#!/usr/bin/env bash
# Büroya e-posta bildirimi göndermek için gönderici e-posta hesabını sunucuya kaydeder. Parola ekranda görünmez.
# Kullanım (Burak'ın bilgisayarında PowerShell): ssh -t root@91.124.63.132 "bash /opt/denetci/deploy/eposta.sh"
# Gmail için: sunucu smtp.gmail.com, port 587, kullanıcı Gmail adresi, parola Google "Uygulama şifresi" (16 harf).
# Kapatmak için: rm /etc/denetci-eposta.env && systemctl restart denetci
set -euo pipefail
read -rp "SMTP sunucusu [smtp.gmail.com]: " SUNUCU
SUNUCU="${SUNUCU:-smtp.gmail.com}"
read -rp "Port [587]: " PORT
PORT="${PORT:-587}"
read -rp "Kullanıcı (e-posta adresi): " KULLANICI
read -rsp "Parola / uygulama şifresi (görünmez): " PAROLA
echo
PAROLA="$(echo -n "$PAROLA" | tr -d '[:space:]')"
umask 077
cat > /etc/denetci-eposta.env <<ENV
DENETCI_SMTP_SUNUCU=$SUNUCU
DENETCI_SMTP_PORT=$PORT
DENETCI_SMTP_KULLANICI=$KULLANICI
DENETCI_SMTP_PAROLA=$PAROLA
DENETCI_SMTP_GONDEREN=$KULLANICI
ENV
chmod 600 /etc/denetci-eposta.env
systemctl restart denetci
echo "Kaydedildi. Bildirimler, Büro bilgilerindeki e-posta adresine gönderilecek."
