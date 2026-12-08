# Oracle 云实例保活 + 一键优化

> 自适应动态保活：按外部负载补 CPU / 内存，业务优先、按需让路。
> Adaptive keep-alive and one-shot optimizer for Oracle Cloud Always Free instances.

![Platform](https://img.shields.io/badge/platform-Ubuntu%2024.04-E95420?logo=ubuntu&logoColor=white)
![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)
![Shell](https://img.shields.io/badge/shell-bash-4EAA25?logo=gnubash&logoColor=white)
![Oracle Cloud](https://img.shields.io/badge/Oracle%20Cloud-Always%20Free-F80000?logo=oracle&logoColor=white)
![Stars](https://img.shields.io/github/stars/Rain48698/JiaGuWen-Oracle?style=social)

## 为什么需要它

Oracle Always Free 实例的回收判据：**7 天内 CPU p95、内存、网络任一项低于 20%**，就会被判定为闲置并回收。

常见做法是"固定烧掉 60% 单核"，但这样有两个问题：业务忙的时候还在抢 CPU，闲的时候又烧得过头。本项目改成**按需补缺口**——只补到 30%，业务一忙就主动让路。

和原版 `spiritLHLS/Oracle-server-keep-alive-script` 的区别：

| | 原版静态方案 | 本项目 |
|---|---|---|
| 策略 | 固定烧 CPU 配额 | 按外部负载动态补位 |
| 业务忙时 | 照样抢 | 外部占用到 40% 释放全部占用 |
| 内存 | 固定占用 | 分块持有，可整块释放 |
| 判定 | 静态配置 | 滞回 + 死区 + 冷却，防抖动 |
| CPU 统计 | 不区分自身/业务 | 扣掉自身占用，避免自己把自己顶过线 |

## 特性

- **三种模式**：`cpu` / `mem` / `both`，一条命令切换
- **自适应控制**：25% 触发 → 补到 30% → 40% 让路，滞回带避免反复开合
- **自己不算负载**：状态判定扣除自身燃烧/持有，杜绝"开→关→开"锯齿
- **CPU**：`nproc` 个占空比燃烧子进程，绕开 Python GIL；子进程退出自动重建
- **内存**：64MB 分块 `bytearray` 逐页触碰，补到目标即停，超线整块释放
- **防抖**：0.5 个百分点死区、60 秒释放冷却、读数异常自动停止增长
- **systemd 托管**：开机自启、崩溃 10 秒重启、`Nice=10` + idle IO、OOM 优先牺牲自己
- **零依赖**：只读 `/proc`，Python 3.8+ 标准库，无第三方包
- **附赠优化脚本**：root 密码登录、BBR、放行所有端口，一条命令搞定

## 快速开始

```bash
git clone https://github.com/Rain48698/JiaGuWen-Oracle.git
cd JiaGuWen-Oracle

# 保活：CPU + 内存
sudo ./oci-keepalive/install.sh both

# 优化：root 密码登录 + BBR + 放行端口
sudo ROOT_PASSWORD='你的密码' ./oci-optimize.sh all
```

装完看状态：

```bash
systemctl status oci-alive --no-pager
journalctl -u oci-alive -f
python3 /usr/local/bin/oci-alive.py --status
```

## 控制逻辑

```
外部占用 < 25%  ──►  打开，补到 30%
外部占用 ≥ 40%  ──►  关闭，释放全部占用，冷却 60 秒
25% ~ 40%       ──►  保持当前状态，不动作
```

"外部占用" = 总占用 − 自身占用。这个口径是整套逻辑的关键：如果用总占用判定，自己补的负载会把自己顶过 40%，变成 5 秒一开一关的锯齿。

- **CPU**：每轮从 `/proc/stat` 取总忙时，扣掉燃烧子进程的 `utime+stime`，按 `(30% − 外部负载) × 核数` 计算需要补几个核。
- **内存**：判定用 `总占用 − 已持有`，增长看总占用，补到 29.5% 收手；外部到 40% 整块释放。

## 配置

全部在 `/etc/oci-alive/env`，改完 `systemctl restart oci-alive`：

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

## 常用命令

```bash
cd oci-keepalive

sudo ./install.sh cpu      # 只保 CPU
sudo ./install.sh mem      # 只保内存
sudo ./install.sh both     # 两个都保（默认）
sudo ./install.sh --status # 看服务状态 + 当前占用

sudo ./install.sh --uninstall    # 卸载
sudo ./install.sh --restore-old  # 恢复原 cpu-limit.service（旧文件还在时）
```

安装时会自动 `disable --now` 旧的 `cpu-limit.service`、`memory-limit.service`、`bandwidth_occupier.*`；加 `--purge-old` 才连文件一起删。

## 优化脚本

```bash
./oci-optimize.sh all              # 三项全做，root 密码交互输入
./oci-optimize.sh all '密码'        # 密码走参数
ROOT_PASSWORD='密码' ./oci-optimize.sh all   # 密码走环境变量，不进 shell 历史
./oci-optimize.sh root | bbr | ports
```

| 功能 | 做了什么 |
|---|---|
| `root` | 设 root 密码；写 `/etc/ssh/sshd_config.d/50-root-password.conf`（排在 `60-cloudimg-settings.conf` 前）；`sshd -t` 校验后 reload |
| `bbr` | 检查内核支持，写 `/etc/sysctl.d/99-bbr.conf`（`fq` + `bbr`），回读确认 |
| `ports` | 关 ufw/firewalld；iptables/ip6tables 顶部插 ACCEPT 并改策略；持久化 |

`ports` 只管实例内部防火墙。**OCI 控制台的 VCN 安全列表还要加入站规则**（源 `0.0.0.0/0`、所有协议），这层在实例内改不了。

## 实测

2 OCPU / 12 GB，Ubuntu 24.04，`both` 模式稳态：

```
启动日志:  触发=25% 补到=30% 释放=40%
实时:      cpu=29.8%   mem=29.8% (3549/11925 MB)   已持有 1600MB
服务:      enabled / active / NRestarts=0
```

滞回验证：临时压入 2.5 GB 内存，外部占用升到 37.7%，仍未触发释放；继续加压越过 40% 后立刻释放全部 832 MB，冷却 60 秒后按新负载重新补位。

## 目录结构

```
.
├── oci-keepalive/
│   ├── oci-alive.py          # 主脚本（Python 3 标准库）
│   ├── oci-alive.service     # systemd 单元
│   ├── env                   # 模式与阈值
│   ├── install.sh            # 安装 / 切模式 / 卸载
│   └── README.md             # 保活模块详细文档
├── oci-optimize.sh           # 实例优化脚本
└── .gitattributes            # 强制 LF，避免 CRLF 破坏脚本
```

## FAQ

**会占满内存吗？**
不会。自身持有上限是物理内存的 50%（`ALIVE_MEM_CAP_PCT`），且只补到 30% 就停，不会一直涨。

**会影响业务吗？**
CPU 燃烧进程 `Nice=10`、`IOSchedulingClass=idle`，业务忙时优先让路；外部占用到 40% 直接全部释放。内存到 40% 同样释放。

**保活真的能防回收吗？**
Oracle 看 7 天 p95，任一指标 ≥20% 就安全。这套稳态在 30% 左右，余量比 20% 红线大一倍。

**需要装什么依赖？**
只需要 `python3`（3.8+，Ubuntu 自带），无 pip 包、无编译。

**装了 1Panel / 宝塔会冲突吗？**
不会。1Panel 管理 iptables 的 `1PANEL_BASIC` 链，`ports` 在 INPUT 顶部插入的 ACCEPT 仍优先生效；1Panel 重载防火墙后重跑一次 `oci-optimize.sh ports` 即可。

**和青龙面板的保活脚本比呢？**
青龙脚本多是定时 `dd`/`yes` 烧固定时长，不看业务负载；这套是闭环控制，按缺口补、按压力退。

## 环境要求

- Ubuntu 24.04（其他 Debian 系应可用，未验证）
- Python 3.8+，仅标准库
- root 权限
- 文件必须 LF 换行（仓库已用 `.gitattributes` 固定），CRLF 会导致 shell 报 `$'\r'`、systemd `EnvironmentFile` 变量带 `\r`

## 注意

- 保活会实际占用 CPU 和内存，部署前确认实例规格和业务负载匹配。
- `ports` 会移除主机防火墙限制，公网暴露面自行控制。
