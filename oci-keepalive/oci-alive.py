#!/usr/bin/env python3
"""OCI 实例保活：自适应 CPU / 内存占用（三模式）

模式:
    --mode cpu    只保 CPU
    --mode mem    只保内存
    --mode both   两个都保（默认）

滞回控制（两个资源各自独立判断）:
    关闭状态：占用率 < START(默认25%)  -> 开始占用，把总占用拉到 START 附近
    开启状态：占用率 >= STOP(默认30%)  -> 释放全部占用，回到关闭状态
    介于 25%~30% 之间：保持当前状态不变，避免来回抖动

实现要点:
    CPU 用独立子进程做占空比燃烧（绕开 Python GIL），统计时扣除这些子进程自身的
    CPU 时间，用"外部负载"算需要补多少，避免自己的负载把自己顶过 STOP 造成振荡。
    内存用分块 bytearray 持有并逐页触碰，每块默认 64MB，涨到 START 即停；超过 STOP
    立即整块释放，并带冷却时间防止反复分配/释放。

依赖: Python 3.8+，仅用标准库，读取 /proc/stat 与 /proc/meminfo。
"""

import argparse
import gc
import multiprocessing as mp
import os
import signal
import sys
import time

try:  # Windows 上只为跑 --selftest，正式运行在 Linux
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

DEFAULT_START = 25.0
DEFAULT_TARGET = 30.0
DEFAULT_STOP = 40.0
DEFAULT_INTERVAL = 5.0
DEFAULT_MEM_STEP_MB = 64
DEFAULT_MEM_CAP_PCT = 50.0
DEFAULT_COOLDOWN = 60.0
DEFAULT_MEM_DEADBAND = 0.5
LOCK_PATH = "/run/oci-alive.lock"


# ---------------- 采样 ----------------

def read_cpu_ticks():
    """返回 (total_ticks, idle_ticks)，含 iowait 计入 idle。"""
    with open("/proc/stat", "r") as fh:
        parts = fh.readline().split()
    vals = [int(x) for x in parts[1:9]]
    idle = vals[3] + vals[4]
    return sum(vals), idle


def read_meminfo():
    """返回 (total_mb, used_pct)；used 用 MemTotal - MemAvailable。"""
    total_kb = avail_kb = 0
    with open("/proc/meminfo", "r") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    if total_kb <= 0:
        raise RuntimeError("读不到 MemTotal")
    used_pct = 100.0 * (total_kb - avail_kb) / total_kb
    return total_kb / 1024.0, used_pct


def own_ticks(pids):
    """这几个子进程累计消耗的 CPU ticks（utime+stime）。"""
    total = 0
    for pid in pids:
        try:
            with open("/proc/%d/stat" % pid, "r") as fh:
                raw = fh.read()
        except OSError:
            continue
        # comm 里可能有空格和括号，从最后一个 ')' 之后开始切
        fields = raw[raw.rfind(")") + 2:].split()
        total += int(fields[11]) + int(fields[12])
    return total


# ---------------- 控制逻辑 ----------------

def decide(state_on, value, start, stop):
    """滞回状态机：返回新的 state_on。"""
    if state_on:
        return value < stop
    return value < start


def cpu_worker(duty, stop_event):
    """占空比燃烧进程。duty 为 0~1，代表单核占用比例。"""
    cycle = 0.10
    while not stop_event.is_set():
        d = duty.value
        if d <= 0.001:
            time.sleep(cycle)
            continue
        busy = min(cycle, cycle * d)
        begin = time.monotonic()
        while time.monotonic() - begin < busy:
            pass
        rest = cycle - busy
        if rest > 0:
            time.sleep(rest)


def alloc_chunk(mb):
    """分配一块内存并逐页触碰，保证计入 RSS 而不是 lazy 零页。"""
    size = int(mb * 1024 * 1024)
    buf = bytearray(size)
    for offset in range(0, size, 4096):
        buf[offset] = 1
    return buf


