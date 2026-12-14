"""e-Defter Yardımcısı: GİB'e gönderilecek (veya gönderilmiş) e-Defter paketini kontrol eder.

Girdi: Luca e-Defter uygulamasının oluşturduğu klasörün zip'i ya da tek tek dosyalar. Bir ay için tipik dosyalar:
    VKN-YYYYAA-Y-000000.xml   yevmiye defteri        VKN-YYYYAA-K-000000.xml   defteri kebir
    VKN-YYYYAA-YB-000000.xml  yevmiye beratı         VKN-YYYYAA-KB-000000.xml  kebir beratı
    VKN-YYYYAA-DR-000000.xml  defter raporu          GIB-VKN-YYYYAA-YB/KB-...  GİB onaylı beratlar
Zip'ler iç içe olabilir (Beratlar.zip, Yevmiyeler.zip...); aynı içerik bir kez sayılır.

Kontroller saf hesaplamadır, hiçbir şeyi değiştirmez. Her bulgu "Ne buldu / Neden önemli / Ne yapmalı" düzenindedir.
Son günler `berat_son_gun` içinde; GİB'in sonradan ilan ettiği uzatmalar bilinmez.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from .parsing import kurus_str

ZIP_SINIR = 300 * 1024 * 1024  # açılmış toplam boyut (sıkıştırma bombasına karşı)
DOSYA_SINIR = 2000
AYLAR = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
ADI_RE = re.compile(r"^(GIB-)?(\d{10,11})-(\d{4})(\d{2})-(Y|K|YB|KB|DR)-(\d+)\.xml$", re.I)


class PaketHatasi(ValueError):
    pass


# ---- Okuma --------------------------------------------------------------------------------------------------------

def _ad(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _c(el, ad):
    return next((c for c in el if _ad(c.tag) == ad), None)


def _t(el, ad) -> str | None:
    c = _c(el, ad) if el is not None else None
    return c.text.strip() if c is not None and c.text and c.text.strip() else None


def _ilk(el, ad) -> str | None:
    for c in el.iter():
        if _ad(c.tag) == ad and c.text and c.text.strip():
            return c.text.strip()
    return None


def _tarih(s):
    try:
        return date.fromisoformat(s.strip()[:10]) if s else None
    except ValueError:
        return None


def _kurus(s) -> int | None:
    if s is None:
        return None
    try:
        return int((Decimal(s.strip().replace(",", ".")) * 100).quantize(Decimal(1)))
    except InvalidOperation:
        return None


@dataclass
class Satir:
    sira: int | None  # lineNumber (yevmiyede ay boyunca artar)
    ana: str
    alt: str | None
    ad: str | None
    tutar: int
    taraf: str | None  # D / C
    tarih: date | None
    belge_turu: str | None
    belge_aciklama: str | None
    belge_no: str | None
    belge_tarihi: date | None
    aciklama: str | None

    @property
    def kod(self) -> str:
        return self.alt or self.ana


@dataclass
class Madde:
    no: str | None  # entryNumber (fiş no)
    sayac: int | None  # entryNumberCounter (yevmiye madde no)
    tarih: date | None
    aciklama: str | None
    toplam_borc: int | None
    toplam_alacak: int | None
    satirlar: list[Satir] = field(default_factory=list)


@dataclass
class Dosya:
    ad: str
    tur: str  # Y, K, YB, KB, DR
    gib: bool  # GİB onaylı berat
    vkn: str | None
    unvan: str | None
    yil: int
    ay: int
    bas: date | None
    bit: date | None
    olusturma: date | None
    program: str | None
    imza: datetime | None = None  # mükellef imzası (berat)
    gib_imza: datetime | None = None  # GİB onay imzası
    maddeler: list[Madde] = field(default_factory=list)
    ozet: dict = field(default_factory=dict)  # DR/berat: (ana hesap, taraf) -> (tutar, adet)


def _imzalar(root) -> list[datetime]:
    out = []
    for el in root.iter():
        if _ad(el.tag) == "SigningTime" and el.text:
            try:
                out.append(datetime.fromisoformat(el.text.strip()))
            except ValueError:
                pass
    return out


def _satir(d) -> Satir:
    hesap = _c(d, "account")
    sub = _c(hesap, "accountSub") if hesap is not None else None
    taraf = (_t(d, "debitCreditCode") or "").upper()[:1] or None
    return Satir(sira=int(x) if (x := _t(d, "lineNumber")) and x.isdigit() else None,
                 ana=_t(hesap, "accountMainID") or "" if hesap is not None else "",
                 alt=_t(sub, "accountSubID"),
                 ad=_t(sub, "accountSubDescription") or _t(hesap, "accountMainDescription") if hesap is not None else None,
                 tutar=_kurus(_t(d, "amount")) or 0, taraf=taraf if taraf in ("D", "C") else None,
                 tarih=_tarih(_t(d, "postingDate")), belge_turu=_t(d, "documentType"),
                 belge_aciklama=_t(d, "documentTypeDescription"), belge_no=_t(d, "documentNumber"),
                 belge_tarihi=_tarih(_t(d, "documentDate")), aciklama=_t(d, "detailComment"))


def dosya_oku(ad: str, data: bytes) -> Dosya | None:
    """Tek bir XML'i okur; e-Defter dosyası değilse None."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    kok = _ad(root.tag)
    if kok not in ("defter", "berat", "defterraporu"):
        return None
    m = ADI_RE.match(ad)
    vkn = None
    for el in root.iter():
        if _ad(el.tag) == "identifier" and el.text and el.text.strip():
            vkn = el.text.strip()
            break
    unvan = None
    for el in root.iter():
        if _ad(el.tag) == "organizationIdentifiers":
            unvan = _t(el, "organizationIdentifier")
            break
    tip = (_ilk(root, "entriesType") or "").lower()
    if kok == "defterraporu":
        tur = "DR"
    elif kok == "berat":
        tur = "YB" if tip == "journal" else "KB"
    else:
        tur = "Y" if tip == "journal" else "K"
    bas, bit = _tarih(_ilk(root, "periodCoveredStart")), _tarih(_ilk(root, "periodCoveredEnd"))
    if m:
        yil, ay = int(m.group(3)), int(m.group(4))
    elif bas:
        yil, ay = bas.year, bas.month
    else:
        return None
    imzalar = _imzalar(root)
    gib = kok == "berat" and (bool(m and m.group(1)) or len(imzalar) > 1)
    f = Dosya(ad=ad, tur=tur, gib=gib, vkn=vkn or (m.group(2) if m else None), unvan=unvan, yil=yil, ay=ay, bas=bas, bit=bit,
              olusturma=_tarih(_ilk(root, "creationDate")), program=_ilk(root, "sourceApplication"),
              imza=imzalar[0] if imzalar else None, gib_imza=imzalar[-1] if gib and len(imzalar) > 1 else None)
    basliklar = [el for el in root.iter() if _ad(el.tag) == "entryHeader"]
    if tur in ("Y", "K"):
        for h in basliklar:
            sayac = _t(h, "entryNumberCounter")
            f.maddeler.append(Madde(no=_t(h, "entryNumber"), sayac=int(sayac) if sayac and sayac.isdigit() else None,
                                    tarih=_tarih(_t(h, "enteredDate")), aciklama=_t(h, "entryComment"),
                                    toplam_borc=_kurus(_t(h, "totalDebit")), toplam_alacak=_kurus(_t(h, "totalCredit")),
                                    satirlar=[_satir(d) for d in h if _ad(d.tag) == "entryDetail"]))
    else:
        for h in basliklar:
            for d in (x for x in h if _ad(x.tag) == "entryDetail"):
                hesap = _c(d, "account")
                ana = _t(hesap, "accountMainID") if hesap is not None else None
                taraf = (_t(d, "debitCreditCode") or "").upper()[:1]
                if ana and taraf in ("D", "C"):
                    adet = _t(d, "documentApplyToNumber")
                    f.ozet[(ana, taraf)] = (_kurus(_t(d, "amount")) or 0, int(adet) if adet and adet.isdigit() else None,
                                            _t(hesap, "accountMainDescription"))
    return f


