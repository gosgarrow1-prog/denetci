"""e-Defter Yardımcısı kontrolleri. Yalnızca SENTETİK paketler (tests/edefter_ornek.py)."""

from datetime import date

import pytest

from denetci import edefter_kontrol as ek
from tests import edefter_ornek as ornek


def _rapor(**kw):
    paket_kw = {k: kw.pop(k) for k in list(kw) if k in ("aylar", "gib", "dosya")}
    return ek.kontrol_et(ek.paket_oku([("paket.zip", ornek.paket(**paket_kw))]), **kw)


def _kodlar(ay):
    return {b.kod for b in ay.bulgular}


def test_temiz_paket():
    r = _rapor(vkn=ornek.VKN)
    assert r.vkn == ornek.VKN and r.unvan == ornek.UNVAN and not r.genel
    assert [a.ad for a in r.aylar] == ["Ocak 2026", "Şubat 2026"]
    oca, sub = r.aylar
    assert oca.durum == "temiz" and not oca.bulgular, oca.bulgular
    assert oca.madde_sayisi == 2 and oca.satir_sayisi == 5 and oca.toplam_borc == 6200_00
    assert oca.gib_onay and oca.gib_onay.date() == date(2026, 3, 1)
    assert "Defter raporu yevmiyeyle aynı" in oca.gecen and "Yevmiye ve kebir hesap hesap aynı" in oca.gecen
    assert sub.durum == "temiz", sub.bulgular  # Şubat madde 3'ten devam ediyor


def test_ic_ice_zip_ve_tekrar_sayilmaz():
    import io
    import zipfile
    ic = ornek.paket(aylar=(1,))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Beratlar.zip", ic)
        zf.writestr("kopya/Yevmiyeler.zip", ic)
    dosyalar = ek.paket_oku([("ust.zip", buf.getvalue())])
    assert sorted(f.tur + ("*" if f.gib else "") for f in dosyalar) == ["DR", "K", "KB", "KB*", "Y", "YB", "YB*"]


def test_dengesiz_madde_ve_baslik():
    bozuk = [("2026-01-01", "AÇILIŞ", [("100", "KASA", "100.01", "K", "5000.00", "D", "1"),
                                      ("500", "SERMAYE", "500.01", "S", "4999.00", "C", "1")])]
    r = _rapor(aylar=(1,), dosya={(1, "Y"): ornek.defter(1, maddeler=bozuk)})
    assert {"E-02", "E-03"} <= _kodlar(r.aylar[0])
    assert r.aylar[0].durum == "hata"


def test_madde_numarasi_atlama():
    r = _rapor(aylar=(1, 2), dosya={(2, "Y"): ornek.defter(2, ilk_madde=5), (2, "K"): ornek.defter(2, "ledger", ilk_madde=5)})
    sub = r.aylar[1]
    assert "E-04" in _kodlar(sub)
    b = next(b for b in sub.bulgular if b.kod == "E-04")
    assert "3 bekleniyordu" in b.ornekler[0]


def test_tarih_sirasi_ve_donem_disi():
    ters = list(reversed(ornek.MADDELER[1])) + [("2026-02-03", "Şubat fişi", [
        ("100", "KASA", "100.01", "K", "1.00", "D", "9"), ("120", "ALICILAR", "120.01", "A", "1.00", "C", "9")])]
    r = _rapor(aylar=(1,), dosya={(1, "Y"): ornek.defter(1, maddeler=ters)})
    b = next(b for b in r.aylar[0].bulgular if b.kod == "E-05")
    assert any("dışında" in o for o in b.ornekler) and any("tarihinden önce" in o for o in b.ornekler)


def test_belge_turu_eksik():
    r = _rapor(aylar=(1,), dosya={(1, "Y"): ornek.defter(1, belgesiz=True)})
    assert "E-06" in _kodlar(r.aylar[0])
    assert next(b for b in r.aylar[0].bulgular if b.kod == "E-06").seviye == "Orta"


def test_yevmiye_kebir_farki():
    eksik_kebir = [ornek.MADDELER[1][0]]
    r = _rapor(aylar=(1,), dosya={(1, "K"): ornek.defter(1, "ledger", maddeler=eksik_kebir)})
    assert "E-07" in _kodlar(r.aylar[0])


def test_defter_raporu_ve_berat_farki():
    r = _rapor(aylar=(1,), gib=False, dosya={(1, "DR"): ornek.ozet(1, oynat=10), (1, "YB"): ornek.ozet(1, "berat", "journal", ["391"], oynat=1)})
    k = _kodlar(r.aylar[0])
    assert {"E-08", "E-09"} <= k
    assert r.aylar[0].gib_onay is None


