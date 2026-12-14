"""Standart veri modeli.

Kurallar:
- Tutarlar tam sayı kuruş olarak saklanır (kayan nokta yok).
- Mükellefe ait her tabloda client_id bulunur; sorgular bu alanla süzülür.
- Orijinal dosya ve ham satırlar değiştirilmez.
"""

from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def now():
    return datetime.now(timezone.utc)


class Buro(Base):
    """Mali müşavirlik bürosu. Her büro yalnızca kendi mükelleflerini ve kullanıcılarını görür (DEMO mükellefler ortaktır).
    1 numaralı büro sunucunun sahibidir; bilgileri ve logoları buro/ klasöründen de okunabilir."""

    __tablename__ = "burolar"
    id: Mapped[int] = mapped_column(primary_key=True)
    ad: Mapped[str] = mapped_column(String(256))
    # Mevzuat asistanı için aylık harcama sınırı ($). Boş: sınırsız.
    yz_aylik_sinir: Mapped[float | None] = mapped_column()
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    totp_secret: Mapped[str] = mapped_column(String(64))
    # Misafir: yalnızca DEMO (sentetik) mükellefleri görür, telefon kodu sorulmaz. Tanıtım için.
    misafir: Mapped[bool] = mapped_column(Boolean, default=False)
    buro_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Büro yöneticisi: kendi bürosunun kullanıcılarını ve büro bilgilerini yönetir.
    yonetici: Mapped[bool] = mapped_column(Boolean, default=False)
    # Sistem yöneticisi (sunucu sahibi): yeni büro açar.
    sistem: Mapped[bool] = mapped_column(Boolean, default=False)
    ad: Mapped[str | None] = mapped_column(String(128))  # raporda "Hazırlayan" (ör. Burak ALTINOK)
    unvan: Mapped[str | None] = mapped_column(String(64))  # ör. SMMM
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Client(Base):
    """Mükellef."""

    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    unvan: Mapped[str] = mapped_column(String(256))
    sirket_turu: Mapped[str | None] = mapped_column(String(64))
    faaliyet: Mapped[str | None] = mapped_column(String(256))
    vkn: Mapped[str | None] = mapped_column(String(16), index=True)  # VKN veya TCKN
    vergi_dairesi: Mapped[str | None] = mapped_column(String(128))
    luca_kodu: Mapped[str | None] = mapped_column(String(64))
    para_birimi: Mapped[str] = mapped_column(String(3), default="TRY")
    # Uygulanan çerçeve. Kurallar bu etikete göre seçilir; ileride BOBİ FRS vb. eklenebilir.
    cerceve: Mapped[str] = mapped_column(String(32), default="THP_VUK")
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    buro_id: Mapped[int | None] = mapped_column(Integer, index=True)  # DEMO mükelleflerde boş (tüm bürolar görür)
    # e-Defter kullanıyor mu (Bu Ay Ne Kaldı'da berat takibi). İlk e-Defter kontrolünde kendiliğinden açılır.
    edefter: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Berat yükleme tercihi: "aylik" (varsayılan) veya "uc_aylik" (geçici vergi dönemleri bazında)
    edefter_donem: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Mükellef Bilgileri ekranında kaydedilen tercihler (boşsa varsayılan)
    vergi_turu: Mapped[str | None] = mapped_column(String(8), nullable=True)  # kurum / sahis; boşsa unvandan tahmin
    muhtasar_donem: Mapped[str | None] = mapped_column(String(16), nullable=True)  # aylik (varsayılan) / uc_aylik
    yetkili: Mapped[str | None] = mapped_column(String(128), nullable=True)
    telefon: Mapped[str | None] = mapped_column(String(32), nullable=True)
    eposta: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notlar: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


def kurum_mu(c) -> bool:
    """Kurumlar vergisi mükellefi mi: Mükellef Bilgileri'nde seçildiyse o, değilse şirket türü/unvandan tahmin."""
    if c.vergi_turu in ("kurum", "sahis"):
        return c.vergi_turu == "kurum"
    from .gecici import mukellef_turu
    return mukellef_turu(c.sirket_turu, c.unvan) == "kurum"


