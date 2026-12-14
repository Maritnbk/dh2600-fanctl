"""温度采集 —— 只读 hwmon 目录（coretemp / drivetemp / nvme / acpitz）。

挂载方式有两种，代码都支持：

1. 推荐：只挂 `/sys:/host/sys:ro`。此时 `/host/sys/class/hwmon/hwmonN`
   的相对符号链接能正常解析，采集是纯 glob + 读文件，微秒级。
2. 旧方式：分别挂 `/sys/class/hwmon` 和 `/sys/devices`。链接在容器内
   无法解析（`os.path.isdir()` 为 False），退化到在 devices 树里深搜。
"""

from __future__ import annotations

import glob
import os
import re
import time

# hwmon 目录扫描结果缓存：key -> (过期时刻, tuple[dir, ...])
_CACHE: dict[tuple, tuple[float, tuple]] = {}

# 缓存时长（秒）。兜底分支要遍历数千目录（实测 ~0.1s/tick），不能每 tick 都扫；
# 但也不能永久缓存 —— 模块可能晚于容器加载，或运行中 modprobe。
# 正结果 5 分钟重扫一次（开销 0.1s/300s，可忽略），空结果 1 分钟重扫。
POSITIVE_TTL = 300.0
NEGATIVE_TTL = 60.0


def _read_int(path: str):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def hwmon_roots(hwmon_root: str = "/host/hwmon") -> list[str]:
    """返回候选 hwmon 目录，按优先级排列。

    `hwmon_root` 保持向后兼容（旧 compose 挂的是 /host/hwmon）；
    同时总是尝试 `<挂载前缀>/sys/class/hwmon`：只挂一个 /sys 时，
    符号链接能解析，不必再走 os.walk 兜底。
    """
    root = hwmon_root.rstrip("/")
    parent = os.path.dirname(root)  # /host
    candidates = [root, os.path.join(parent, "sys", "class", "hwmon")]
    seen: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.append(c)
    return seen


def read_temps(hwmon_root: str = "/host/hwmon") -> dict:
    """返回各温度（摄氏度，整数）与最大值。

    {
      "cpu": int|None,      # coretemp 各核最大
      "cpu_cores": [...],
      "hdd": int|None,      # drivetemp 各盘最大（系统风扇的主温度源）
      "hdd_all": [...],
      "nvme": int|None,     # 所有 nvme 传感器最大
      "nvme_all": [...],
      "chipset": int|None,  # acpitz
      "sys_max": int|None,  # 系统风扇用的温度 = max(hdd, nvme, chipset)，绝不含 CPU
      "max": int|None,      # 以上全部最大
    }
    """
    cpu_cores: list[int] = []
    nvme: list[int] = []
    hdd: list[int] = []
    chipset = None

    for hw in _iter_hwmon_dirs(hwmon_root):
        name_path = os.path.join(hw, "name")
        try:
            with open(name_path) as f:
                name = f.read().strip()
        except OSError:
            continue

        for tpath in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            milli = _read_int(tpath)
            if milli is None:
                continue
            celsius = round(milli / 1000)

            if name == "coretemp":
                cpu_cores.append(celsius)
            elif name in ("drivetemp", "sata_hdd"):
                # SATA 机械盘/SSD。UGOS 的 hdd_temp_* 曲线本来就是针对它调的，
                # 系统风扇必须以它为主温度源，否则硬盘过热时风扇不会提速。
                hdd.append(celsius)
            elif name == "nvme":
                nvme.append(celsius)
            elif name in ("acpitz", "k10temp", "zenpower"):
                chipset = celsius if chipset is None else max(chipset, celsius)

    cpu = max(cpu_cores) if cpu_cores else None
    nvme_max = max(nvme) if nvme else None
    hdd_max = max(hdd) if hdd else None

    # 系统风扇的温度源：硬盘 > NVMe > 芯片组，**绝不含 CPU**
    # （CPU 有自己那一路风扇和更高的阈值）。三者都读不到时 sys_max 为 None，
    # 由 Controller 判定为故障并停手 —— 不要退回用 max（含 CPU）顶替。
    sys_candidates = [v for v in (hdd_max, nvme_max, chipset) if v is not None]
    sys_max = max(sys_candidates) if sys_candidates else None

    candidates = [v for v in (cpu, hdd_max, nvme_max, chipset) if v is not None]
    return {
        "cpu": cpu,
        "cpu_cores": cpu_cores,
        "hdd": hdd_max,
        "hdd_all": hdd,
        "nvme": nvme_max,
        "nvme_all": nvme,
        "chipset": chipset,
        "sys_max": sys_max,
        "max": max(candidates) if candidates else None,
    }