def _xmller(ad: str, data: bytes, out: list, toplam: list, derinlik=0):
    if ad.lower().endswith(".xml"):
        out.append((ad.rsplit("/", 1)[-1], data))
        return
    if not ad.lower().endswith(".zip") or derinlik > 3:
        return
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PaketHatasi(f"{ad} açılamadı (bozuk ZIP).")
    for info in zf.infolist():
        if info.is_dir() or info.flag_bits & 0x1:
            continue
        isim = info.filename.replace("\\", "/")
        if not isim.lower().endswith((".xml", ".zip")) or "__macosx" in isim.lower():
            continue
        toplam[0] += info.file_size
        if toplam[0] > ZIP_SINIR or len(out) > DOSYA_SINIR:
            raise PaketHatasi("Paket çok büyük. Ay ay yükleyin.")
        _xmller(isim, zf.read(info), out, toplam, derinlik + 1)


def paket_oku(dosyalar: list[tuple[str, bytes]]) -> list[Dosya]:
    """Yüklenen dosyalardan (xml/zip) e-Defter dosyalarını çıkarır. Aynı içerik bir kez alınır."""
    ham, toplam = [], [0]
    for ad, data in dosyalar:
        _xmller(ad, data, ham, toplam)
    gorulen, out = set(), []
    for ad, data in ham:
        h = hashlib.sha256(data).hexdigest()
        if h in gorulen:
            continue
        gorulen.add(h)
        if (f := dosya_oku(ad, data)) is not None:
            out.append(f)
    return out


