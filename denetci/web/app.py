"""Web arayüzü. Yalnızca 127.0.0.1 üzerinde çalışacak şekilde tasarlandı (tek kullanıcı, yerel kurulum)."""

import secrets
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer
from starlette.middleware.sessions import SessionMiddleware

from .. import db
from ..auth import LoginThrottle, hash_password, parola_en_az, verify_password, verify_totp
from ..checks.engine import RELIABILITY_LABELS, NoData, run_analysis
from ..config import RULESET_VERSION
from ..checks.registry import ALL_RULES, ARKA_PLAN
from ..config import MAX_YUKLEME_BAYT, data_dir, sunucu, telefon_kodu
from ..importer.load import DuplicateFile, ImportError_, confirm, create_draft, preview
from ..importer.luca import PROFILE_LABELS
from ..importer.tables import DOC_FIELDS, DOC_LABELS, FIELD_DEFS, REQUIRED
from ..yz import maliyet as yz_maliyet
from .. import aciklama, takip, yil_sonu
from ..models import kurum_mu
from ..models import (Buro, IsDurumu, YzSoru, AnalysisRun, AuditLog, Client, Declaration, Finding, FindingCase, FindingEvidence, ImportBatch, InvoiceList, Period, RawRow,
                      SourceFile, User)
from ..parsing import ParseError, kurus_str, parse_amount
from ..finance import SINIFLAR, summarize
from ..checks import kdv_oran
from .. import efatura, gv_adimlar
from ..checks.engine import build_context
from ..importer.clients import ClientRow, ListError, mark_existing, parse_client_list
from ..importer.tables import UnsupportedFile
from ..importer.ingest import find_or_create_period, ingest, peek
from ..importer.beyanname import donem_adi as beyan_donem_adi
from ..importer.firma import en_iyi as firma_en_iyi, eslesir as firma_eslesir
from .. import beyannameler, buro, eposta
from ..analyses import build as build_analyses, kdv_amounts
from ..gecici import ALANLAR as GV_ALANLAR, AYLAR_DONEM as GV_DONEM_ADI, MALIYET_YONTEMLERI as GV_MALIYET, hesapla as gv_hesapla
from ..parametreler import GECICI_VERGI
from ..asistan import GOREV as ASISTAN_GOREV, GOREVLER as ASISTAN_GOREVLER, nasil as asistan_nasil, secenekler as asistan_secenekler, uygun as asistan_uygun
from ..oneriler import ONCELIK_ADI, build as oneriler_build
from .charts import aylik_grafik, balance_bars, benford_grafik, gosterge, kopru, selale, tl_short, yatay_cubuk
from .. import raporlar

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.filters["tl"] = kurus_str


def _wa_numara(tel) -> str:
    """WhatsApp bağlantısı için numara (90XXXXXXXXXX); boş ya da okunamazsa '' (kişi WhatsApp'ta seçilir)."""
    d = "".join(ch for ch in str(tel or "") if ch.isdigit())
    if d.startswith("0"):
        d = d[1:]
    if len(d) == 10:
        d = "90" + d
    return d if 11 <= len(d) <= 15 else ""


templates.env.filters["wa"] = _wa_numara
templates.env.globals["RELIABILITY_LABELS"] = RELIABILITY_LABELS
templates.env.globals["DOC_LABELS"] = DOC_LABELS
templates.env.globals["SINIFLAR"] = SINIFLAR
templates.env.globals["tl_short"] = tl_short
# Stil dosyası değişince tarayıcı eskisini önbellekten kullanmasın.
templates.env.globals["static_v"] = str(int((HERE / "static" / "style.css").stat().st_mtime))
AYLAR = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]


def donem_adi(p) -> str:
    if p is None:
        return ""
    if p.tur == "aylik":
        return f"{AYLAR[p.baslangic.month - 1]} {p.baslangic.year}"
    if p.tur == "yillik":
        return f"{p.baslangic.year} yılı"
    if p.baslangic.day == 1 and p.baslangic.year == p.bitis.year and (p.bitis + timedelta(days=1)).day == 1:
        return f"{AYLAR[p.baslangic.month - 1]}–{AYLAR[p.bitis.month - 1]} {p.bitis.year}"
    if p.baslangic.month == p.bitis.month and p.baslangic.year == p.bitis.year and p.baslangic.day == 1:
        return f"{AYLAR[p.baslangic.month - 1]} {p.baslangic.year}"
    return f"{p.baslangic:%d.%m.%Y} – {p.bitis:%d.%m.%Y}"


def tl0(kurus) -> str:
    """Kuruşsuz TL: 5.005.585"""
    if kurus is None:
        return "—"
    v = round(kurus / 100)
    return ("−" if v < 0 else "") + f"{abs(v):,}".replace(",", ".")


templates.env.filters["donem_adi"] = donem_adi
templates.env.filters["tl0"] = tl0
templates.env.filters["sayi"] = lambda n: f"{int(n or 0):,}".replace(",", ".")
templates.env.filters["id_of"] = id
templates.env.filters["trkucuk"] = lambda s: (s or "").replace("I", "ı").replace("İ", "i").lower()


def yerel_tarih(dt) -> str:
    """UTC zamanı Türkiye saatiyle gün.ay.yıl saat:dakika."""
    if dt is None:
        return "—"
    from datetime import timezone as _tz
    from zoneinfo import ZoneInfo
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    return dt.astimezone(ZoneInfo("Europe/Istanbul")).strftime("%d.%m.%Y %H:%M")


templates.env.filters["yerel_tarih"] = yerel_tarih


def yz_metin(text: str):
    """Asistan yanıtını güvenli HTML'e çevirir: paragraflar, '- ' ile başlayan listeler, **kalın**."""
    import html
    import re
    from markupsafe import Markup
    out, liste = [], []

    def satir(t):
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(t))

    def kapat():
        if liste:
            out.append("<ul>" + "".join(f"<li>{x}</li>" for x in liste) + "</ul>")
            liste.clear()
    for par in re.split(r"\n\s*\n", text or ""):
        for ln in par.strip().splitlines():
            m = re.match(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)", ln)
            if m:
                liste.append(satir(m.group(1)))
            else:
                kapat()
                if ln.strip():
                    out.append(f"<p>{satir(ln.strip().lstrip('#').strip())}</p>")
        kapat()
    return Markup("".join(out))


templates.env.filters["yz_metin"] = yz_metin
templates.env.globals["maliyet"] = yz_maliyet
templates.env.globals["efatura_neden"] = lambda e, yon: __import__("denetci.efatura", fromlist=["neden"]).neden(e, yon)
templates.env.globals["PROFILE_LABELS"] = PROFILE_LABELS
templates.env.globals["beyan_donem"] = beyan_donem_adi
templates.env.globals["ONCELIK_ADI"] = ONCELIK_ADI
templates.env.globals["buro"] = buro.bilgiler
templates.env.globals["gosterge"] = gosterge
templates.env.globals["ROW_CLASS_LABELS"] = {
    "kayit": "✓ kayıt", "ara_toplam": "Σ ara toplam", "baslik": "≡ başlık", "bilgi": "i bilgi", "bos": "boş",
    "belirsiz": "? belirsiz", "hatali": "✗ hatalı", "ust_hesap": "↑ üst hesap", "grup": "≡ hesap grubu",
    "acilis": "↦ nakli yekün"}
templates.env.globals["SUMMARY_LABELS"] = {
    "kayit": "Aktarılan kayıt", "ara_toplam": "Ayıklanan ara toplam", "baslik": "Başlık", "bilgi": "Bilgi satırı",
    "bos": "Boş", "belirsiz": "Belirsiz (alınmadı)", "hatali": "Hatalı (alınmadı)",
    "ust_hesap": "Üst hesap satırı (toplanmadı)", "grup": "Hesap grubu başlığı", "acilis": "Nakli yekün (önceki dönem)"}

STATUS_LABELS = {"yeni": "Yeni", "inceleniyor": "İnceleniyor", "aciklandi": "Açıklandı"}
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
KIND_LABELS = {"A": "Aritmetik/veri tutarsızlığı", "K": "Kurala dayalı olası uygunsuzluk", "I": "İstatistiksel anomali",
               "D": "Ek belge / mesleki değerlendirme"}
templates.env.globals["KIND_LABELS"] = KIND_LABELS
templates.env.globals["HUKUM"] = lambda kind: aciklama.HUKUM.get(kind, aciklama.HUKUM["K"])[0]
templates.env.globals["NEDEN"] = lambda rule_id: aciklama.NEDEN.get(rule_id, "")
templates.env.globals["ADIMLAR"] = lambda f: aciklama.adimlar(f.next_step)[0]
templates.env.globals["kod_aranir"] = lambda u: kod_aranir(u)
SEVERITY_ORDER = {"Kritik": 0, "Yüksek": 1, "Orta": 2, "Düşük": 3}

throttle = LoginThrottle()


def _secret_key() -> str:
    path = data_dir() / ".oturum_anahtari"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


class LoginRequired(Exception):
    pass


def get_session():
    s = db.SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def current_user(request: Request, s=Depends(get_session)) -> User:
    uid = request.session.get("uid")
    user = s.get(User, uid) if uid else None
    if not user:
        raise LoginRequired()
    b = s.get(Buro, buro_no(user))
    if b is not None and not b.aktif:
        request.session.clear()
        raise LoginRequired()
    if user.misafir and request.url.path.startswith(("/mukellef/yeni", "/mukellef/liste")):
        # Misafir yalnızca DEMO mükellefleri görebilir; gerçek mükellef ve liste işlemleri kapalı.
        raise HTTPException(403, "Misafir hesabıyla yapılamaz")
    cid = request.path_params.get("cid")
    if cid is not None and not gorebilir(user, s.get(Client, int(cid))):
        # Büro yalıtımı: başka büronun mükellefi yokmuş gibi davranılır.
        raise HTTPException(404, "Bulunamadı")
    return user


def buro_no(user) -> int:
    return (user.buro_id if user is not None else None) or 1


def gorebilir(user, c) -> bool:
    """DEMO mükellefleri herkes görür; gerçek mükellefleri yalnızca kendi bürosunun (misafir olmayan) kullanıcıları."""
    if c is None:
        return False
    if c.is_demo:
        return True
    return not user.misafir and (c.buro_id or 1) == buro_no(user)


def _mukellef_suzgeci(q, user):
    if user is None or user.misafir:
        return q.where(Client.is_demo.is_(True))
    bid = buro_no(user)
    kosul = Client.buro_id == bid
    if bid == 1:
        kosul = kosul | Client.buro_id.is_(None)
    return q.where(Client.is_demo.is_(True) | kosul)


def gorunen_mukellefler(s, user):
    return list(s.scalars(_mukellef_suzgeci(select(Client), user)))


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["csrf"] = tok
    return tok


async def form_checked(request: Request) -> dict:
    form = await request.form()
    expected = request.session.get("csrf", "")
    if not expected or not secrets.compare_digest(str(form.get("csrf", "")), expected):
        raise HTTPException(403, "Geçersiz form anahtarı. Sayfayı yenileyip tekrar deneyin.")
    return form


def render(request: Request, name: str, **ctx):
    ctx["request"] = request
    ctx["csrf"] = csrf_token(request)
    ctx.setdefault("telefon_kodu", telefon_kodu())
    ctx.setdefault("sunucu", sunucu())
    if request.session.get("uid") and "shell" not in ctx:
        ctx["shell"] = _shell(request.session["uid"], ctx.get("c"), ctx.get("p"))
    return templates.TemplateResponse(request, name, ctx)


_ALFABE = "0123456789aâbcçdefgğhıiîjklmnoöprsştuûüvyzqwx"


def tr_sira(text: str) -> tuple:
    """Türkçe alfabe sırası için anahtar (Ç, Ğ, İ, Ö, Ş, Ü yerinde; büyük/küçük harf ayrımı yok)."""
    t = (text or "").replace("I", "ı").replace("İ", "i").lower()
    return tuple(_ALFABE.index(ch) if ch in _ALFABE else 100 + ord(ch) for ch in t)


def _shell(uid: int, c, p) -> dict:
    """Sol menü ve üst çubuk için: mükellef listesi, dönemler, son analiz ve açık bulgu sayısı."""
    with db.SessionLocal() as s:
        user = s.get(User, uid)
        q = _mukellef_suzgeci(select(Client.id, Client.unvan, Client.is_demo), user)
        sh = {"username": user.username if user else "", "misafir": bool(user is None or user.misafir),
              "bu": buro.bilgiler(buro_no(user)), "clients": sorted(s.execute(q), key=lambda r: (r.is_demo, tr_sira(r.unvan))), "c": c, "p": None, "periods": [],
            "run": None, "badge": 0}
        if c is None:
            return sh
        sh["periods"] = list(s.scalars(select(Period).where(Period.client_id == c.id)
                                       .order_by(Period.bitis.desc(), Period.baslangic)))
        pid = getattr(p, "id", None) or (sh["periods"][0].id if sh["periods"] else None)
        dolu = set(s.scalars(select(ImportBatch.period_id).where(ImportBatch.client_id == c.id,
                                                                 ImportBatch.status == "onaylandi")))
        dolu |= set(s.scalars(select(AnalysisRun.period_id).where(AnalysisRun.client_id == c.id)))
        sh["donem_gruplari"] = donem_gruplari(sh["periods"], dolu, pid, _today())
        from .. import cari
        sh["cari_bildirim"] = cari.acik_sayisi(s, c.id)
        sh["p"] = next((pp for pp in sh["periods"] if pp.id == pid), None)
        if sh["p"]:
            run = s.scalar(select(AnalysisRun).where(AnalysisRun.client_id == c.id, AnalysisRun.period_id == pid)
                           .order_by(AnalysisRun.id.desc()))
            if run:
                closed = {cs.fingerprint for cs in s.scalars(select(FindingCase).where(
                    FindingCase.client_id == c.id, FindingCase.status == "aciklandi"))}
                sh["run"] = run
                sh["badge"] = sum(1 for f in s.scalars(select(Finding).where(Finding.run_id == run.id))
                                  if f.fingerprint not in closed and f.rule_id not in ARKA_PLAN)
        s.expunge_all()
        return sh


def _today() -> date:
    return date.today()


def _ay_sonu(y: int, m: int) -> date:
    return (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))


def donem_gruplari(periods, dolu: set, pid, bugun: date) -> list:
    """Dönem seçicisi: her yıl için aylık ve 3 aylık dönemler (bugüne kadar), sonra diğer dönemler.
    Seçenek: {"bas", "bit", "ad", "id" (varsa), "dolu", "secili"}."""
    by_range = {(pp.baslangic, pp.bitis): pp for pp in periods}
    years = sorted({pp.bitis.year for pp in periods} | {bugun.year}, reverse=True)
    groups, used = [], set()

    def opt(bas, bit, ad):
        pp = by_range.get((bas, bit))
        if pp:
            used.add(pp.id)
        return {"bas": bas.isoformat(), "bit": bit.isoformat(), "ad": ad, "id": pp.id if pp else None,
                "dolu": bool(pp and pp.id in dolu), "secili": bool(pp and pp.id == pid)}

    for y in years:
        aylar = [opt(date(y, m, 1), _ay_sonu(y, m), f"{AYLAR[m - 1]} {y}") for m in range(12, 0, -1) if date(y, m, 1) <= bugun]
        ceyrek = [opt(date(y, 3 * q - 2, 1), _ay_sonu(y, 3 * q), f"{q}. çeyrek: {AYLAR[3 * q - 3]}–{AYLAR[3 * q - 1]} {y}")
                  for q in range(4, 0, -1) if date(y, 3 * q - 2, 1) <= bugun]
        kumulatif = [opt(date(y, 1, 1), _ay_sonu(y, 3 * q),
                         f"Ocak–{AYLAR[3 * q - 1]} {y} ({'yıl sonu' if q == 4 else f'{q}. geçici vergi dönemi'})")
                     for q in range(4, 0, -1) if date(y, 3 * q - 2, 1) <= bugun]
        groups.append((f"Aylık · {y}", aylar))
        groups.append((f"3 aylık (çeyrek) · {y}", ceyrek))
        groups.append((f"Geçici vergi, yılbaşından · {y}", kumulatif))
    diger = [{"bas": pp.baslangic.isoformat(), "bit": pp.bitis.isoformat(), "ad": donem_adi(pp), "id": pp.id,
              "dolu": pp.id in dolu, "secili": pp.id == pid} for pp in periods if pp.id not in used]
    if diger:
        groups.append(("Diğer dönemler", diger))
    return [(g, o) for g, o in groups if o]


def _ilk_analiz(s, c, p):
    """Dönem başka bir dosyadan (ör. geniş yevmiye) veri alabiliyorsa ve henüz analiz yoksa analizi çalıştırır."""
    if p.kesin or s.scalar(select(AnalysisRun.id).where(AnalysisRun.period_id == p.id).limit(1)):
        return
    try:
        run_analysis(s, c, p)
    except NoData:
        pass


