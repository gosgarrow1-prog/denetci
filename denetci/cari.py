"""Mükellefe gönderilen cari bakiye sayfası: alıcılar (120, 121, 340) ve satıcılar (320, 321, 159) için bakiye ve
hareket dökümü, alacak/borç yaşlandırması ve karşı firmayla mutabakat.

Veri, mükellefin en son yüklenen döneminden alınır (yeni dosya yüklenince sayfa kendiliğinden güncellenir).
Her cari (alt hesap) için kaynak sırası:
  1. Muavin (nakli yekün dahil) — cari muavinde varsa.
  2. Yılbaşından yevmiye (açılış fişi dahil).
  3. Dönem yevmiyesi; dönem başı devri mizandaki kapanış bakiyesinden geriye hesaplanır.
  4. Yalnızca mizan: hareket yok, yalnızca bakiye.
Tutarlar kuruştur. Net bakiye: borç +, alacak −.
"""

import secrets
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select

from .models import CariBaglanti, CariBildirim, CariMutabakat, CariOnay, Period

TUR_SINIF = {"Tahsilat": "tahsilat", "Satış": "satis", "Ödeme": "odeme", "Alış": "alis", "İade": "iade", "Devir": "devir",
             "Senet": "senet", "Avans": "avans", "Mahsup": "mahsup"}
GRUPLAR = {"alici": ("120", "Alıcılar"), "satici": ("320", "Satıcılar")}
# Ana hesap -> (grup, kısa ad). Alıcı tarafı: müşterilerle ilgili hesaplar; satıcı tarafı: tedarikçilerle ilgili.
HESAPLAR = {"120": ("alici", ""), "121": ("alici", "Alacak senedi"), "340": ("alici", "Alınan avans"),
            "320": ("satici", ""), "321": ("satici", "Borç senedi"), "159": ("satici", "Verilen avans")}
YAS_DILIMLERI = ("0–30 gün", "31–60 gün", "61–90 gün", "90+ gün")


@dataclass
class Hareket:
    tarih: date | None
    fis: str
    aciklama: str
    borc: int
    alacak: int
    bakiye: int = 0
    tur: str = ""  # Tahsilat, Satış, Ödeme, Alış, İade, Devir

    @property
    def sinif(self) -> str:
        return TUR_SINIF.get(self.tur, "diger")


@dataclass
class Cari:
    kod: str
    ad: str
    grup: str  # alici, satici
    devir: int = 0
    devir_bilinmiyor: bool = False
    hareketler: list = field(default_factory=list)
    bakiye: int = 0
    yas: list | None = None  # açık bakiyenin fatura tarihine göre dağılımı (YAS_DILIMLERI); yalnızca 120/320

    @property
    def ana(self) -> str:
        return self.kod[:3]

    @property
    def tip(self) -> str:
        """Ana hesabın kısa adı (120/320 için boş)."""
        return HESAPLAR.get(self.ana, ("", ""))[1]

    @property
    def gecikmis(self) -> int:
        return self.yas[3] if self.yas else 0

    @property
    def tahsilat_odeme(self) -> int:
        """Dönemdeki toplam tahsilat (alıcı) veya ödeme (satıcı)."""
        t = "Tahsilat" if self.grup == "alici" else "Ödeme"
        return sum(h.alacak if self.grup == "alici" else h.borc for h in self.hareketler if h.tur == t)

    @property
    def son_hareket(self):
        return self.hareketler[-1].tarih if self.hareketler else None


@dataclass
class CariOzet:
    tarih: date | None = None  # kayıtların işlendiği son tarih (dönem sonu)
    donem: Period | None = None
    kaynak: str = ""
    alicilar: list = field(default_factory=list)
    saticilar: list = field(default_factory=list)

    def toplam(self, grup: str) -> int:
        return sum(c.bakiye for c in (self.alicilar if grup == "alici" else self.saticilar))

    @property
    def bos(self) -> bool:
        return not self.alicilar and not self.saticilar

    def yas(self, grup: str) -> list:
        """Gruptaki tüm carilerin yaş dilimleri toplamı."""
        out = [0, 0, 0, 0]
        for c in (self.alicilar if grup == "alici" else self.saticilar):
            for i, v in enumerate(c.yas or ()):
                out[i] += v
        return out

    def gecikmis_sayisi(self, grup: str) -> int:
        return sum(1 for c in (self.alicilar if grup == "alici" else self.saticilar) if c.gecikmis)

    def bul(self, kod: str):
        return next((x for x in self.alicilar + self.saticilar if x.kod == kod), None)


