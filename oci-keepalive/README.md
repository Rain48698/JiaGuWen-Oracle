# OCI 自适应保活（CPU / 内存 / 两者）

替代原来的 `spiritLHLS/Oracle-server-keep-alive-script` 静态配额方案。原版是"永远烧固定 60% 单核"，
新版按实际占用动态补：低于 25% 才占，补到 30% 左右，达到 40% 就放，把资源让给业务。

## 文件

| 文件 | 说明 |
|---|---|
| `oci-alive.py` | 主脚本，只依赖 Python 3 标准库，读 `/proc/stat`、`/proc/meminfo` |
| `oci-alive.service` | systemd 单元，`Restart=on-failure`，`Nice=10`（不跟业务抢优先级） |
| `env` | `/etc/oci-alive/env`，模式与阈值都在这 |
| `install.sh` | 安装 / 切模式 / 卸载 |
| `backup/` | 服务器上原版 12 个文件的完整副本 |

## 三种模式

```bash
sudo ./install.sh cpu     # 只保 CPU
sudo ./install.sh mem     # 只保内存
sudo ./install.sh both    # 两个都保（默认）
sudo ./install.sh both --purge-old   # 顺带彻底删除原 spiritLHLS 那套文件
```

切换模式只需重跑一次，脚本会改写 `/etc/oci-alive/env` 再重启服务，不用手动编辑。

## 控制逻辑

两类资源各自独立跑同一个滞回状态机，判定值都是**扣除自身占用后的外部负载**，
否则自己补的负载会把自己顶过 40%，形成"开→关→开"的锯齿：

```
关闭状态：占用率 < 25%   -> 打开，补到 30% 左右
开启状态：占用率 >= 40%  -> 关闭，释放全部占用
25% ~ 40% 之间          -> 保持当前状态，不动作
```

- **CPU**：起 `nproc` 个占空比燃烧子进程。统计时从总忙时里扣掉子进程自身消耗，用"外部负载"
  判定状态并计算还差多少，避免自己把自己顶过 40% 引发振荡。目标补到 30%，2 核机器即 0.6 核。
- **内存**：判定值用 `总占用 - 自己持有`。按 64MB 一块 `bytearray` 分配并逐页触碰，补到总占用
  30% 附近停；外部占用达到 40% 整块释放。
  增长时留 `ALIVE_MEM_DEADBAND`（默认 0.5 个百分点）余量，实际收在 29.5% 左右，避免
  `MemAvailable` 随页缓存抖动把占用顶到释放线附近。释放后有 60 秒冷却，防止业务内存抖动
  导致反复分配/释放。默认最多占物理内存 50%。

阈值都可改，见 `env` 里的 `ALIVE_START` / `ALIVE_TARGET` / `ALIVE_STOP` / `ALIVE_INTERVAL` /
`ALIVE_MEM_STEP_MB` / `ALIVE_MEM_CAP_PCT` / `ALIVE_COOLDOWN`，改完 `systemctl restart oci-alive`。

## 验证

```bash
systemctl status oci-alive --no-pager
journalctl -u oci-alive -f          # 每轮打印 cpu/mem 占用与开关状态
python3 /usr/local/bin/oci-alive.py --status   # 一次性读数
python3 /usr/local/bin/oci-alive.py --selftest # 状态机模拟，不占资源
```

日志里认这两个关键字：`cpu 总=.. 外部=.. 状态=开/关`、`mem 总=.. 外部=.. 已持有=..MB 状态=开/关`。
Oracle 判闲置看 7 天 CPU p95，稳态保持在 25% 以上就安全。

## 卸载 / 回退

```bash
sudo ./install.sh --uninstall   # 停用并删除新版
sudo ./install.sh --restore-old # 停用新版并重新启用原 cpu-limit.service
```

安装时会自动 `disable --now` 掉旧的 `cpu-limit.service`、`memory-limit.service`、
`bandwidth_occupier.timer/service`。加 `--purge-old` 才会连文件一起删；不加则旧文件保留，
随时能 `--restore-old` 回退。
