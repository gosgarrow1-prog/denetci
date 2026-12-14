"""Mükellef Bilgileri ekranı ve tercihlerin etkisi (sentetik veri)."""

from denetci.models import Client, kurum_mu
from denetci.web.app import _wa_numara
from test_web import app_client, csrf, login  # noqa: F401


def _mukellef(**kw):
    from denetci import db
    with db.SessionLocal() as s:
        c = Client(unvan=kw.pop("unvan", "ORNEK TİCARET LTD. ŞTİ."), buro_id=1, **kw)
        s.add(c)
        s.commit()
        return c.id


def test_wa_numara():
    assert _wa_numara("0532 111 22 33") == "905321112233"
    assert _wa_numara("+90 (532) 111-22-33") == "905321112233"
    assert _wa_numara(None) == "" and _wa_numara("123") == ""


def test_kurum_mu_tercih_oncelikli():
    c = Client(unvan="ALİ VELİ", sirket_turu=None)
    assert not kurum_mu(c)
    c.vergi_turu = "kurum"
    assert kurum_mu(c)
    c2 = Client(unvan="X A.Ş.", vergi_turu="sahis")
    assert not kurum_mu(c2)


def test_bilgiler_kaydet(app_client):
    login(app_client)
    cid = _mukellef()
    r = app_client.get(f"/mukellef/{cid}/bilgiler")
    assert r.status_code == 200 and "Mükellef Bilgileri" in r.text and "şu an <b>kurum</b>" in r.text
    tok = csrf(app_client, f"/mukellef/{cid}/bilgiler")
    r = app_client.post(f"/mukellef/{cid}/bilgiler", data={
        "csrf": tok, "unvan": "ORNEK TİCARET LTD. ŞTİ.", "vkn": "1234567890", "vergi_dairesi": "Kadıköy",
        "vergi_turu": "kurum", "muhtasar_donem": "uc_aylik", "edefter": "1", "edefter_donem": "uc_aylik",
        "yetkili": "Ayşe Yılmaz", "telefon": "0532 111 22 33", "eposta": "a@example.com", "notlar": "Ay sonu evrak geç gelir"},
        follow_redirects=True)
    assert "Bilgiler kaydedildi" in r.text
    from denetci import db
    with db.SessionLocal() as s:
        c = s.get(Client, cid)
        assert (c.vkn, c.vergi_dairesi, c.vergi_turu, c.muhtasar_donem, c.edefter, c.edefter_donem, c.telefon) == \
            ("1234567890", "Kadıköy", "kurum", "uc_aylik", True, "uc_aylik", "0532 111 22 33")
        assert c.notlar == "Ay sonu evrak geç gelir"
    t = app_client.get("/takip?goster=hepsi").text
    assert "wa.me/905321112233?text=" in t


def test_uc_aylik_muhtasar_takipte_ceyrek(app_client):
    import re
    login(app_client)
    aylik = _mukellef(unvan="AYLIK LTD")
    uc = _mukellef(unvan="UCAYLIK LTD", muhtasar_donem="uc_aylik")
    t = app_client.get("/takip?goster=hepsi").text
    kartlar = {m.group(1): m.group(2) for m in re.finditer(r'<a href="/mukellef/(\d+)">.*?</a>(.*?)</section>', t, re.S)}
    assert "Muhtasar ve SGK" in kartlar[str(aylik)]
    uc_kart = kartlar[str(uc)]
    ay_list = re.findall(r'name="ay" value="(\d+)"><input type="hidden" name="is_turu" value="muhtasar"', uc_kart)
    assert all(int(a) % 3 == 0 for a in ay_list)  # yalnız çeyrek sonu
    if ay_list:
        assert "–" in uc_kart
