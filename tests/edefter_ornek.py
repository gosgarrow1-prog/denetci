"""SENTETİK e-Defter paketi üretir (GİB XBRL-GL düzeninde; Luca e-Defter çıktısının yapısını taklit eder).

Gerçek mükellef verisi içermez. Testlerde e-Defter okuyucusu ve e-Defter Yardımcısı için kullanılır.
"""

import io
import zipfile
from collections import defaultdict

NS = ('xmlns:edefter="http://www.edefter.gov.tr" xmlns:xbrli="http://www.xbrl.org/2003/instance" '
      'xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25" xmlns:gl-bus="http://www.xbrl.org/int/gl/bus/2006-10-25" '
      'xmlns:ds="http://www.w3.org/2000/09/xmldsig#" xmlns:xades="http://uri.etsi.org/01903/v1.3.2#"')
VKN = "1234567890"
UNVAN = "DEMO ÖRNEK TİCARET A.Ş."

# (tarih, açıklama, [(ana, ana adı, alt, alt adı, tutar, D/C, belge no)])
MADDELER = {
    1: [("2026-01-01", "AÇILIŞ FİŞİ", [("100", "KASA", "100.01", "Merkez kasa", "5000.00", "D", "1"),
                                          ("500", "SERMAYE", "500.01", "Sermaye", "5000.00", "C", "1")]),
        ("2026-01-15", "Satış faturası", [("120", "ALICILAR", "120.01", "Müşteri A", "1200.00", "D", "ABC2026000000001"),
                                          ("600", "YURT İÇİ SATIŞLAR", "600.01", "Yurtiçi", "1000.00", "C", "ABC2026000000001"),
                                          ("391", "HESAPLANAN KDV", "391.01", "%20", "200.00", "C", "ABC2026000000001")])],
    2: [("2026-02-10", "Tahsilat", [("100", "KASA", "100.01", "Merkez kasa", "1200.00", "D", "5"),
                                    ("120", "ALICILAR", "120.01", "Müşteri A", "1200.00", "C", "5")])],
}


def _ust(kok, tur, yil, ay, ctx="c"):
    son = 31 if ay in (1, 3, 5, 7, 8, 10, 12) else 30 if ay != 2 else 28
    return (f'<?xml version="1.0" encoding="UTF-8"?><edefter:{kok} {NS}><xbrli:xbrl>'
            f'<xbrli:context id="{ctx}"><xbrli:entity><xbrli:identifier scheme="http://www.gib.gov.tr">{VKN}</xbrli:identifier>'
            f'</xbrli:entity></xbrli:context><gl-cor:accountingEntries><gl-cor:documentInfo>'
            f'<gl-cor:entriesType>{tur}</gl-cor:entriesType><gl-cor:creationDate>{yil}-{ay:02d}-28</gl-cor:creationDate>'
            f'<gl-cor:periodCoveredStart>{yil}-{ay:02d}-01</gl-cor:periodCoveredStart>'
            f'<gl-cor:periodCoveredEnd>{yil}-{ay:02d}-{son}</gl-cor:periodCoveredEnd>'
            f'<gl-bus:sourceApplication>SENTETIK##DENEME</gl-bus:sourceApplication></gl-cor:documentInfo>'
            f'<gl-cor:entityInformation><gl-bus:organizationIdentifiers>'
            f'<gl-bus:organizationIdentifier>{UNVAN}</gl-bus:organizationIdentifier>'
            f'<gl-bus:organizationDescription>Kurum Unvanı</gl-bus:organizationDescription>'
            f'</gl-bus:organizationIdentifiers></gl-cor:entityInformation>')


def _alt(kok, imzalar=("2026-03-01T10:00:00+03:00",)):
    imza = "".join(f"<ds:Signature><xades:SigningTime>{t}</xades:SigningTime></ds:Signature>" for t in imzalar)
    return f"</gl-cor:accountingEntries></xbrli:xbrl>{imza}</edefter:{kok}>"


def _detay(no, sat, tarih, belge_no, belge_turu="other", belge_acik="MAHSUP FİŞİ"):
    ana, ana_ad, alt, alt_ad, tutar, dc, _ = sat
    bt = f"<gl-cor:documentType>{belge_turu}</gl-cor:documentType>" if belge_turu else ""
    ba = f"<gl-cor:documentTypeDescription>{belge_acik}</gl-cor:documentTypeDescription>" if belge_acik else ""
    return (f"<gl-cor:entryDetail><gl-cor:lineNumber>{no}</gl-cor:lineNumber><gl-cor:account>"
            f"<gl-cor:accountMainID>{ana}</gl-cor:accountMainID><gl-cor:accountMainDescription>{ana_ad}</gl-cor:accountMainDescription>"
            f"<gl-cor:accountSub><gl-cor:accountSubDescription>{alt_ad}</gl-cor:accountSubDescription>"
            f"<gl-cor:accountSubID>{alt}</gl-cor:accountSubID></gl-cor:accountSub></gl-cor:account>"
            f"<gl-cor:amount>{tutar}</gl-cor:amount><gl-cor:debitCreditCode>{dc}</gl-cor:debitCreditCode>"
            f"<gl-cor:postingDate>{tarih}</gl-cor:postingDate>{bt}{ba}"
            f"<gl-cor:documentNumber>{belge_no}</gl-cor:documentNumber><gl-cor:documentDate>{tarih}</gl-cor:documentDate>"
            f"</gl-cor:entryDetail>")