def _grup(kod: str):
    """Cari alt hesabının grubu (alici/satici); ana hesabın kendisi veya başka hesaplar için None."""
    ana = kod[:3]
    if ana in HESAPLAR and len(kod) > 3:
        return HESAPLAR[ana][0]
    return None


def _tur(grup: str, borc: int, alacak: int, aciklama: str, fis_tipi: str | None, ana: str = "") -> str:
    metin = f"{aciklama or ''} {fis_tipi or ''}".lower().replace("İ", "i").replace("I", "ı")
    if "açılış" in metin or "acilis" in metin or "devir" in metin:
        return "Devir"
    if "iade" in metin:
        return "İade"
    b = borc > alacak
    if ana == "121":
        return "Senet" if b else "Tahsilat"
    if ana == "321":
        return "Ödeme" if b else "Senet"
    if ana == "340":
        return "Mahsup" if b else "Avans"
    if ana == "159":
        return "Avans" if b else "Mahsup"
    if grup == "alici":
        return "Satış" if b else "Tahsilat"
    return "Ödeme" if b else "Alış"


def yaslandir(cr: "Cari", tarih: date) -> list | None:
    """Açık bakiyeyi en yeni faturalardan geriye doğru dağıtır (ilk giren ilk kapanır) ve fatura tarihine göre
    0–30 / 31–60 / 61–90 / 90+ gün dilimlerine ayırır. Yalnızca 120 ve 320 hesaplarında, olağan yönlü bakiyede.
    Faturalarla karşılanamayan kısım dönem başı devridir; yılbaşından önceye ait sayılır."""
    if cr.ana not in ("120", "320") or tarih is None:
        return None
    yon = 1 if cr.grup == "alici" else -1
    kalan = cr.bakiye * yon
    dil = [0, 0, 0, 0]
    if kalan <= 0:
        return dil

    def ekle(t, tutar):
        gun = (tarih - t).days if t else 999
        dil[0 if gun <= 30 else 1 if gun <= 60 else 2 if gun <= 90 else 3] += tutar

    for h in reversed(cr.hareketler):
        artis = (h.borc - h.alacak) * yon
        if h.tur == "Devir" or artis <= 0:
            continue
        pay = min(kalan, artis)
        ekle(h.tarih, pay)
        kalan -= pay
        if kalan == 0:
            return dil
    ilk = cr.hareketler[0].tarih if cr.hareketler else None
    ekle(date(ilk.year, 1, 1) if ilk else None, kalan)
    return dil


def _sirala(cariler) -> list:
    """Firma adına göre; aynı firmanın senet/avans hesabı ana carisinin hemen altında."""
    from .web.app import tr_sira
    return sorted(cariler, key=lambda c: (tr_sira(c.ad), c.ana not in ("120", "320"), c.ana))