class Period(Base):
    __tablename__ = "periods"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    baslangic: Mapped[date] = mapped_column(Date)
    bitis: Mapped[date] = mapped_column(Date)
    tur: Mapped[str] = mapped_column(String(16))  # aylik, uc_aylik, yillik, ara
    kapanis_durumu: Mapped[str] = mapped_column(String(16), default="oncesi")  # oncesi, sonrasi
    enflasyon_duzeltmesi: Mapped[str] = mapped_column(String(16), default="bilinmiyor")
    # Önceki ayın KDV beyannamesindeki "sonraki döneme devreden KDV" (kuruş); kullanıcı girer.
    devreden_kdv: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Kesinleşen dönem kilitlenir: yükleme, geri alma ve yeniden analiz yapılmaz (kilidi açılabilir).
    durum: Mapped[str | None] = mapped_column(String(16), default="acik")  # acik, kesin
    kesin_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kesin_kullanici: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kesin_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notlar: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Geçici vergi girdileri (kuruş): kkeg, istisna, gecmis_zarar, indirim, onceki_odenen; oran ve tür (kurum/sahis).
    gv: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    @property
    def kesin(self) -> bool:
        return self.durum == "kesin"


class SourceFile(Base):
    __tablename__ = "source_files"
    __table_args__ = (UniqueConstraint("client_id", "sha256"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    orig_name: Mapped[str] = mapped_column(String(256))
    size: Mapped[int] = mapped_column(Integer)
    stored_path: Mapped[str] = mapped_column(String(512))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ImportBatch(Base):
    __tablename__ = "import_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("periods.id"), index=True)
    source_file_id: Mapped[int] = mapped_column(ForeignKey("source_files.id"))
    doc_type: Mapped[str | None] = mapped_column(String(16))  # mizan, yevmiye
    status: Mapped[str] = mapped_column(String(16), default="taslak")  # taslak, onaylandi, iptal
    # Tanınan program biçimi (ör. luca_yevmiye). Boşsa genel kolon eşleme kullanılır.
    profile: Mapped[str | None] = mapped_column(String(32))
    sheet: Mapped[str | None] = mapped_column(String(128))
    header_row: Mapped[int | None] = mapped_column(Integer)
    mapping: Mapped[dict] = mapped_column(JSON, default=dict)
    number_format: Mapped[str] = mapped_column(String(4), default="tr")
    version: Mapped[int] = mapped_column(Integer, default=0)
    supersedes_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RawRow(Base):
    __tablename__ = "raw_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    sheet: Mapped[str] = mapped_column(String(128))
    row_no: Mapped[int] = mapped_column(Integer)  # dosyadaki satır numarası (1'den başlar)
    cells: Mapped[list] = mapped_column(JSON)
    row_class: Mapped[str] = mapped_column(String(16))  # kayit, ara_toplam, baslik, bilgi, bos, belirsiz, hatali
    note: Mapped[str | None] = mapped_column(Text)


class JournalLine(Base):
    """Kayıt düzeyi satır. Yevmiye, defteri kebir ve muavinden gelen satırlar burada tutulur;
    hangi belgeden geldiği batch'in doc_type alanından anlaşılır. Belgeler birbirine eklenmez."""

    __tablename__ = "journal_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    raw_row_id: Mapped[int] = mapped_column(ForeignKey("raw_rows.id"))
    fis_no: Mapped[str] = mapped_column(String(64))
    madde_no: Mapped[str | None] = mapped_column(String(32))
    fis_tipi: Mapped[str | None] = mapped_column(String(32))
    evrak_no: Mapped[str | None] = mapped_column(String(64))
    tarih: Mapped[date] = mapped_column(Date)
    hesap_kodu: Mapped[str] = mapped_column(String(64), index=True)
    hesap_adi: Mapped[str | None] = mapped_column(String(256))
    aciklama: Mapped[str | None] = mapped_column(Text)
    borc: Mapped[int] = mapped_column(Integer, default=0)
    alacak: Mapped[int] = mapped_column(Integer, default=0)


class OpeningBalance(Base):
    """Kebir/muavindeki "Nakli Yekün": seçilen tarih aralığından önceki birikmiş borç/alacak."""

    __tablename__ = "opening_balances"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    raw_row_id: Mapped[int] = mapped_column(ForeignKey("raw_rows.id"))
    hesap_kodu: Mapped[str] = mapped_column(String(64))
    borc: Mapped[int] = mapped_column(Integer, default=0)
    alacak: Mapped[int] = mapped_column(Integer, default=0)


class TrialBalanceLine(Base):
    """Mizan satırı."""

    __tablename__ = "trial_balance_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    raw_row_id: Mapped[int] = mapped_column(ForeignKey("raw_rows.id"))
    hesap_kodu: Mapped[str] = mapped_column(String(64), index=True)
    hesap_adi: Mapped[str | None] = mapped_column(String(256))
    acilis_borc: Mapped[int | None] = mapped_column(Integer)
    acilis_alacak: Mapped[int | None] = mapped_column(Integer)
    borc: Mapped[int] = mapped_column(Integer, default=0)
    alacak: Mapped[int] = mapped_column(Integer, default=0)
    bakiye_borc: Mapped[int | None] = mapped_column(Integer)
    bakiye_alacak: Mapped[int | None] = mapped_column(Integer)
    parent_kodu: Mapped[str | None] = mapped_column(String(64))
    is_leaf: Mapped[bool] = mapped_column(Boolean, default=True)


class AnalysisRun(Base):
    __tablename__ = "analysis_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("periods.id"))
    mizan_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    yevmiye_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    ruleset_version: Mapped[str] = mapped_column(String(16))
    engine_version: Mapped[str] = mapped_column(String(16))
    reliability: Mapped[str] = mapped_column(String(16))  # uygun, kismen, kritik
    rule_results: Mapped[list] = mapped_column(JSON, default=list)
    # Analizde kullanılan tüm belge sürümleri: {"yevmiye": batch_id, "kebir": batch_id, ...}
    source_batches: Mapped[dict | None] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Finding(Base):
    __tablename__ = "findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_runs.id"), index=True)
    rule_id: Mapped[str] = mapped_column(String(16))
    rule_version: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(2))  # A, K, I, D
    severity: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(256))
    hesap_kodu: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[int | None] = mapped_column(Integer)
    explanation: Mapped[str] = mapped_column(Text)
    certainty: Mapped[str] = mapped_column(Text)
    next_step: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(256), index=True)


