"""Mükellefe gönderilen cari sayfası: bakiye hesabı ve giriş gerektirmeyen bağlantı."""
import re
from datetime import date

from denetci import cari, db
from denetci.checks.rules import Context
from denetci.models import CariBaglanti, Client
from tests.test_web import app_client, csrf, login  # noqa: F401


class J:
    def __init__(self, kod, tarih, borc=0, alacak=0, ad=None, aciklama="", evrak=None, i=0):
        self.hesap_kodu, self.tarih, self.borc, self.alacak, self.hesap_adi = kod, tarih, borc, alacak, ad
        self.aciklama, self.evrak_no, self.fis_no, self.fis_tipi, self.id = aciklama, evrak, str(i), None, i


def test_yilbasindan_yevmiye_bakiye_ve_turler():
    ytd = [J("120.01.001", date(2026, 1, 1), 50_000, 0, "Alıcı A", "Açılış kaydı", i=1),
           J("120.01.001", date(2026, 2, 3), 30_000, 0, "Alıcı A", "Satış faturası", "F1", i=2),
           J("120.01.001", date(2026, 2, 9), 0, 60_000, "Alıcı A", "Banka tahsilatı", i=3),
           J("320.01.001", date(2026, 3, 1), 0, 40_000, "Satıcı X", "Alış faturası", i=4),
           J("320.01.001", date(2026, 3, 5), 10_000, 0, "Satıcı X", "EFT ödeme", i=5),
           J("320.01.002", date(2026, 3, 5), 0, 0, "Boş", i=6),
           J("100.01", date(2026, 3, 5), 10_000, 0, "Kasa", i=7)]
    ctx = Context("THP_VUK", date(2026, 3, 1), date(2026, 3, 31), None, [], ytd=ytd)
    oz = cari.hesapla(ctx)
    assert [c.ad for c in oz.alicilar] == ["Alıcı A"] and [c.ad for c in oz.saticilar] == ["Satıcı X"]
    a = oz.alicilar[0]
    assert a.bakiye == 20_000 and [h.tur for h in a.hareketler] == ["Devir", "Satış", "Tahsilat"]
    assert a.tahsilat_odeme == 60_000
    s = oz.saticilar[0]
    assert s.bakiye == -30_000 and [h.tur for h in s.hareketler] == ["Alış", "Ödeme"] and s.tahsilat_odeme == 10_000
    assert oz.toplam("satici") == -30_000


def test_donem_yevmiyesi_devri_mizandan():
    class M:
        def __init__(self, kod, ad, bb, ba):
            self.hesap_kodu, self.hesap_adi, self.bakiye_borc, self.bakiye_alacak, self.is_leaf = kod, ad, bb, ba, True
    mizan = [M("120.01", "Alıcı B", 70_000, 0), M("120.02", "Alıcı C", 5_000, 0)]
    yev = [J("120.01", date(2026, 9, 2), 0, 30_000, aciklama="Tahsilat", i=1)]
    oz = cari.hesapla(Context("THP_VUK", date(2026, 9, 1), date(2026, 9, 30), mizan, yev))
    b = next(c for c in oz.alicilar if c.kod == "120.01")
    assert b.ad == "Alıcı B" and b.devir == 100_000 and b.bakiye == 70_000
    c = next(c for c in oz.alicilar if c.kod == "120.02")
    assert c.hareketler == [] and c.bakiye == 5_000


def test_baglanti_girissiz_acilir_ve_kapatilir(app_client):  # noqa: F811
    from denetci import synthetic_luca
    from denetci.config import data_dir
    from denetci.importer.ingest import ingest
    with db.SessionLocal() as s:
        c = Client(unvan="Cari Deneme Ltd.", buro_id=1)
        s.add(c)
        s.flush()
        for path in synthetic_luca.generate(data_dir() / "syn", hatali=False, mizan=True).values():
            ingest(s, c, path.name, path.read_bytes(), None)
        s.commit()
        cid = c.id
    login(app_client)
    sayfa = app_client.get(f"/mukellef/{cid}/cari")
    assert sayfa.status_code == 200 and "Bağlantı oluştur" in sayfa.text
    tok = csrf(app_client, f"/mukellef/{cid}/cari")
    app_client.post(f"/mukellef/{cid}/cari/baglanti", data={"csrf": tok})
    with db.SessionLocal() as s:
        anahtar = s.query(CariBaglanti).filter_by(client_id=cid, aktif=True).one().anahtar
    assert len(anahtar) >= 20
    app_client.post("/cikis", data={"csrf": csrf(app_client, f"/mukellef/{cid}/cari")})
    r = app_client.get(f"/cari/{anahtar}")
    assert r.status_code == 200 and "Cari Deneme Ltd." in r.text and "noindex" in r.text
    assert "Alıcılar" in r.text
    assert app_client.get("/cari/yanlis-anahtar").status_code == 404
    with db.SessionLocal() as s:
        kod = cari.mukellef_ozeti(s, s.get(Client, cid)).alicilar[0].kod
    ex = app_client.get(f"/cari/{anahtar}/ekstre/{kod}")
    assert ex.status_code == 200 and "Cari Hesap Ekstresi" in ex.text and "bakiyesi vermektedir" in ex.text
    assert app_client.get(f"/cari/{anahtar}/ekstre/999.99").status_code == 404
    login(app_client)
    tok = csrf(app_client, f"/mukellef/{cid}/cari")
    assert re.search(r"1 kez açtı", app_client.get(f"/mukellef/{cid}/cari").text)
    app_client.post(f"/mukellef/{cid}/cari/iptal", data={"csrf": tok})
    assert app_client.get(f"/cari/{anahtar}").status_code == 404