def hesapla(ctx) -> CariOzet:
    """Kontrol bağlamından (checks.engine.build_context) cari özeti."""
    oz = CariOzet(tarih=ctx.period_end)
    adlar = {}
    for ln in (ctx.mizan or []):
        if ln.hesap_adi:
            adlar[ln.hesap_kodu] = ln.hesap_adi
    for src in (ctx.ytd, ctx.yevmiye, ctx.kebir):
        for j in src or []:
            if j.hesap_adi and _grup(j.hesap_kodu):
                adlar.setdefault(j.hesap_kodu, j.hesap_adi)

    mizan_bakiye = {}
    if ctx.mizan and not ctx.mizan_hareket:
        for ln in ctx.leaves:
            if _grup(ln.hesap_kodu):
                if ln.bakiye_borc is not None or ln.bakiye_alacak is not None:
                    mizan_bakiye[ln.hesap_kodu] = (ln.bakiye_borc or 0) - (ln.bakiye_alacak or 0)
                else:
                    mizan_bakiye[ln.hesap_kodu] = (ln.acilis_borc or 0) - (ln.acilis_alacak or 0) + ln.borc - ln.alacak

    def topla(src, son=ctx.period_end, ilk=None):
        out = {}
        for j in src or []:
            if _grup(j.hesap_kodu) and j.tarih <= son and (ilk is None or j.tarih >= ilk):
                out.setdefault(j.hesap_kodu, []).append(j)
        return out

    muavin = topla(ctx.muavin)
    muavin_devir = {}
    for o in ctx.openings.get("muavin", []):
        if _grup(o.hesap_kodu):
            muavin_devir[o.hesap_kodu] = muavin_devir.get(o.hesap_kodu, 0) + o.borc - o.alacak
    ytd = topla(ctx.ytd)
    donem = topla(ctx.yevmiye, ilk=ctx.period_start)

    kaynaklar = set()
    kodlar = set(muavin) | set(muavin_devir) | set(ytd) | set(donem) | set(mizan_bakiye)
    # Alt hesabı olan ara seviye kodları (ör. 120.01 altında 120.01.001) cari sayılmaz.
    kodlar = {k for k in kodlar if not any(x != k and x.startswith(k + ".") for x in kodlar)}
    for kod in kodlar:
        g = _grup(kod)
        c = Cari(kod, adlar.get(kod) or kod, g)
        if kod in muavin or kod in muavin_devir:
            satirlar, c.devir = muavin.get(kod, []), muavin_devir.get(kod, 0)
            kaynaklar.add("muavin")
        elif kod in ytd:
            satirlar = ytd[kod]
            kaynaklar.add("yılbaşından yevmiye")
        elif kod in donem:
            satirlar = donem[kod]
            hareket = sum(j.borc - j.alacak for j in satirlar)
            if kod in mizan_bakiye:
                c.devir = mizan_bakiye[kod] - hareket
            else:
                c.devir_bilinmiyor = True
            kaynaklar.add("yevmiye")
        else:
            satirlar = []
            c.devir = mizan_bakiye[kod]
            kaynaklar.add("mizan")
        bakiye = c.devir
        for j in sorted(satirlar, key=lambda j: (j.tarih, j.id or 0)):
            bakiye += j.borc - j.alacak
            c.hareketler.append(Hareket(j.tarih, j.evrak_no or "", j.aciklama or "", j.borc, j.alacak,
                                        bakiye, _tur(g, j.borc, j.alacak, j.aciklama, j.fis_tipi, kod[:3])))
        c.bakiye = bakiye
        c.yas = yaslandir(c, ctx.period_end)
        if c.bakiye == 0 and not any(h.borc or h.alacak for h in c.hareketler):
            continue
        (oz.alicilar if g == "alici" else oz.saticilar).append(c)
    oz.alicilar, oz.saticilar = _sirala(oz.alicilar), _sirala(oz.saticilar)
    oz.kaynak = ", ".join(sorted(kaynaklar))
    return oz


def mukellef_ozeti(session, client) -> CariOzet:
    """Mükellefin cari verisi olan en son dönemine göre özet."""
    from .checks.engine import build_context
    periods = session.scalars(select(Period).where(Period.client_id == client.id)
                              .order_by(Period.bitis.desc(), Period.baslangic)).all()
    for p in periods:
        ctx, _ = build_context(session, client, p)
        if ctx is None:
            continue
        oz = hesapla(ctx)
        if not oz.bos:
            oz.donem = p
            return oz
    return CariOzet()


# ---- Bağlantı ---------------------------------------------------------------

def aktif_baglanti(session, client_id: int):
    return session.scalar(select(CariBaglanti).where(CariBaglanti.client_id == client_id, CariBaglanti.aktif.is_(True))
                          .order_by(CariBaglanti.id.desc()))


def yeni_baglanti(session, client_id: int, kullanici: str) -> CariBaglanti:
    """Eski bağlantıyı kapatır, yenisini açar. Bağlantı tahmin edilemeyen rastgele bir anahtardır."""
    iptal(session, client_id)
    b = CariBaglanti(client_id=client_id, anahtar=secrets.token_urlsafe(18), olusturan=kullanici)
    session.add(b)
    session.flush()
    return b