# ---- Son günler ---------------------------------------------------------------------------------------------------

def _ay_ekle(y, m, n):
    m += n
    return y + (m - 1) // 12, (m - 1) % 12 + 1


def berat_son_gun(yil: int, ay: int, kurum: bool, uc_aylik: bool = False) -> date:
    """Berat son günü (Elektronik Defter Genel Tebliği Sıra No 1; Sıra No 5 ve 6 ile değişik).

    Aylık yükleme: ilgili ayı izleyen 4. ayın 10'u (gelir vergisi mükellefleri) veya 14'ü (kurumlar ve diğerleri).
    Üç aylık (geçici vergi dönemleri bazında) yükleme: dönemin son ayını izleyen 3. ayın 10'u / 14'ü
    (Ocak–Mart → Haziran, Nisan–Haziran → Eylül, Temmuz–Eylül → Aralık); dönemin her ayı aynı günü paylaşır.
    Hesap döneminin son ayı / son dönemi (Ekim–Aralık üç aylıkta, Aralık aylıkta): gelir vergisinde Nisan 10,
    kurumlarda Mayıs 14 (yıllık beyan ayını izleyen ay). Tatile denk gelirse ilk iş gününe kayar.
    GİB'in uzatma sirkülerleri ayrıca kontrol edilmelidir.
    """
    from .takip import kaydir
    if uc_aylik:
        ay = ((ay - 1) // 3 + 1) * 3  # çeyreğin son ayı
    if ay == 12:
        d = date(yil + 1, 5, 14) if kurum else date(yil + 1, 4, 10)
    else:
        y, m = _ay_ekle(yil, ay, 3 if uc_aylik else 4)
        d = date(y, m, 14 if kurum else 10)
    return kaydir(d)


def ceyrek_adi(yil: int, ay: int) -> str:
    bas = ((ay - 1) // 3) * 3 + 1
    return f"{AYLAR[bas - 1]}–{AYLAR[bas + 1]} {yil}"


def kurum_mu(sirket_turu: str | None, unvan: str) -> bool:
    from .gecici import mukellef_turu
    return mukellef_turu(sirket_turu, unvan) == "kurum"


# ---- Kontroller ---------------------------------------------------------------------------------------------------

@dataclass
class Bulgu:
    kod: str
    baslik: str
    seviye: str  # Kritik, Yüksek, Orta, Bilgi
    ne_buldu: str
    neden: str
    ne_yapmali: str
    ornekler: list[str] = field(default_factory=list)


@dataclass
class AyRaporu:
    yil: int
    ay: int
    dosyalar: dict  # tur -> Dosya (GİB onaylı beratlar "GYB"/"GKB")
    bulgular: list[Bulgu]
    gecen: list[str]  # geçen kontrollerin kısa listesi
    madde_sayisi: int = 0
    satir_sayisi: int = 0
    toplam_borc: int = 0
    son_gun: date | None = None
    gib_onay: datetime | None = None
    hesaplar: dict = field(default_factory=dict)  # ana hesap -> [borç, alacak] (yevmiyeden)

    @property
    def ad(self) -> str:
        return f"{AYLAR[self.ay - 1]} {self.yil}"

    @property
    def durum(self) -> str:
        if any(b.seviye in ("Kritik", "Yüksek") for b in self.bulgular):
            return "hata"
        if any(b.seviye == "Orta" for b in self.bulgular):
            return "uyari"
        return "temiz"


@dataclass
class PaketRaporu:
    vkn: str | None
    unvan: str | None
    aylar: list[AyRaporu]
    genel: list[Bulgu]  # paket düzeyi (kimlik, eksik ay)
    dosya_sayisi: int


def _tl(k: int) -> str:
    return kurus_str(k) + " TL"


def _toplamlar(maddeler, anahtar):
    t = defaultdict(lambda: [0, 0, 0])
    for m in maddeler:
        for s in m.satirlar:
            x = t[anahtar(s)]
            x[0 if s.taraf == "D" else 1] += s.tutar
            x[2] += 1
    return t


def _ay_kontrol(yil, ay, ds: dict, onceki_son: int | None, kurum: bool, mizan: dict | None,
                uc_aylik: bool = False) -> AyRaporu:
    b: list[Bulgu] = []
    gecen: list[str] = []
    y, k = ds.get("Y"), ds.get("K")
    ay_bas = date(yil, ay, 1)
    ay_son = date(*_ay_ekle(yil, ay, 1), 1) - timedelta(days=1)
    r = AyRaporu(yil, ay, ds, b, gecen, son_gun=berat_son_gun(yil, ay, kurum, uc_aylik))

    eksik = [ad for tur, ad in (("Y", "yevmiye defteri"), ("K", "defteri kebir")) if tur not in ds]
    if eksik:
        b.append(Bulgu("E-01", "Defter dosyası eksik", "Yüksek",
                       f"{r.ad} için {' ve '.join(eksik)} dosyası pakette yok.",
                       "Yevmiye ve kebir birlikte gönderilir; biri eksikse berat alınamaz ve aşağıdaki karşılaştırmalar yapılamaz.",
                       "Luca e-Defter ekranından ilgili ayın dosyalarını yeniden dışa aktarıp ekleyin."))
    if y is None:
        return r
    r.madde_sayisi = len(y.maddeler)
    r.satir_sayisi = sum(len(m.satirlar) for m in y.maddeler)
    r.toplam_borc = sum(s.tutar for m in y.maddeler for s in m.satirlar if s.taraf == "D")

    # E-02 madde denkliği ve başlık toplamları
    denk, baslik = [], []
    for m in y.maddeler:
        db = sum(s.tutar for s in m.satirlar if s.taraf == "D")
        ca = sum(s.tutar for s in m.satirlar if s.taraf == "C")
        if db != ca:
            denk.append(f"Madde {m.sayac or m.no} ({m.tarih:%d.%m.%Y}): borç {_tl(db)}, alacak {_tl(ca)}" if m.tarih else
                        f"Madde {m.sayac or m.no}: borç {_tl(db)}, alacak {_tl(ca)}")
        if (m.toplam_borc is not None and m.toplam_borc != db) or (m.toplam_alacak is not None and m.toplam_alacak != ca):
            baslik.append(f"Madde {m.sayac or m.no}: başlıkta {_tl(m.toplam_borc or 0)} / {_tl(m.toplam_alacak or 0)}, "
                          f"satırlarda {_tl(db)} / {_tl(ca)}")
    if denk:
        b.append(Bulgu("E-02", "Borç ve alacağı eşit olmayan madde", "Kritik",
                       f"{len(denk)} yevmiye maddesinde borç toplamı alacak toplamına eşit değil.",
                       "Denk olmayan maddeyle e-Defter GİB doğrulamasından geçmez; mizan ve beyannameler de bozulur.",
                       "Maddeyi Luca'da açıp eksik veya fazla satırı düzeltin, sonra e-Defteri yeniden oluşturun.", denk[:20]))
    else:
        gecen.append("Bütün maddelerde borç = alacak")
    if baslik:
        b.append(Bulgu("E-03", "Madde toplamı satırlarla tutmuyor", "Yüksek",
                       f"{len(baslik)} maddede başlıktaki toplam ile satırların toplamı farklı.",
                       "Dosya bozulmuş ya da elle değiştirilmiş olabilir; GİB doğrulamasında hata verir.",
                       "e-Defteri Luca'dan yeniden oluşturun; dosyayı elle düzenlemeyin.", baslik[:20]))

    # E-04 madde numarası sürekliliği
    sayaclar = [m.sayac for m in y.maddeler if m.sayac is not None]
    sorun = []
    if len(sayaclar) != len(y.maddeler):
        sorun.append(f"{len(y.maddeler) - len(sayaclar)} maddede yevmiye madde numarası yok")
    beklenen = (onceki_son + 1) if onceki_son is not None else (1 if ay == 1 else None)
    if sayaclar:
        if beklenen is not None and sayaclar[0] != beklenen:
            sorun.append(f"Ay {sayaclar[0]} numarasıyla başlıyor; önceki aydan sonra {beklenen} bekleniyordu"
                         if onceki_son is not None else f"Yılın ilk ayı {sayaclar[0]} numarasıyla başlıyor; 1 bekleniyordu")
        for a, c in zip(sayaclar, sayaclar[1:]):
            if c == a:
                sorun.append(f"{a} numarası iki kez kullanılmış")
            elif c != a + 1:
                sorun.append(f"{a} ile {c} arasında numara atlanmış" if c > a else f"{a} sonrasında {c} geliyor (geri gidiyor)")
    if sorun:
        b.append(Bulgu("E-04", "Yevmiye madde numaralarında boşluk veya tekrar", "Yüksek",
                       f"Yevmiye madde numaraları kesintisiz artmıyor ({len(sorun)} yerde).",
                       "Yevmiye madde numarası yıl boyunca müteselsil olmalıdır; boşluk veya tekrar, silinmiş ya da sonradan eklenmiş kayıt izlenimi verir.",
                       "Luca'da fiş numaralarını yeniden sıralayın (madde numarası ver) ve e-Defteri yeniden oluşturun. "
                       "Önceki ay zaten berat aldıysa önce o ayın son numarasını kontrol edin.", sorun[:20]))
    else:
        gecen.append("Madde numaraları kesintisiz")

    # E-05 tarih sırası ve dönem dışı tarih
    tarih_sorun = []
    onceki = None
    for m in y.maddeler:
        if m.tarih is None:
            tarih_sorun.append(f"Madde {m.sayac or m.no}: tarih yok")
            continue
        if not (ay_bas <= m.tarih <= ay_son):
            tarih_sorun.append(f"Madde {m.sayac or m.no}: {m.tarih:%d.%m.%Y} tarihi {r.ad} dışında")
        if onceki and m.tarih < onceki[1]:
            tarih_sorun.append(f"Madde {m.sayac or m.no} ({m.tarih:%d.%m.%Y}), önceki madde {onceki[0]} ({onceki[1]:%d.%m.%Y}) tarihinden önce")
        onceki = (m.sayac or m.no, m.tarih)
    if tarih_sorun:
        b.append(Bulgu("E-05", "Tarih sırası bozuk veya dönem dışı kayıt", "Yüksek",
                       f"{len(tarih_sorun)} maddede tarih sırası veya dönem sorunu var.",
                       "Yevmiye maddeleri tarih sırasıyla numaralanır; dönem dışı veya geriye giden tarih GİB doğrulamasında hata verir ya da incelemede soru doğurur.",
                       "Luca'da fişleri tarihe göre sıralayıp madde numaralarını yeniden verin; dönem dışı fişi doğru aya taşıyın.",
                       tarih_sorun[:20]))
    else:
        gecen.append("Tarih sırası doğru, dönem dışı kayıt yok")

    # E-06 belge bilgileri
    belge = []
    for m in y.maddeler:
        for s in m.satirlar:
            eksik = []
            if not s.belge_turu:
                eksik.append("belge türü")
            elif s.belge_turu == "other" and not s.belge_aciklama:
                eksik.append("belge türü açıklaması ('diğer' seçilmiş)")
            if s.belge_turu and s.belge_turu != "other" and not s.belge_no:
                eksik.append("belge numarası")
            if s.belge_turu and s.belge_turu != "other" and not s.belge_tarihi:
                eksik.append("belge tarihi")
            if eksik:
                belge.append(f"Madde {m.sayac or m.no}, {s.kod}: {', '.join(eksik)} yok")
            elif s.belge_tarihi and m.tarih and s.belge_tarihi > m.tarih:
                belge.append(f"Madde {m.sayac or m.no}, {s.kod}: belge tarihi ({s.belge_tarihi:%d.%m.%Y}) kayıt tarihinden sonra")
    if belge:
        b.append(Bulgu("E-06", "Belge bilgisi eksik satır", "Orta",
                       f"{len(belge)} satırda belge türü, numarası veya tarihi eksik ya da hatalı.",
                       "e-Defterde her kaydın dayandığı belge gösterilmelidir; eksik belge bilgisi GİB doğrulamasında hata ya da incelemede soru doğurur.",
                       "Luca'da ilgili fiş satırlarına belge türü, numara ve tarih girin. Fatura dışı belgede 'diğer' seçip açıklama yazın.",
                       belge[:20]))
    else:
        gecen.append("Belge bilgileri tam")

    # E-07 yevmiye–kebir
    if k is not None:
        ty = _toplamlar(y.maddeler, lambda s: s.kod)
        tk = _toplamlar(k.maddeler, lambda s: s.kod)
        fark = []
        for kod in sorted(set(ty) | set(tk)):
            a, c = ty.get(kod, [0, 0, 0]), tk.get(kod, [0, 0, 0])
            if a[0] != c[0] or a[1] != c[1]:
                fark.append(f"{kod}: yevmiye {_tl(a[0])} / {_tl(a[1])}, kebir {_tl(c[0])} / {_tl(c[1])}")
            elif a[2] != c[2]:
                fark.append(f"{kod}: yevmiyede {a[2]} satır, kebirde {c[2]} satır")
        if fark:
            b.append(Bulgu("E-07", "Yevmiye ile kebir tutmuyor", "Kritik",
                           f"{len(fark)} hesapta yevmiye ve kebir toplamları farklı.",
                           "Kebir yevmiyeden oluşur; ikisi farklıysa dosyalar farklı zamanlarda oluşturulmuştur ve beratlar birbirini tutmaz.",
                           "İki defteri Luca'da aynı anda yeniden oluşturun; arada fiş değiştiyse önce düzeltmeyi bitirin.", fark[:20]))
        else:
            gecen.append("Yevmiye ve kebir hesap hesap aynı")

    # E-08 defter raporu (DR) ve beratlardaki özet tutarlar
    ana_t = _toplamlar(y.maddeler, lambda s: s.ana)
    satir_say = defaultdict(int)
    for m in y.maddeler:
        for s in m.satirlar:
            satir_say[(s.ana, s.taraf)] += 1
    for tur, ad, kod in (("DR", "defter raporu", "E-08"), ("YB", "yevmiye beratı", "E-09"), ("KB", "kebir beratı", "E-09")):
        f = ds.get(tur) or ds.get("G" + tur)
        if f is None or not f.ozet:
            continue
        fark = []
        for (ana, taraf), (tutar, adet, ad_) in sorted(f.ozet.items()):
            defter = ana_t.get(ana, [0, 0, 0])[0 if taraf == "D" else 1]
            yon = "borç" if taraf == "D" else "alacak"
            if defter != tutar:
                fark.append(f"{ana} {ad_ or ''} {yon}: {ad} {_tl(tutar)}, yevmiye {_tl(defter)}")
            elif tur == "DR" and adet is not None and adet != satir_say.get((ana, taraf), 0):
                fark.append(f"{ana} {ad_ or ''} {yon}: {ad} {adet} satır, yevmiye {satir_say.get((ana, taraf), 0)} satır")
        if tur == "DR":
            for ana in sorted(set(ana_t) - {a for a, _ in f.ozet}):
                fark.append(f"{ana}: yevmiyede hareket var, defter raporunda yok")
        if fark:
            b.append(Bulgu(kod, f"{ad[0].upper() + ad[1:]} yevmiyeyle tutmuyor", "Kritik",
                           f"{ad[0].upper() + ad[1:]} ile yevmiye defteri {len(fark)} kalemde farklı.",
                           "Berat ve defter raporu defterin özetidir; farklıysa defter beratı aldıktan sonra değişmiş ya da yanlış dosya eklenmiştir.",
                           "Beratı alınmış ay ise defteri değiştirmeyin; doğru dosyanın eklendiğini kontrol edin. "
                           "Berat alınmadıysa e-Defteri ve beratı yeniden oluşturun.", fark[:20]))
        else:
            gecen.append(f"{ad[0].upper() + ad[1:]} yevmiyeyle aynı")

    # E-10 mizan karşılaştırması. mizan: {"hesaplar": {ana: (b, a)}, "onceki": {ana: (b, a)} (yılbaşından ise önceki
    # ayların e-Defter toplamı), "aralik": "01.01.2026–31.03.2026"}
    if mizan is not None:
        fark = []
        onceki = mizan.get("onceki") or {}
        hesaplar = mizan["hesaplar"]
        for ana in sorted(set(ana_t) | set(hesaplar) | set(onceki)):
            a = ana_t.get(ana, [0, 0, 0])
            ob, oa = onceki.get(ana, (0, 0))
            eb, ea = a[0] + ob, a[1] + oa
            mb, ma = hesaplar.get(ana, (0, 0))
            if abs(eb - mb) > 1 or abs(ea - ma) > 1:
                fark.append(f"{ana}: e-Defter {_tl(eb)} / {_tl(ea)}, Luca mizanı {_tl(mb)} / {_tl(ma)}")
        kapsam = f" ({mizan['aralik']} toplamı)" if mizan.get("aralik") and onceki else ""
        if fark:
            b.append(Bulgu("E-10", "e-Defter Luca mizanıyla tutmuyor", "Yüksek",
                           f"{len(fark)} ana hesapta e-Defter toplamı Denetçi'ye yüklenen Luca mizanından farklı{kapsam}.",
                           "e-Defter oluşturulduktan sonra Luca'da kayıt değişmiş olabilir; beyannameler mizandan, berat e-Defterden alınır ve ikisi ayrışır.",
                           "Farklı hesapların fişlerini Luca'da kontrol edin. Mizan daha güncelse e-Defteri yeniden oluşturun (berat alınmadıysa).",
                           fark[:20]))
        else:
            gecen.append("Luca mizanıyla aynı")
    r.hesaplar = {k: [v[0], v[1]] for k, v in ana_t.items()}

    # Berat durumu (bilgi)
    gy, gk = ds.get("GYB"), ds.get("GKB")
    if gy or gk:
        r.gib_onay = max(x.gib_imza or x.imza for x in (gy, gk) if x)
        gecen.append(f"GİB onaylı berat var ({r.gib_onay:%d.%m.%Y})")
        if gy is None or gk is None:
            b.append(Bulgu("E-11", "GİB onaylı beratlardan biri yok", "Orta",
                           f"{'Yevmiye' if gy is None else 'Kebir'} beratının GİB onaylı hali pakette yok.",
                           "Yevmiye ve kebir beratı birlikte onaylanır; biri yoksa yükleme yarım kalmış olabilir.",
                           "e-Defter uygulamasında ayın berat durumuna bakın; GİB onaylı beratı indirip saklayın."))
    return r


def mizan_hareketleri(satirlar, acilis_dahil: bool = False) -> dict:
    """TrialBalanceLine listesinden ana hesap bazında (borç, alacak) hareket. acilis_dahil: yılbaşından alınmış mizanda
    açılış kolonu da hareket sayılır (e-Defterde açılış fişi yevmiyededir)."""
    t = defaultdict(lambda: [0, 0])
    for ln in satirlar:
        if not ln.is_leaf:
            continue
        ana = re.split(r"[.\- ]", ln.hesap_kodu.strip(), maxsplit=1)[0][:3]
        t[ana][0] += (ln.borc or 0) + ((ln.acilis_borc or 0) if acilis_dahil else 0)
        t[ana][1] += (ln.alacak or 0) + ((ln.acilis_alacak or 0) if acilis_dahil else 0)
    return {k: tuple(v) for k, v in t.items()}


def kontrol_et(dosyalar: list[Dosya], vkn: str | None = None, unvan: str | None = None, kurum: bool = True,
               mizanlar: dict | None = None, onceki_sayac: dict | None = None, uc_aylik: bool = False) -> PaketRaporu:
    """mizanlar: {(yil, ay): {ana: (borç, alacak)}}; onceki_sayac: {(yil, ay): son madde no} (daha önce kontrol edilmiş aylar)."""
    if not dosyalar:
        raise PaketHatasi("Pakette e-Defter dosyası bulunamadı. Luca e-Defter klasörünü zip'leyip ya da XML dosyalarını yükleyin.")
    genel: list[Bulgu] = []
    vknler = {f.vkn for f in dosyalar if f.vkn}
    if len(vknler) > 1:
        genel.append(Bulgu("E-12", "Pakette birden fazla mükellef var", "Kritik",
                           f"Dosyalarda farklı vergi numaraları var: {', '.join(sorted(vknler))}.",
                           "Başka mükellefin dosyası karışmışsa yanlış defter kontrol edilir veya gönderilir.",
                           "Paketi mükellef bazında ayırıp tekrar yükleyin."))
    if vkn and vknler and vkn not in vknler:
        genel.append(Bulgu("E-12", "Dosyalar başka mükellefe ait", "Kritik",
                           f"Dosyalardaki vergi numarası ({', '.join(sorted(vknler))}) seçili mükellefin numarasıyla ({vkn}) aynı değil.",
                           "Yanlış mükellefin defteri kontrol ediliyor olabilir.",
                           "Doğru mükellefi seçin ya da mükellef kartındaki VKN'yi düzeltin."))
    aylar: dict[tuple, dict] = defaultdict(dict)
    for f in dosyalar:
        anahtar = ("G" + f.tur) if f.gib else f.tur
        aylar[(f.yil, f.ay)].setdefault(anahtar, f)
    sirali = sorted(aylar)
    # Eksik aylar (yevmiyesi olan ilk ve son ay arasında)
    yevmiyeli = [a for a in sirali if "Y" in aylar[a]]
    if len(yevmiyeli) > 1:
        ilk, son = yevmiyeli[0], yevmiyeli[-1]
        a, eksik = ilk, []
        while a < son:
            a = _ay_ekle(*a, 1)
            if a not in aylar or "Y" not in aylar[a]:
                eksik.append(f"{AYLAR[a[1] - 1]} {a[0]}")
        if eksik:
            genel.append(Bulgu("E-13", "Arada eksik ay var", "Orta",
                               f"Pakette {', '.join(eksik)} için yevmiye yok.",
                               "Madde numarası sürekliliği aylar arasında kontrol edilir; eksik ay olunca bu kontrol yapılamaz.",
                               "Eksik ayların dosyalarını da ekleyin (bilerek yüklemediyseniz önemsemeyin)."))
    raporlar, son_sayac = [], None
    onceki_sayac = onceki_sayac or {}
    for (yil, ay) in sirali:
        onceki = _ay_ekle(yil, ay, -1)
        if son_sayac is not None and onceki in [(r.yil, r.ay) for r in raporlar]:
            bas = son_sayac
        else:
            bas = onceki_sayac.get(onceki)
        r = _ay_kontrol(yil, ay, aylar[(yil, ay)], bas, kurum, (mizanlar or {}).get((yil, ay)), uc_aylik)
        raporlar.append(r)
        y = aylar[(yil, ay)].get("Y")
        sayaclar = [m.sayac for m in y.maddeler if m.sayac is not None] if y else []
        son_sayac = max(sayaclar) if sayaclar else None
    ilk = next((f for f in dosyalar if f.unvan), dosyalar[0])
    return PaketRaporu(vkn=next(iter(vknler)) if len(vknler) == 1 else vkn, unvan=ilk.unvan or unvan, aylar=raporlar,
                       genel=genel, dosya_sayisi=len(dosyalar))


def son_sayac(rapor: AyRaporu) -> int | None:
    y = rapor.dosyalar.get("Y")
    s = [m.sayac for m in y.maddeler if m.sayac is not None] if y else []
    return max(s) if s else None