def test_mukellef_kayit_bildirir_buro_cozer(app_client):  # noqa: F811
    from denetci import synthetic_luca
    from denetci.config import data_dir
    from denetci.importer.ingest import ingest
    from denetci.models import CariBildirim
    with db.SessionLocal() as s:
        c = Client(unvan="Bildirim Deneme Ltd.", buro_id=1)
        s.add(c)
        s.flush()
        for path in synthetic_luca.generate(data_dir() / "syn2", hatali=False, mizan=True).values():
            ingest(s, c, path.name, path.read_bytes(), None)
        bag = cari.yeni_baglanti(s, c.id, "burak")
        anahtar, cid = bag.anahtar, c.id
        kod = cari.mukellef_ozeti(s, c).alicilar[0].kod
        s.commit()
    sayfa = app_client.get(f"/cari/{anahtar}")
    assert "cs-bildir" in sayfa.text
    r = app_client.post(f"/cari/{anahtar}/bildir", data={"kod": kod, "sira": "0", "mesaj": "Bu tahsilat bize ait değil", "gonderen": "Ali"})
    assert r.status_code == 200
    assert app_client.post(f"/cari/{anahtar}/bildir", data={"kod": kod, "sira": "0", "mesaj": " "}).status_code == 400
    assert app_client.post(f"/cari/{anahtar}/bildir", data={"kod": "999", "mesaj": "x"}).status_code == 400
    assert app_client.post("/cari/yanlis/bildir", data={"kod": kod, "mesaj": "x"}).status_code == 404
    assert "Bildirildi" in app_client.get(f"/cari/{anahtar}").text
    login(app_client)
    ic = app_client.get(f"/mukellef/{cid}/cari").text
    assert "Bu tahsilat bize ait değil" in ic and "1 açık" in ic
    with db.SessionLocal() as s:
        bid = s.query(CariBildirim).one().id
    app_client.post(f"/mukellef/{cid}/cari/bildirim/{bid}", data={"csrf": csrf(app_client, f"/mukellef/{cid}/cari")})
    with db.SessionLocal() as s:
        assert s.get(CariBildirim, bid).durum == "cozuldu"


def test_ekstre_onay_kasesi_ve_dogrulama(app_client):  # noqa: F811
    from denetci import synthetic_luca
    from denetci.config import data_dir
    from denetci.importer.ingest import ingest
    from denetci.models import CariOnay
    with db.SessionLocal() as s:
        c = Client(unvan="Onay Deneme Ltd.", buro_id=1)
        s.add(c)
        s.flush()
        for path in synthetic_luca.generate(data_dir() / "syn3", hatali=False, mizan=True).values():
            ingest(s, c, path.name, path.read_bytes(), None)
        anahtar = cari.yeni_baglanti(s, c.id, "burak").anahtar
        kod = cari.mukellef_ozeti(s, c).alicilar[0].kod
        s.commit()
    url = f"/cari/{anahtar}/ekstre/{kod}"
    assert "Onayla ve kaşe bas" in app_client.get(url).text
    assert app_client.post(url + "/onay", data={"onaylayan": "Ayşe Kaya"}).status_code == 400  # kutu işaretsiz
    r = app_client.post(url + "/onay", data={"onaylayan": "Ayşe Kaya", "gorev": "Muhasebe", "kabul": "1"}, follow_redirects=False)
    assert r.status_code == 303
    sayfa = app_client.get(url).text
    assert "ONAYLANDI" in sayfa and "Ayşe Kaya" in sayfa and "Onayla ve kaşe bas" not in sayfa
    with db.SessionLocal() as s:
        o = s.query(CariOnay).one()
    d = app_client.get(f"/dogrula/{o.kod}")
    assert d.status_code == 200 and "Bu onay geçerlidir" in d.text and "Onay Deneme Ltd." in d.text
    assert app_client.get("/dogrula/YOK0-YOK0").status_code == 404
    # Kayıt değişirse eski kaşe görünmez
    cr = cari.Cari(kod, "x", "alici", devir=1, bakiye=1)
    assert cari.ekstre_ozeti(cr, None) != o.ozet
