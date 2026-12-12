#!/usr/bin/env bash
# Bag Radar — every update. Run on the server:
#
#   cd <project folder> && bash deploy/deploy.sh            pull the latest code, rebuild, restart, check
#   bash deploy/deploy.sh --no-pull                         same, with the code as it is now (e.g. after
#                                                           `git checkout <older version>` to go back)
#
# Each step prints what it does; if the site does not come back, it prints the program's last log lines.
set -euo pipefail
cd "$(dirname "$0")/.."
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"
DC="$DOCKER compose"
export COMPOSE_BAKE=false            # plain builder (no "buildx isn't installed" warning)
[ -f .env ] || { echo "找不到 .env，停止。"; exit 1; }

if [ "${1:-}" != "--no-pull" ]; then
    say "1/4 拉取最新代码"
    git pull --ff-only
fi
echo "版本：$(git log -1 --format='%h %ad %s' --date=format:'%Y-%m-%d %H:%M')"

say "2/4 构建"
$DC build

if ss -ltnp 2>/dev/null | grep -q ':5001 ' && ! $DC ps --status running 2>/dev/null | grep -q web; then
    echo "5001 端口被别的程序占着（很可能是旧的 start_debug.py）。先运行 bash deploy/setup-server.sh 完成切换。"
    exit 1
fi

say "3/4 启动"
# data/: files kept on the server (appointment photos…). The program in the container runs as uid 1000.
mkdir -p data
[ "$(stat -c %u data)" = "1000" ] || sudo chown -R 1000:1000 data
$DC up -d --remove-orphans

say "4/4 检查网站"
for _ in $(seq 1 45); do
    if curl -fs -o /dev/null --max-time 5 http://127.0.0.1:5001/login 2>/dev/null; then
        echo "网站正常 ✓"
        $DC ps
        $DOCKER image prune -f >/dev/null 2>&1 || true      # drop old builds (disk space)
        exit 0
    fi
    sleep 2
done

echo "网站 90 秒内没有正常启动。最近的日志："
$DC logs --tail 80 web || true
echo
echo "退回上一个版本：git log --oneline -5 找到上一版，git checkout <版本号> && bash deploy/deploy.sh --no-pull"
exit 1
