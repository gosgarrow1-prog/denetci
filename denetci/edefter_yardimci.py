"""e-Defter Yardımcısı'nın veritabanı tarafı: paketi kontrol eder, Luca mizanını bulur, sonucu ay ay saklar."""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select

from . import edefter_kontrol as ek
from .importer.load import latest_batch
from .models import Client, EDefterKontrol, Period, TrialBalanceLine


def _ay_sonu(yil, ay):
    return date(*ek._ay_ekle(yil, ay, 1), 1) - timedelta(days=1)


def _mizan(s, client_id: int, yil: int, ay: int, edefter_aylik: dict) -> dict | None:
    """Ayın sonunda biten, Denetçi'ye yüklenmiş Luca mizanı. Yalnız o ayı kapsıyorsa doğrudan; yılbaşından
    kapsıyorsa önceki ayların e-Defter toplamları da gerekir (edefter_aylik: {(yil, ay): {ana: [b, a]}})."""
    bas, son = date(yil, ay, 1), _ay_sonu(yil, ay)
    for p in s.scalars(select(Period).where(Period.client_id == client_id, Period.bitis == son).order_by(Period.baslangic.desc())):
        b = latest_batch(s, client_id, p.id, "mizan")
        if b is None:
            continue
        rng = b.summary.get("tarih_araligi") or [p.baslangic.isoformat(), p.bitis.isoformat()]
        try:
            r0, r1 = date.fromisoformat(str(rng[0])[:10]), date.fromisoformat(str(rng[1])[:10])
        except (TypeError, ValueError, IndexError):
            continue
        if r1 != son:
            continue
        satirlar = list(s.scalars(select(TrialBalanceLine).where(TrialBalanceLine.batch_id == b.id)))
        if r0 == bas and ay != 1:
            return {"hesaplar": ek.mizan_hareketleri(satirlar)}
        if r0 == date(yil, 1, 1):
            onceki: dict = {}
            for a in range(1, ay):
                t = edefter_aylik.get((yil, a))
                if t is None:
                    return None  # önceki aylardan biri kontrol edilmemiş: yılbaşından karşılaştırma yapılamaz
                for ana, (bb, aa) in t.items():
                    x = onceki.setdefault(ana, [0, 0])
                    x[0] += bb
                    x[1] += aa
            return {"hesaplar": ek.mizan_hareketleri(satirlar, acilis_dahil=True),
                    "onceki": {k: tuple(v) for k, v in onceki.items()},
                    "aralik": f"{r0:%d.%m.%Y}–{r1:%d.%m.%Y}"}
    return None


def kayitlar(s, client_id: int) -> list[EDefterKontrol]:
    return list(s.scalars(select(EDefterKontrol).where(EDefterKontrol.client_id == client_id)
                          .order_by(EDefterKontrol.yil.desc(), EDefterKontrol.ay.desc())))