def test_eksik_dosya_ve_eksik_ay():
    r = _rapor(aylar=(1, 2), dosya={(1, "K"): None})
    assert "E-01" in _kodlar(r.aylar[0])
    p = ek.paket_oku([("a.zip", ornek.paket(aylar=(1,))), ("b.xml", ornek.defter(3, maddeler=[("2026-03-05", "Mart", ornek.MADDELER[2][0][2])], ilk_madde=4))])
    r = ek.kontrol_et(p)
    assert any(b.kod == "E-13" and "Şubat 2026" in b.ne_buldu for b in r.genel)


def test_baska_mukellef():
    r = _rapor(aylar=(1,), vkn="9999999999")
    assert r.genel and r.genel[0].kod == "E-12" and r.genel[0].seviye == "Kritik"


def test_mizan_karsilastirma():
    h = {"100": (5000_00, 0), "500": (0, 5000_00), "120": (1200_00, 0), "600": (0, 1000_00), "391": (0, 200_00)}
    mizan = {(2026, 1): {"hesaplar": dict(h)}}
    assert "E-10" not in _kodlar(_rapor(aylar=(1,), mizanlar=mizan).aylar[0])
    mizan[(2026, 1)]["hesaplar"]["600"] = (0, 900_00)
    r = _rapor(aylar=(1,), mizanlar=mizan)
    b = next(b for b in r.aylar[0].bulgular if b.kod == "E-10")
    assert b.ornekler == ["600: e-Defter 0,00 TL / 1.000,00 TL, Luca mizanı 0,00 TL / 900,00 TL"]


def test_mizan_yilbasindan():
    """Şubat sonu, yılbaşından alınmış mizan: Ocak'ın e-Defter toplamı 'onceki' olarak eklenir."""
    kum = {"100": (6200_00, 0), "500": (0, 5000_00), "120": (1200_00, 1200_00), "600": (0, 1000_00), "391": (0, 200_00)}
    onceki = {"100": (5000_00, 0), "500": (0, 5000_00), "120": (1200_00, 0), "600": (0, 1000_00), "391": (0, 200_00)}
    mizan = {(2026, 2): {"hesaplar": kum, "onceki": onceki, "aralik": "01.01.2026–28.02.2026"}}
    r = _rapor(aylar=(2,), mizanlar=mizan, onceki_sayac={(2026, 1): 2})
    assert "Luca mizanıyla aynı" in r.aylar[1 - 1].gecen and not r.aylar[0].bulgular
    assert r.aylar[0].hesaplar == {"100": [1200_00, 0], "120": [0, 1200_00]}


def test_bos_paket():
    with pytest.raises(ek.PaketHatasi):
        ek.kontrol_et(ek.paket_oku([("x.xml", b"<?xml version='1.0'?><kok/>")]))


@pytest.mark.parametrize("yil,ay,kurum,beklenen", [
    (2026, 1, True, date(2026, 5, 14)),
    (2026, 1, False, date(2026, 5, 11)),   # 10 Mayıs 2026 pazar
    (2026, 9, True, date(2027, 1, 14)),
    (2026, 12, True, date(2027, 5, 14)),
    (2026, 12, False, date(2027, 4, 12)),  # 10 Nisan 2027 cumartesi
])
def test_berat_son_gun(yil, ay, kurum, beklenen):
    assert ek.berat_son_gun(yil, ay, kurum) == beklenen


# ---- Web: yükleme, sayfa, Bu Ay Ne Kaldı ----------------------------------------------------------------------------

from test_web import app_client, csrf, login  # noqa: E402,F401


def _mukellef(unvan="DEMO ÖRNEK TİCARET A.Ş.", vkn=ornek.VKN, sirket_turu="A.Ş."):
    from denetci import db
    from denetci.models import Client
    with db.SessionLocal() as s:
        c = Client(unvan=unvan, vkn=vkn, sirket_turu=sirket_turu, buro_id=1)
        s.add(c)
        s.commit()
        return c.id


def test_web_yukle_ve_goster(app_client):
    login(app_client)
    cid = _mukellef()
    r = app_client.get(f"/mukellef/{cid}/e-defter")
    assert r.status_code == 200 and "e-Defter Yardımcısı" in r.text and "Henüz e-Defter kontrol edilmedi" in r.text
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    bozuk = [("2026-02-10", "Tahsilat", [("100", "KASA", "100.01", "K", "1200.00", "D", "5"),
                                         ("120", "ALICILAR", "120.01", "A", "1100.00", "C", "5")])]
    paket = ornek.paket(aylar=(1, 2), dosya={(2, "Y"): ornek.defter(2, maddeler=bozuk)})
    r = app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok},
                        files=[("dosya", ("edefter.zip", paket, "application/zip"))], follow_redirects=True)
    assert r.status_code == 200
    t = r.text
    assert "Ocak 2026, Şubat 2026 kontrol edildi" in t
    assert "Sorun bulunmadı" in t and "Gönderilmeden düzeltilmeli" in t
    assert "Borç ve alacağı eşit olmayan madde" in t and "Ne yapmalı?" in t and "GİB onaylı berat" in t
    from denetci import db
    from denetci.models import Client, EDefterKontrol
    with db.SessionLocal() as s:
        assert s.get(Client, cid).edefter is True
        ks = s.query(EDefterKontrol).order_by(EDefterKontrol.ay).all()
        assert [(k.ay, k.durum) for k in ks] == [(1, "temiz"), (2, "hata")]
        assert ks[0].sonuc["son_sayac"] == 2 and ks[0].gib_onay is not None
    # Şubat düzeltilip tek başına yüklenince Ocak'ın son madde numarası kayıttan alınır
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    tek = ornek.paket(aylar=(2,))
    app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok}, files=[("dosya", ("subat.zip", tek, "application/zip"))])
    with db.SessionLocal() as s:
        assert [k.durum for k in s.query(EDefterKontrol).order_by(EDefterKontrol.ay)] == ["temiz", "temiz"]


