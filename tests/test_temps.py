"""温度采集：分组、sys_max 的来源、挂载方式兼容、缓存。"""

from __future__ import annotations

import os

import temps


def test_groups_by_chip_name(hwmon):
    root, _ = hwmon
    t = temps.read_temps(str(root))
    assert t["cpu"] == 45
    assert t["hdd"] == 38
    assert t["nvme"] == 41
    assert t["chipset"] == 32
    assert t["max"] == 45


def test_sys_max_never_includes_cpu(hwmon):
    """CPU 烧到 95℃ 也不能推高系统风扇的温度源。"""
    root, setter = hwmon
    setter("coretemp", 95)
    t = temps.read_temps(str(root))
    assert t["cpu"] == 95
    assert t["max"] == 95
    assert t["sys_max"] == 41  # nvme(41) vs hdd(38) vs chipset(32)


def test_sys_max_prefers_hdd_when_hotter(hwmon):
    root, setter = hwmon
    setter("drivetemp", 52)
    assert temps.read_temps(str(root))["sys_max"] == 52


def test_sys_max_none_when_only_cpu(hwmon):
    """只有 CPU 温度时 sys_max 必须是 None（而不是拿 CPU 顶替）。"""
    root, _ = hwmon
    for d in ("hwmon1", "hwmon2", "hwmon3"):
        (root / d / "name").write_text("other\n")
    t = temps.read_temps(str(root))
    assert t["cpu"] == 45
    assert t["sys_max"] is None
    assert t["max"] == 45


def test_multi_sensor_max(hwmon):
    root, _ = hwmon
    d = root / "hwmon1"
    (d / "temp2_input").write_text("55000\n")
    t = temps.read_temps(str(root))
    assert t["hdd"] == 55
    assert t["hdd_all"] == [38, 55]


def test_ignores_unreadable_and_garbage(hwmon):
    root, _ = hwmon
    (root / "hwmon1" / "temp1_input").write_text("not-a-number\n")
    t = temps.read_temps(str(root))
    assert t["hdd"] is None
    assert t["sys_max"] == 41  # 退到 nvme


def test_empty_root_returns_all_none(tmp_path):
    t = temps.read_temps(str(tmp_path / "nope"))
    assert t == {
        "cpu": None,
        "cpu_cores": [],
        "hdd": None,
        "hdd_all": [],
        "nvme": None,
        "nvme_all": [],
        "chipset": None,
        "sys_max": None,
        "max": None,
    }


def test_dir_cache_avoids_rescan(hwmon, monkeypatch):
    """第二次调用命中缓存，不该再扫描 hwmon 目录。

    注意 read_temps 内部还会对每个 hwmon 目录 glob `temp*_input`，
    那是读温度必需的，不在缓存范围内 —— 只统计目录级扫描。
    """
    root, _ = hwmon
    temps.read_temps(str(root))
    scanned: list[str] = []
    real_glob = temps.glob.glob

    def counting_glob(*a, **kw):
        pattern = str(a[0])
        # 目录级扫描的 pattern 以 hwmon* 结尾，温度文件是 temp*_input
        if pattern.endswith("hwmon*"):
            scanned.append(pattern)
        return real_glob(*a, **kw)

    monkeypatch.setattr(temps.glob, "glob", counting_glob)
    temps.read_temps(str(root))
    assert scanned == []


def test_cache_invalidated(hwmon):
    root, _ = hwmon
    assert temps.read_temps(str(root))["hdd"] == 38
    (root / "hwmon4").mkdir()
    (root / "hwmon4" / "name").write_text("drivetemp\n")
    (root / "hwmon4" / "temp1_input").write_text("61000\n")
    assert temps.read_temps(str(root))["hdd"] == 38  # 仍是缓存
    temps.invalidate_cache()
    assert temps.read_temps(str(root))["hdd"] == 61


def test_sys_mount_preferred_over_legacy(tmp_path):
    """推荐挂载：只挂 /sys，hwmonN 是相对符号链接也能解析。"""
    sysdir = tmp_path / "sys"
    cls = sysdir / "class" / "hwmon"
    cls.mkdir(parents=True)
    dev = sysdir / "devices" / "platform" / "coretemp.0" / "hwmon" / "hwmon0"
    dev.mkdir(parents=True)
    (dev / "name").write_text("coretemp\n")
    (dev / "temp1_input").write_text("51000\n")
    # 相对路径：tmp/sys/class/hwmon/hwmon0 往上两级 = tmp/sys/
    os.symlink("../../devices/platform/coretemp.0/hwmon/hwmon0", cls / "hwmon0")

    t = temps.read_temps(str(tmp_path / "hwmon"))
    assert t["cpu"] == 51


def test_legacy_two_mount_fallback_walks_devices(tmp_path):
    """旧挂载：/host/hwmon 与 /host/devices 分挂，符号链接无法解析 → 深搜兜底。"""
    host = tmp_path
    (host / "hwmon").mkdir()
    deep = host / "devices" / "pci0000" / "ata1" / "host0" / "target0" / "0" / "hwmon" / "hwmon2"
    deep.mkdir(parents=True)
    (deep / "name").write_text("drivetemp\n")
    (deep / "temp1_input").write_text("44000\n")

    t = temps.read_temps(str(host / "hwmon"))
    assert t["hdd"] == 44


def test_ugos_curve_parsing(tmp_path):
    conf = tmp_path / "dh2600.conf"
    conf.write_text(
        "# comment\ncpu_temp_stop=42\nhdd_temp_max = 55\nbogus=abc\nnoequals\nnegative=-3\n"
    )
    out = temps.read_ugos_curve(str(tmp_path))
    assert out == {"cpu_temp_stop": 42, "hdd_temp_max": 55, "negative": -3}


def test_ugos_curve_missing_file(tmp_path):
    assert temps.read_ugos_curve(str(tmp_path)) == {}