def isle(s, c: Client, yuklenen: list[tuple[str, bytes]], kullanici: str | None) -> ek.PaketRaporu:
    dosyalar = ek.paket_oku(yuklenen)
    if not dosyalar:
        raise ek.PaketHatasi("Yüklenen dosyalarda e-Defter bulunamadı. Luca e-Defter klasörünü zip'leyip ya da "
                             "yevmiye/kebir XML dosyalarını yükleyin.")
    eski = {(k.yil, k.ay): k for k in kayitlar(s, c.id)}
    aylik = {a: (k.sonuc or {}).get("hesaplar") or {} for a, k in eski.items()}
    # Bu paketteki ayların yevmiye toplamları (önceki aylar için yılbaşından mizan karşılaştırmasında kullanılır)
    for f in dosyalar:
        if f.tur == "Y" and not f.gib:
            t: dict = {}
            for m in f.maddeler:
                for x in m.satirlar:
                    v = t.setdefault(x.ana, [0, 0])
                    v[0 if x.taraf == "D" else 1] += x.tutar
            aylik[(f.yil, f.ay)] = t
    aylar = sorted({(f.yil, f.ay) for f in dosyalar})
    mizanlar = {a: m for a in aylar if (m := _mizan(s, c.id, a[0], a[1], aylik)) is not None}
    onceki_sayac = {a: k.sonuc.get("son_sayac") for a, k in eski.items() if (k.sonuc or {}).get("son_sayac")}
    kurum = ek.kurum_mu(c.sirket_turu, c.unvan)
    rapor = ek.kontrol_et(dosyalar, vkn=c.vkn, unvan=c.unvan, kurum=kurum, mizanlar=mizanlar, onceki_sayac=onceki_sayac,
                         uc_aylik=c.edefter_donem == "uc_aylik")
    if any(b.kod == "E-12" for b in rapor.genel):
        return rapor  # başka mükellefin dosyası: kaydetme
    for r in rapor.aylar:
        sonuc = {
            "bulgular": [b.__dict__ for b in r.bulgular], "gecen": r.gecen, "madde": r.madde_sayisi, "satir": r.satir_sayisi,
            "toplam_borc": r.toplam_borc, "son_gun": r.son_gun.isoformat() if r.son_gun else None,
            "son_sayac": ek.son_sayac(r), "hesaplar": r.hesaplar, "mizan": (r.yil, r.ay) in mizanlar,
            "dosyalar": sorted(f.ad for f in r.dosyalar.values()),
        }
        k = eski.get((r.yil, r.ay))
        if k is None:
            k = EDefterKontrol(client_id=c.id, yil=r.yil, ay=r.ay)
            s.add(k)
        k.durum, k.sonuc, k.kullanici = r.durum, sonuc, kullanici
        # GİB onayı bir kez görüldüyse, sonra onaysız paket yüklense de kaybolmaz
        k.gib_onay = r.gib_onay or k.gib_onay
        from .models import now
        k.created_at = now()
    if c.edefter is None:
        c.edefter = True
    if not c.vkn and rapor.vkn:
        c.vkn = rapor.vkn
    s.flush()
    return rapor


def bekleyenler(c: Client, kayit: list[EDefterKontrol], bugun: date, gun: int | None = None) -> list[dict]:
    """Son günü geçmemiş berat işleri (aylıkta ay, üç aylıkta çeyrek başına bir satır). gun verilirse yalnız o kadar
    gün içindekiler. Her satır: ad, son, kalan, yil, ay (çeyrekte son ay), aylar, kontroller, onayli."""
    kurum = ek.kurum_mu(c.sirket_turu, c.unvan)
    uc = c.edefter_donem == "uc_aylik"
    k_ay = {(k.yil, k.ay): k for k in kayit}
    out, gorulen = [], set()
    for ofs in range(-6, 0):
        y, a = ek._ay_ekle(bugun.year, bugun.month, ofs)
        if uc:
            a = ((a - 1) // 3 + 1) * 3
            if (y, a) in gorulen:
                continue
            gorulen.add((y, a))
            aylar = [(y, a - 2), (y, a - 1), (y, a)]
            if date(*ek._ay_ekle(y, a, 1), 1) > bugun:
                continue  # çeyrek bitmedi
        else:
            aylar = [(y, a)]
        son = ek.berat_son_gun(y, a, kurum, uc)
        if son < bugun or (gun is not None and son > bugun + timedelta(days=gun)):
            continue
        kontroller = [k_ay.get(x) for x in aylar]
        out.append({"ad": ek.ceyrek_adi(y, a) if uc else f"{ek.AYLAR[a - 1]} {y}",
                    "kisa": ek.ceyrek_adi(y, a).rsplit(" ", 1)[0] if uc else ek.AYLAR[a - 1],
                    "son": son, "kalan": (son - bugun).days, "yil": y, "ay": a, "aylar": aylar, "kontroller": kontroller,
                    "onayli": all(k is not None and k.gib_onay for k in kontroller),
                    "hata": sum(1 for k in kontroller if k is not None
                                for b in (k.sonuc or {}).get("bulgular", []) if b.get("seviye") in ("Kritik", "Yüksek")),
                    "eksik": sum(1 for k in kontroller if k is None)})
    out.sort(key=lambda x: x["son"])
    return out