def defter(ay, tur="journal", maddeler=None, ilk_madde=None, belgesiz=False):
    maddeler = MADDELER[ay] if maddeler is None else maddeler
    sayac = ilk_madde or (1 if ay == 1 else 1 + sum(len(MADDELER[a]) for a in MADDELER if a < ay))
    govde, satir = [], 0
    for tarih, acik, sats in maddeler:
        if tur == "journal":
            db = sum(float(s[4]) for s in sats if s[5] == "D")
            dets = []
            for s in sats:
                satir += 1
                dets.append(_detay(satir, s, tarih, s[6], belge_turu=None if belgesiz else "other"))
            govde.append(f"<gl-cor:entryHeader><gl-cor:enteredDate>{tarih}</gl-cor:enteredDate>"
                         f"<gl-cor:entryNumber>{sayac:05d}</gl-cor:entryNumber><gl-cor:entryComment>{acik}</gl-cor:entryComment>"
                         f"<gl-bus:totalDebit>{db:.2f}</gl-bus:totalDebit><gl-bus:totalCredit>{db:.2f}</gl-bus:totalCredit>"
                         f"<gl-cor:entryNumberCounter>{sayac}</gl-cor:entryNumberCounter>{''.join(dets)}</gl-cor:entryHeader>")
        else:
            for s in sats:
                satir += 1
                govde.append(f"<gl-cor:entryHeader>{_detay(satir, s, tarih, s[6])}</gl-cor:entryHeader>")
        sayac += 1
    kok = "defter"
    return (_ust(kok, tur, 2026, ay) + "".join(govde) + _alt(kok)).encode()


def ozet(ay, kok="defterraporu", tur="trialbalance", hesaplar=None, imzalar=("2026-03-01T10:00:00+03:00",), oynat=0):
    t = defaultdict(lambda: [0.0, 0])
    for _tarih, _acik, sats in MADDELER[ay]:
        for s in sats:
            x = t[(s[0], s[5])]
            x[0] += float(s[4])
            x[1] += 1
    anahtarlar = sorted({a for a, _ in t}) if hesaplar is None else hesaplar
    dets, n = [], 0
    for ana in anahtarlar:
        for dc in ("D", "C"):
            n += 1
            tutar, adet = t.get((ana, dc), [0.0, 0])
            if n == 1:
                tutar += oynat
            dets.append(f"<gl-cor:entryDetail><gl-cor:lineNumber>{n}</gl-cor:lineNumber><gl-cor:account>"
                        f"<gl-cor:accountMainID>{ana}</gl-cor:accountMainID></gl-cor:account>"
                        f"<gl-cor:amount>{tutar:.2f}</gl-cor:amount><gl-cor:debitCreditCode>{dc}</gl-cor:debitCreditCode>"
                        f"<gl-cor:documentApplyToNumber>{adet}</gl-cor:documentApplyToNumber></gl-cor:entryDetail>")
    return (_ust(kok, tur, 2026, ay) + f"<gl-cor:entryHeader>{''.join(dets)}</gl-cor:entryHeader>" + _alt(kok, imzalar)).encode()


def paket(aylar=(1, 2), gib=True, **degisiklik) -> bytes:
    """Luca klasör düzeninde zip: VKN/01.01.2026-31.12.2026/AA/... ; degisiklik: (ay, tur) -> bytes ile dosya değiştirir."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for ay in aylar:
            on = f"{VKN}/01.01.2026-31.12.2026/{ay:02d}/"
            ad = f"{VKN}-2026{ay:02d}"
            dosyalar = {
                "Y": defter(ay), "K": defter(ay, "ledger"), "DR": ozet(ay),
                "YB": ozet(ay, "berat", "journal", ["391", "600"]), "KB": ozet(ay, "berat", "ledger", ["391", "600"]),
            }
            for (a, tur), v in degisiklik.get("dosya", {}).items():
                if a == ay:
                    dosyalar[tur] = v
            for tur, v in dosyalar.items():
                if v is not None:
                    zf.writestr(f"{on}{ad}-{tur}-000000.xml", v)
            if gib:
                for tur, tip in (("YB", "journal"), ("KB", "ledger")):
                    zf.writestr(f"{on}GIB-{ad}-{tur}-000000.xml",
                                ozet(ay, "berat", tip, ["391", "600"],
                                     imzalar=("2026-03-01T10:00:00+03:00", "2026-03-01T10:05:00+03:00")))
    return buf.getvalue()
