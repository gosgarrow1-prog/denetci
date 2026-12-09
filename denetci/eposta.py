"""Büroya e-posta bildirimi (mükellef kayıt bildirimi, karşı firma mutabakat yanıtı, ekstre onayı).

Gönderici hesap sunucuda /etc/denetci-eposta.env dosyasındaki ayarlarla tanımlanır (deploy/eposta.sh yazar):
    DENETCI_SMTP_SUNUCU, DENETCI_SMTP_PORT (587), DENETCI_SMTP_KULLANICI, DENETCI_SMTP_PAROLA, DENETCI_SMTP_GONDEREN
Alıcı, büronun "Büro bilgileri"ndeki e-posta adresidir. Ayar yoksa hiçbir şey gönderilmez, uygulama çalışmaya devam eder.
Gönderim arka planda yapılır; sayfa beklemez, hata olursa yalnızca günlüğe yazılır.
"""

import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage

log = logging.getLogger(__name__)


def ayarli() -> bool:
    return bool(os.environ.get("DENETCI_SMTP_SUNUCU"))


def _gonder(alici: str, konu: str, metin: str) -> None:
    sunucu = os.environ["DENETCI_SMTP_SUNUCU"]
    port = int(os.environ.get("DENETCI_SMTP_PORT") or 587)
    kullanici = os.environ.get("DENETCI_SMTP_KULLANICI", "")
    m = EmailMessage()
    m["From"] = os.environ.get("DENETCI_SMTP_GONDEREN") or kullanici
    m["To"] = alici
    m["Subject"] = konu
    m.set_content(metin)
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(sunucu, port, context=ctx, timeout=20) as s:
                if kullanici:
                    s.login(kullanici, os.environ.get("DENETCI_SMTP_PAROLA", ""))
                s.send_message(m)
        else:
            with smtplib.SMTP(sunucu, port, timeout=20) as s:
                s.starttls(context=ctx)
                if kullanici:
                    s.login(kullanici, os.environ.get("DENETCI_SMTP_PAROLA", ""))
                s.send_message(m)
    except Exception:  # noqa: BLE001 — bildirim gönderilemese de uygulama işine devam eder
        log.exception("E-posta gönderilemedi")


def gonder(alici: str | None, konu: str, metin: str) -> bool:
    """Arka planda gönderir. Ayar ya da alıcı yoksa False."""
    alici = (alici or "").strip()
    if not ayarli() or "@" not in alici:
        return False
    threading.Thread(target=_gonder, args=(alici, konu, metin), daemon=True).start()
    return True