def alt_donemler(bas: date, bit: date) -> list[tuple[date, date]]:
    """Bir aralığın içindeki tam aylar, tam çeyrekler ve (yılbaşından başlıyorsa) yılbaşından çeyrek sonları."""
    out = []
    y, m = bas.year, bas.month
    while date(y, m, 1) <= bit:
        s_, e_ = date(y, m, 1), _ay_sonu(y, m)
        if s_ >= bas and e_ <= bit:
            out.append((s_, e_))
            if m % 3 == 0:
                q = (date(y, m - 2, 1), e_)
                if q[0] >= bas:
                    out.append(q)
                if bas == date(y, 1, 1) and m != 3:
                    out.append((date(y, 1, 1), e_))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return [r for r in dict.fromkeys(out) if r != (bas, bit)]


def alt_donemleri_ac(s, c, p) -> int:
    """Birden çok ayı kapsayan yevmiye yüklenince içindeki ay, çeyrek ve yılbaşından dönemleri açıp analiz eder."""
    from ..importer.load import latest_batch
    if latest_batch(s, c.id, p.id, "yevmiye") is None:
        return 0
    n = 0
    for bas, bit in alt_donemler(p.baslangic, p.bitis):
        sp = find_or_create_period(s, c, bas, bit)
        if sp.kesin:
            continue
        try:
            run_analysis(s, c, sp)
            n += 1
        except NoData:
            pass
    return n


def gv_donemi(s, c, p, create: bool):
    """Seçili dönemin bittiği çeyrek sonuna ait yılbaşından (kümülatif) geçici vergi dönemi; çeyrek sonu değilse None."""
    if p is None or p.bitis.month % 3 or p.bitis != _ay_sonu(p.bitis.year, p.bitis.month):
        return None
    start = date(p.bitis.year, 1, 1)
    if p.baslangic == start:
        return p
    gp = s.scalar(select(Period).where(Period.client_id == c.id, Period.baslangic == start, Period.bitis == p.bitis))
    if gp is None and create:
        gp = find_or_create_period(s, c, start, p.bitis)
    if gp is not None and not gp.gv:
        # Daha önce çeyrek dönemine girilmiş geçici vergi bilgileri varsa kümülatif döneme taşınır.
        old = next((pp.gv for pp in s.scalars(select(Period).where(Period.client_id == c.id, Period.bitis == p.bitis))
                    if pp.gv), None)
        if old and create:
            gp.gv = dict(old)
    return gp


def gv_kaynak(s, c, end: date):
    """Geçici vergi için yılbaşından bakiyeleri veren en uygun dönem: aynı tarihte biten dönemler arasından
    önce yılbaşından başlayan, sonra diğerleri (ör. nakli yekünlü kebir içeren çeyrek). (ctx, dönem) döner."""
    from ..finance import ana_balances
    cands = sorted(s.scalars(select(Period).where(Period.client_id == c.id, Period.bitis == end)),
                   key=lambda pp: pp.baslangic)
    first = (None, None)
    for pp in cands:
        ctx = build_context(s, c, pp)[0]
        if ctx is None:
            continue
        if ana_balances(ctx)[0] is not None:
            return ctx, pp
        if first[0] is None:
            first = (ctx, pp)
    return first


def gv_for(s, c, p, decls):
    """Seçili dönem için geçici vergi ön hesaplaması (kümülatif dönemin girdileriyle). (Hesap, gv dönemi, kaynak dönem)."""
    gp = gv_donemi(s, c, p, create=False) or p
    ctx, src = gv_kaynak(s, c, p.bitis)
    return gv_hesapla(ctx, gp, c, decls), gp, src


def _buro_kullanicilari(s, user=None, bid: int | None = None) -> list[int]:
    bid = bid or buro_no(user)
    kosul = User.buro_id == bid
    if bid == 1:
        kosul = kosul | User.buro_id.is_(None)
    return list(s.scalars(select(User.id).where(kosul)))


def _yz_soru(s, user, qid: int):
    q = s.get(YzSoru, qid)
    return q if q is not None and q.user_id in _buro_kullanicilari(s, user) else None


def _yz_bu_ay(s, bid: int) -> float:
    """Büronun bu ayki yaklaşık mevzuat asistanı harcaması ($)."""
    from datetime import datetime, timezone
    from ..yz import maliyet as m
    simdi = datetime.now(timezone.utc)
    bas = simdi.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    ids = _buro_kullanicilari(s, bid=bid)
    return sum(m(q.model, q.giris, q.cikis, q.arama) for q in
               s.scalars(select(YzSoru).where(YzSoru.user_id.in_(ids), YzSoru.created_at >= bas)))


def _sinir(deger, varsayilan):
    """Aylık $ sınırı: boş → varsayılan, '0' → kullanılamaz, 'sınırsız' / '-' → None."""
    v = str(deger if deger is not None else "").strip().lower().replace(",", ".")
    if not v:
        return varsayilan
    if v in ("-", "sınırsız", "sinirsiz", "yok"):
        return None
    try:
        return max(0.0, round(float(v), 2))
    except ValueError:
        return varsayilan


def owned(s, model, obj_id: int, client_id: int):
    """Mükellef yalıtımı: nesne bu mükellefe ait değilse 404."""
    obj = s.get(model, obj_id)
    if obj is None or getattr(obj, "client_id", None) != client_id:
        raise HTTPException(404, "Bulunamadı")
    return obj


def kod_aranir(user) -> bool:
    """Telefon kodu yalnızca sunucu sahibi büronun (1 numaralı) kullanıcılarından istenir; diğer bürolara verilen hesaplarda
    ve misafirde yalnızca parola yeterlidir."""
    return bool(telefon_kodu() and user is not None and not user.misafir and buro_no(user) == 1)


def audit(s, user, action, client_id=None, detail=None):
    s.add(AuditLog(user_id=user.id if user else None, client_id=client_id, action=action, detail=detail))


