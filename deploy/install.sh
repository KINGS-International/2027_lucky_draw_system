#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'USAGE'
Usage:
  sudo bash deploy/install.sh --existing-proxy [--bind 127.0.0.1:5173]
  sudo bash deploy/install.sh --existing-proxy --bind 172.20.4.100:5173 --allow-lan-http
  sudo bash deploy/install.sh --domain draw.example.com --email it@example.com
USAGE
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    usage
    exit 0
fi

domain=''
email=''
bind=''
existing_proxy=false
allow_lan_http=false
while (( $# )); do
    case "$1" in
        --existing-proxy) existing_proxy=true; shift; continue ;;
        --allow-lan-http) allow_lan_http=true; shift; continue ;;
    esac
    if (( $# < 2 )); then usage >&2; exit 2; fi
    case "$1" in
        --domain) domain=$2 ;;
        --email) email=$2 ;;
        --bind) bind=$2 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift 2
done

label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
if $existing_proxy; then
    if [[ -n $domain || -n $email ]]; then usage >&2; exit 2; fi
    bind=${bind:-127.0.0.1:5173}
    ipv4_octet='(0|[1-9][0-9]{0,2})'
    if [[ ! $bind =~ ^($ipv4_octet\.){3}$ipv4_octet:[1-9][0-9]{0,4}$ ]]; then
        usage >&2; exit 2
    fi
    IFS=. read -r -a octets <<<"${bind%:*}"
    for octet in "${octets[@]}"; do
        if (( octet > 255 )); then usage >&2; exit 2; fi
    done
    if (( ${bind##*:} > 65535 )); then usage >&2; exit 2; fi
elif [[ -n $bind || ! $domain =~ ^($label\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$ || ${#domain} -gt 253 ||
      ! $email =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ || $email == -* ]]; then
    usage >&2
    exit 2
else
    bind=127.0.0.1:8097
fi
if $allow_lan_http; then
    if ! $existing_proxy || [[ ! $bind =~ ^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.) ]]; then
        echo 'LAN HTTP sign-in requires --existing-proxy and a private IPv4 --bind address.' >&2
        exit 2
    fi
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
probe_host=${bind%:*}
port=${bind##*:}
if [[ $probe_host == 0.0.0.0 ]]; then probe_host=127.0.0.1; fi

files=(app.py wsgi.py KINGS_Lucky_Draw.html login.html winners.html requirements.txt deploy/kings-lucky-draw.service)
if ! $existing_proxy; then files+=(deploy/nginx.conf); fi
for file in "${files[@]}"; do
    [[ -f $source_dir/$file ]] || { echo "Missing project file $file" >&2; exit 1; }
done

exec 9>/run/lock/kings-lucky-draw-install.lock
flock -n 9 || { echo 'Another KINGS Lucky Draw installation is running.' >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
packages=(ca-certificates curl iproute2 python3-venv sqlite3)
if ! $existing_proxy; then packages+=(nginx certbot); fi
apt-get update
apt-get install -y "${packages[@]}"

if ! $existing_proxy && [[ -e $enabled || -L $enabled ]]; then
    [[ -L $enabled && $(readlink -f -- "$enabled") == "$site" ]] || {
        echo "Cannot manage the existing Nginx site at $enabled." >&2
        exit 1
    }
fi

listeners=$(ss -H -ltnp "sport = :$port")
if [[ -n $listeners ]]; then
    service_pid=$(systemctl show -p MainPID --value "$service" || true)
    if [[ ! $service_pid =~ ^[1-9][0-9]*$ || $listeners != *"pid=$service_pid,"* ]]; then
        printf 'Port %s is already in use. Stop the old app before running this command again.\n' "$port" >&2
        exit 1
    fi
fi

install -d -o root -g root -m 0755 "$app_dir"
if ! $existing_proxy; then install -d -o root -g root -m 0755 "$acme_root"; fi
if ! id -u kingsdraw >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin kingsdraw
fi
install -o root -g root -m 0644 "$source_dir"/{app.py,wsgi.py,KINGS_Lucky_Draw.html,login.html,winners.html,requirements.txt} "$app_dir/"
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
PY
    install -o root -g root -m 0600 "$scratch/environment" "$env_file"
fi

lan_http_host=''
if $allow_lan_http; then lan_http_host=$bind; fi
printf 'KINGS_LAN_HTTP_HOST=%s\n' "$lan_http_host" >"$scratch/lan-environment"
install -o root -g root -m 0644 "$scratch/lan-environment" /etc/kings-lucky-draw-lan.env

sed "s/127\.0\.0\.1:8097/$bind/" "$source_dir/deploy/$service" >"$scratch/$service"
install -o root -g root -m 0644 "$scratch/$service" "/etc/systemd/system/$service"
systemctl daemon-reload
systemctl enable "$service"
systemctl restart "$service"

# An unauthenticated response confirms Gunicorn loaded the application and its SQLite schema.
wait_for_page() {
    local expected=$1 status
    shift
    for (( attempt = 0; attempt < 20; attempt++ )); do
        status=$(curl --noproxy '*' --max-time 2 --silent --output /dev/null --write-out '%{http_code}' "$@") || status=''
        [[ $status == "$expected" ]] && return 0
        sleep 1
    done
    return 1
}
wait_for_page 303 "http://$probe_host:$port/admin" &&
    wait_for_page 200 "http://$probe_host:$port/login" &&
    wait_for_page 200 "http://$probe_host:$port/winners" || {
    echo 'Application did not start. Run sudo journalctl -u kings-lucky-draw -n 50.' >&2
    exit 1
}

if $existing_proxy; then
    printf '\nLucky Draw is listening on %s.\nCredentials file: %s\n' "$bind" "$env_file"
    if $allow_lan_http; then
        printf 'LAN sign-in: http://%s/admin\nWinners: http://%s/winners\n' "$bind" "$bind"
    else
        printf 'Open /admin and /winners on your existing HTTPS domain.\n'
    fi
    exit 0
fi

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

wait_for_page 303 --resolve "$domain:443:127.0.0.1" "https://$domain/admin" &&
    wait_for_page 200 --resolve "$domain:443:127.0.0.1" "https://$domain/login" &&
    wait_for_page 200 --resolve "$domain:443:127.0.0.1" "https://$domain/winners" || {
    echo 'HTTPS login check failed. Check Nginx, the certificate and the service logs.' >&2
    exit 1
}

printf '\nAdmin:   https://%s/admin\nWinners: https://%s/winners\nCredentials file: %s\n' "$domain" "$domain" "$env_file"
