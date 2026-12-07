#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    echo "Run this installer with sudo: sudo bash install.sh" >&2
    exit 1
fi

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
app_dir=/opt/instadownloader
config_dir=/etc/instadownloader
config_file="$config_dir/bot.env"

if [[ ! -f "$config_file" ]]; then
    read -rsp 'Bot token from BotFather: ' token
    printf '\n'
    read -rp 'Admin Telegram numeric user ID: ' admin_id
    if [[ ! "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ || ! "$admin_id" =~ ^[1-9][0-9]{0,18}$ ]]; then
        echo 'Invalid bot token or admin ID.' >&2
        exit 1
    fi
fi

apt-get update
apt-get install -y python3 python3-venv ca-certificates
if ! id instadownloader >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/instadownloader --shell /usr/sbin/nologin instadownloader
fi

install -d -m 0755 "$app_dir"
install -d -m 0700 "$config_dir"
python3 -m venv "$app_dir/.venv"
"$app_dir/.venv/bin/python" -m pip install -r "$source_dir/requirements.txt"
install -m 0644 "$source_dir/bot.py" "$app_dir/bot.py"
install -m 0644 "$source_dir/instadownloader.service" /etc/systemd/system/instadownloader.service

if [[ ! -f "$config_file" ]]; then
    (umask 077; printf 'BOT_TOKEN=%s\nADMIN_ID=%s\n' "$token" "$admin_id" > "$config_file")
fi

systemctl daemon-reload
systemctl enable instadownloader.service
systemctl restart instadownloader.service
systemctl --no-pager status instadownloader.service