def create_app() -> FastAPI:
    db.init_db()
    app = FastAPI(title="Denetçi", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=_secret_key(), same_site="strict", max_age=8 * 3600,
                       session_cookie="denetci_oturum", https_only=sunucu())
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.get("/buro/logo-{tema}.png")
    def buro_logo(tema: str, request: Request, s=Depends(get_session)):
        uid = request.session.get("uid")
        yol = buro.logo_yolu(tema, buro_no(s.get(User, uid) if uid else None)) or _404()
        return FileResponse(yol, media_type="image/png", headers={"Cache-Control": "private, no-cache"})

    @app.exception_handler(LoginRequired)
    async def _login_redirect(request, exc):
        return _redirect(None, "/giris")

    # ---- Giriş --------------------------------------------------------------

    @app.get("/giris", response_class=HTMLResponse)
    def login_form(request: Request):
        return render(request, "login.html", error=None)

    @app.post("/giris")
    async def login(request: Request, s=Depends(get_session)):
        form = await form_checked(request)
        username = str(form.get("kullanici", "")).strip()
        if throttle.locked(username):
            return render(request, "login.html", error="Çok fazla hatalı deneme. 5 dakika sonra tekrar deneyin.")
        user = s.scalar(select(User).where(User.username == username))
        if user is not None and (b := s.get(Buro, buro_no(user))) is not None and not b.aktif:
            user = None
        hatirlandi = bool(user) and _cihaz_hatirlaniyor(request, user)
        ok = user and verify_password(str(form.get("parola", "")), user.password_hash) and \
            (not kod_aranir(user) or hatirlandi or verify_totp(user.totp_secret, str(form.get("kod", ""))))
        if not ok:
            throttle.fail(username)
            audit(s, None, "giris_basarisiz", detail=username[:64])
            return render(request, "login.html", error="Kullanıcı adı, parola veya doğrulama kodu hatalı."
                          if telefon_kodu() else "Kullanıcı adı veya parola hatalı.")
        throttle.reset(username)
        request.session.clear()
        request.session["uid"] = user.id
        request.session["csrf"] = secrets.token_urlsafe(24)
        audit(s, user, "giris")
        r = _redirect(s, "/takip")
        if kod_aranir(user) and form.get("hatirla") and not hatirlandi:
            r.set_cookie(CIHAZ_CEREZI, _cihaz_imzaci().dumps({"u": user.id, "k": _anahtar_izi(user)}),
                         max_age=CIHAZ_GUN * 86400, httponly=True, secure=sunucu(), samesite="strict")
        return r

    @app.post("/cikis")
    async def logout(request: Request):
        await form_checked(request)
        request.session.clear()
        return _redirect(None, "/giris")

    # ---- Portföy ve mükellef -----------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def portfolio(request: Request, user=Depends(current_user), s=Depends(get_session)):
        rows = []
        for c in gorunen_mukellefler(s, user):
            period = s.scalar(select(Period).where(Period.client_id == c.id).order_by(Period.bitis.desc()))
            run = s.scalar(select(AnalysisRun).where(AnalysisRun.client_id == c.id, AnalysisRun.period_id == period.id)
                           .order_by(AnalysisRun.id.desc())) if period else None
            sev = {"Kritik": 0, "Yüksek": 0, "Orta": 0}
            if run:
                for sv, n in s.execute(select(Finding.severity, func.count()).where(Finding.run_id == run.id,
                                                                            Finding.rule_id.notin_(ARKA_PLAN))
                                       .group_by(Finding.severity)):
                    sev[sv] = n
            rows.append({"c": c, "run": run, "period": period, "sev": sev, "open_high": sev["Kritik"] + sev["Yüksek"],
                         "rel": run.reliability if run else None})
        rows.sort(key=lambda r: (r["c"].is_demo, tr_sira(r["c"].unvan)))
        return render(request, "portfolio.html", active="mukellefler", rows=rows, has_demo=any(r["c"].is_demo for r in rows))


    # ---- Büro iş takibi ---------------------------------------------------------

    def _takip_hucre(s, c, kod, yil, ay, decls, durumlar):
        """Bir mükellefin bir ay işi için durum: verildi / kontrol (n önemli bulgu) / bekliyor."""
        tur_beyan = {"kdv": "kdv", "muhtasar": "muhtasar", "gecici": "gecici"}[kod]
        elle = durumlar.get((c.id, yil, ay, kod))
        d = beyannameler.bul(decls, tur_beyan, yil, ay)
        if d is None and kod == "muhtasar" and c.muhtasar_donem == "uc_aylik":  # üç aylık beyan çeyreğin herhangi ayına kayıtlı olabilir
            d = next((x for m in (ay - 2, ay - 1) if (x := beyannameler.bul(decls, tur_beyan, yil, m))), None)
        if d is not None or elle:
            return {"durum": "verildi", "elle": bool(elle) and d is None, "beyan": d is not None}
        if kod == "muhtasar":
            return {"durum": "bekliyor"}
        ay_bas, ay_son = date(yil, ay, 1), date(yil + (ay == 12), ay % 12 + 1, 1) - timedelta(days=1)
        for p in s.scalars(select(Period).where(Period.client_id == c.id, Period.baslangic <= ay_son, Period.bitis >= ay_bas)
                           .order_by(Period.bitis)):
            if kod == "gecici" and p.bitis != ay_son:
                continue
            if kod == "kdv" and not (p.baslangic <= ay_bas and p.bitis >= ay_son):
                continue
            run = s.scalar(select(AnalysisRun).where(AnalysisRun.period_id == p.id).order_by(AnalysisRun.id.desc()))
            if run:
                n = s.scalar(select(func.count()).select_from(Finding).where(Finding.run_id == run.id,
                             Finding.severity.in_(["Kritik", "Yüksek"]), Finding.rule_id.notin_(ARKA_PLAN)))
                return {"durum": "kontrol", "onemli": n, "donem": p.id}
        return {"durum": "bekliyor"}

    @app.get("/takip", response_class=HTMLResponse)
    def takip_page(request: Request, user=Depends(current_user), s=Depends(get_session), goster: str = "acik"):
        """Bu ay ne kaldı: her mükellef için bir kart; kartta yaklaşan işler, durumları ve tek tıkla yapılacak işlem."""
        from .. import cari
        bugun = date.today()
        clients = gorunen_mukellefler(s, user)
        durumlar = {(d.client_id, d.yil, d.ay, d.is_turu): d for d in s.scalars(
            select(IsDurumu).where(IsDurumu.client_id.in_([c.id for c in clients] or [0])))}
        # Yaklaşan işler; son günü geçen iş listeden kendiliğinden düşer (elle kapatmak gerekmez)
        isler = []
        for ofs in range(-3, 1):
            yil, a = takip._ay_ekle(bugun.year, bugun.month, ofs)
            for kod, ad in [(k, n) for k, n, *_ in takip.ISLER]:
                son = takip.son_gun(kod, yil, a)
                donem_sonu = date(yil + (a == 12), a % 12 + 1, 1) - timedelta(days=1)
                if son and donem_sonu < bugun and bugun <= son <= bugun + timedelta(days=45):
                    isler.append({"kod": kod, "ad": ad, "yil": yil, "ay": a, "donem": takip.donem_adi(yil, a),
                                  "ay_adi": takip.AYLAR[a - 1], "son": son, "kalan": (son - bugun).days, "biten": 0})
        isler.sort(key=lambda i: (i["son"], i["ad"]))
        # e-Defter berat süreleri (yalnız e-Defter kullanan mükellefler; son gün kuruma/şahsa göre değişir)
        from .. import edefter_kontrol as ek, edefter_yardimci
        from ..models import EDefterKontrol
        edk = {(k.client_id, k.yil, k.ay): k for k in s.scalars(
            select(EDefterKontrol).where(EDefterKontrol.client_id.in_([c.id for c in clients if c.edefter] or [0])))}
        ed_vade: dict = {}
        kartlar = []
        for c in clients:
            decls = beyannameler.aktif(s, c.id)
            satirlar = []
            if c.edefter:
                kurum = kurum_mu(c)
                kayit = [k for (cid_, _y, _a), k in edk.items() if cid_ == c.id]
                for x in edefter_yardimci.bekleyenler(c, kayit, bugun, 45):
                    yil, a, son = x["yil"], x["ay"], x["son"]
                    i = {"kod": "edefter", "ad": "e-Defter beratı", "yil": yil, "ay": a, "donem": x["ad"],
                         "ay_adi": x["kisa"], "son": son, "kalan": x["kalan"]}
                    elle = durumlar.get((c.id, yil, a, "edefter"))
                    v = ed_vade.setdefault((son, x["ad"], kurum), [0, 0])
                    v[1] += 1
                    if x["onayli"] or elle:
                        h, seviye = {"durum": "verildi", "elle": bool(elle) and not x["onayli"], "beyan": x["onayli"]}, "tamam"
                        v[0] += 1
                    elif x["eksik"] < len(x["aylar"]):
                        h = {"durum": "kontrol", "onemli": x["hata"], "eksik": x["eksik"]}
                        seviye = "bulgu" if x["hata"] else ("hazir" if not x["eksik"] else "belge")
                    else:
                        h, seviye = {"durum": "bekliyor"}, "belge"
                    satirlar.append({"is": i, "h": h, "seviye": seviye})
            for i in isler:
                orj = i
                if i["kod"] == "muhtasar" and c.muhtasar_donem == "uc_aylik":
                    if i["ay"] % 3:
                        continue  # üç aylık muhtasar: yalnız çeyrek sonu ayları (beyan izleyen ayın 26'sı)
                    i = {**i, "ay_adi": ek.ceyrek_adi(i["yil"], i["ay"]).rsplit(" ", 1)[0], "donem": ek.ceyrek_adi(i["yil"], i["ay"])}
                h = _takip_hucre(s, c, i["kod"], i["yil"], i["ay"], decls, durumlar)
                if h["durum"] == "verildi":
                    orj["biten"] += 1
                    seviye = "tamam"
                elif h["durum"] == "kontrol":
                    seviye = "bulgu" if h["onemli"] else "hazir"
                else:
                    seviye = "belge"
                satirlar.append({"is": i, "h": h, "seviye": seviye})
            satirlar.sort(key=lambda r: (r["is"]["son"], r["is"]["ad"]))
            acik = [r for r in satirlar if r["seviye"] != "tamam"]
            bildirim = cari.acik_sayisi(s, c.id)
            en_yakin = min((r["is"]["kalan"] for r in acik), default=999)
            kartlar.append({"c": c, "satirlar": satirlar, "acik": len(acik), "bildirim": bildirim, "en_yakin": en_yakin,
                            "bulgu": sum(r["h"].get("onemli") or 0 for r in acik),
                            "belge_eksik": [r for r in acik if r["seviye"] == "belge" and r["is"]["kod"] != "edefter"],
                            "belge_son": min((r["is"]["son"] for r in acik if r["seviye"] == "belge" and r["is"]["kod"] != "edefter"),
                                             default=None)})
        # Önce işi kalanlar (en yakın son güne göre), sonra tamamlananlar; örnek mükellefler en sonda
        kartlar.sort(key=lambda k: (k["c"].is_demo, not (k["acik"] or k["bildirim"]), k["en_yakin"], tr_sira(k["c"].unvan)))
        sayim = {"toplam": len(kartlar), "acik": sum(1 for k in kartlar if k["acik"] or k["bildirim"]),
                 "belge": sum(1 for k in kartlar if k["belge_eksik"]), "bulgu": sum(1 for k in kartlar if k["bulgu"]),
                 "tamam": sum(1 for k in kartlar if not (k["acik"] or k["bildirim"]))}
        if goster not in ("acik", "belge", "bulgu", "tamam", "hepsi"):
            goster = "acik"
        filtre = {"acik": lambda k: k["acik"] or k["bildirim"], "belge": lambda k: k["belge_eksik"],
                  "bulgu": lambda k: k["bulgu"], "tamam": lambda k: not (k["acik"] or k["bildirim"]), "hepsi": lambda k: True}[goster]
        vadeler = sorted([{"tarih": i["son"], "ad": f'{i["ad"]} ({i["donem"]})', "kalan": i["kalan"],
                           "biten": i["biten"], "toplam": len(clients)} for i in isler]
                         + [{"tarih": v.tarih, "ad": f"{v.ad} ({v.donem})", "kalan": v.kalan, "biten": None, "toplam": None}
                            for v in takip.yaklasan(bugun, 45) if v.ad.startswith(("KDV 2", "Damga"))]
                         + [{"tarih": son, "ad": f"e-Defter beratı ({donem}{'' if kurum else ', şahıs'})", "kalan": (son - bugun).days,
                             "biten": n[0], "toplam": n[1]} for (son, donem, kurum), n in ed_vade.items()],
                         key=lambda v: v["tarih"])
        return render(request, "takip.html", active="takip", kartlar=[k for k in kartlar if filtre(k)], sayim=sayim,
                      goster=goster, bugun=bugun, isler=isler, vadeler=vadeler)

    @app.post("/takip/isaretle")
    async def takip_isaretle(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabı işaretleme yapamaz.")
        try:
            cid, yil, a = int(form["client_id"]), int(form["yil"]), int(form["ay"])
        except (KeyError, ValueError):
            raise HTTPException(400, "Geçersiz istek.")
        kod = str(form.get("is_turu", ""))
        if kod not in takip.ISIM or cid not in {c.id for c in gorunen_mukellefler(s, user)}:
            raise HTTPException(404, "Bulunamadı.")
        mevcut = s.scalar(select(IsDurumu).where(IsDurumu.client_id == cid, IsDurumu.yil == yil, IsDurumu.ay == a,
                                                 IsDurumu.is_turu == kod))
        if form.get("islem") == "geri" and mevcut:
            s.delete(mevcut)
        elif form.get("islem") != "geri" and not mevcut:
            s.add(IsDurumu(client_id=cid, yil=yil, ay=a, is_turu=kod, kullanici=user.username))
        audit(s, user, "is_isaretle", cid, f"{kod} {yil}-{a:02d} {form.get('islem', 'verildi')}")
        return _redirect(s, "/takip")

    @app.get("/mevzuat", response_class=HTMLResponse)
    def mevzuat_page(request: Request, soru: int | None = None, user=Depends(current_user), s=Depends(get_session)):
        from .. import yz
        gecmis = list(s.scalars(select(YzSoru).where(YzSoru.user_id.in_(_buro_kullanicilari(s, user)))
                                .order_by(YzSoru.id.desc()).limit(30)))
        secili = _yz_soru(s, user, soru) if soru else (gecmis[0] if gecmis and request.session.pop("yz_yeni", None) else None)
        hata = request.session.pop("yz_hata", None)
        return render(request, "mevzuat.html", active="mevzuat", gecmis=gecmis, secili=secili, hata=hata,
                      hazir=yz.hazir() and not user.misafir, misafir=user.misafir, model=yz.MODEL)

    @app.post("/mevzuat")
    async def mevzuat_sor(request: Request, user=Depends(current_user), s=Depends(get_session)):
        import asyncio
        from .. import yz
        form = await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabı mevzuat asistanını kullanamaz.")
        metin = str(form.get("soru", "")).strip()
        onceki = _yz_soru(s, user, int(form["devam"])) if str(form.get("devam", "")).isdigit() else None
        gecmis = [{"soru": onceki.soru, "cevap": onceki.cevap}] if onceki else None
        b = s.get(Buro, buro_no(user))
        if b is not None and b.yz_aylik_sinir is not None and _yz_bu_ay(s, buro_no(user)) >= b.yz_aylik_sinir:
            request.session["yz_hata"] = {"mesaj": f"Büronuzun bu ayki mevzuat asistanı sınırı ({b.yz_aylik_sinir:.2f} $) doldu. "
                                          "Sınırı artırmak için sistem yöneticisine başvurun.", "soru": metin[:4000]}
            return _redirect(s, "/mevzuat")
        try:
            c = await asyncio.to_thread(yz.sor, metin, gecmis)
        except yz.YzHatasi as exc:
            request.session["yz_hata"] = {"mesaj": str(exc), "soru": metin[:4000]}
            return _redirect(s, "/mevzuat")
        q = YzSoru(user_id=user.id, soru=metin[:4000], cevap=c.metin, kaynaklar=[list(k) for k in c.kaynaklar],
                   model=c.model, giris=c.giris, cikis=c.cikis, arama=c.arama)
        s.add(q)
        s.flush()
        audit(s, user, "yz_soru", None, f"soru={q.id} giris={c.giris} cikis={c.cikis} arama={c.arama}")
        return _redirect(s, f"/mevzuat?soru={q.id}")

    # ---- Kullanıcılar, parolalar ve bürolar ------------------------------------

    def _yonetebilir(user, hedef) -> bool:
        """Kendi parolası herkes; büro yöneticisi kendi bürosunu; sistem yöneticisi herkesi."""
        if hedef is None or user.misafir:
            return False
        if hedef.id == user.id or user.sistem:
            return True
        return bool(user.yonetici) and buro_no(hedef) == buro_no(user)

    @app.get("/kullanicilar", response_class=HTMLResponse)
    def kullanicilar_page(request: Request, user=Depends(current_user), s=Depends(get_session)):
        if user.misafir:
            raise HTTPException(403, "Misafir hesabıyla yapılamaz")
        bid = buro_no(user)
        if user.yonetici or user.sistem:
            ids = set(_buro_kullanicilari(s, user))
            if user.sistem:
                ids |= set(s.scalars(select(User.id).where(User.misafir.is_(True))))
            kullanicilar = [k for k in s.scalars(select(User).order_by(User.misafir, User.username)) if k.id in ids]
        else:
            kullanicilar = [user]
        burolar = []
        if user.sistem:
            for b in s.scalars(select(Buro).order_by(Buro.id)):
                burolar.append({"b": b, "kullanici": [k for k in s.scalars(select(User).where(User.buro_id == b.id))],
                                "mukellef": s.scalar(select(func.count()).select_from(Client).where(Client.buro_id == b.id)),
                                "harcama": _yz_bu_ay(s, b.id)})
        return render(request, "kullanicilar.html", active="kullanicilar", kullanicilar=kullanicilar, ben=user,
                      mesaj=request.session.pop("k_mesaj", None), yeni_anahtar=request.session.pop("k_anahtar", None),
                      en_az=parola_en_az, buro_bilgi=buro.bilgiler(bid), buro_kaydi=s.get(Buro, bid), burolar=burolar,
                      yz_harcama=_yz_bu_ay(s, bid), telefon_kodu=telefon_kodu())

    def _k_mesaj(request, alan, metin, hata=False):
        request.session["k_mesaj"] = {"alan": alan, "hata": hata, "metin": metin}

    @app.post("/kullanicilar/{uid}/parola")
    async def kullanici_parola(uid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        hedef = s.get(User, uid)
        if not _yonetebilir(user, hedef):
            raise HTTPException(403, "Bu kullanıcının parolasını değiştiremezsiniz")
        yeni, tekrar = str(form.get("yeni", "")), str(form.get("tekrar", ""))
        n = parola_en_az(bool(hedef.misafir))
        hata = None
        if hedef.id == user.id and not verify_password(str(form.get("mevcut", "")), user.password_hash):
            hata = "Şu anki parolanız yanlış."
        elif len(yeni) < n:
            hata = f"Parola en az {n} karakter olmalı."
        elif yeni != tekrar:
            hata = "İki parola birbirini tutmuyor."
        if hata:
            _k_mesaj(request, f"u{uid}", hata, True)
            return _redirect(s, "/kullanicilar")
        hedef.password_hash = hash_password(yeni)
        audit(s, user, "parola_degisti", None, hedef.username)
        _k_mesaj(request, f"u{uid}", f"{hedef.username} kullanıcısının parolası değiştirildi.")
        return _redirect(s, "/kullanicilar")

    @app.post("/kullanicilar/{uid}/telefon-anahtari")
    async def kullanici_telefon(uid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        await form_checked(request)
        hedef = s.get(User, uid)
        if not _yonetebilir(user, hedef) or not kod_aranir(hedef):
            raise HTTPException(403, "Yapılamaz")
        from ..auth import new_totp_secret, otpauth_uri
        hedef.totp_secret = new_totp_secret()
        audit(s, user, "telefon_anahtari_yenilendi", None, hedef.username)
        request.session["k_anahtar"] = {"uid": hedef.id, "kullanici": hedef.username, "anahtar": hedef.totp_secret,
                                        "uri": otpauth_uri(hedef.totp_secret, hedef.username)}
        return _redirect(s, "/kullanicilar")

    def _kullanici_olustur(s, form, bid: int, yonetici: bool, misafir: bool = False):
        """Formdan kullanıcı oluşturur; (kullanıcı, hata) döner."""
        import re
        from ..auth import new_totp_secret
        ad_k = str(form.get("kullanici", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{3,32}", ad_k):
            return None, "Kullanıcı adı 3–32 karakter olmalı; yalnızca harf (Türkçe karakter olmadan), rakam, nokta, tire."
        if s.scalar(select(User).where(func.lower(User.username) == ad_k.lower())):
            return None, "Bu kullanıcı adı zaten var."
        pw, n = str(form.get("parola", "")), parola_en_az(misafir)
        if len(pw) < n:
            return None, f"Parola en az {n} karakter olmalı."
        if pw != str(form.get("parola2", "")):
            return None, "İki parola birbirini tutmuyor."
        u = User(username=ad_k, password_hash=hash_password(pw), totp_secret=new_totp_secret(), misafir=misafir,
                 buro_id=bid, yonetici=yonetici and not misafir, ad=str(form.get("ad", "")).strip()[:128] or None,
                 unvan=str(form.get("unvan", "")).strip()[:64] or None)
        s.add(u)
        s.flush()
        return u, None

    def _anahtar_goster(request, u):
        from ..auth import otpauth_uri
        if kod_aranir(u):
            request.session["k_anahtar"] = {"uid": u.id, "kullanici": u.username, "anahtar": u.totp_secret,
                                            "uri": otpauth_uri(u.totp_secret, u.username)}

    @app.post("/kullanicilar/yeni")
    async def kullanici_yeni(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if not (user.yonetici or user.sistem) or user.misafir:
            raise HTTPException(403, "Yalnızca büro yöneticisi kullanıcı ekleyebilir")
        misafir = bool(form.get("misafir")) and bool(user.sistem)
        u, hata = _kullanici_olustur(s, form, buro_no(user), bool(form.get("yonetici")), misafir)
        if hata:
            _k_mesaj(request, "yeni", hata, True)
            return _redirect(s, "/kullanicilar")
        audit(s, user, "kullanici_ekle", None, u.username)
        _anahtar_goster(request, u)
        _k_mesaj(request, "yeni", f"{u.username} kullanıcısı eklendi.")
        return _redirect(s, "/kullanicilar")

    @app.post("/kullanicilar/{uid}/bilgi")
    async def kullanici_bilgi(uid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        hedef = s.get(User, uid)
        if not _yonetebilir(user, hedef):
            raise HTTPException(403, "Yapılamaz")
        hedef.ad = str(form.get("ad", "")).strip()[:128] or None
        hedef.unvan = str(form.get("unvan", "")).strip()[:64] or None
        if hedef.id != user.id and (user.yonetici or user.sistem) and not hedef.misafir:
            hedef.yonetici = bool(form.get("yonetici"))
        _k_mesaj(request, f"u{uid}", "Bilgiler kaydedildi.")
        return _redirect(s, "/kullanicilar")

    @app.post("/kullanicilar/{uid}/sil")
    async def kullanici_sil(uid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        await form_checked(request)
        hedef = s.get(User, uid)
        if not _yonetebilir(user, hedef) or hedef.id == user.id or hedef.sistem:
            raise HTTPException(403, "Bu kullanıcı silinemez")
        audit(s, user, "kullanici_sil", None, hedef.username)
        s.delete(hedef)
        _k_mesaj(request, "yeni", f"{hedef.username} kullanıcısı silindi.")
        return _redirect(s, "/kullanicilar")

    @app.post("/buro/bilgiler")
    async def buro_bilgi_kaydet(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if not (user.yonetici or user.sistem) or user.misafir:
            raise HTTPException(403, "Yalnızca büro yöneticisi")
        bid = buro_no(user)
        buro.kaydet(bid, {k: form.get(k) for k in buro.ALANLAR},
                    str(form.get("telefonlar", "")).replace(",", "\n").splitlines())
        b = s.get(Buro, bid)
        if b is not None and str(form.get("unvan", "")).strip():
            b.ad = str(form.get("unvan")).strip()[:256]
        hata = None
        for tema in buro.LOGOLAR:
            up = form.get(f"logo_{tema}")
            if up is not None and getattr(up, "filename", ""):
                try:
                    buro.logo_kaydet(bid, tema, await up.read())
                except ValueError as exc:
                    hata = str(exc) if str(exc) != "tema" else "Logo kaydedilemedi."
        audit(s, user, "buro_bilgileri", None, f"buro={bid}")
        _k_mesaj(request, "buro", hata or "Büro bilgileri kaydedildi.", bool(hata))
        return _redirect(s, "/kullanicilar#buro")

    @app.post("/burolar/yeni")
    async def buro_yeni(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if not user.sistem:
            raise HTTPException(403, "Yalnızca sistem yöneticisi büro açabilir")
        ad = str(form.get("buro_ad", "")).strip()
        if not ad:
            _k_mesaj(request, "burolar", "Büro adı gerekli.", True)
            return _redirect(s, "/kullanicilar#burolar")
        b = Buro(ad=ad[:256], yz_aylik_sinir=_sinir(form.get("sinir"), 2.0))
        s.add(b)
        s.flush()
        u, hata = _kullanici_olustur(s, form, b.id, True)
        if hata:
            s.rollback()
            _k_mesaj(request, "burolar", hata, True)
            return _redirect(s, "/kullanicilar#burolar")
        buro.kaydet(b.id, {"unvan": ad}, [])
        audit(s, user, "buro_ac", None, f"buro={b.id} yonetici={u.username}")
        _anahtar_goster(request, u)
        _k_mesaj(request, "burolar", f"{ad} bürosu açıldı. Yönetici kullanıcı: {u.username}.")
        return _redirect(s, "/kullanicilar#burolar")

    @app.post("/burolar/{bid}")
    async def buro_guncelle(bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if not user.sistem:
            raise HTTPException(403, "Yalnızca sistem yöneticisi")
        b = s.get(Buro, bid) or _404()
        b.yz_aylik_sinir = _sinir(form.get("sinir"), None)
        if bid != buro_no(user):
            b.aktif = bool(form.get("aktif"))
        audit(s, user, "buro_guncelle", None, f"buro={bid} sinir={b.yz_aylik_sinir} aktif={b.aktif}")
        _k_mesaj(request, "burolar", f"{b.ad} güncellendi.")
        return _redirect(s, "/kullanicilar#burolar")

    @app.post("/mukellef/yeni")
    async def client_create(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        unvan = str(form.get("unvan", "")).strip()
        if not unvan:
            raise HTTPException(400, "Unvan gerekli")
        c = Client(buro_id=buro_no(user), unvan=unvan[:256], sirket_turu=str(form.get("sirket_turu", ""))[:64] or None,
                   faaliyet=str(form.get("faaliyet", ""))[:256] or None, vkn=str(form.get("vkn", "")).strip()[:16] or None)
        s.add(c)
        s.flush()
        audit(s, user, "mukellef_olustur", c.id)
        return _redirect(s, f"/mukellef/{c.id}")

    # ---- Mükellef listesi (Luca) --------------------------------------------

    @app.post("/mukellef/liste", response_class=HTMLResponse)
    async def client_list_upload(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        up = form.get("dosya")
        if not up or not getattr(up, "filename", ""):
            return _redirect(s, "/")
        content = await up.read()
        if len(content) > MAX_YUKLEME_BAYT:
            return render(request, "error.html", title="Dosya çok büyük", message="Liste 20 MB'tan küçük olmalı.", back="/")
        try:
            rows = parse_client_list(up.filename, content)
        except (ListError, UnsupportedFile) as exc:
            return render(request, "error.html", title="Liste okunamadı", message=str(exc), back="/")
        except Exception:
            return render(request, "error.html", title="Liste okunamadı", message="Dosya açılamadı. Luca'dan .xlsx olarak yeniden alın.", back="/")
        mark_existing(rows, [x for x in gorunen_mukellefler(s, user) if not x.is_demo])
        data = _signer().dumps([r.__dict__ for r in rows])
        return render(request, "client_list.html", rows=rows, filename=up.filename, data=data)

    @app.post("/mukellef/liste/onayla")
    async def client_list_confirm(request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        try:
            rows = _signer().loads(str(form.get("veri", "")))
        except BadSignature:
            raise HTTPException(400, "Liste verisi bozulmuş; listeyi yeniden yükleyin.")
        chosen = {int(v) for v in form.getlist("sec") if str(v).isdigit()}
        existing = [x for x in gorunen_mukellefler(s, user) if not x.is_demo]
        added = 0
        for i, r in enumerate(rows):
            if i not in chosen or r["durum"] != "yeni":
                continue
            # Onay ile yükleme arasında eklenmiş olabilir; tekrar kontrol et.
            if mark_existing([ClientRow(**r)], existing)[0].durum != "yeni":
                continue
            c = Client(buro_id=buro_no(user), unvan=r["unvan"], vkn=r["vkn"], vergi_dairesi=r["vergi_dairesi"], luca_kodu=r["luca_kodu"],
                       sirket_turu=(r["sirket_turu"] or None) and r["sirket_turu"][:64], faaliyet=r["faaliyet"])
            s.add(c)
            existing.append(c)
            added += 1
        s.flush()
        audit(s, user, "mukellef_listesi", None, f"{added} mükellef eklendi")
        return _redirect(s, "/")

    # ---- DEMO -------------------------------------------------------------------

    @app.post("/demo")
    async def demo(request: Request, user=Depends(current_user), s=Depends(get_session)):
        await form_checked(request)
        c = s.scalar(select(Client).where(Client.is_demo.is_(True)))
        if not c:
            from .. import synthetic_luca
            c = Client(unvan="DEMO — Örnek Ticaret A.Ş. (SENTETİK)", sirket_turu="A.Ş.", faaliyet="Toptan ticaret (sentetik)",
                       is_demo=True)
            s.add(c)
            s.flush()
            files = synthetic_luca.generate(data_dir() / "demo_dosyalari", hatali=True, mizan=True)
            periods = set()
            for path in files.values():
                o = ingest(s, c, path.name, path.read_bytes(), None)
                if o.period:
                    periods.add(o.period)
            for p in periods:
                run_analysis(s, c, p)
        return _redirect(s, f"/mukellef/{c.id}")

    # ---- Mükellef paneli ----------------------------------------------------------

    def _period_of(s, cid, donem):
        periods = list(s.scalars(select(Period).where(Period.client_id == cid).order_by(Period.bitis.desc(), Period.baslangic)))
        p = owned(s, Period, donem, cid) if donem else (periods[0] if periods else None)
        return periods, p

    def _view(s, c, p, request) -> dict:
        """Bir dönemin panelde gösterilen her şeyi: belgeler, analiz, bulgular, finansal özet, analiz gereksinimleri."""
        periods, _ = _period_of(s, c.id, None)
        v = {"c": c, "p": p, "periods": periods, "flash": request.session.pop("flash", None), "batches": [], "files": {},
             "latest": {}, "run": None, "findings": [], "cases": {}, "sev_counts": {}, "fin": None, "prev_fin": None,
             "prev_ratios": {}, "results": [], "kdv": {}}
        ctx = None
        prev_exists = False
        if p:
            batches = list(s.scalars(select(ImportBatch).where(ImportBatch.client_id == c.id, ImportBatch.period_id == p.id,
                                                               ImportBatch.status != "iptal").order_by(ImportBatch.id.desc())))
            v["batches"] = batches
            v["files"] = {b.source_file_id: s.get(SourceFile, b.source_file_id) for b in batches}
            run = s.scalar(select(AnalysisRun).where(AnalysisRun.client_id == c.id, AnalysisRun.period_id == p.id)
                           .order_by(AnalysisRun.id.desc()))
            if run and run.ruleset_version != RULESET_VERSION and not p.kesin:
                # Kontroller güncellendi (yeni kural eklendi): açık dönem bir kez yeniden analiz edilir.
                try:
                    run = run_analysis(s, c, p)
                except NoData:
                    pass
            findings = list(s.scalars(select(Finding).where(Finding.run_id == run.id))) if run else []
            findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), -(abs(f.amount or 0))))
            cases = {cs.fingerprint: cs for cs in s.scalars(select(FindingCase).where(FindingCase.client_id == c.id))}
            open_f = [f for f in findings if f.fingerprint not in cases or cases[f.fingerprint].status != "aciklandi"]
            ctx, latest = build_context(s, c, p)
            yb = latest.get("yevmiye")
            if yb is not None and yb.period_id != p.id:
                v["turetilmis"] = (s.get(SourceFile, yb.source_file_id), s.get(Period, yb.period_id))
            for b in latest.values():  # başka döneme yüklenmiş (geniş) yevmiyenin dosyası da listelensin
                if b and b.source_file_id not in v["files"]:
                    v["files"][b.source_file_id] = s.get(SourceFile, b.source_file_id)
            tum_f = open_f
            open_f = [f for f in open_f if f.rule_id not in ARKA_PLAN]  # büro içi ek incelemeler sayılara girmez
            v.update(run=run, findings=open_f, findings_tum=tum_f, cases=cases, latest={k: b for k, b in latest.items() if b},
                     sev_counts={k: sum(1 for f in open_f if f.severity == k) for k in ("Kritik", "Yüksek", "Orta", "Düşük")},
                     results=run.rule_results if run else [])
            if ctx:
                earlier = s.scalars(select(Period).where(Period.client_id == c.id, Period.bitis < p.baslangic)
                                    .order_by(Period.bitis.desc())).all()
                for pp in earlier:
                    pctx, _ = build_context(s, c, pp)
                    if pctx:
                        if not ctx.previous:
                            ctx.previous.append(pctx)
                        if v["prev_fin"] is None:
                            v["prev_fin"] = summarize(pctx)
                        prev_exists = True
                        break
                v["fin"] = summarize(ctx)
                v["kdv"] = kdv_amounts(ctx)
            if v["prev_fin"]:
                v["prev_ratios"] = {r.key: r for r in v["prev_fin"].oranlar}
        v["decls"] = beyannameler.aktif(s, c.id)
        v["decl_files"] = {d.source_file_id: s.get(SourceFile, d.source_file_id) for d in v["decls"]}
        v["fatura_listeleri"] = list(s.scalars(select(InvoiceList).where(InvoiceList.client_id == c.id, InvoiceList.durum == "aktif")
                                               .order_by(InvoiceList.baslangic.desc())))
        v["decl_files"].update({x.source_file_id: s.get(SourceFile, x.source_file_id) for x in v["fatura_listeleri"]})
        v["analyses"] = build_analyses(p, v["latest"], ctx, v["fin"], prev_exists, v["decls"])
        v["ratios"] = {r.key: r for r in v["fin"].oranlar} if v["fin"] else {}
        return v

    def _alerts(v, c) -> list:
        """Dikkat gerektirenler: açık bulgular ve analizler için eksik belgeler."""
        out = []
        level = {"Kritik": "onemli", "Yüksek": "onemli", "Orta": "dikkat", "Düşük": "bilgi"}
        for f in v["findings"]:
            out.append({"level": level.get(f.severity, "bilgi"), "text": f.title, "detail": f.rule_id,
                        "amount": f.amount, "href": f"/mukellef/{c.id}/bulgu/{f.id}", "action": "İncele"})
        q = f"?donem={v['p'].id}" if v["p"] else ""
        for a in v["analyses"]:
            if a.yakinda:
                continue
            for n in a.missing:
                out.append({"level": "bilgi", "text": f"{a.title}: {n.label} eksik.", "detail": n.hint, "amount": None,
                            "href": f"/mukellef/{c.id}/{a.link}{q}", "action": "Tamamla"})
        return out

    @app.get("/mukellef/{cid}", response_class=HTMLResponse)
    def client_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None,
                    asistan: str | None = None, sec: int = 0):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        v["alerts"] = _alerts(v, c)
        g = ASISTAN_GOREV.get(asistan or "")
        av = {"gorev": g, "gorevler": ASISTAN_GOREVLER, "uygun": False}
        if g:
            av["uygun"] = asistan_uygun(g, p) and not sec
            if av["uygun"]:
                analyses = v["analyses"]
                if g.key == "gecici":
                    _, src = gv_kaynak(s, c, p.bitis)
                    if src is not None and src.id != p.id:
                        analyses = _view(s, c, src, request)["analyses"]
                av["analizler"] = [a for a in analyses if a.key in g.analizler]
                av["nasil"] = asistan_nasil(g, p)
                if not any(a.missing for a in av["analizler"]):  # belgeler tamam: doğrudan seçilen analiz açılır
                    return _redirect(s, f"/mukellef/{cid}/{g.link}?donem={p.id}")
            else:
                av["secenekler"] = asistan_secenekler(g, _today())
        v["asistan"] = av
        if p:
            _kdv_view(s, c, p, v)
        return render(request, "client.html", active="panel", **v)

    @app.get("/mukellef/{cid}/belgeler", response_class=HTMLResponse)
    def documents_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        from .. import arsiv
        return render(request, "documents.html", active="belgeler", arsiv_yolu=str(arsiv.mukellef_klasoru(c)),
                      sunucu=sunucu(), **_view(s, c, p, request))

    @app.get("/mukellef/{cid}/arsiv.zip")
    def archive_zip(cid: int, user=Depends(current_user), s=Depends(get_session)):
        from .. import arsiv
        c = s.get(Client, cid) or _404()
        icerik = arsiv.zip_olarak(c) or _404()
        audit(s, user, "arsiv_indir", client_id=c.id)
        s.commit()
        ad = quote(f"{arsiv._temiz(c.unvan)} - belgeler.zip")
        return Response(icerik, media_type="application/zip",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{ad}"})

    @app.get("/mukellef/{cid}/finansal", response_class=HTMLResponse)
    def finance_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        fin = v["fin"]
        v["balance_chart"] = None
        if fin and fin.has_balance:
            b = fin.bilanco
            v["balance_chart"] = balance_bars(
                [("Dönen varlıklar", b["1"], "--s1"), ("Duran varlıklar", b["2"], "--s2")],
                [("Kısa vadeli yabancı kaynaklar", b["3"], "--s3"), ("Uzun vadeli yabancı kaynaklar", b["4"], "--s4"),
                 ("Özkaynaklar + dönem sonucu", b["5"] + (fin.donem_sonucu_kapanmamis or 0), "--s5")])
        v["analysis"] = next(a for a in v["analyses"] if a.key == "finansal")
        gv = gv_for(s, c, p, v["decls"])[0] if p else None
        v["oneriler"] = oneriler_build(v["fin"], v["prev_fin"], v["findings"], gv, p)
        if p:
            _nakit_view(s, c, p, v)
        return render(request, "finance.html", active="finansal", **v)

    # ---- Mükellefe cari sayfası ----------------------------------------------------

    def _cari_url(request, anahtar):
        return str(request.base_url).rstrip("/") + f"/cari/{anahtar}"

    @app.get("/mukellef/{cid}/cari", response_class=HTMLResponse)
    def cari_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        from .. import cari
        c = s.get(Client, cid) or _404()
        periods, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        v["oz"] = cari.mukellef_ozeti(s, c)
        v["bag"] = cari.aktif_baglanti(s, c.id)
        v["bu"] = buro.bilgiler(c.buro_id or buro_no(user))
        v["logo_url"] = "/buro/logo-acik.png" if v["bu"]["logolar"]["acik"] else ""
        v["misafir"] = user.misafir
        v["ekstre_kok"] = f"/mukellef/{c.id}/cari/ekstre"
        v["bildirimler"] = cari.bildirimler(s, c.id)
        v["bildirilen"] = cari.bildirilmis(s, c.id)
        v["mutabakatlar"] = cari.mutabakatlar(s, c.id)
        v["mutabakat"] = cari.son_mutabakatlar(s, c.id)
        v["excel_url"] = f"/mukellef/{c.id}/cari/excel"
        v["eposta_ayarli"] = eposta.ayarli()
        if v["bag"]:
            v["url"] = _cari_url(request, v["bag"].anahtar)
            v["wa_metin"] = (f"Merhaba, {c.unvan} cari hesap durumunuzu (alıcı ve satıcı bakiyeleri, tahsilat ve ödemeler) "
                             f"aşağıdaki bağlantıdan görebilirsiniz:\n{v['url']}\n{v['bu'].get('unvan', '')}")
        return render(request, "cari.html", active="cari", **v)

    @app.post("/mukellef/{cid}/cari/baglanti")
    async def cari_baglanti(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from .. import cari
        await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabıyla yapılamaz")
        c = s.get(Client, cid) or _404()
        cari.yeni_baglanti(s, c.id, user.username)
        audit(s, user, "cari_baglanti", client_id=c.id)
        request.session["flash"] = [{"filename": "Bağlantı", "status": "aktarildi",
                                     "message": "Yeni bağlantı hazır. Varsa eski bağlantı artık açılmaz."}]
        return _redirect(s, f"/mukellef/{c.id}/cari")

    @app.post("/mukellef/{cid}/cari/iptal")
    async def cari_iptal(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from .. import cari
        await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabıyla yapılamaz")
        c = s.get(Client, cid) or _404()
        cari.iptal(s, c.id)
        audit(s, user, "cari_iptal", client_id=c.id)
        request.session["flash"] = [{"filename": "Bağlantı", "status": "aktarildi", "message": "Bağlantı kapatıldı, artık açılmaz."}]
        return _redirect(s, f"/mukellef/{c.id}/cari")

    @app.get("/cari/{anahtar}", response_class=HTMLResponse)
    def cari_paylasim(anahtar: str, request: Request, s=Depends(get_session)):
        """Mükellefin giriş yapmadan açtığı sayfa. Yalnızca bağlantının mükellefini gösterir."""
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        bag.son_acilis = _now()
        bag.acilis_sayisi = (bag.acilis_sayisi or 0) + 1
        bu = buro.bilgiler(c.buro_id)
        ctx = {"request": request, "c": c, "oz": cari.mukellef_ozeti(s, c), "bu": bu, "ekstre_kok": f"/cari/{anahtar}/ekstre",
               "bildir_url": f"/cari/{anahtar}/bildir", "bildirilen": cari.bildirilmis(s, c.id),
               "mutabakat": cari.son_mutabakatlar(s, c.id), "excel_url": f"/cari/{anahtar}/excel",
               "logo_url": f"/cari/{anahtar}/logo.png" if bu["logolar"]["acik"] else ""}
        s.commit()
        return templates.TemplateResponse(request, "cari_paylasim.html", ctx,
                                          headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow",
                                                   "Referrer-Policy": "no-referrer"})

    @app.post("/cari/{anahtar}/bildir")
    async def cari_bildir(anahtar: str, request: Request, s=Depends(get_session)):
        """Mükellefin giriş yapmadan gönderdiği kayıt bildirimi (anahtar yetki yerine geçer)."""
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        form = await request.form()
        sira = str(form.get("sira") or "").strip()
        b = cari.bildir(s, bag, cari.mukellef_ozeti(s, c), str(form.get("kod") or ""),
                        int(sira) if sira.isdigit() else None, str(form.get("mesaj") or ""), str(form.get("gonderen") or ""))
        if b is None:
            raise HTTPException(400, "Bildirim alınamadı")
        audit(s, None, "cari_bildirim", client_id=c.id, detail=f"bildirim={b.id}")
        s.commit()
        kayit = f"{b.tarih:%d.%m.%Y} · {b.aciklama or ''} · {((b.borc or b.alacak or 0) / 100):,.2f} TL" if b.tarih else "Eksik kayıt"
        _buro_eposta(request, c, f"Cari bildirimi: {c.unvan} · {b.cari_ad}",
                     f"{c.unvan} cari sayfasından bir kayıt bildirdi.\n\nCari: {b.cari_ad} ({b.hesap_kodu})\nKayıt: {kayit}\n"
                     f"Mesaj: {b.mesaj}\nGönderen: {b.gonderen or '-'}\n\nBildirimler: {{kok}}/mukellef/{c.id}/cari#bildirimler")
        return {"ok": True}

    @app.post("/mukellef/{cid}/cari/bildirim/{bid}")
    async def cari_bildirim_durum(cid: int, bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from ..models import CariBildirim
        form = await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabıyla yapılamaz")
        b = owned(s, CariBildirim, bid, cid)
        if form.get("islem") == "sil":
            audit(s, user, "cari_bildirim_sil", client_id=cid, detail=f"bildirim={b.id} {b.cari_ad}: {b.mesaj[:200]}")
            s.delete(b)
            return _redirect(s, f"/mukellef/{cid}/cari#bildirimler")
        if form.get("islem") == "ac":
            b.durum, b.cozuldu_at, b.cozen = "acik", None, None
        else:
            b.durum, b.cozuldu_at, b.cozen = "cozuldu", _now(), user.username
        audit(s, user, "cari_bildirim_" + b.durum, client_id=cid, detail=f"bildirim={b.id}")
        return _redirect(s, f"/mukellef/{cid}/cari#bildirimler")

    def _kok(request):
        return str(request.base_url).rstrip("/")

    def _buro_eposta(request, c, konu, metin):
        """Büronun e-posta adresine arka planda bildirim (ayar yoksa sessizce geçer)."""
        eposta.gonder(buro.bilgiler(c.buro_id).get("eposta"), konu, metin.replace("{kok}", _kok(request)))

    def _ekstre_cari(s, c, kod):
        from .. import cari
        oz = cari.mukellef_ozeti(s, c)
        cr = oz.bul(kod) or _404()
        return oz, cr

    _GIZLI = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}

    def _ekstre(request, s, c, kod, anahtar=None, mut=None):
        """anahtar: mükellefin bağlantısıyla açıldı (onay ve mutabakat isteği yapılabilir).
        mut: karşı firmanın mutabakat bağlantısıyla açıldı (yanıt formu)."""
        from .. import cari
        oz, cr = _ekstre_cari(s, c, kod)
        ilk = cr.hareketler[0].tarih if cr.hareketler else None
        bas = ilk.replace(month=1, day=1) if ilk and ilk.year == oz.tarih.year else ilk
        onay = cari.onay_bul(s, c.id, cr.kod, cari.ekstre_ozeti(cr, oz.tarih))
        eski = None if onay or mut else cari.son_onay(s, c.id, cr.kod)
        ctx = {"request": request, "c": c, "oz": oz, "cr": cr, "bas": bas, "bugun": _today(), "onay": onay, "eski_onay": eski,
               "onay_url": f"/cari/{anahtar}/ekstre/{cr.kod}/onay" if anahtar else None,
               "dogrula_kok": _kok(request) + "/dogrula", "kok": _kok(request), "mut": mut,
               "toplam_borc": sum(h.borc for h in cr.hareketler), "toplam_alacak": sum(h.alacak for h in cr.hareketler)}
        if anahtar:
            m = cari.mutabakat_al(s, c.id, cr, oz.tarih)
            ctx["mutabakat_url"] = f"{_kok(request)}/mutabakat/{m.anahtar}"
            ctx["mutabakat_istek"] = m
            ctx["excel_url"] = f"/cari/{anahtar}/excel?kod={quote(cr.kod)}"
            ctx["wa_mutabakat"] = (f"Sayın {cr.ad}, {oz.tarih:%d.%m.%Y} tarihli cari hesap ekstremiz ektedir. "
                                   f"Bakiyeyi onaylıyorsanız ya da farklılık varsa aşağıdaki bağlantıdan bildirebilirsiniz:\n"
                                   f"{ctx['mutabakat_url']}\n{c.unvan}")
            s.commit()
        elif mut is None:
            ctx["excel_url"] = f"/mukellef/{c.id}/cari/excel?kod={quote(cr.kod)}"
        return templates.TemplateResponse(request, "cari_ekstre.html", ctx, headers=_GIZLI)

    @app.get("/cari/{anahtar}/ekstre/{kod}", response_class=HTMLResponse)
    def cari_ekstre(anahtar: str, kod: str, request: Request, s=Depends(get_session)):
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        return _ekstre(request, s, c, kod, anahtar)

    @app.post("/cari/{anahtar}/ekstre/{kod}/onay")
    async def cari_ekstre_onay(anahtar: str, kod: str, request: Request, s=Depends(get_session)):
        """Mükellef ekstreyi kendi adına onaylar; ekstreye doğrulama kodlu kaşe basılır."""
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        form = await request.form()
        oz, cr = _ekstre_cari(s, c, kod)
        if not form.get("kabul"):
            raise HTTPException(400, "Onay kutusu işaretlenmedi")
        o = cari.onayla(s, bag, cr, oz.tarih, str(form.get("onaylayan") or ""), str(form.get("gorev") or ""))
        if o is None:
            raise HTTPException(400, "Ad soyad gerekli")
        audit(s, None, "cari_onay", client_id=c.id, detail=f"onay={o.id} kod={o.kod}")
        _buro_eposta(request, c, f"Ekstre onaylandı: {c.unvan} · {cr.ad}",
                     f"{c.unvan}, {cr.ad} cari ekstresini onayladı.\nOnaylayan: {o.onaylayan}"
                     f"{' (' + o.gorev + ')' if o.gorev else ''}\nDoğrulama kodu: {o.kod}\n\n{{kok}}/dogrula/{o.kod}")
        return _redirect(s, f"/cari/{anahtar}/ekstre/{quote(kod)}")

    @app.get("/dogrula/{kod}", response_class=HTMLResponse)
    def cari_onay_dogrula(kod: str, request: Request, s=Depends(get_session)):
        """Ekstredeki kaşenin gerçek olup olmadığını herkes doğrulayabilir (yalnızca kaşedeki bilgiler gösterilir)."""
        from .. import cari
        o = cari.dogrula(s, kod)
        c = s.get(Client, o.client_id) if o else None
        return templates.TemplateResponse(request, "cari_dogrula.html", {"request": request, "o": o, "c": c, "kod": kod},
                                          status_code=200 if o else 404,
                                          headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"})

    @app.get("/mukellef/{cid}/cari/ekstre/{kod}", response_class=HTMLResponse)
    def cari_ekstre_ic(cid: int, kod: str, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        return _ekstre(request, s, c, kod)

    def _excel_yanit(oz, c, kod):
        from ..cari_excel import excel
        if kod and not oz.bul(kod):
            _404()
        ad = "cari-ekstre" if kod else "cari-durum"
        return Response(excel(oz, c.unvan, kod or None),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={**_GIZLI, "Content-Disposition": f'attachment; filename="{ad}-{_today():%Y%m%d}.xlsx"'})

    @app.get("/cari/{anahtar}/excel")
    def cari_excel(anahtar: str, s=Depends(get_session), kod: str = ""):
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        return _excel_yanit(cari.mukellef_ozeti(s, c), c, kod)

    @app.get("/mukellef/{cid}/cari/excel")
    def cari_excel_ic(cid: int, user=Depends(current_user), s=Depends(get_session), kod: str = ""):
        from .. import cari
        c = s.get(Client, cid) or _404()
        return _excel_yanit(cari.mukellef_ozeti(s, c), c, kod)

    def _mutabakat_ac(s, anahtar):
        """Mutabakat bağlantısı -> (kayıt, mükellef, güncel ekstrenin kaydı). Kayıtlar değiştiyse güncel kayıt yenidir."""
        from .. import cari
        m = cari.mutabakat_bul(s, anahtar) or _404()
        c = s.get(Client, m.client_id) or _404()
        oz = cari.mukellef_ozeti(s, c)
        cr = oz.bul(m.hesap_kodu) or _404()
        guncel = m if m.ozet == cari.ekstre_ozeti(cr, oz.tarih) else cari.mutabakat_al(s, c.id, cr, oz.tarih)
        return m, c, guncel

    @app.get("/mutabakat/{anahtar}", response_class=HTMLResponse)
    def cari_mutabakat(anahtar: str, request: Request, s=Depends(get_session)):
        """Karşı firmanın (mükellefin müşterisi/tedarikçisi) giriş yapmadan açtığı ekstre ve mutabakat formu."""
        m, c, guncel = _mutabakat_ac(s, anahtar)
        guncel.acilis_sayisi = (guncel.acilis_sayisi or 0) + 1
        guncel.son_acilis = _now()
        s.commit()
        return _ekstre(request, s, c, m.hesap_kodu, mut={"kayit": guncel, "eskidi": guncel is not m,
                                                         "url": f"/mutabakat/{anahtar}"})

    @app.post("/mutabakat/{anahtar}")
    async def cari_mutabakat_yanit(anahtar: str, request: Request, s=Depends(get_session)):
        from .. import cari
        m, c, guncel = _mutabakat_ac(s, anahtar)
        form = await request.form()
        try:
            tutar = parse_amount(str(form.get("tutar") or "0")) or 0
        except (ParseError, ValueError, TypeError):
            tutar = 0
        if not guncel.yanit:
            if not cari.mutabakat_yanitla(guncel, str(form.get("yanit") or ""), tutar, str(form.get("yon") or ""),
                                          str(form.get("ad") or ""), str(form.get("aciklama") or "")):
                raise HTTPException(400, "Yanıt eksik: ad soyad ve (mutabık değilseniz) bakiye gerekli")
            audit(s, None, "cari_mutabakat_" + guncel.yanit, client_id=c.id, detail=f"mutabakat={guncel.id}")
            s.commit()
            if guncel.yanit == "mutabik":
                sonuc = "MUTABIKIZ dedi."
            else:
                sonuc = (f"MUTABIK DEĞİLİZ dedi. Onların kayıtlarındaki bakiye: {abs(guncel.karsi_bakiye) / 100:,.2f} TL"
                         f" (bizdeki {abs(guncel.bakiye) / 100:,.2f} TL).")
            _buro_eposta(request, c, f"Mutabakat yanıtı: {c.unvan} · {guncel.cari_ad}",
                         f"{guncel.cari_ad}, {c.unvan} ile {guncel.kayit_tarihi:%d.%m.%Y} tarihli cari ekstre için {sonuc}\n"
                         f"Yanıtlayan: {guncel.yanitlayan}\nAçıklama: {guncel.yanit_aciklama or '-'}\n\n"
                         f"{{kok}}/mukellef/{c.id}/cari#mutabakat")
        return _redirect(s, f"/mutabakat/{anahtar}")

    @app.get("/cari/{anahtar}/logo.png")
    def cari_logo(anahtar: str, s=Depends(get_session)):
        from .. import cari
        bag = cari.bul(s, anahtar) or _404()
        c = s.get(Client, bag.client_id) or _404()
        yol = buro.logo_yolu("acik", c.buro_id) or _404()
        return FileResponse(yol, media_type="image/png")

    @app.get("/mukellef/{cid}/ceyrek", response_class=HTMLResponse)
    def ceyrek_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        from .. import ceyrek
        c = s.get(Client, cid) or _404()
        periods, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        v["cy"] = ceyrek.analiz(s, c, p.bitis) if p else None
        # Çeyrek dönemlerine geçiş bağlantıları
        v["cy_donemler"] = [x for x in sorted(periods, key=lambda x: x.baslangic)
                            if x.baslangic.day == 1 and x.baslangic.month in (1, 4, 7, 10)
                            and (x.bitis.month - x.baslangic.month) == 2 and x.baslangic.year == x.bitis.year]
        return render(request, "ceyrek.html", active="ceyrek", **v)

    def _konu_ozetleri(s, c, p, v) -> list:
        """Genel rapordaki 'Konulara göre durum' tablosu: her konu için belge durumu, kontrol ve bulgu sayısı."""
        out = []
        by_key = {a.key: a for a in v["analyses"]}
        results = v["results"]
        harita = [("kdv", "kdv"), ("gecici", "gecici"), ("risk", "risk"), ("mutabakat", "mutabakat"), ("finansal", "finansal")]
        for konu, akey in harita:
            a = by_key.get(akey)
            if a is None:
                continue
            rs = [r for r in results if r["id"] in a.rules]
            out.append({"konu": konu, "baslik": raporlar.KONU[konu].baslik, "durum": a.status,
                        "eksik": [n.label for n in a.missing],
                        "gecti": sum(1 for r in rs if r["status"] == "gecti"), "kontrol": len(rs),
                        "bulgu": sum(1 for f in v["findings"] if f.rule_id in a.rules)})
        k30 = [f for f in v["findings"] if f.rule_id == "K-30"]
        r30 = next((r for r in results if r["id"] == "K-30"), None)
        out.insert(3, {"konu": "fatura", "baslik": raporlar.KONU["fatura"].baslik,
                       "durum": "hazir" if v.get("fatura_listeleri") else "eksik",
                       "eksik": [] if v.get("fatura_listeleri") else ["e-Fatura / e-Arşiv listesi"],
                       "gecti": int(bool(r30 and r30["status"] == "gecti")), "kontrol": int(bool(r30)), "bulgu": len(k30)})
        return out

    def _rapor_konu(s, c, p, v, konu, request) -> None:
        """Seçilen konunun ayrıntılı rapor bölümü için gereken verileri v'ye ekler."""
        by_key = {a.key: a for a in v["analyses"]}

        def filtre(a):
            return ([r for r in v["results"] if r["id"] in a.rules], [f for f in v["findings"] if f.rule_id in a.rules])

        if konu == "finansal":
            fin = v["fin"]
            rf = raporlar.finansal(fin, v["prev_fin"], raporlar.aylik(s, c, p))
            v["rf"] = rf
            v["rf_aylik"] = aylik_grafik(rf.aylar)
            v["rf_selale"] = selale(fin.gelir_tablosu) if fin and fin.has_income else None
            v["rf_gider"] = yatay_cubuk([(f"{kod} {ad}".strip(), t) for kod, ad, t in rf.giderler])
            _nakit_view(s, c, p, v)
            if fin and fin.has_balance:
                b = fin.bilanco
                v["balance_chart"] = balance_bars(
                    [("Dönen varlıklar", b["1"], "--s1"), ("Duran varlıklar", b["2"], "--s2")],
                    [("Kısa vadeli yabancı kaynaklar", b["3"], "--s3"), ("Uzun vadeli yabancı kaynaklar", b["4"], "--s4"),
                     ("Özkaynaklar + dönem sonucu", b["5"] + (fin.donem_sonucu_kapanmamis or 0), "--s5")])
        elif konu == "kdv":
            _kdv_view(s, c, p, v)
            a = by_key["kdv"]
            v["kdv_a"] = a
            v["kdv_results"], v["kdv_findings"] = filtre(a)
            if beyannameler.tek_ay(p.baslangic, p.bitis):
                v["kdv_onceki"] = beyannameler.onceki_ay_kdv(v["decls"], p.baslangic)
        elif konu == "fatura":
            if "efatura" not in v:
                _kdv_view(s, c, p, v)
            v["k30"] = next((r for r in v["results"] if r["id"] == "K-30"), None)
            v["k30_findings"] = [f for f in v["findings"] if f.rule_id == "K-30"]
        elif konu == "gecici":
            gp = gv_donemi(s, c, p, create=False) or p
            ctx, src = gv_kaynak(s, c, p.bitis)
            a = by_key["gecici"]
            results, findings = v["results"], v["findings"]
            if src is not None and src.id != p.id:
                sv = _view(s, c, src, request)
                a = next(x for x in sv["analyses"] if x.key == "gecici")
                results, findings = sv["results"], sv["findings"]
            v["gv_a"] = a
            v["gv_results"] = [r for r in results if r["id"] in a.rules]
            v["gv_findings"] = [f for f in findings if f.rule_id in a.rules]
            v["gv_donem"] = gp
            v["GV_DONEM"], v["GV_PARAM"] = GV_DONEM_ADI, GECICI_VERGI
            if v["gv"] is not None:
                v["gv_adim"] = gv_adimlar.adimlar(c, gp, v["gv"], v["gv_results"], v["gv_findings"])
        elif konu == "ceyrek":
            from .. import ceyrek
            cy = ceyrek.analiz(s, c, p.bitis)
            v["cy"] = cy
            v["cy_grafik"] = aylik_grafik(cy.aylar) if cy else None
        elif konu == "kredibilite":
            _nakit_view(s, c, p, v)
            v["kr"] = raporlar.kredibilite(v["fin"], v.get("nakit"))
            v["NOTLAR"], v["BANKA_BELGELERI"] = raporlar.NOTLAR, raporlar.BANKA_BELGELERI
        elif konu in ("risk", "mutabakat"):
            a = by_key[konu]
            v[f"{konu}_a"] = a
            v[f"{konu}_results"], v[f"{konu}_findings"] = filtre(a)
            if konu == "risk":
                for ek in ("hesap_plani", "stopaj"):  # ayrı sayfadaki kontroller raporda risk başlığı altında
                    if ek in by_key:
                        r2, f2 = filtre(by_key[ek])
                        v["risk_results"], v["risk_findings"] = v["risk_results"] + r2, v["risk_findings"] + f2

    @app.get("/mukellef/{cid}/rapor", response_class=HTMLResponse)
    def report_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None,
                    konu: list[str] = Query(default=[])):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        if not p:
            return _redirect(s, f"/mukellef/{cid}")
        v = _view(s, c, p, request)
        v["alerts"] = _alerts(v, c)
        v["now"] = _now()
        v["gv"] = gv_for(s, c, p, v["decls"])[0]
        v["GV_ALANLAR"] = GV_ALANLAR
        v["oneriler"] = oneriler_build(v["fin"], v["prev_fin"], v["findings"], v["gv"], p)
        v["whatsapp"] = _whatsapp_ozeti(c, p, v)
        v["hazirlayan"] = buro.hazirlayan(user.username, user.ad, user.unvan, buro_no(user))
        v["konular"] = raporlar.secilen(konu)
        v["KONULAR"], v["KONU"] = raporlar.KONULAR, raporlar.KONU
        v["rapor_baslik"] = raporlar.baslik(v["konular"])
        v["konu_ozet"] = _konu_ozetleri(s, c, p, v)
        for k in v["konular"]:
            _rapor_konu(s, c, p, v, k, request)
        return render(request, "report.html", active="rapor", **v)

    @app.get("/mukellef/{cid}/gecici-vergi", response_class=HTMLResponse)
    def gv_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        gp = gv_donemi(s, c, p, create=True)
        if gp is not None and gp.id != p.id:
            return _redirect(s, f"/mukellef/{cid}/gecici-vergi?donem={gp.id}")
        v = _view(s, c, p, request)
        ctx, src = gv_kaynak(s, c, p.bitis) if p else (None, None)
        a = next(x for x in v["analyses"] if x.key == "gecici")
        results, findings = v["results"], v["findings"]
        if src is not None and src.id != p.id:
            sv = _view(s, c, src, request)
            a = next(x for x in sv["analyses"] if x.key == "gecici")
            results, findings = sv["results"], sv["findings"]
        v.update(analysis=a, gv=gv_hesapla(ctx, p, c, v["decls"]) if p else None, GV_ALANLAR=GV_ALANLAR, GV_PARAM=GECICI_VERGI,
                 GV_DONEM=GV_DONEM_ADI, GV_MALIYET=GV_MALIYET, gv_src=src,
                 a_results=[r for r in results if r["id"] in a.rules],
                 a_findings=[f for f in findings if f.rule_id in a.rules])
        if p and v["gv"] is not None:
            v["gv_adimlar"] = gv_adimlar.adimlar(c, p, v["gv"], v["a_results"], v["a_findings"])
        return render(request, "gecici.html", active="gecici", **v)

    @app.post("/mukellef/{cid}/donem/{pid}/gv-adim")
    async def gv_adim(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        p = owned(s, Period, pid, cid)
        form = await form_checked(request)
        back = f"/mukellef/{cid}/gecici-vergi?donem={pid}"
        if (r := _guard(request, p, cid, back)):
            return r
        key = str(form.get("adim", ""))
        if key in gv_adimlar.ELLE:
            gv = dict(p.gv or {})
            ad = dict(gv.get("adimlar") or {})
            ad[key] = form.get("deger") == "1"
            gv["adimlar"] = ad
            p.gv = gv
            audit(s, user, "gv_adim", cid, f"period={pid} {key}={ad[key]}")
        return _redirect(s, back + "#adimlar")

    @app.post("/mukellef/{cid}/donem/{pid}/gecici-vergi")
    async def gv_save(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        owned(s, Period, pid, cid)
        p = s.get(Period, pid)
        form = await form_checked(request)
        back = f"/mukellef/{cid}/gecici-vergi?donem={pid}"
        if (r := _guard(request, p, cid, back)):
            return r
        gv, bad = {"kaydedildi": True, "adimlar": (p.gv or {}).get("adimlar") or {}}, []
        for key, label, _ in GV_ALANLAR:
            raw = str(form.get(key, "")).replace("₺", "").replace("TL", "").strip()
            if not raw:
                continue  # boş: girilmedi (defterden veya beyannameden bulunan tutar kullanılır)
            try:
                val = parse_amount(raw, "tr")
            except ParseError:
                val = None
            if val is None or val < 0:
                bad.append(label)
            else:
                gv[key] = val
        tur = str(form.get("tur", ""))
        if tur in ("kurum", "sahis"):
            gv["tur"] = tur
        yontem = str(form.get("maliyet", "otomatik"))
        gv["maliyet"] = yontem if yontem in GV_MALIYET else "otomatik"
        bko = str(form.get("brut_kar_orani", "")).replace("%", "").replace(",", ".").strip()
        if bko:
            try:
                gv["brut_kar_orani"] = float(bko) / 100
            except ValueError:
                bad.append("Brüt kâr oranı")
        stok = str(form.get("donem_sonu_stok", "")).replace("₺", "").replace("TL", "").strip()
        if stok:
            try:
                gv["donem_sonu_stok"] = parse_amount(stok, "tr")
            except ParseError:
                bad.append("Dönem sonu stok")
        gv["asgari"] = "yok" if form.get("asgari") == "yok" else "uygula"
        ai = str(form.get("asgari_indirim", "")).replace("₺", "").replace("TL", "").strip()
        if ai:
            try:
                gv["asgari_indirim"] = parse_amount(ai, "tr")
            except ParseError:
                bad.append("Asgari vergide düşülecek istisna ve indirimler")
        oran_raw = str(form.get("oran", "")).replace("%", "").replace(",", ".").strip()
        if oran_raw:
            try:
                o = float(oran_raw)
                gv["oran"] = o / 100 if o > 1 else o
            except ValueError:
                bad.append("Oran")
        if bad:
            request.session["flash"] = [{"filename": "Geçici vergi", "status": "hata", "message": "Okunamayan tutar: " + ", ".join(bad)}]
            return _redirect(s, back)
        p.gv = gv
        audit(s, user, "gecici_vergi_girdi", cid, f"period={pid}")
        request.session["flash"] = [{"filename": "Geçici vergi", "status": "aktarildi", "message": "Bilgiler kaydedildi, hesaplama güncellendi."}]
        return _redirect(s, back)

    @app.get("/mukellef/{cid}/asistan")
    def asistan_donem(cid: int, gorev: str, bas: str, bit: str, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        if gorev not in ASISTAN_GOREV:
            _404()
        try:
            b, e = date.fromisoformat(bas), date.fromisoformat(bit)
        except ValueError:
            raise HTTPException(400, "Tarihler geçersiz")
        if e < b or (e - b).days > 400:
            raise HTTPException(400, "Dönem geçersiz")
        p = find_or_create_period(s, c, b, e)
        _ilk_analiz(s, c, p)
        return _redirect(s, f"/mukellef/{cid}?donem={p.id}&asistan={gorev}#asistan")

    @app.get("/mukellef/{cid}/donem-sec")
    def period_select(cid: int, bas: str, bit: str, geri: str = "", user=Depends(current_user), s=Depends(get_session)):
        """Seçicideki henüz olmayan bir ay veya 3 aylık dönemi açar (boş dönem oluşturur) ve o sayfaya döner."""
        c = s.get(Client, cid) or _404()
        try:
            b, e = date.fromisoformat(bas), date.fromisoformat(bit)
        except ValueError:
            raise HTTPException(400, "Tarihler geçersiz")
        if e < b or (e - b).days > 400:
            raise HTTPException(400, "Dönem geçersiz")
        p = find_or_create_period(s, c, b, e)
        _ilk_analiz(s, c, p)
        base = geri if geri.startswith(f"/mukellef/{cid}") and "?" not in geri and "//" not in geri else f"/mukellef/{cid}"
        return _redirect(s, f"{base}?donem={p.id}")

    @app.get("/mukellef/{cid}/fatura-mutabakati", response_class=HTMLResponse)
    def fatura_page(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        if p:
            _kdv_view(s, c, p, v)
        a = next(x for x in v["analyses"] if x.key == "kdv")
        v["k30"] = next((r for r in v["results"] if r["id"] == "K-30"), None)
        v["k30_findings"] = [f for f in v["findings"] if f.rule_id == "K-30"]
        return render(request, "fatura.html", active="fatura", analysis=a, **v)


    # ---- Yıl sonu kontrol listesi -----------------------------------------------

    def _ys_durumlar(s, cid, yil):
        return {d.is_turu: d for d in s.scalars(select(IsDurumu).where(IsDurumu.client_id == cid, IsDurumu.yil == yil,
                                                                       IsDurumu.ay == 12,
                                                                       IsDurumu.is_turu.like("ys-%")))}

    # ---- Mükellef Bilgileri -----------------------------------------------------

    @app.get("/mukellef/{cid}/bilgiler", response_class=HTMLResponse)
    def client_info(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from ..gecici import mukellef_turu
        c = s.get(Client, cid) or _404()
        return render(request, "bilgiler.html", active="bilgiler", c=c, p=None,
                      tahmin=mukellef_turu(c.sirket_turu, c.unvan), kaydedildi=request.session.pop("bilgi_kayit", None))

    @app.post("/mukellef/{cid}/bilgiler")
    async def client_info_save(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from .. import edefter_kontrol as ek, edefter_yardimci
        c = s.get(Client, cid) or _404()
        form = await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabı mükellef bilgilerini değiştiremez.")

        def metin(ad, n):
            return str(form.get(ad, "")).strip()[:n] or None

        if not metin("unvan", 256):
            raise HTTPException(400, "Unvan gerekli")
        c.unvan = metin("unvan", 256)
        for ad, n in (("vkn", 16), ("vergi_dairesi", 128), ("sirket_turu", 64), ("faaliyet", 256), ("luca_kodu", 64),
                      ("yetkili", 128), ("telefon", 32), ("eposta", 128)):
            setattr(c, ad, metin(ad, n))
        c.notlar = str(form.get("notlar", "")).strip()[:4000] or None
        c.vergi_turu = form.get("vergi_turu") if form.get("vergi_turu") in ("kurum", "sahis") else None
        c.muhtasar_donem = "uc_aylik" if form.get("muhtasar_donem") == "uc_aylik" else "aylik"
        c.edefter = form.get("edefter") == "1"
        eski_donem = c.edefter_donem
        c.edefter_donem = "uc_aylik" if form.get("edefter_donem") == "uc_aylik" else "aylik"
        for k in edefter_yardimci.kayitlar(s, cid):  # kayıtlı e-Defter aylarının berat son günü yeni tercihe göre
            if k.sonuc:
                k.sonuc = {**k.sonuc, "son_gun": ek.berat_son_gun(k.yil, k.ay, kurum_mu(c), c.edefter_donem == "uc_aylik").isoformat()}
        audit(s, user, "mukellef_bilgi", cid, f"edefter_donem {eski_donem}->{c.edefter_donem}")
        request.session["bilgi_kayit"] = True
        return _redirect(s, f"/mukellef/{cid}/bilgiler")

    # ---- e-Defter Yardımcısı -----------------------------------------------------

    @app.get("/mukellef/{cid}/e-defter", response_class=HTMLResponse)
    def edefter_page(cid: int, request: Request, yil: int | None = None, user=Depends(current_user), s=Depends(get_session)):
        from .. import edefter_kontrol as ek, edefter_yardimci
        c = s.get(Client, cid) or _404()
        kayit = edefter_yardimci.kayitlar(s, cid)
        yillar = sorted({k.yil for k in kayit}, reverse=True)
        yil = yil if yil in yillar else (yillar[0] if yillar else None)
        aylar = [k for k in kayit if k.yil == yil]
        bugun = _today()
        kurum = kurum_mu(c)
        # Berat süresi geçmemiş, henüz GİB onayı görülmemiş aylar / çeyrekler
        bekleyen = [x for x in edefter_yardimci.bekleyenler(c, kayit, bugun) if not x["onayli"]]
        return render(request, "edefter.html", active="edefter", c=c, p=None, aylar=aylar, yillar=yillar, yil=yil,
                      AYLAR=ek.AYLAR, bekleyen=bekleyen, kurum=kurum, bugun=bugun,
                      sonuc=request.session.pop("edefter_sonuc", None))

    @app.post("/mukellef/{cid}/e-defter")
    async def edefter_yukle(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        from .. import edefter_kontrol as ek, edefter_yardimci
        c = s.get(Client, cid) or _404()
        form = await form_checked(request)
        if form.get("islem") == "takip":
            c.edefter = form.get("deger") == "1"
            audit(s, user, "edefter_takip", cid, str(c.edefter))
            return _redirect(s, f"/mukellef/{cid}/e-defter")
        if form.get("islem") == "donem":
            c.edefter_donem = "uc_aylik" if form.get("deger") == "uc_aylik" else "aylik"
            for k in edefter_yardimci.kayitlar(s, cid):  # kayıtlı ayların son günü yeni tercihe göre
                if k.sonuc:
                    k.sonuc = {**k.sonuc, "son_gun": ek.berat_son_gun(k.yil, k.ay, kurum_mu(c),
                                                                     c.edefter_donem == "uc_aylik").isoformat()}
            audit(s, user, "edefter_donem", cid, c.edefter_donem)
            return _redirect(s, f"/mukellef/{cid}/e-defter")
        yuklenen, toplam = [], 0
        for up in form.getlist("dosya"):
            if not getattr(up, "filename", None):
                continue
            content = await up.read()
            toplam += len(content)
            if toplam > 5 * MAX_YUKLEME_BAYT:
                request.session["edefter_sonuc"] = {"hata": "Dosyalar çok büyük. Ay ay yükleyin."}
                return _redirect(s, f"/mukellef/{cid}/e-defter")
            yuklenen.append((up.filename, content))
        try:
            rapor = edefter_yardimci.isle(s, c, yuklenen, user.username)
        except ek.PaketHatasi as e:
            request.session["edefter_sonuc"] = {"hata": str(e)}
            return _redirect(s, f"/mukellef/{cid}/e-defter")
        audit(s, user, "edefter_kontrol", cid, ", ".join(a.ad for a in rapor.aylar)[:200])
        request.session["edefter_sonuc"] = {
            "aylar": [a.ad for a in rapor.aylar], "dosya": rapor.dosya_sayisi,
            "genel": [b.__dict__ for b in rapor.genel],
            "kaydedilmedi": any(b.kod == "E-12" for b in rapor.genel)}
        yil = rapor.aylar[-1].yil if rapor.aylar else ""
        return _redirect(s, f"/mukellef/{cid}/e-defter?yil={yil}")

    @app.get("/mukellef/{cid}/yil-sonu", response_class=HTMLResponse)
    def yil_sonu_page(cid: int, request: Request, yil: int | None = None, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        periods = list(s.scalars(select(Period).where(Period.client_id == cid).order_by(Period.bitis.desc())))
        yillar = sorted({p.bitis.year for p in periods}, reverse=True) or [_today().year]
        yil = yil if yil in yillar else yillar[0]
        run = None
        for p in [p for p in periods if p.bitis.year == yil]:  # yılın en son dönemi, analizi olan
            run = s.scalar(select(AnalysisRun).where(AnalysisRun.period_id == p.id).order_by(AnalysisRun.id.desc()))
            if run:
                kaynak = p
                break
        sonuc = {r["id"]: r for r in (run.rule_results if run else [])}
        marks = _ys_durumlar(s, cid, yil)
        satirlar = []
        for i in yil_sonu.ISLER:
            elle = marks.get(yil_sonu.sakla_kodu(i.key))
            if i.kurallar:
                rs = [sonuc[k] for k in i.kurallar if k in sonuc]
                if any(r["status"] == "bulgu" for r in rs):
                    otomatik = "bulgu"
                elif rs and all(r["status"] == "gecti" for r in rs):
                    otomatik = "gecti"
                else:
                    otomatik = "yok"
                mesaj = " ".join(r["message"] for r in rs if r["status"] == "bulgu")
            else:
                otomatik, mesaj = None, ""
            durum = "yapildi" if elle else (otomatik or "bekliyor")
            satirlar.append({"i": i, "durum": durum, "otomatik": otomatik, "mesaj": mesaj, "elle": bool(elle)})
        yapilan = sum(1 for x in satirlar if x["durum"] in ("yapildi", "gecti"))
        return render(request, "yil_sonu.html", active="yilsonu", c=c, p=kaynak if run else None, yil=yil, yillar=yillar,
                      satirlar=satirlar, yapilan=yapilan, analiz_var=bool(run))

    @app.post("/mukellef/{cid}/yil-sonu/isaretle")
    async def yil_sonu_isaretle(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        form = await form_checked(request)
        if user.misafir:
            raise HTTPException(403, "Misafir hesabı işaretleme yapamaz.")
        s.get(Client, cid) or _404()
        try:
            yil = int(form["yil"])
        except (KeyError, ValueError):
            raise HTTPException(400, "Geçersiz istek.")
        key = str(form.get("is", ""))
        if key not in yil_sonu.ISIM:
            raise HTTPException(404, "Bulunamadı.")
        kod = yil_sonu.sakla_kodu(key)
        mevcut = s.scalar(select(IsDurumu).where(IsDurumu.client_id == cid, IsDurumu.yil == yil, IsDurumu.ay == 12,
                                                 IsDurumu.is_turu == kod))
        if form.get("islem") == "geri":
            if mevcut:
                s.delete(mevcut)
        elif not mevcut:
            s.add(IsDurumu(client_id=cid, yil=yil, ay=12, is_turu=kod, kullanici=user.username))
        audit(s, user, "yil_sonu_isaretle", cid, f"{key} {yil} {form.get('islem', 'yapildi')}")
        return _redirect(s, f"/mukellef/{cid}/yil-sonu?yil={yil}")

    @app.get("/mukellef/{cid}/kredibilite")
    def kredibilite_page(cid: int, user=Depends(current_user), s=Depends(get_session), donem: int | None = None):
        s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        return RedirectResponse(f"/mukellef/{cid}/rapor?" + (f"donem={p.id}&" if p else "") + "konu=kredibilite", status_code=303)

    @app.get("/mukellef/{cid}/{key}", response_class=HTMLResponse)
    def analysis_page(cid: int, key: str, request: Request, user=Depends(current_user), s=Depends(get_session),
                      donem: int | None = None):
        keys = {"kdv": "kdv", "mutabakat": "mutabakat", "risk": "risk", "stopaj": "stopaj", "hesap-plani": "hesap_plani"}
        if key not in keys:
            _404()
        c = s.get(Client, cid) or _404()
        _, p = _period_of(s, cid, donem)
        v = _view(s, c, p, request)
        a = next(x for x in v["analyses"] if x.key == keys[key])
        v["analysis"] = a
        v["a_results"] = [r for r in v["results"] if r["id"] in a.rules]
        v["a_findings"] = [f for f in (v.get("findings_tum", v["findings"]) if key == "risk" else v["findings"]) if f.rule_id in a.rules]
        if p and key == "kdv" and beyannameler.tek_ay(p.baslangic, p.bitis):
            v["kdv_onceki"] = beyannameler.onceki_ay_kdv(v["decls"], p.baslangic)
            v["kdv_bu"] = beyannameler.bul(v["decls"], "kdv", p.bitis.year, p.bitis.month)
        if p and key == "kdv":
            _kdv_view(s, c, p, v)
        if p and key == "risk":
            _benford_view(s, c, p, v)
        return render(request, "analysis.html", active=keys[key], **v)

    @app.post("/mukellef/{cid}/donem/{pid}/devreden-kdv")
    async def set_devreden(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        p = owned(s, Period, pid, cid)
        form = await form_checked(request)
        if (r := _guard(request, p, cid, f"/mukellef/{cid}/kdv?donem={pid}")):
            return r
        raw = str(form.get("tutar", "")).strip()
        if raw == "":
            p.devreden_kdv = None
        else:
            try:
                val = parse_amount(raw.replace("₺", "").replace("TL", "").strip(), "tr")
            except ParseError:
                val = None
            if val is None or val < 0:
                request.session["flash"] = [{"filename": "Devreden KDV", "status": "hata",
                                             "message": "Tutar okunamadı. Örnek: 125.430,50"}]
                return _redirect(s, f"/mukellef/{cid}/kdv?donem={pid}")
            p.devreden_kdv = val
        audit(s, user, "devreden_kdv", cid, f"period={pid}")
        msg = "Devreden KDV kaydedildi."
        try:
            run_analysis(s, c, p)
            msg += " KDV kontrolleri yeniden çalıştı."
        except NoData:
            msg += " Belgeler yüklenince kontrollerde kullanılacak."
        request.session["flash"] = [{"filename": "Devreden KDV", "status": "aktarildi", "message": msg}]
        return _redirect(s, f"/mukellef/{cid}/kdv?donem={pid}")

    @app.post("/mukellef/{cid}/yukle")
    async def upload_many(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        form = await form_checked(request)
        period = owned(s, Period, int(form["donem"]), cid) if str(form.get("donem", "")).isdigit() else None
        outcomes, touched, held = [], {}, []
        others = [x for x in gorunen_mukellefler(s, user) if x.id != c.id]
        uploads = []
        for up in form.getlist("dosya"):
            if getattr(up, "filename", ""):
                content = await up.read()
                uploads.append((up.filename, content, peek(up.filename, content)))
        foreign = [i.get("firma") or i.get("vkn") for _, _, i in uploads if _yabanci(i, c)]
        decl_added = False
        for filename, content, info in uploads:
            firma = info.get("firma")
            # Dosya başka bir firmaya ait görünüyorsa aktarmadan önce sor. Unvan yazmayan dosya (ör. kebir),
            # aynı yüklemedeki diğer dosyalar başka firmaya aitse o da bekletilir.
            if foreign and len(content) <= MAX_YUKLEME_BAYT and (_yabanci(info, c) or not (firma or info.get("vkn"))):
                ref = firma or foreign[0]
                oneri = _oneri(info, ref, others)
                held.append({"id": _hold(content, filename), "filename": Path(filename).name[:200],
                             "firma": (firma[:200] + (f" (VKN {info['vkn']})" if info.get("vkn") else "")) if firma
                             else f"dosyada yazmıyor (aynı yüklemedeki dosyalar: {foreign[0][:120]})",
                             "oneri": oneri.id if oneri else None})
                continue
            o = ingest(s, c, filename, content, period)
            outcomes.append(o)
            if o.batch:
                audit(s, user, "dosya_yukle", cid, f"batch={o.batch.id}")
            if o.declaration:
                audit(s, user, "beyanname_yukle", cid, f"declaration={o.declaration.id}")
                decl_added = True
            if getattr(o, "fatura", None):
                audit(s, user, "fatura_listesi_yukle", cid, f"list={o.fatura.id}")
                decl_added = True
            if o.status == "aktarildi" and o.period:
                touched[o.period.id] = o.period
        for p in touched.values():
            run_analysis(s, c, p)
        alt = sum(alt_donemleri_ac(s, c, p) for p in list(touched.values()))
        if alt:
            outcomes.append(type("O", (), {"filename": "Dönemlere ayırma", "status": "aktarildi",
                                           "message": f"Yevmiye {alt} alt döneme (ay, çeyrek, yılbaşından) ayrıldı ve her biri analiz edildi."})())
        if decl_added:
            _rerun_open(s, c, skip=set(touched))
        request.session["flash"] = [{"filename": o.filename, "status": o.status, "message": o.message} for o in outcomes]
        if held:
            request.session["bekleyen"] = {"cid": cid, "donem": period.id if period else None, "items": held}
            return _redirect(s, f"/mukellef/{cid}/yukle/kontrol")
        pending = next((o for o in outcomes if o.status == "esleme"), None)
        if pending and not touched:
            return _redirect(s, f"/mukellef/{cid}/aktarim/{pending.batch.id}")
        target = next(iter(touched.values()), None) or (outcomes[0].period if outcomes and outcomes[0].period else period)
        if decl_added and not touched:
            return _redirect(s, f"/mukellef/{cid}/belgeler" + (f"?donem={target.id}" if target else "") + "#beyannameler")
        return _redirect(s, f"/mukellef/{cid}" + (f"?donem={target.id}" if target else ""))

    @app.get("/mukellef/{cid}/yukle/kontrol", response_class=HTMLResponse)
    def upload_check(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        b = request.session.get("bekleyen")
        if not b or b.get("cid") != cid:
            return _redirect(s, f"/mukellef/{cid}")
        clients = sorted(gorunen_mukellefler(s, user), key=lambda x: (x.is_demo, tr_sira(x.unvan)))
        names = {x.id: x.unvan for x in clients}
        flash = request.session.pop("flash", None)
        return render(request, "upload_check.html", c=c, items=b["items"], clients=clients, names=names, flash=flash)

    @app.post("/mukellef/{cid}/yukle/kontrol")
    async def upload_check_confirm(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        form = await form_checked(request)
        b = request.session.pop("bekleyen", None)
        if not b or b.get("cid") != cid:
            return _redirect(s, f"/mukellef/{cid}")
        outcomes, touched, decl_clients = [], {}, {}
        for it in b["items"]:
            path = _held_path(it["id"])
            choice = str(form.get(f"hedef_{it['id']}", ""))
            if path is None:
                continue
            if choice.isdigit():
                target = s.get(Client, int(choice))
                if target and gorebilir(user, target):
                    period = s.get(Period, b["donem"]) if target.id == cid and b.get("donem") else None
                    o = ingest(s, target, it["filename"], path.read_bytes(), period)
                    o.filename = f"{it['filename']} → {target.unvan}"
                    outcomes.append(o)
                    if o.batch:
                        audit(s, user, "dosya_yukle", target.id, f"batch={o.batch.id} firma_uyarisi_onaylandi")
                    if o.declaration:
                        audit(s, user, "beyanname_yukle", target.id, f"declaration={o.declaration.id} firma_uyarisi_onaylandi")
                        decl_clients[target.id] = target
                    if getattr(o, "fatura", None):
                        decl_clients[target.id] = target
                    if o.status == "aktarildi" and o.period:
                        touched[(target.id, o.period.id)] = (target, o.period)
            else:
                outcomes.append(type("O", (), {"filename": it["filename"], "status": "tekrar", "message": "Yüklenmedi."})())
            path.unlink(missing_ok=True)
        for tc_, tp in touched.values():
            run_analysis(s, tc_, tp)
            alt_donemleri_ac(s, tc_, tp)
        for dc in decl_clients.values():
            _rerun_open(s, dc, skip={k[1] for k in touched if k[0] == dc.id})
        request.session["flash"] = [{"filename": o.filename, "status": o.status, "message": o.message} for o in outcomes]
        dest = next(iter(touched.values()), None)
        if dest:
            return _redirect(s, f"/mukellef/{dest[0].id}?donem={dest[1].id}")
        if decl_clients:
            return _redirect(s, f"/mukellef/{next(iter(decl_clients))}/belgeler#beyannameler")
        return _redirect(s, f"/mukellef/{cid}")

    # ---- Dönem işlemleri: geri alma, temizleme, kesinleştirme, not, rapor ---------

    def _rerun(s, c, p):
        try:
            run_analysis(s, c, p)
        except NoData:
            _clear_runs(s, c, p)

    def _guard(request, p, cid, back):
        """Kesinleşmiş dönemde değişiklik yapılmaz."""
        if p.kesin:
            request.session["flash"] = [{"filename": p_name(p), "status": "hata",
                                         "message": "Dönem kesinleştirilmiş. Değişiklik için önce kilidini açın."}]
            return _redirect(None, back)
        return None

    @app.post("/mukellef/{cid}/aktarim/{bid}/geri-al")
    async def batch_undo(cid: int, bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        b = owned(s, ImportBatch, bid, cid)
        await form_checked(request)
        p = s.get(Period, b.period_id)
        back = f"/mukellef/{cid}/belgeler?donem={p.id}"
        if (r := _guard(request, p, cid, back)):
            return r
        b.status = "iptal"
        s.flush()
        _rerun(s, c, p)
        sf = s.get(SourceFile, b.source_file_id)
        audit(s, user, "aktarim_geri_al", cid, f"batch={bid}")
        request.session["flash"] = [{"filename": sf.orig_name, "status": "aktarildi",
                                     "message": "Yükleme geri alındı; kontroller kalan belgelerle yeniden çalıştı."}]
        return _redirect(s, back)

    @app.post("/mukellef/{cid}/fatura/{lid}")
    async def invoice_list_action(cid: int, lid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        """Fatura listesinin yönünü seçer (giden/gelen) veya listeyi kaldırır."""
        c = s.get(Client, cid) or _404()
        lst = owned(s, InvoiceList, lid, cid)
        form = await form_checked(request)
        islem = str(form.get("islem", ""))
        if islem == "geri-al":
            lst.durum = "iptal"
            msg = "Fatura listesi kaldırıldı; açık dönemlerin kontrolleri yeniden çalıştı."
        elif islem in ("giden", "gelen"):
            lst.yon, lst.yon_kaynak = islem, "secildi"
            msg = f"Liste {'giden (satış)' if islem == 'giden' else 'gelen (alış)'} faturalar olarak işaretlendi; eşleştirme yapıldı."
        else:
            _404()
        s.flush()
        _rerun_open(s, c)
        audit(s, user, "fatura_listesi_" + islem, cid, f"list={lid}")
        sf = s.get(SourceFile, lst.source_file_id)
        request.session["flash"] = [{"filename": sf.orig_name, "status": "aktarildi", "message": msg}]
        geri = str(form.get("geri", ""))
        return _redirect(s, geri if geri.startswith(f"/mukellef/{cid}") else f"/mukellef/{cid}/belgeler#faturalar")

    @app.post("/mukellef/{cid}/beyanname/{did}/geri-al")
    async def declaration_undo(cid: int, did: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        d = owned(s, Declaration, did, cid)
        form = await form_checked(request)
        d.durum = "iptal"
        s.flush()
        _rerun_open(s, c)
        audit(s, user, "beyanname_geri_al", cid, f"declaration={did}")
        sf = s.get(SourceFile, d.source_file_id)
        request.session["flash"] = [{"filename": sf.orig_name, "status": "aktarildi",
                                     "message": "Beyanname kaldırıldı; açık dönemlerin kontrolleri yeniden çalıştı."}]
        donem = str(form.get("donem", ""))
        return _redirect(s, f"/mukellef/{cid}/belgeler" + (f"?donem={donem}" if donem.isdigit() else "") + "#beyannameler")

    @app.post("/mukellef/{cid}/donem/{pid}/temizle")
    async def period_clear(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        p = owned(s, Period, pid, cid)
        await form_checked(request)
        if (r := _guard(request, p, cid, f"/mukellef/{cid}?donem={pid}")):
            return r
        n = 0
        for b in s.scalars(select(ImportBatch).where(ImportBatch.client_id == cid, ImportBatch.period_id == pid,
                                                     ImportBatch.status != "iptal")):
            b.status = "iptal"
            n += 1
        p.devreden_kdv = None
        s.flush()
        _clear_runs(s, c, p)
        audit(s, user, "donem_temizle", cid, f"period={pid} belge={n}")
        request.session["flash"] = [{"filename": donem_adi(p), "status": "aktarildi",
                                     "message": f"Dönem temizlendi: {n} belge ve analiz sonuçları kaldırıldı. Orijinal dosyalar arşivde duruyor."}]
        return _redirect(s, f"/mukellef/{cid}?donem={pid}")

    @app.post("/mukellef/{cid}/donem/{pid}/kesinlestir")
    async def period_finalize(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        owned(s, Period, pid, cid)
        p = s.get(Period, pid)
        await form_checked(request)
        run = s.scalar(select(AnalysisRun).where(AnalysisRun.client_id == cid, AnalysisRun.period_id == pid)
                       .order_by(AnalysisRun.id.desc()))
        if not run:
            request.session["flash"] = [{"filename": donem_adi(p), "status": "hata",
                                         "message": "Kesinleştirmek için önce belgeleri yükleyip analizi çalıştırın."}]
            return _redirect(s, f"/mukellef/{cid}?donem={pid}")
        p.durum, p.kesin_at, p.kesin_kullanici, p.kesin_run_id = "kesin", _now(), user.username, run.id
        audit(s, user, "donem_kesinlestir", cid, f"period={pid} run={run.id}")
        request.session["flash"] = [{"filename": donem_adi(p), "status": "aktarildi",
                                     "message": "Dönem kesinleştirildi. Belgeler ve analiz sonuçları kilitlendi."}]
        return _redirect(s, f"/mukellef/{cid}?donem={pid}")

    @app.post("/mukellef/{cid}/donem/{pid}/kilidi-ac")
    async def period_unlock(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        p = owned(s, Period, pid, cid)
        await form_checked(request)
        p.durum = "acik"
        audit(s, user, "donem_kilidi_ac", cid, f"period={pid}")
        request.session["flash"] = [{"filename": donem_adi(p), "status": "esleme",
                                     "message": "Dönemin kilidi açıldı; belgeler ve analiz yeniden değiştirilebilir."}]
        return _redirect(s, f"/mukellef/{cid}?donem={pid}")

    @app.post("/mukellef/{cid}/donem/{pid}/not")
    async def period_note(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        p = owned(s, Period, pid, cid)
        form = await form_checked(request)
        p.notlar = str(form.get("notlar", "")).strip()[:10000] or None
        audit(s, user, "donem_not", cid, f"period={pid}")
        request.session["flash"] = [{"filename": donem_adi(p), "status": "aktarildi", "message": "Dönem notu kaydedildi."}]
        return _redirect(s, f"/mukellef/{cid}?donem={pid}#not")

    @app.post("/mukellef/{cid}/donem")
    async def period_create(cid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        form = await form_checked(request)
        try:
            bas = date.fromisoformat(str(form["baslangic"]))
            bit = date.fromisoformat(str(form["bitis"]))
        except (KeyError, ValueError):
            raise HTTPException(400, "Tarihler geçersiz")
        if bit < bas:
            raise HTTPException(400, "Bitiş başlangıçtan önce olamaz")
        p = Period(client_id=c.id, baslangic=bas, bitis=bit, tur=str(form.get("tur", "ara")),
                   kapanis_durumu=str(form.get("kapanis_durumu", "oncesi")),
                   enflasyon_duzeltmesi=str(form.get("enflasyon", "bilinmiyor")))
        s.add(p)
        s.flush()
        return _redirect(s, f"/mukellef/{cid}/donem/{p.id}")

    @app.get("/mukellef/{cid}/donem/{pid}", response_class=HTMLResponse)
    def period_page(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session), hata: str | None = None):
        c = s.get(Client, cid) or _404()
        p = owned(s, Period, pid, cid)
        batches = list(s.scalars(select(ImportBatch).where(ImportBatch.client_id == cid, ImportBatch.period_id == pid)
                                 .order_by(ImportBatch.id.desc())))
        files = {b.source_file_id: s.get(SourceFile, b.source_file_id) for b in batches}
        runs = list(s.scalars(select(AnalysisRun).where(AnalysisRun.client_id == cid, AnalysisRun.period_id == pid)
                              .order_by(AnalysisRun.id.desc())))
        return render(request, "period.html", c=c, p=p, batches=batches, files=files, runs=runs, hata=hata)

    # ---- İçe aktarma --------------------------------------------------------

    @app.post("/mukellef/{cid}/donem/{pid}/yukle")
    async def upload(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        p = owned(s, Period, pid, cid)
        form = await form_checked(request)
        if (r := _guard(request, p, cid, f"/mukellef/{cid}?donem={pid}")):
            return r
        up = form.get("dosya")
        if not up or not getattr(up, "filename", ""):
            return _redirect(s, f"/mukellef/{cid}/donem/{pid}?hata=Dosya+seçilmedi")
        content = await up.read()
        try:
            batch = create_draft(s, c, p, up.filename, content)
        except DuplicateFile as exc:
            return render(request, "error.html", c=c, title="Bu dosya zaten yüklenmiş",
                          message=f"Aynı içerikteki dosya ({exc.existing.orig_name}) bu mükellef için daha önce yüklendi. "
                                  "Kayıtların çoğalmaması için tekrar alınmadı.", back=f"/mukellef/{cid}/donem/{pid}")
        except ImportError_ as exc:
            s.rollback()
            return render(request, "error.html", c=c, title="Dosya alınamadı", message=str(exc), back=f"/mukellef/{cid}/donem/{pid}")
        audit(s, user, "dosya_yukle", cid, f"batch={batch.id}")
        return _redirect(s, f"/mukellef/{cid}/aktarim/{batch.id}")

    @app.get("/mukellef/{cid}/aktarim/{bid}", response_class=HTMLResponse)
    def batch_page(cid: int, bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        b = owned(s, ImportBatch, bid, cid)
        sf = s.get(SourceFile, b.source_file_id)
        rows = preview(s, b, limit=60) if b.status == "taslak" else []
        header = next((r["cells"] for r in rows if r["row_no"] == b.header_row), [])
        ncols = max((len(r["cells"]) for r in rows), default=0)
        return render(request, "batch.html", c=c, b=b, sf=sf, rows=rows, header=header, ncols=ncols,
                      FIELD_DEFS=FIELD_DEFS, DOC_FIELDS=DOC_FIELDS, REQUIRED=REQUIRED)

    @app.post("/mukellef/{cid}/aktarim/{bid}/onayla")
    async def batch_confirm(cid: int, bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        b = owned(s, ImportBatch, bid, cid)
        form = await form_checked(request)
        if (r := _guard(request, s.get(Period, b.period_id), cid, f"/mukellef/{cid}/aktarim/{bid}")):
            return r
        doc_type = str(form.get("doc_type", ""))
        mapping = {}
        for f in DOC_FIELDS.get(doc_type, []):
            v = str(form.get(f"map_{f}", ""))
            if v.isdigit():
                mapping[f] = int(v)
        try:
            confirm(s, b, doc_type, mapping, "en" if form.get("number_format") == "en" else "tr")
        except ImportError_ as exc:
            s.rollback()
            return render(request, "error.html", c=c, title="Aktarım onaylanamadı", message=str(exc),
                          back=f"/mukellef/{cid}/aktarim/{bid}")
        audit(s, user, "aktarim_onayla", cid, f"batch={bid}")
        return _redirect(s, f"/mukellef/{cid}/aktarim/{bid}")

    @app.post("/mukellef/{cid}/aktarim/{bid}/iptal")
    async def batch_cancel(cid: int, bid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        b = owned(s, ImportBatch, bid, cid)
        await form_checked(request)
        if b.status == "taslak":
            b.status = "iptal"
        return _redirect(s, f"/mukellef/{cid}/donem/{b.period_id}")

    # ---- Analiz ve bulgular -------------------------------------------------

    @app.post("/mukellef/{cid}/donem/{pid}/analiz")
    async def analyse(cid: int, pid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        p = owned(s, Period, pid, cid)
        await form_checked(request)
        form = await request.form()
        if (r := _guard(request, p, cid, f"/mukellef/{cid}?donem={pid}")):
            return r
        try:
            run = run_analysis(s, c, p)
        except NoData as exc:
            return _redirect(s, f"/mukellef/{cid}/donem/{pid}?hata={exc}")
        audit(s, user, "analiz", cid, f"run={run.id}")
        if form.get("geri") == "panel":
            return _redirect(s, f"/mukellef/{cid}?donem={pid}")
        return _redirect(s, f"/mukellef/{cid}/analiz/{run.id}")

    @app.get("/mukellef/{cid}/analiz/{rid}", response_class=HTMLResponse)
    def run_page(cid: int, rid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        run = owned(s, AnalysisRun, rid, cid)
        p = s.get(Period, run.period_id)
        findings = list(s.scalars(select(Finding).where(Finding.run_id == rid, Finding.client_id == cid)))
        findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.rule_id, f.hesap_kodu or ""))
        cases = {cs.fingerprint: cs for cs in s.scalars(select(FindingCase).where(FindingCase.client_id == cid))}
        # Önceki analizde olup bu analizde görülmeyen bulgular
        prev = s.scalar(select(AnalysisRun).where(AnalysisRun.client_id == cid, AnalysisRun.period_id == run.period_id,
                                                  AnalysisRun.id < rid).order_by(AnalysisRun.id.desc()))
        gone = []
        if prev:
            now_fps = {f.fingerprint for f in findings}
            gone = [f for f in s.scalars(select(Finding).where(Finding.run_id == prev.id)) if f.fingerprint not in now_fps]
        src = run.source_batches or {"mizan": run.mizan_batch_id, "yevmiye": run.yevmiye_batch_id}
        batches = {k: owned(s, ImportBatch, v, cid) for k, v in src.items() if v}
        files = {k: s.get(SourceFile, b.source_file_id) for k, b in batches.items()}
        rules = {r.id: r for r, _ in ALL_RULES}
        return render(request, "run.html", active="bulgular", c=c, p=p, run=run, findings=findings, cases=cases, gone=gone,
                      batches=batches, files=files, rules=rules)

    @app.get("/mukellef/{cid}/bulgu/{fid}", response_class=HTMLResponse)
    def finding_page(cid: int, fid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        c = s.get(Client, cid) or _404()
        f = owned(s, Finding, fid, cid)
        run = s.get(AnalysisRun, f.run_id)
        evidence = []
        for ev in s.scalars(select(FindingEvidence).where(FindingEvidence.finding_id == fid, FindingEvidence.client_id == cid)):
            raw = owned(s, RawRow, ev.raw_row_id, cid)
            batch = s.get(ImportBatch, raw.batch_id)
            sf = s.get(SourceFile, batch.source_file_id)
            header = s.scalar(select(RawRow).where(RawRow.batch_id == batch.id, RawRow.row_no == batch.header_row))
            evidence.append({"ev": ev, "raw": raw, "batch": batch, "sf": sf, "header": header.cells if header else []})
        case = s.scalar(select(FindingCase).where(FindingCase.client_id == cid, FindingCase.fingerprint == f.fingerprint))
        rule = next((r for r, _ in ALL_RULES if r.id == f.rule_id), None)
        return render(request, "finding.html", c=c, f=f, run=run, evidence=evidence, case=case, rule=rule,
                      acik=aciklama.bulgu(f, rule))

    @app.post("/mukellef/{cid}/bulgu/{fid}/durum")
    async def finding_status(cid: int, fid: int, request: Request, user=Depends(current_user), s=Depends(get_session)):
        f = owned(s, Finding, fid, cid)
        form = await form_checked(request)
        status = str(form.get("durum", "yeni"))
        if status not in STATUS_LABELS:
            raise HTTPException(400, "Geçersiz durum")
        case = s.scalar(select(FindingCase).where(FindingCase.client_id == cid, FindingCase.fingerprint == f.fingerprint))
        case.status = status
        case.note = str(form.get("not", ""))[:5000] or None
        audit(s, user, "bulgu_durum", cid, f"{f.fingerprint} -> {status}")
        return _redirect(s, f"/mukellef/{cid}/bulgu/{fid}")

    return app


def _redirect(s, url):
    """Yönlendirmeden önce kaydet: tarayıcı yeni sayfayı istediğinde değişiklik veritabanında olmalı."""
    if s is not None:
        s.commit()
    return RedirectResponse(url, status_code=303)


CIHAZ_CEREZI = "denetci_cihaz"
CIHAZ_GUN = 30


def _cihaz_imzaci():
    return URLSafeTimedSerializer(_secret_key(), salt="cihaz-hatirla")


def _anahtar_izi(user) -> str:
    """Telefon kodu anahtarı yenilenince hatırlanan cihazlar geçersiz olsun diye anahtarın kısa özeti."""
    import hashlib
    return hashlib.sha256(user.totp_secret.encode()).hexdigest()[:16]


def _cihaz_hatirlaniyor(request, user) -> bool:
    """Bu tarayıcı son 30 gün içinde bu kullanıcı için 'bu bilgisayarı hatırla' ile işaretlendiyse telefon kodu sorulmaz."""
    tok = request.cookies.get(CIHAZ_CEREZI)
    if not tok:
        return False
    try:
        v = _cihaz_imzaci().loads(tok, max_age=CIHAZ_GUN * 86400)
    except BadSignature:
        return False
    return v.get("u") == user.id and v.get("k") == _anahtar_izi(user)


def _signer():
    return URLSafeSerializer(_secret_key(), salt="mukellef-listesi")


def summarize_empty():
    from ..finance import Summary
    return Summary()


def _whatsapp_ozeti(c, p, v) -> str:
    """Rapordan mükellefe WhatsApp ile gönderilebilecek kısa düz metin özet."""
    tl = kurus_str
    satir = [f"*{c.unvan}*", f"{donem_adi(p)} dönem kontrolü ({_now():%d.%m.%Y})", ""]
    findings = v.get("findings") or []
    if v.get("run") is None:
        satir.append("Bu dönem için henüz kontrol yapılmadı.")
    elif not findings:
        satir.append("✅ Kontrollerde açık bulgu yok.")
    else:
        satir.append(f"⚠️ {len(findings)} konuya bakılması gerekiyor:")
        for f in findings[:6]:
            tutar = f" ({tl(abs(f.amount))} TL)" if f.amount else ""
            satir.append(f"• {f.title}{tutar}")
        if len(findings) > 6:
            satir.append(f"• … ve {len(findings) - 6} konu daha (ayrıntılar raporda)")
    eksik = [al["text"] for al in v.get("alerts") or [] if al.get("action") == "Tamamla"]
    if eksik:
        satir += ["", "📄 Bizden istenen belgeler:"] + [f"• {e}" for e in eksik[:5]]
    b = buro.bilgiler(c.buro_id or 1)
    if b.get("unvan"):
        satir += ["", b["unvan"]] + ([b["telefonlar"][0]] if b.get("telefonlar") else [])
    return "\n".join(satir)


def _404():
    raise HTTPException(404, "Bulunamadı")


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _yabanci(info: dict, c) -> bool:
    """Dosya başka bir firmaya mı ait? Beyannamede VKN varsa ve mükellefin VKN'si kayıtlıysa VKN'ye bakılır."""
    if info.get("vkn") and c.vkn:
        return info["vkn"] != c.vkn
    return bool(info.get("firma")) and not firma_eslesir(info["firma"], c.unvan)


def _oneri(info: dict, ref: str, others):
    if info.get("vkn"):
        by_vkn = next((x for x in others if x.vkn and x.vkn == info["vkn"]), None)
        if by_vkn:
            return by_vkn
    return firma_en_iyi(ref, others)


def _nakit_view(s, c, p, v) -> None:
    """Nakit akım tablosu ve köprü grafiği (finansal analiz ve kredibilite)."""
    from .. import nakit
    if "nakit" in v:
        return
    ctx = build_context(s, c, p)[0]
    na = nakit.hesapla(ctx) if ctx else None
    v["nakit"], v["NAKIT_BOLUM"] = na, nakit.BOLUMLER
    if na:
        v["nakit_grafik"] = kopru([("Dönem başı nakit", na.nakit_bas, "toplam"),
                                   ("Faaliyetler", na.toplam.get("faaliyet", 0), "adim"),
                                   ("Yatırımlar", na.toplam.get("yatirim", 0), "adim"),
                                   ("Finansman", na.toplam.get("finansman", 0), "adim"),
                                   ("Dönem sonu nakit (hesaplanan)", na.nakit_bas + na.degisim, "toplam")], "Nakit köprüsü")


def _benford_view(s, c, p, v) -> None:
    """Benford analizi (risk sayfası ve risk raporu): ilk rakam dağılımı ve grafiği."""
    from .. import benford
    from ..checks.risk import _kayitlar
    ctx = build_context(s, c, p)[0]
    if ctx is None:
        return
    lines, kaynak = _kayitlar(ctx)
    b = benford.analiz([max(j.borc, j.alacak) for j in lines]) if lines else None
    if b is not None:
        v["benford"], v["benford_kaynak"] = b, kaynak
        v["benford_grafik"] = benford_grafik(b)
        v["BENFORD_UYGUNLUK"], v["BENFORD_BEKLENEN"] = benford.UYGUNLUK_ADI, benford.BEKLENEN


def _kdv_view(s, c, p, v) -> None:
    """KDV hesap özeti ve oran tablosu (KDV sayfası ve gösterge paneli)."""
    ctx = build_context(s, c, p)[0]
    if ctx is None:
        return
    v["kdv_ozet"] = kdv_oran.ozet(ctx)
    d = kdv_oran.dokum(ctx)
    if d is not None:
        v["kdv_dokum"] = d
        v["kdv_durum"] = {id(r): kdv_oran.durum(ctx, r) for r in d.hesaplanan + d.indirilecek}
        v["kdv_yorum"] = [(r, y) for r in d.hesaplanan + d.indirilecek if (y := kdv_oran.yorum(ctx, r))]
    v["efatura"] = [(yon, sonuc) for yon in ("giden", "gelen") if (rows := ctx.faturalar.get(yon))
                    and (sonuc := efatura.eslestir(ctx, rows, yon))]
    v["efatura_belirsiz"] = list(s.scalars(select(InvoiceList).where(
        InvoiceList.client_id == c.id, InvoiceList.durum == "aktif", InvoiceList.yon.is_(None),
        InvoiceList.baslangic <= p.bitis, InvoiceList.bitis >= p.baslangic)))
    if beyannameler.tek_ay(p.baslangic, p.bitis):
        v.setdefault("kdv_bu", beyannameler.bul(v.get("decls") or beyannameler.aktif(s, c.id), "kdv", p.bitis.year, p.bitis.month))


def _rerun_open(s, c, skip=()):
    """Beyanname eklenince/kaldırılınca mükellefin açık dönemlerinin kontrollerini yeniler."""
    for p in s.scalars(select(Period).where(Period.client_id == c.id)):
        if p.id in skip or p.kesin:
            continue
        try:
            run_analysis(s, c, p)
        except NoData:
            pass


def p_name(p) -> str:
    return donem_adi(p)


def _hold_dir() -> Path:
    d = data_dir() / "bekleyen"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _hold(content: bytes, filename: str) -> str:
    """Onay bekleyen dosyayı geçici olarak saklar; rastgele kimlik döner."""
    hid = secrets.token_hex(12) + Path(filename).suffix.lower()[:6]
    (_hold_dir() / hid).write_bytes(content)
    return hid


def _held_path(hid: str) -> Path | None:
    import re
    if not re.fullmatch(r"[0-9a-f]{24}(\.[a-z]{1,5})?", hid or ""):
        return None
    path = _hold_dir() / hid
    return path if path.exists() else None


def _clear_runs(s, c, p):
    """Dönemin analiz sonuçlarını siler (belge kalmadığında veya dönem temizlendiğinde)."""
    from sqlalchemy import delete
    run_ids = [r.id for r in s.scalars(select(AnalysisRun).where(AnalysisRun.client_id == c.id, AnalysisRun.period_id == p.id))]
    if not run_ids:
        return
    f_ids = [f.id for f in s.scalars(select(Finding).where(Finding.run_id.in_(run_ids)))]
    if f_ids:
        s.execute(delete(FindingEvidence).where(FindingEvidence.finding_id.in_(f_ids)))
        s.execute(delete(Finding).where(Finding.id.in_(f_ids)))
    s.execute(delete(AnalysisRun).where(AnalysisRun.id.in_(run_ids)))
    s.flush()