def test_web_baska_mukellef_kaydedilmez(app_client):
    login(app_client)
    cid = _mukellef(unvan="BAŞKA LTD", vkn="9999999999")
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    r = app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok},
                        files=[("dosya", ("p.zip", ornek.paket(aylar=(1,)), "application/zip"))], follow_redirects=True)
    assert "sonuç kaydedilmedi" in r.text and "Dosyalar başka mükellefe ait" in r.text
    from denetci import db
    from denetci.models import EDefterKontrol
    with db.SessionLocal() as s:
        assert s.query(EDefterKontrol).count() == 0


def test_web_bos_yukleme_hata(app_client):
    login(app_client)
    cid = _mukellef()
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    r = app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok},
                        files=[("dosya", ("a.xml", b"<?xml version='1.0'?><kok/>", "text/xml"))], follow_redirects=True)
    assert "e-Defter bulunamadı" in r.text


def test_takipte_berat_satiri(app_client):
    login(app_client)
    cid = _mukellef()
    assert "e-Defter beratı" not in app_client.get("/takip?goster=hepsi").text  # e-Defter işaretli değil
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok, "islem": "takip", "deger": "1"})
    t = app_client.get("/takip?goster=hepsi").text
    assert "e-Defter beratı" in t and "e-Defter kontrol edilmedi" in t and "Kontrol et" in t


@pytest.mark.parametrize("yil,ay,kurum,beklenen", [
    (2026, 1, True, date(2026, 6, 15)),    # Ocak–Mart → 14 Haziran 2026 pazar → 15
    (2026, 3, False, date(2026, 6, 10)),
    (2026, 5, True, date(2026, 9, 14)),    # Nisan–Haziran → Eylül
    (2026, 9, False, date(2026, 12, 10)),  # Temmuz–Eylül → Aralık
    (2026, 10, True, date(2027, 5, 14)),   # Ekim–Aralık → yıllık beyanı izleyen ay
    (2026, 11, False, date(2027, 4, 12)),
])
def test_berat_son_gun_uc_aylik(yil, ay, kurum, beklenen):
    assert ek.berat_son_gun(yil, ay, kurum, uc_aylik=True) == beklenen


def test_bekleyenler_aylik_ve_uc_aylik():
    from denetci.edefter_yardimci import bekleyenler
    from denetci.models import Client
    c = Client(unvan="X A.Ş.", sirket_turu="A.Ş.", edefter=True)
    bugun = date(2026, 12, 14)
    aylik = bekleyenler(c, [], bugun)
    assert [x["ad"] for x in aylik][:3] == ["Ağustos 2026", "Eylül 2026", "Ekim 2026"]
    c.edefter_donem = "uc_aylik"
    uc = bekleyenler(c, [], bugun)
    assert [(x["ad"], x["son"]) for x in uc] == [("Temmuz–Eylül 2026", date(2026, 12, 14))]
    assert uc[0]["eksik"] == 3 and uc[0]["aylar"] == [(2026, 7), (2026, 8), (2026, 9)]


def test_web_uc_aylik_secimi(app_client):
    login(app_client)
    cid = _mukellef()
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok}, files=[("dosya", ("p.zip", ornek.paket(aylar=(1,)), "application/zip"))])
    tok = csrf(app_client, f"/mukellef/{cid}/e-defter")
    app_client.post(f"/mukellef/{cid}/e-defter", data={"csrf": tok, "islem": "donem", "deger": "uc_aylik"})
    from denetci import db
    from denetci.models import Client, EDefterKontrol
    with db.SessionLocal() as s:
        assert s.get(Client, cid).edefter_donem == "uc_aylik"
        assert s.query(EDefterKontrol).one().sonuc["son_gun"] == "2026-06-15"
    t = app_client.get(f"/mukellef/{cid}/e-defter").text
    assert "Üç aylık (geçici vergi dönemleri)" in t