def iptal(session, client_id: int) -> None:
    for b in session.scalars(select(CariBaglanti).where(CariBaglanti.client_id == client_id, CariBaglanti.aktif.is_(True))):
        b.aktif = False


def bul(session, anahtar: str):
    if not anahtar or len(anahtar) > 64:
        return None
    return session.scalar(select(CariBaglanti).where(CariBaglanti.anahtar == anahtar, CariBaglanti.aktif.is_(True)))


# ---- Mükellef bildirimleri ----------------------------------------------------

MESAJ_SINIR = 1000
ACIK_BILDIRIM_SINIRI = 100  # bir bağlantıdan açık bekleyebilecek en çok bildirim


def bildirimler(session, client_id: int) -> list:
    """Açıklar önce, en yeniler üstte."""
    rows = session.scalars(select(CariBildirim).where(CariBildirim.client_id == client_id)
                           .order_by(CariBildirim.id.desc())).all()
    return sorted(rows, key=lambda b: b.durum != "acik")


def acik_sayisi(session, client_id: int) -> int:
    from sqlalchemy import func
    return session.scalar(select(func.count()).select_from(CariBildirim).where(
        CariBildirim.client_id == client_id, CariBildirim.durum == "acik")) or 0


def bildirilmis(session, client_id: int) -> set:
    """Açık bildirimi olan hareketlerin anahtarları: (hesap, tarih, borç, alacak)."""
    return {(b.hesap_kodu, b.tarih, b.borc, b.alacak) for b in session.scalars(select(CariBildirim).where(
        CariBildirim.client_id == client_id, CariBildirim.durum == "acik"))}


def bildir(session, bag, oz: CariOzet, kod: str, sira: int | None, mesaj: str, gonderen: str | None):
    """sira: carinin hareket listesindeki sıra (0'dan); None ise cari geneli. Geçersizse None döner."""
    mesaj = (mesaj or "").strip()[:MESAJ_SINIR]
    if not mesaj:
        return None
    cr = next((x for x in oz.alicilar + oz.saticilar if x.kod == kod), None)
    if cr is None:
        return None
    from sqlalchemy import func
    acik = session.scalar(select(func.count()).select_from(CariBildirim).where(
        CariBildirim.baglanti_id == bag.id, CariBildirim.durum == "acik")) or 0
    if acik >= ACIK_BILDIRIM_SINIRI:
        return None
    b = CariBildirim(client_id=bag.client_id, baglanti_id=bag.id, hesap_kodu=cr.kod, cari_ad=cr.ad, mesaj=mesaj,
                     gonderen=(gonderen or "").strip()[:128] or None)
    if sira is not None:
        if not 0 <= sira < len(cr.hareketler):
            return None
        h = cr.hareketler[sira]
        b.tarih, b.aciklama, b.borc, b.alacak = h.tarih, h.aciklama, h.borc, h.alacak
    session.add(b)
    session.flush()
    return b


# ---- Ekstre onayı (kaşe) ------------------------------------------------------

def ekstre_ozeti(cr: Cari, tarih) -> str:
    """Ekstrenin içeriğinin parmak izi: devir, tüm hareketler ve tarih. Kayıt değişirse değişir."""
    import hashlib
    parcalar = [cr.kod, str(tarih), str(cr.devir)] + [f"{h.tarih}|{h.borc}|{h.alacak}" for h in cr.hareketler]
    return hashlib.sha256("\n".join(parcalar).encode()).hexdigest()


def onay_bul(session, client_id: int, kod: str, ozet: str):
    return session.scalar(select(CariOnay).where(CariOnay.client_id == client_id, CariOnay.hesap_kodu == kod,
                                                 CariOnay.ozet == ozet).order_by(CariOnay.id.desc()))


def son_onay(session, client_id: int, kod: str):
    return session.scalar(select(CariOnay).where(CariOnay.client_id == client_id, CariOnay.hesap_kodu == kod)
                          .order_by(CariOnay.id.desc()))


def _onay_kodu() -> str:
    harf = "ABCDEFGHJKLMNPRSTUVYZ23456789"
    k = "".join(secrets.choice(harf) for _ in range(8))
    return f"{k[:4]}-{k[4:]}"


