#!/usr/bin/env bash
# Bag Radar — one-time server setup (safe to run again; every step checks first and skips what is done).
#
#   cd <project folder> && bash deploy/setup-server.sh
#
# 1. swap file (the server has 1.6 GB RAM and no swap; building the container needs headroom)
# 2. Docker + docker compose, nginx, certbot (whatever is missing — works on a brand-new Ubuntu server too)
# 3. HTTPS certificate for bagradar.com / www / tools: creates it on a new server, or adds the names
#    that are missing once their DNS points here
# 4. nginx: installs deploy/nginx/bagradar.conf (backs up the old files first; restores them if nginx rejects it)
# 5. switches from the old `python3 start_debug.py` to Docker (asks first)
#
# Nothing here touches MongoDB (Atlas) or .env. Other nginx sites on this server (e.g. auth.bagradar.com)
# are left as they are; only the bagradar / bagrader site files are replaced.
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT_DIR="$(pwd)"
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

[ -f .env ] || { echo "找不到 .env（应在 $PROJECT_DIR/.env）。先放好 .env 再运行。"; exit 1; }

# ------------------------------------------------------------------ 1. swap
say "1/5 交换空间（swap）"
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ]; then
    sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
    echo "已加 2 GB swap"
else
    echo "已有 swap，跳过"
fi

# ------------------------------------------------------------------ 2. Docker
say "2/5 Docker、nginx、certbot"
MISSING=""
sudo docker compose version >/dev/null 2>&1 || MISSING="$MISSING docker.io docker-compose-v2"
command -v nginx >/dev/null 2>&1 || MISSING="$MISSING nginx"
command -v certbot >/dev/null 2>&1 || MISSING="$MISSING certbot python3-certbot-nginx"
if [ -n "$MISSING" ]; then
    # noninteractive + NEEDRESTART_MODE=a: no "Which services should be restarted?" dialog
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
    # shellcheck disable=SC2086
    sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq $MISSING
fi
sudo systemctl enable --now docker nginx >/dev/null 2>&1 || true
sudo docker compose version

# ------------------------------------------------------------------ 3. certificate
say "3/5 HTTPS 证书"
# A name can only be put on the certificate once its DNS points to this server.
THIS_IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null \
           || curl -fsS --max-time 5 https://ifconfig.me 2>/dev/null || true)"   # this server's public IP
CERT_INFO="$(sudo certbot certificates 2>/dev/null | grep -A6 'Certificate Name: bagradar.com$' || true)"
HAVE="$(echo "$CERT_INFO" | sed -n 's/.*Domains: //p')"
WANT=""
for d in bagradar.com www.bagradar.com tools.bagradar.com; do
    ip="$(getent ahostsv4 "$d" | awk 'NR==1{print $1}' || true)"
    if echo " $HAVE " | grep -q " $d "; then
        WANT="$WANT $d"                                   # already on the certificate: keep it
    elif [ -n "$THIS_IP" ] && [ "$ip" = "$THIS_IP" ]; then
        WANT="$WANT $d"                                   # points here: add it
    else
        echo "跳过 $d：还没解析到这台服务器（解析到 ${ip:-无}，本机 ${THIS_IP:-未知}）。DNS 生效后再运行一次本脚本。"
    fi
done
if [ -z "$WANT" ]; then
    echo "没有可以申请证书的域名。先把 bagradar.com 解析到这台服务器，再运行一次本脚本。"
    exit 1
fi
if [ "$(echo $WANT | tr ' ' '\n' | sort | tr '\n' ' ')" = "$(echo $HAVE | tr ' ' '\n' | sort | tr '\n' ' ')" ]; then
    echo "证书已包含：$HAVE"
else
    ARGS=""; for d in $WANT; do ARGS="$ARGS -d $d"; done
    # certonly: certbot only fetches the certificate; it never edits our nginx files.
    # shellcheck disable=SC2086
    sudo certbot certonly --nginx --cert-name bagradar.com --expand --non-interactive --agree-tos \
        --register-unsafely-without-email $ARGS
fi

# ------------------------------------------------------------------ 4. nginx
say "4/5 nginx"
BACKUP="/etc/nginx/le-backup-$(date +%Y%m%d-%H%M%S)"
sudo mkdir -p "$BACKUP"
sudo cp -a /etc/nginx/sites-available /etc/nginx/sites-enabled "$BACKUP"/
sudo cp deploy/nginx/bagradar.conf /etc/nginx/sites-available/bagradar
sudo rm -f /etc/nginx/sites-enabled/bagradar /etc/nginx/sites-enabled/bagrader
sudo ln -s /etc/nginx/sites-available/bagradar /etc/nginx/sites-enabled/bagradar
if sudo nginx -t; then
    sudo systemctl reload nginx
    echo "nginx 已更新（旧配置备份在 $BACKUP）"
else
    echo "新配置没通过检查，恢复旧配置。"
    sudo rm -rf /etc/nginx/sites-available /etc/nginx/sites-enabled
    sudo cp -a "$BACKUP"/sites-available "$BACKUP"/sites-enabled /etc/nginx/
    sudo nginx -t && sudo systemctl reload nginx
    exit 1
fi

# ------------------------------------------------------------------ 5. switch to Docker
say "5/5 切换到 Docker 运行"
OLD_PIDS="$(pgrep -f 'start_debug.py|python3? app.py' || true)"
if sudo docker compose ps --status running 2>/dev/null | grep -q web; then
    echo "已经在用 Docker 运行，跳过。以后更新用：bash deploy/deploy.sh"
    exit 0
fi
if [ -n "$OLD_PIDS" ]; then
    echo "旧的程序正在运行（进程 $OLD_PIDS）。切换时网站会停 1–3 分钟。"
    read -r -p "现在停掉旧程序、改用 Docker？[y/N] " answer
    [ "${answer:-N}" = "y" ] || [ "${answer:-N}" = "Y" ] || { echo "没有切换。准备好后再运行一次本脚本。"; exit 0; }
    COMPOSE_BAKE=false sudo -E docker compose build   # build first, so the site is down only for the restart
    kill $OLD_PIDS || sudo kill $OLD_PIDS
    sleep 3
fi
bash deploy/deploy.sh --no-pull
echo
echo "完成。以后每次更新只要：cd $PROJECT_DIR && bash deploy/deploy.sh"
echo "要退回旧的运行方式：sudo docker compose down && nohup python3 start_debug.py > app.log 2>&1 &"
