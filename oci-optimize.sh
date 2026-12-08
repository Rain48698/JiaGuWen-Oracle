#!/usr/bin/env bash
# 甲骨文实例优化脚本
# 功能: 1) root 账号密码 SSH 登录  2) 开启 BBR  3) 放行所有端口
#
# 用法:
#   ./oci-optimize.sh all              # 三项全做，root 密码交互输入
#   ./oci-optimize.sh all '密码'       # 三项全做，密码作为参数
#   ROOT_PASSWORD='密码' ./oci-optimize.sh all   # 密码走环境变量（不进 shell 历史）
#   ./oci-optimize.sh root [密码]      # 只开 root 密码登录
#   ./oci-optimize.sh bbr              # 只开 BBR
#   ./oci-optimize.sh ports            # 只放行所有端口（本机防火墙层）
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "需要 root 运行"; exit 1; }

SSHD_DROPIN=/etc/ssh/sshd_config.d/50-root-password.conf
BBR_CONF=/etc/sysctl.d/99-bbr.conf

log() { printf '\n==> %s\n' "$*"; }

# ---------------- 1. root 密码登录 ----------------
enable_root_login() {
  local pass="${1:-${ROOT_PASSWORD:-}}"
  if [ -z "$pass" ]; then
    read -r -s -p "设置 root 密码: " pass; echo
    read -r -s -p "再输一次: " pass2; echo
    [ "$pass" = "$pass2" ] || { echo "两次不一致"; exit 1; }
  fi
  [ -n "$pass" ] || { echo "密码不能为空"; exit 1; }

  log "设置 root 密码"
  printf 'root:%s\n' "$pass" | chpasswd
  passwd -S root | awk '{print "root 密码状态:", $2}'

  log "写入 SSHD drop-in: $SSHD_DROPIN"
  # 必须排在 60-cloudimg-settings.conf 之前，sshd 取第一个出现的值
  cat > "$SSHD_DROPIN" <<'EOF'
PermitRootLogin yes
PasswordAuthentication yes
KbdInteractiveAuthentication yes
EOF
  chmod 644 "$SSHD_DROPIN"

  sshd -t || { echo "sshd 配置校验失败"; exit 1; }
  systemctl reload ssh 2>/dev/null || systemctl restart ssh

  log "生效值"
  sshd -T | grep -Ei '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication)'
  echo "注意: drop-in 里任何文件名排序在 50- 之前且写了 PasswordAuthentication no 的，会覆盖本文件。"
}

# ---------------- 2. BBR ----------------
enable_bbr() {
  log "检查内核 BBR 支持"
  modprobe tcp_bbr 2>/dev/null || true
  if ! sysctl -n net.ipv4.tcp_available_congestion_control | grep -qw bbr; then
    echo "当前内核不支持 BBR，跳过"
    return 1
  fi

  log "写入 $BBR_CONF"
  cat > "$BBR_CONF" <<'EOF'
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
EOF
  chmod 644 "$BBR_CONF"
  sysctl -q -p "$BBR_CONF"

  log "生效值"
  echo "qdisc           = $(sysctl -n net.core.default_qdisc)"
  echo "congestion      = $(sysctl -n net.ipv4.tcp_congestion_control)"
}

# ---------------- 3. 放行所有端口 ----------------
open_all_ports() {
  log "关闭 ufw / firewalld（如果存在）"
  if command -v ufw >/dev/null 2>&1; then ufw --force disable >/dev/null 2>&1 || true; fi
  if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
    firewall-cmd --set-default-zone=trusted >/dev/null 2>&1 || true
    firewall-cmd --reload >/dev/null 2>&1 || true
  fi

  log "iptables: INPUT/FORWARD 策略 ACCEPT + 顶部插 ACCEPT"
  iptables -C INPUT -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -j ACCEPT
  iptables -C FORWARD -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -j ACCEPT
  iptables -P INPUT ACCEPT
  iptables -P FORWARD ACCEPT
  iptables -P OUTPUT ACCEPT

  if command -v ip6tables >/dev/null 2>&1; then
    ip6tables -C INPUT -j ACCEPT 2>/dev/null || ip6tables -I INPUT 1 -j ACCEPT
    ip6tables -C FORWARD -j ACCEPT 2>/dev/null || ip6tables -I FORWARD 1 -j ACCEPT
    ip6tables -P INPUT ACCEPT
    ip6tables -P FORWARD ACCEPT
    ip6tables -P OUTPUT ACCEPT
  fi

  log "持久化"
  if command -v netfilter-persistent >/dev/null 2>&1; then
    netfilter-persistent save >/dev/null 2>&1 || true
  elif [ -d /etc/iptables ]; then
    iptables-save > /etc/iptables/rules.v4
    command -v ip6tables-save >/dev/null 2>&1 && ip6tables-save > /etc/iptables/rules.v6 || true
  fi

  log "当前策略"
  iptables -S | head -5
  echo
  echo "本机防火墙已全放行。云端还有一层必须手动配："
  echo "OCI 控制台 -> 网络 -> VCN -> 安全列表 -> 添加入站规则"
  echo "  源 0.0.0.0/0，IP 协议 所有协议（或分别加 TCP/UDP 1-65535）"
  echo "否则实例层面的端口仍然不通。"
}

case "${1:-}" in
  all)
    enable_root_login "${2:-}"
    enable_bbr || true
    open_all_ports
    ;;
  root)  enable_root_login "${2:-}" ;;
  bbr)   enable_bbr ;;
  ports) open_all_ports ;;
  *)
    echo "用法: $0 all [密码] | root [密码] | bbr | ports"
    exit 1
    ;;
esac

log "完成"
