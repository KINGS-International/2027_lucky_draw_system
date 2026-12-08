#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo 'Usage: sudo bash deploy/install.sh --domain draw.example.com --email it@example.com'
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    usage
    exit 0
fi

domain=''
email=''
while (( $# )); do
    if (( $# < 2 )); then usage >&2; exit 2; fi
    case "$1" in
        --domain) domain=$2 ;;
        --email) email=$2 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift 2
done

label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
if [[ ! $domain =~ ^($label\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$ || ${#domain} -gt 253 ||
      ! $email =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ || $email == -* ]]; then
    usage >&2
    exit 2
fi
if (( EUID != 0 )) || [[ ! -d /run/systemd/system ]] || ! command -v apt-get >/dev/null; then
    echo 'Run as root on an Ubuntu server with systemd and APT.' >&2
    exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
app_dir=/opt/kings-lucky-draw
env_file=/etc/kings-lucky-draw.env
site=/etc/nginx/sites-available/kings-lucky-draw
enabled=/etc/nginx/sites-enabled/kings-lucky-draw
acme_root=/var/www/kings-lucky-draw-acme
certificate=/etc/letsencrypt/live/$domain
service=kings-lucky-draw.service

for file in app.py wsgi.py KINGS_Lucky_Draw.html winners.html requirements.txt deploy/kings-lucky-draw.service deploy/nginx.conf; do
    [[ -f $source_dir/$file ]] || { echo "Missing project file $file" >&2; exit 1; }
done

exec 9>/run/lock/kings-lucky-draw-install.lock
flock -n 9 || { echo 'Another KINGS Lucky Draw installation is running.' >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates certbot curl nginx python3-venv sqlite3

if [[ -e $enabled || -L $enabled ]]; then
    [[ -L $enabled && $(readlink -f -- "$enabled") == "$site" ]] || {
        echo "Cannot manage the existing Nginx site at $enabled." >&2
        exit 1
    }
fi

install -d -o root -g root -m 0755 "$app_dir" "$acme_root"
if ! id -u kingsdraw >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin kingsdraw
fi
install -o root -g root -m 0644 "$source_dir"/{app.py,wsgi.py,KINGS_Lucky_Draw.html,winners.html,requirements.txt} "$app_dir/"
if [[ ! -x $app_dir/.venv/bin/python ]]; then
    python3 -m venv "$app_dir/.venv"
fi
"$app_dir/.venv/bin/python" -m pip install --disable-pip-version-check -r "$app_dir/requirements.txt"

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
if [[ ! -e $env_file && ! -L $env_file ]]; then
    python3 - >"$scratch/environment" <<'PY'
import secrets

print("KINGS_DB=/var/lib/kings-lucky-draw/draw.sqlite3")
print("KINGS_ADMIN_USER=admin")
print(f"KINGS_ADMIN_PASSWORD={secrets.token_urlsafe(32)}")
print("KINGS_VIEWER_USER=viewer")
print(f"KINGS_VIEWER_PASSWORD={secrets.token_urlsafe(32)}")
PY
    install -o root -g root -m 0600 "$scratch/environment" "$env_file"
fi

install -o root -g root -m 0644 "$source_dir/deploy/$service" "/etc/systemd/system/$service"
systemctl daemon-reload
systemctl enable "$service"
systemctl restart "$service"

# An unauthenticated response confirms Gunicorn loaded the application and its SQLite schema.
wait_for_login() {
    local status
    for (( attempt = 0; attempt < 20; attempt++ )); do
        status=$(curl --noproxy '*' --max-time 2 --silent --output /dev/null --write-out '%{http_code}' "$@") || status=''
        [[ $status == 401 ]] && return 0
        sleep 1
    done
    return 1
}
wait_for_login http://127.0.0.1:8097/admin || {
    echo 'Application did not start. Run sudo journalctl -u kings-lucky-draw -n 50.' >&2
    exit 1
}

enable_site() {
    local config=$1
    local previous=0
    local linked=0
    if [[ -f $site ]]; then
        cp -p -- "$site" "$scratch/site.previous"
        previous=1
    fi
    install -o root -g root -m 0644 "$config" "$site"
    if [[ ! -L $enabled ]]; then
        ln -s -- "$site" "$enabled"
        linked=1
    fi
    if nginx -t && systemctl reload nginx; then
        return 0
    fi
    if (( previous )); then
        cp -p -- "$scratch/site.previous" "$site"
    else
        rm -f -- "$site"
    fi
    if (( linked )); then rm -f -- "$enabled"; fi
    return 1
}

systemctl enable --now nginx
# Always add the HTTP challenge route before issuing or updating a certificate.
# Use the full TLS template immediately if a certificate already exists.
if [[ ! -s $certificate/fullchain.pem || ! -s $certificate/privkey.pem ]]; then
    awk '1; /^}$/ { exit }' "$source_dir/deploy/nginx.conf" |
        sed 's/return 301 https:\/\/\$server_name\$request_uri;/return 503;/' |
        sed "s/DRAW_DOMAIN/$domain/g" >"$scratch/nginx-http.conf"
    enable_site "$scratch/nginx-http.conf"
else
    sed "s/DRAW_DOMAIN/$domain/g" "$source_dir/deploy/nginx.conf" >"$scratch/nginx-https.conf"
    enable_site "$scratch/nginx-https.conf"
fi

certbot certonly --webroot -w "$acme_root" -d "$domain" --cert-name "$domain" \
    --non-interactive --agree-tos --email "$email" --keep-until-expiring
sed "s/DRAW_DOMAIN/$domain/g" "$source_dir/deploy/nginx.conf" >"$scratch/nginx-https.conf"
enable_site "$scratch/nginx-https.conf"

install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
cat >"$scratch/nginx-renewal" <<'HOOK'
#!/bin/sh
nginx -t && systemctl reload nginx
HOOK
install -m 0755 "$scratch/nginx-renewal" /etc/letsencrypt/renewal-hooks/deploy/kings-lucky-draw-nginx
systemctl enable --now certbot.timer

wait_for_login --resolve "$domain:443:127.0.0.1" "https://$domain/admin" &&
    wait_for_login --resolve "$domain:443:127.0.0.1" "https://$domain/winners" || {
    echo 'HTTPS login check failed. Check Nginx, the certificate and the service logs.' >&2
    exit 1
}

printf '\nAdmin:   https://%s/admin\nWinners: https://%s/winners\nCredentials file: %s\n' "$domain" "$domain" "$env_file"