def onayla(session, bag, cr: Cari, tarih, onaylayan: str, gorev: str | None):
    onaylayan = (onaylayan or "").strip()[:128]
    if not onaylayan:
        return None
    ozet = ekstre_ozeti(cr, tarih)
    var = onay_bul(session, bag.client_id, cr.kod, ozet)
    if var:
        return var
    o = CariOnay(client_id=bag.client_id, baglanti_id=bag.id, hesap_kodu=cr.kod, cari_ad=cr.ad, ozet=ozet,
                 bakiye=cr.bakiye, kayit_tarihi=tarih, onaylayan=onaylayan, gorev=(gorev or "").strip()[:128] or None,
                 kod=_onay_kodu())
    session.add(o)
    session.flush()
    return o


def dogrula(session, kod: str):
    kod = (kod or "").strip().upper()
    if len(kod) > 16:
        return None
    return session.scalar(select(CariOnay).where(CariOnay.kod == kod))


# ---- Karşı firmayla mutabakat -------------------------------------------------
# Mükellef ekstreyi karşı firmaya gönderirken bir mutabakat bağlantısı da gönderir. Karşı firma giriş yapmadan
# "Mutabıkız" ya da "Mutabık değiliz, bizdeki bakiye ..." diye yanıt verir; yanıt mükellefin ve büronun sayfasına düşer.
# Bağlantı ekstrenin o anki içeriğine bağlıdır; kayıtlar değişirse aynı bağlantı güncel ekstreyi gösterir.

KARSI_YONLER = {"borcluyuz": 1, "alacakliyiz": -1, "sifir": 0}


def mutabakat_al(session, client_id: int, cr: Cari, tarih) -> CariMutabakat:
    """Bu ekstre içeriği için mutabakat kaydı (yoksa açar)."""
    ozet = ekstre_ozeti(cr, tarih)
    m = session.scalar(select(CariMutabakat).where(CariMutabakat.client_id == client_id,
                                                   CariMutabakat.hesap_kodu == cr.kod, CariMutabakat.ozet == ozet))
    if m is None:
        m = CariMutabakat(client_id=client_id, hesap_kodu=cr.kod, cari_ad=cr.ad, ozet=ozet, bakiye=cr.bakiye,
                          kayit_tarihi=tarih, anahtar=secrets.token_urlsafe(18))
        session.add(m)
        session.flush()
    return m


def mutabakat_bul(session, anahtar: str):
    if not anahtar or len(anahtar) > 64:
        return None
    return session.scalar(select(CariMutabakat).where(CariMutabakat.anahtar == anahtar))


def mutabakat_yanitla(m: CariMutabakat, yanit: str, tutar: int | None, yon: str, ad: str, aciklama: str) -> bool:
    """yanit: mutabik / degil. 'degil' ise karşı firmanın kendi kayıtlarındaki bakiyesi (tutar, yön) istenir."""
    ad = (ad or "").strip()[:128]
    if yanit not in ("mutabik", "degil") or not ad or m.yanit:
        return False
    if yanit == "degil":
        if yon not in KARSI_YONLER or (yon != "sifir" and not tutar):
            return False
        # Mükellefin defterindeki yöne çevir: karşı firma "size borçluyuz" diyorsa mükellefte borç (+) bakiye.
        m.karsi_bakiye = 0 if yon == "sifir" else KARSI_YONLER[yon] * abs(int(tutar))
    m.yanit, m.yanitlayan = yanit, ad
    m.yanit_aciklama = (aciklama or "").strip()[:1000] or None
    from .models import now
    m.yanit_at = now()
    return True


def mutabakatlar(session, client_id: int) -> list:
    """Yanıt verilmiş mutabakatlar, en yeni önce."""
    return session.scalars(select(CariMutabakat).where(CariMutabakat.client_id == client_id,
                                                       CariMutabakat.yanit.is_not(None))
                           .order_by(CariMutabakat.yanit_at.desc())).all()


def son_mutabakatlar(session, client_id: int) -> dict:
    """Her cari için en son yanıt: {hesap_kodu: CariMutabakat}."""
    out = {}
    for m in mutabakatlar(session, client_id):
        out.setdefault(m.hesap_kodu, m)
    return out
