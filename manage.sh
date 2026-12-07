#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

printf '%s\n' 'Instagram Downloader' '1) Install' '2) Update' '0) Exit'
read -rp 'Select an option: ' option
case "$option" in
    1|2) ;;
    0) exit 0 ;;
    *) echo 'Invalid option.' >&2; exit 1 ;;
esac

if (( EUID != 0 )); then
    echo 'Run this script with sudo.' >&2
    exit 1
fi

if [[ "$option" == 2 && ! -f /etc/instadownloader/bot.env ]]; then
    echo 'No installation found. Run this script and select Install.' >&2
    exit 1
fi

if ! command -v git >/dev/null 2>&1; then
    apt-get update
    apt-get install -y git ca-certificates
fi

checkout="$(mktemp -d)"
trap 'rm -rf -- "$checkout"' EXIT
git clone --depth 1 --branch main https://github.com/mmdaranjmob/instadownloader.git "$checkout"
bash "$checkout/install.sh"
