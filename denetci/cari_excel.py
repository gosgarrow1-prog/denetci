"""Cari özetin Excel dökümü: Özet sayfası (her cari bir satır, yaşlandırmayla) ve Hareketler sayfası."""

import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .cari import YAS_DILIMLERI

_TL = '#,##0.00;[Red]-#,##0.00'
_BASLIK = Font(bold=True, color="FFFFFF")
_ZEMIN = PatternFill("solid", fgColor="1F2A44")


def _tablo(ws, basliklar, satirlar, para_sutunlari, genislik):
    ws.append(basliklar)
    for h in ws[ws.max_row]:
        h.font, h.fill, h.alignment = _BASLIK, _ZEMIN, Alignment(vertical="center")
    bas = ws.max_row
    for r in satirlar:
        ws.append(r)
    for col in para_sutunlari:
        for (c,) in ws.iter_rows(min_row=bas + 1, min_col=col, max_col=col):
            c.number_format = _TL
    for i, w in enumerate(genislik, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=bas + 1, column=1)
    ws.auto_filter.ref = f"A{bas}:{get_column_letter(len(basliklar))}{ws.max_row}"


def _durum(cr) -> str:
    b = cr.bakiye if cr.grup == "alici" else -cr.bakiye
    if b > 0:
        return "Alacağınız" if cr.grup == "alici" else "Borcunuz"
    if b < 0:
        return "Avans · borcunuz" if cr.grup == "alici" else "Avans · alacağınız"
    return "Kapandı"


def excel(oz, unvan: str, kod: str | None = None) -> bytes:
    cariler = [c for c in oz.alicilar + oz.saticilar if kod is None or c.kod == kod]
    wb = Workbook()
    ws = wb.active
    ws.title = "Özet"
    ws.append([unvan])
    ws["A1"].font = Font(bold=True, size=13)
    if oz.tarih:
        ws.append([f"{oz.tarih:%d.%m.%Y} tarihine kadar muhasebeye işlenmiş kayıtlar"])
    ws.append([])
    satirlar = []
    for c in cariler:
        yas = [v / 100 for v in c.yas] if c.yas else ["", "", "", ""]
        satirlar.append(["Alıcı" if c.grup == "alici" else "Satıcı", c.kod, c.ad, c.tip or "Cari", _durum(c),
                         abs(c.bakiye) / 100, *yas, c.son_hareket])
    _tablo(ws, ["Grup", "Hesap kodu", "Firma", "Hesap", "Durum", "Bakiye (TL)", *YAS_DILIMLERI, "Son hareket"],
           satirlar, range(6, 11), [9, 16, 38, 16, 20, 16, 13, 13, 13, 13, 13])
    for (c,) in ws.iter_rows(min_row=5, min_col=11, max_col=11):
        c.number_format = "dd.mm.yyyy"

    hs = wb.create_sheet("Hareketler")
    satirlar = []
    for c in cariler:
        if c.devir or c.devir_bilinmiyor:
            satirlar.append([c.ad, c.kod, None, "", "Devir", "Önceki dönemden devir", None, None, c.devir / 100])
        for h in c.hareketler:
            satirlar.append([c.ad, c.kod, h.tarih, h.fis, h.tur, h.aciklama, h.borc / 100 or None,
                             h.alacak / 100 or None, h.bakiye / 100])
    _tablo(hs, ["Firma", "Hesap kodu", "Tarih", "Belge no", "Tür", "Açıklama", "Borç", "Alacak", "Bakiye (borç +)"],
           satirlar, range(7, 10), [34, 16, 11, 14, 10, 44, 14, 14, 16])
    for (c,) in hs.iter_rows(min_row=2, min_col=3, max_col=3):
        c.number_format = "dd.mm.yyyy"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
