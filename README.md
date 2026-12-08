# JiaGuWen 服务器运维脚本

甲骨文云（OCI）实例的两套运维脚本：一套自适应保活，一套实例初始化优化。均在 Ubuntu 24.04 / 2C12G A1 实例上实测。

| 目录 / 文件 | 作用 |
|---|---|
| `oci-keepalive/` | 自适应保活：按实际负载动态补 CPU 和内存，避免 Oracle 闲置回收 |
| `oci-optimize.sh` | 实例优化：root 密码登录、BBR、放行所有端口 |

## 一、保活：oci-keepalive

### 为什么要它

Oracle Always Free 实例的回收判据是 7 天内 **CPU p95、内存、网络任一项低于 20%**。原版 `spiritLHLS/Oracle-server-keep-alive-script` 是静态烧固定 CPU 配额，业务忙时还在抢资源。这套改成按需补：只补缺口，业务一忙就让路。

### 控制逻辑

```
外部占用 < 25%   -> 开始占用，补到 30%
外部占用 >= 40%  -> 释放全部占用
25% ~ 40%        -> 保持当前状态，不动作
```

判定值都是**扣除自身占用后的外部负载**，否则自己补的负载会把自己顶过释放线，形成"开→关→开"锯齿。

- **CPU**：起 `nproc` 个占空比燃烧子进程（绕开 Python GIL）。每轮从 `/proc/stat` 算总忙时，扣掉子进程自身的 utime+stime，按 `(30% - 外部负载) × 核数` 补差额。
- **内存**：按 64MB 一块 `bytearray` 分配并逐页触碰，补到总占用 30%（留 0.5 死区，实际 29.5%），外部占用到 40% 整块释放。释放后冷却 60 秒，防抖。默认最多占物理内存 50%。

### 安装

```bash
# 前提：root、python3
./install.sh both                       # 安装并启用：CPU + 内存
./install.sh cpu                        # 只保 CPU
./install.sh mem                        # 只保内存
./install.sh both --purge-old           # 顺带删除原 spiritLHLS 那套文件
```

安装会写入：

- `/usr/local/bin/oci-alive.py`
- `/etc/systemd/system/oci-alive.service`
- `/etc/oci-alive/env`

并自动 `disable --now` 旧的 `cpu-limit.service`、`memory-limit.service`、`bandwidth_occupier.*`。

### 配置

全部在 `/etc/oci-alive/env`：

| 变量 | 默认 | 含义 |
|---|---|---|
| `ALIVE_MODE` | `both` | `cpu` / `mem` / `both` |
| `ALIVE_START` | `25` | 低于此值开始占用 |
| `ALIVE_TARGET` | `30` | 补到的目标占用率 |
| `ALIVE_STOP` | `40` | 达到此值释放全部占用 |
| `ALIVE_INTERVAL` | `5` | 采样间隔（秒） |
| `ALIVE_MEM_STEP_MB` | `64` | 内存分配块大小 |
| `ALIVE_MEM_CAP_PCT` | `50` | 自身最多占物理内存比例 |
| `ALIVE_COOLDOWN` | `60` | 释放后冷却秒数 |
| `ALIVE_MEM_DEADBAND` | `0.5` | 内存增长死区（百分点） |

改完 `systemctl restart oci-alive`。

### 运维与验证

```bash
systemctl status oci-alive --no-pager
journalctl -u oci-alive -f                      # 每分钟一行全量状态，状态切换立即打印
python3 /usr/local/bin/oci-alive.py --status    # 一次性读数
python3 /usr/local/bin/oci-alive.py --selftest  # 状态机模拟，不占资源
```

日志关键字：`cpu 总=.. 外部=.. 状态=开/关`、`mem 总=.. 外部=.. 已持有=..MB 状态=开/关`。

服务自带：`Restart=on-failure` + 10 秒重试、`Nice=10`、`IOSchedulingClass=idle`、`OOMScoreAdjust=200`（真到 OOM 优先牺牲保活，保业务）、`KillMode=mixed`（SIGTERM 时先释放内存再退出）。

### 卸载 / 回退

```bash
./install.sh --uninstall          # 停用并删除
./install.sh --restore-old        # 停用并恢复原 cpu-limit.service（旧文件还在时有效）
```

## 二、优化：oci-optimize.sh

三个功能，可单独或一次全做：

```bash
./oci-optimize.sh all              # 三项全做，root 密码交互输入
./oci-optimize.sh all '密码'        # 密码走参数
ROOT_PASSWORD='密码' ./oci-optimize.sh all   # 密码走环境变量，不进 shell 历史
./oci-optimize.sh root | bbr | ports
```

| 功能 | 做了什么 |
|---|---|
| `root` | `chpasswd` 设 root 密码；写 `/etc/ssh/sshd_config.d/50-root-password.conf`（必须排在 `60-cloudimg-settings.conf` 前，sshd 取第一个值）；`sshd -t` 校验后 reload；打印 `sshd -T` 生效值 |
| `bbr` | 检查内核支持，写 `/etc/sysctl.d/99-bbr.conf`（`fq` + `bbr`），`sysctl -p` 并回读确认 |
| `ports` | 关 ufw/firewalld；iptables/ip6tables 的 INPUT/FORWARD 顶部插 ACCEPT 并把策略改 ACCEPT；`netfilter-persistent save` 持久化 |

`ports` 只处理实例内部防火墙。**OCI 控制台的 VCN 安全列表还要加入站规则**（源 `0.0.0.0/0`、所有协议，或 TCP/UDP 1-65535），这层在实例内部改不了，脚本会提示。

## 三、环境要求

- Ubuntu 24.04（其他 Debian 系应可用，未验证）
- `python3` 3.8+，只用标准库
- root 权限
- 所有文本文件为 LF 换行（仓库已用 `.gitattributes` 固定），CRLF 会导致 shell 脚本报 `$'\r'`、systemd `EnvironmentFile` 变量带 `\r`

## 注意事项

- 保活脚本会实际占用 CPU 和内存，部署前确认实例规格与业务负载匹配。
- `ports` 会移除主机防火墙限制，公网暴露面由使用者自行控制。
- 服务器若装了 1Panel，它会管理 iptables（`1PANEL_BASIC` 链）；`ports` 在 INPUT 顶部插入的 ACCEPT 仍然优先生效，但 1Panel 后续重载规则时可能需要重跑。