class FindingEvidence(Base):
    __tablename__ = "finding_evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    finding_id: Mapped[int] = mapped_column(ForeignKey("findings.id"), index=True)
    raw_row_id: Mapped[int] = mapped_column(ForeignKey("raw_rows.id"))
    label: Mapped[str] = mapped_column(String(256))


class FindingCase(Base):
    """Bulgu takibi. Parmak izi düzeyinde tutulur; yeni analizde notlar kaybolmaz.
    Durum değişikliği kaynak veriye dokunmaz."""

    __tablename__ = "finding_cases"
    __table_args__ = (UniqueConstraint("client_id", "fingerprint"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16), default="yeni")  # yeni, inceleniyor, aciklandi
    note: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer)
    client_id: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class YzSoru(Base):
    """Mevzuat asistanına sorulan soru ve yanıtı (büro içi arşiv; mükellef verisi içermez)."""
    __tablename__ = "yz_soru"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer)
    soru: Mapped[str] = mapped_column(Text)
    cevap: Mapped[str] = mapped_column(Text)
    kaynaklar: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(64))
    giris: Mapped[int] = mapped_column(Integer, default=0)
    cikis: Mapped[int] = mapped_column(Integer, default=0)
    arama: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Declaration(Base):
    """GİB'den indirilmiş beyanname (PDF) özeti. Mükellef düzeyindedir; dönemle (yıl, ay) eşleşir.
    tur: kdv (ay = beyan ayı) veya gecici (ay = dönem sonu ayı: 3, 6, 9, 12). Tutarlar kuruş."""

    __tablename__ = "declarations"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    source_file_id: Mapped[int] = mapped_column(ForeignKey("source_files.id"))
    tur: Mapped[str] = mapped_column(String(16))
    alt: Mapped[str | None] = mapped_column(String(16))
    yil: Mapped[int] = mapped_column(Integer)
    ay: Mapped[int] = mapped_column(Integer)
    vkn: Mapped[str | None] = mapped_column(String(16))
    unvan: Mapped[str | None] = mapped_column(String(256))
    onay: Mapped[str | None] = mapped_column(String(32))
    duzeltme: Mapped[bool] = mapped_column(Boolean, default=False)
    alanlar: Mapped[dict] = mapped_column(JSON, default=dict)
    durum: Mapped[str] = mapped_column(String(16), default="aktif")  # aktif, iptal
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class InvoiceList(Base):
    """Yüklenen e-Fatura / e-Arşiv fatura listesi. yon: giden (satış), gelen (alış) veya None (henüz belli değil)."""

    __tablename__ = "invoice_lists"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    source_file_id: Mapped[int] = mapped_column(ForeignKey("source_files.id"))
    yon: Mapped[str | None] = mapped_column(String(8))
    yon_kaynak: Mapped[str | None] = mapped_column(String(16))  # defter (eşleşmeden bulundu) veya secildi
    baslangic: Mapped[date] = mapped_column(Date)
    bitis: Mapped[date] = mapped_column(Date)
    adet: Mapped[int] = mapped_column(Integer, default=0)
    durum: Mapped[str] = mapped_column(String(16), default="aktif")  # aktif, iptal
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class InvoiceRow(Base):
    __tablename__ = "invoice_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("invoice_lists.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    satir: Mapped[int] = mapped_column(Integer, default=0)
    tarih: Mapped[date] = mapped_column(Date, index=True)
    no: Mapped[str] = mapped_column(String(64))
    tip: Mapped[str | None] = mapped_column(String(32))
    vkn: Mapped[str | None] = mapped_column(String(16))
    unvan: Mapped[str | None] = mapped_column(String(256))
    tevkifat: Mapped[str | None] = mapped_column(String(16))
    ozel_matrah: Mapped[int] = mapped_column(Integer, default=0)
    kdv: Mapped[dict] = mapped_column(JSON, default=dict)  # {"20": kuruş}
    matrah: Mapped[dict] = mapped_column(JSON, default=dict)
    toplam: Mapped[int] = mapped_column(Integer, default=0)

    @property
    def kdv_toplam(self) -> int:
        return sum((self.kdv or {}).values())

    @property
    def matrah_toplam(self) -> int:
        return sum((self.matrah or {}).values()) + (self.ozel_matrah or 0)