def log(msg, log_file=None):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    if log_file:
        try:
            if os.path.exists(log_file) and os.path.getsize(log_file) > 131072:
                os.replace(log_file, log_file + ".1")
            with open(log_file, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# ---------------- 主程序 ----------------

def acquire_lock():
    if fcntl is None:
        return None
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("已有 oci-alive 在运行，退出", file=sys.stderr)
        sys.exit(0)
    return fd


def run_status(mode):
    total_mb, used = read_meminfo()
    t1, i1 = read_cpu_ticks()
    time.sleep(1.0)
    t2, i2 = read_cpu_ticks()
    dt = max(1, t2 - t1)
    cpu_pct = 100.0 * (dt - (i2 - i1)) / dt
    cores = os.cpu_count() or 1
    print("mode=%s  cpu=%.1f%%  mem=%.1f%% (%.1f/%.0f MB)  cores=%d"
          % (mode, cpu_pct, used, total_mb * used / 100.0, total_mb, cores))


def ensure_workers(workers, duties, stop_event):
    """子进程意外退出时原地重建，保持燃烧能力。"""
    for idx, proc in enumerate(workers):
        if proc.is_alive():
            continue
        new = mp.Process(target=cpu_worker, args=(duties[idx], stop_event), daemon=True)
        new.start()
        workers[idx] = new


def log_tick(log_file, tick, msg, force):
    """默认每 12 轮（约1分钟）打一次全量状态，状态切换时立即打。"""
    if force or tick % 12 == 0:
        log(msg, log_file)


def main():
    ap = argparse.ArgumentParser(description="OCI 自适应保活")
    ap.add_argument("--mode", choices=("cpu", "mem", "both"),
                    default=os.environ.get("ALIVE_MODE", "both"))
    ap.add_argument("--start", type=float, default=float(os.environ.get("ALIVE_START", DEFAULT_START)))
    ap.add_argument("--target", type=float, default=float(os.environ.get("ALIVE_TARGET", DEFAULT_TARGET)),
                    help="触发后补到的目标占用率")
    ap.add_argument("--stop", type=float, default=float(os.environ.get("ALIVE_STOP", DEFAULT_STOP)))
    ap.add_argument("--interval", type=float, default=float(os.environ.get("ALIVE_INTERVAL", DEFAULT_INTERVAL)))
    ap.add_argument("--mem-step", type=int, default=int(os.environ.get("ALIVE_MEM_STEP_MB", DEFAULT_MEM_STEP_MB)))
    ap.add_argument("--mem-cap-pct", type=float, default=float(os.environ.get("ALIVE_MEM_CAP_PCT", DEFAULT_MEM_CAP_PCT)))
    ap.add_argument("--cooldown", type=float, default=float(os.environ.get("ALIVE_COOLDOWN", DEFAULT_COOLDOWN)))
    ap.add_argument("--mem-deadband", type=float,
                    default=float(os.environ.get("ALIVE_MEM_DEADBAND", DEFAULT_MEM_DEADBAND)),
                    help="内存增长死区（百分点），防止 MemAvailable 抖动导致冲过 STOP")
    ap.add_argument("--log", default=os.environ.get("ALIVE_LOG", ""))
    ap.add_argument("--status", action="store_true", help="打印一次当前占用后退出")
    ap.add_argument("--selftest", action="store_true", help="跑状态机模拟，不占用资源")
    args = ap.parse_args()

    if args.start >= args.stop:
        ap.error("--start 必须小于 --stop")
    if args.start <= 0 or args.stop > 100:
        ap.error("阈值要在 0~100 之间")
    if not (args.start <= args.target < args.stop):
        ap.error("--target 必须在 start 和 stop 之间")

    if args.selftest:
        seq = [10, 24, 26, 35, 41, 38, 20, 45, 27, 15, 25.5, 40]
        state = False
        for v in seq:
            new = decide(state, v, args.start, args.stop)
            flag = "ON " if new else "OFF"
            chg = " <- 切换" if new != state else ""
            print("占用=%5.1f%%  %s%s" % (v, flag, chg))
            state = new
        return 0

    if args.status:
        run_status(args.mode)
        return 0

    log_file = args.log or None
    lock_fd = acquire_lock()  # noqa: F841 进程退出前一直持有
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    cores = os.cpu_count() or 1
    total_mb, _ = read_meminfo()
    cap_mb = int(total_mb * args.mem_cap_pct / 100.0)

    # ---- CPU worker 池：每个 worker 最多贡献 1 核 ----
    stop_event = None
    workers = []
    duties = []
    if args.mode in ("cpu", "both"):
        stop_event = mp.Event()
        for _ in range(cores):
            duty = mp.Value("d", 0.0)
            proc = mp.Process(target=cpu_worker, args=(duty, stop_event), daemon=True)
            proc.start()
            workers.append(proc)
            duties.append(duty)

    # ---- 状态 ----
    cpu_on = False
    mem_on = False
    mem_chunks = []
    held_mb = 0
    last_mem_release = -1e9
    cooldown_noted = False

    prev_total, prev_idle = read_cpu_ticks()
    prev_own = own_ticks([p.pid for p in workers])

    mode_text = {"cpu": "只保CPU", "mem": "只保内存", "both": "CPU+内存"}[args.mode]
    log("启动: 模式=%s 触发=%.0f%% 补到=%.0f%% 释放=%.0f%% 间隔=%.0fs 核心=%d 内存上限=%dMB"
        % (mode_text, args.start, args.target, args.stop, args.interval, cores, cap_mb), log_file)

    def shutdown(signum, _frame):
        log("收到信号 %d，释放资源退出" % signum, log_file)
        if stop_event is not None:
            stop_event.set()
        for proc in workers:
            proc.join(timeout=2)
        mem_chunks.clear()
        gc.collect()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    tick = 0

    while True:
        time.sleep(args.interval)
        tick += 1

        # ---- CPU 采样 ----
        if args.mode in ("cpu", "both"):
            ensure_workers(workers, duties, stop_event)
            total, idle = read_cpu_ticks()
            own = own_ticks([p.pid for p in workers])
            d_total = total - prev_total
            d_idle = idle - prev_idle
            d_own = own - prev_own
            prev_total, prev_idle, prev_own = total, idle, own
            if d_total > 0:
                busy = max(0, d_total - d_idle)
                total_pct = 100.0 * busy / d_total
                ext_ticks = max(0, busy - max(0, d_own))
                ext_pct = 100.0 * ext_ticks / d_total

                was_cpu_on = cpu_on
                # 用外部负载判定：自己烧的负载不算"业务占用"，否则会自己把自己顶过 STOP
                cpu_on = decide(cpu_on, ext_pct, args.start, args.stop)

                if cpu_on:
                    extra_cores = max(0.0, min(float(cores), (args.target - ext_pct) / 100.0 * cores))
                else:
                    extra_cores = 0.0

                full = int(extra_cores)
                frac = extra_cores - full
                for idx, duty in enumerate(duties):
                    if idx < full:
                        duty.value = 1.0
                    elif idx == full:
                        duty.value = frac
                    else:
                        duty.value = 0.0

                log_tick(log_file, tick,
                         "cpu 总=%5.1f%% 外部=%5.1f%% 占比目标=%.2f核 状态=%s"
                         % (total_pct, ext_pct, extra_cores, "开" if cpu_on else "关"),
                         cpu_on != was_cpu_on)

        # ---- 内存采样与控制 ----
        if args.mode in ("mem", "both"):
            _, used_pct = read_meminfo()
            total_mb_now = total_mb
            held_pct = 100.0 * held_mb / total_mb_now if total_mb_now > 0 else 0.0
            other_pct = max(0.0, used_pct - held_pct)  # 扣掉自己持有的部分
            was_on = mem_on
            mem_on = decide(mem_on, other_pct, args.start, args.stop)

            if was_on and not mem_on:
                held_mb = 0
                mem_chunks.clear()
                gc.collect()
                last_mem_release = time.monotonic()
                cooldown_noted = False
                log("mem 外部=%.1f%%，释放全部占用" % other_pct, log_file)
            elif not was_on and mem_on and (time.monotonic() - last_mem_release) < args.cooldown:
                mem_on = False
                if not cooldown_noted:
                    log("mem 处于冷却期（%.0f秒），暂不重新占用" % args.cooldown, log_file)
                    cooldown_noted = True

            if mem_on:
                # 增长目标看"总占用"：补到 target 附近就收手；状态判定才用外部负载
                stop_grow = max(args.start, args.target - args.mem_deadband)
                while used_pct < stop_grow and (held_mb + args.mem_step) <= cap_mb:
                    try:
                        mem_chunks.append(alloc_chunk(args.mem_step))
                    except MemoryError:
                        log("mem 分配失败，停止增长（已持有 %dMB）" % held_mb, log_file)
                        break
                    held_mb += args.mem_step
                    held_pct = 100.0 * held_mb / total_mb_now
                    prev_used = used_pct
                    _, used_pct = read_meminfo()
                    other_pct = max(0.0, used_pct - held_pct)
                    # 防御性兜底：加了内存但总占用几乎没涨，说明读数被缓存干扰，别继续硬加
                    if used_pct < prev_used + 0.2:
                        log("mem 总占用读数未随分配上涨，本轮停止增长（已持有 %dMB）" % held_mb, log_file)
                        break

            log_tick(log_file, tick,
                     "mem 总=%5.1f%% 外部=%5.1f%% 已持有=%4dMB 状态=%s"
                     % (used_pct, other_pct, held_mb, "开" if mem_on else "关"),
                     mem_on != was_on)


if __name__ == "__main__":
    sys.exit(main())
