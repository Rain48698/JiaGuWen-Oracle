#!/usr/bin/env bash
# 安装/切换 oci-alive 保活服务
# 用法:
#   ./install.sh cpu               只保 CPU
#   ./install.sh mem               只保内存
#   ./install.sh both              两个都保
#   ./install.sh both --purge-old  安装并彻底删除原 spiritLHLS 那套文件
#   ./install.sh --status
#   ./install.sh --uninstall
#   ./install.sh --restore-old     卸载并尝试恢复原 cpu-limit.service（旧文件还在时有效）
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
BIN=/usr/local/bin/oci-alive.py
UNIT=/etc/systemd/system/oci-alive.service
ENVDIR=/etc/oci-alive
OLD_UNITS="cpu-limit.service memory-limit.service bandwidth_occupier.timer bandwidth_occupier.service"
OLD_BINS="cpu-limit.sh memory-limit.sh bandwidth_occupier.sh oalive-cron-runner.sh"

[ "$(id -u)" -eq 0 ] || { echo "需要 root 运行"; exit 1; }
command -v python3 >/dev/null || { echo "缺 python3"; exit 1; }

stop_old() {
  for u in $OLD_UNITS; do
    systemctl disable --now "$u" >/dev/null 2>&1 || true
  done
}

purge_old() {
  stop_old
  for b in $OLD_BINS; do rm -f "/usr/local/bin/$b"; done
  for u in $OLD_UNITS; do rm -f "/etc/systemd/system/$u"; done
  rm -rf /etc/systemd/system/cpu-limit.service.d
  rm -rf /etc/systemd/system/bandwidth_occupier.timer.d
  rm -rf /etc/systemd/system.control/cpu-limit.service.d
  rm -rf /etc/oalive /var/log/oalive /var/lib/oalive
  rm -rf /tmp/oalive-*
  systemctl daemon-reload
  echo "原 oalive 文件已全部删除"
}

case "${1:-}" in
  --status)
    systemctl --no-pager --lines=0 status oci-alive.service 2>/dev/null | head -5 || echo "未安装"
    python3 "$BIN" --status 2>/dev/null || true
    exit 0
    ;;
  --uninstall|--restore-old)
    systemctl disable --now oci-alive.service >/dev/null 2>&1 || true
    rm -f "$UNIT" "$BIN"
    rm -rf "$ENVDIR"
    systemctl daemon-reload
    echo "oci-alive 已卸载"
    if [ "${1:-}" = "--restore-old" ]; then
      if [ -f /etc/systemd/system/cpu-limit.service ]; then
        systemctl enable --now cpu-limit.service >/dev/null 2>&1 || true
        echo "已恢复原 cpu-limit.service"
      else
        echo "原 cpu-limit.service 已不存在，无法恢复（用本地 backup/ 手动装回）"
      fi
    fi
    exit 0
    ;;
  cpu|mem|both)
    MODE=$1
    PURGE=${2:-}
    ;;
  *)
    echo "用法: $0 cpu|mem|both [--purge-old] | --status | --uninstall | --restore-old"
    exit 1
    ;;
esac

install -m 0755 "$HERE/oci-alive.py" "$BIN"
install -m 0644 "$HERE/oci-alive.service" "$UNIT"
mkdir -p "$ENVDIR"
if [ -f "$ENVDIR/env" ]; then
  sed -i "s/^ALIVE_MODE=.*/ALIVE_MODE=$MODE/" "$ENVDIR/env"
else
  install -m 0644 "$HERE/env" "$ENVDIR/env"
  sed -i "s/^ALIVE_MODE=.*/ALIVE_MODE=$MODE/" "$ENVDIR/env"
fi

stop_old
systemctl daemon-reload
systemctl enable oci-alive.service >/dev/null
systemctl restart oci-alive.service

[ "$PURGE" = "--purge-old" ] && purge_old

sleep 2
echo "== 已安装，模式: $MODE =="
systemctl --no-pager --lines=8 status oci-alive.service || true
python3 "$BIN" --status || true