class IsDurumu(Base):
    """Büro iş takibinde elle işaretlenen durum (ör. beyanname verildi). Beyanname PDF'i yüklenmişse
    ayrıca işaret gerekmez. is_turu: kdv, muhtasar, gecici."""

    __tablename__ = "is_durumlari"
    __table_args__ = (UniqueConstraint("client_id", "yil", "ay", "is_turu"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    yil: Mapped[int] = mapped_column(Integer)
    ay: Mapped[int] = mapped_column(Integer)
    is_turu: Mapped[str] = mapped_column(String(16))
    durum: Mapped[str] = mapped_column(String(16), default="verildi")
    kullanici: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class EDefterKontrol(Base):
    """e-Defter Yardımcısı'nın bir mükellefin bir ayı için son kontrol sonucu (ay başına tek kayıt, yeniden yüklenince
    güncellenir). XML dosyalarının kendisi saklanmaz; yalnızca özet, bulgular ve ana hesap toplamları."""

    __tablename__ = "edefter_kontrolleri"
    __table_args__ = (UniqueConstraint("client_id", "yil", "ay"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    yil: Mapped[int] = mapped_column(Integer)
    ay: Mapped[int] = mapped_column(Integer)
    durum: Mapped[str] = mapped_column(String(16))  # temiz, uyari, hata
    gib_onay: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sonuc: Mapped[dict] = mapped_column(JSON, default=dict)
    kullanici: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CariBaglanti(Base):
    """Mükellefe gönderilen cari bakiye sayfasının bağlantısı. Giriş gerektirmez; anahtarı bilen sayfayı görür.
    Her mükellefin en fazla bir açık bağlantısı olur; iptal edilen bağlantı bir daha açılmaz."""

    __tablename__ = "cari_baglantilar"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    anahtar: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    olusturan: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    son_acilis: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acilis_sayisi: Mapped[int] = mapped_column(Integer, default=0)


class CariBildirim(Base):
    """Mükellefin cari sayfasından bildirdiği hatalı/eksik kayıt. Kaynak veriye dokunmaz; büro inceler ve çözüldü işaretler."""

    __tablename__ = "cari_bildirimler"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    baglanti_id: Mapped[int | None] = mapped_column(Integer)
    hesap_kodu: Mapped[str] = mapped_column(String(64))
    cari_ad: Mapped[str | None] = mapped_column(String(256))
    # Bildirilen hareket (boşsa cari geneli, ör. listede olmayan bir fatura)
    tarih: Mapped[date | None] = mapped_column(Date, nullable=True)
    aciklama: Mapped[str | None] = mapped_column(Text)
    borc: Mapped[int | None] = mapped_column(Integer)
    alacak: Mapped[int | None] = mapped_column(Integer)
    mesaj: Mapped[str] = mapped_column(Text)
    gonderen: Mapped[str | None] = mapped_column(String(128))
    durum: Mapped[str] = mapped_column(String(16), default="acik")  # acik, cozuldu
    cevap: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    cozuldu_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cozen: Mapped[str | None] = mapped_column(String(64))


class CariOnay(Base):
    """Mükellefin bir cari ekstresini kendi adına onaylaması (elektronik onay kaşesi; e-imza değildir).
    Onay, ekstrenin o anki içeriğine (özet) bağlıdır: kayıtlar değişirse kaşe görünmez, yeniden onay gerekir."""

    __tablename__ = "cari_onaylar"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    baglanti_id: Mapped[int | None] = mapped_column(Integer)
    hesap_kodu: Mapped[str] = mapped_column(String(64))
    cari_ad: Mapped[str | None] = mapped_column(String(256))
    ozet: Mapped[str] = mapped_column(String(64))
    bakiye: Mapped[int] = mapped_column(Integer)
    kayit_tarihi: Mapped[date | None] = mapped_column(Date, nullable=True)  # ekstrenin "tarihi itibarıyla" tarihi
    onaylayan: Mapped[str] = mapped_column(String(128))
    gorev: Mapped[str | None] = mapped_column(String(128))
    kod: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CariMutabakat(Base):
    """Mükellefin bir ekstresi için karşı firmadan (müşteri/tedarikçi) istenen mutabakat ve yanıtı.
    Bağlantı (anahtar) giriş gerektirmez; ekstrenin o anki içeriğine (özet) bağlıdır."""

    __tablename__ = "cari_mutabakatlar"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    hesap_kodu: Mapped[str] = mapped_column(String(64))
    cari_ad: Mapped[str | None] = mapped_column(String(256))
    ozet: Mapped[str] = mapped_column(String(64))
    bakiye: Mapped[int] = mapped_column(Integer)  # mükellefin kayıtlarındaki bakiye (borç +)
    kayit_tarihi: Mapped[date | None] = mapped_column(Date, nullable=True)
    anahtar: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    acilis_sayisi: Mapped[int] = mapped_column(Integer, default=0)
    son_acilis: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    yanit: Mapped[str | None] = mapped_column(String(16))  # mutabik / degil
    karsi_bakiye: Mapped[int | None] = mapped_column(Integer)  # karşı firmanın bildirdiği, mükellef yönünde (borç +)
    yanitlayan: Mapped[str | None] = mapped_column(String(128))
    yanit_aciklama: Mapped[str | None] = mapped_column(Text)
    yanit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