def _iter_hwmon_dirs(hwmon_root: str):
    """遍历 hwmon 目录。

    /sys/class/hwmon 下是相对符号链接（如 hwmon3 -> ../../devices/...），
    若只挂载了 /sys/class/hwmon，链接在容器内无法解析。此时依次尝试：

    1. `<前缀>/sys/class/hwmon`（只挂 /sys 时链接可解析）；
    2. 在 devices 树里按目录名深搜（旧挂载方式的兜底）。

    结果按 (候选根, devices 根) 缓存：hwmon 拓扑只在加载/卸载模块时
    变化，而兜底分支要遍历数千个目录，每个 tick 都走一遍纯属浪费。
    """
    roots = hwmon_roots(hwmon_root)
    # devices 根跟随挂载前缀推导（/host/sys -> /host/sys/devices；
    # 旧式 /host/hwmon -> /host/devices），测试与自定义挂载点都不用改代码。
    alts = []
    for r in roots:
        parent = os.path.dirname(r.rstrip("/"))
        for alt in (os.path.join(parent, "devices"), os.path.join(parent, "sys", "devices")):
            if alt not in alts:
                alts.append(alt)

    key = (tuple(roots), tuple(os.path.isdir(a) for a in alts))
    cached = _CACHE.get(key)
    if cached is not None and time.monotonic() < cached[0]:
        return list(cached[1])

    dirs = []
    for root in roots:
        for hw in sorted(glob.glob(os.path.join(root, "hwmon*"))):
            if os.path.isdir(hw) and os.path.exists(os.path.join(hw, "name")):
                dirs.append(hw)
        if dirs:
            break

    if not dirs:
        dirs = _search_devices(alts)

    # 找到结果缓存 POSITIVE_TTL 秒（hwmon 拓扑只在模块加载/卸载时变化，
    # 但运行中 modprobe drivetemp 也要能被发现）；空结果缓存更短。
    ttl = POSITIVE_TTL if dirs else NEGATIVE_TTL
    _CACHE[key] = (time.monotonic() + ttl, tuple(dirs))
    return list(dirs)


def _search_devices(alts: list[str]) -> list[str]:
    """在 devices 树里按目录名找 hwmon 目录（旧挂载方式的兜底）。"""
    for alt in alts:
        if not os.path.isdir(alt):
            continue
        # 兜底：直接在 devices 树里找 hwmon 目录
        found = []
        base_depth = alt.rstrip("/").count(os.sep)
        for root, subdirs, files in os.walk(alt):
            if os.path.basename(root).startswith("hwmon") and "name" in files:
                found.append(root)
            # drivetemp 位于 devices/pci.../ata1/host0/target0:0:0/
            # 0:0:0:0/hwmon/hwmonN，相对 devices 根深度为 8（hwmon 目录本身）。
            # 原上限 6 会把它整枝剪掉，导致硬盘温度永远读不到。
            if root.count(os.sep) - base_depth > 10:
                subdirs[:] = []
        if found:
            return sorted(found)
    return []


def invalidate_cache() -> None:
    """模块热插拔后可调用，强制下一次重新扫描。"""
    _CACHE.clear()


def read_ugos_curve(default_dir: str = "/host/default") -> dict:
    """读取 UGOS 的温控曲线参数（只读参考，供 UI 展示/载入）。"""
    path = os.path.join(default_dir, "dh2600.conf")
    out: dict[str, int] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if re.fullmatch(r"-?\d+", v):
                    out[k] = int(v)
    except OSError:
        return {}
    return out
