#!/usr/bin/env bash
# 홈서버에서 실행: 조회 웹(fly.kyabe.me)을 오라클에 올리고 재시작한다. ftd/ 웹 코드를 고친 뒤에 돌린다.
# DB는 bin/publish-db가 따로 보낸다. 터널은 설치만 하고 켜져 있으면 건드리지 않는다.
#   오라클 /opt/ftd (코드, lib/), /var/lib/ftd/ftd.db (사본), /etc/ftd (터널 설정·자격증명)
set -euo pipefail
cd "$(dirname "$0")/.."
tunnel_json=$HOME/.cloudflared/1be4f315-f319-4fd0-aff0-b22a835c1a37.json

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/ftd"
cp ftd/{__init__,adapter,bag,db,flightcheck,history,itinerary,rail,trip,web}.py ftd/{fly,route,web}.html ftd/{bag,rail,trip}.toml "$stage/ftd/"
# 오라클(ARM)에는 pip가 없어서 여기서 그쪽 휠을 받아 보낸다
uv pip install -q --target "$stage/lib" --python-version 3.12 \
    --python-platform aarch64-unknown-linux-gnu --only-binary :all: -r oracle/requirements.txt
cp oracle/{ftd-web.service,ftd-web-tunnel.service,cloudflared.yml} "$stage/"
chmod -R u=rwX,go=rX "$stage"

ssh oracle 'rm -rf ~/.cache/ftd-deploy && mkdir -p ~/.cache/ftd-deploy'
rsync -a "$stage/" oracle:.cache/ftd-deploy/
ssh oracle 'umask 077; cat > ~/.cache/ftd-deploy/tunnel.json' < "$tunnel_json"
ssh oracle 'set -e
  cd ~/.cache/ftd-deploy
  id ftd >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin ftd
  sudo install -d -m 755 /opt/ftd
  sudo install -d -m 755 -o ubuntu -g ubuntu /var/lib/ftd
  sudo rsync -a --delete --chown=root:root ftd lib /opt/ftd/
  sudo install -d -m 750 -o root -g ftd /etc/ftd
  sudo install -m 640 -o root -g ftd cloudflared.yml tunnel.json /etc/ftd/
  sudo install -m 644 ftd-web.service ftd-web-tunnel.service /etc/systemd/system/
  rm -rf ~/.cache/ftd-deploy
  sudo systemctl daemon-reload
  sudo systemctl enable -q ftd-web
  sudo systemctl restart ftd-web
  for _ in $(seq 20); do curl -fs http://127.0.0.1:8077/api/health && exit 0; sleep 1; done
  sudo journalctl -u ftd-web -n 30 --no-pager; exit 1'
echo
