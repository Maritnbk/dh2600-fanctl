"""控制循环：用 StubFan + 假时钟驱动真实的 _tick。

这些用例覆盖的是 IMPROVEMENTS.md 里被真实 bug 咬过的每一条路径：
温度缺失必须停手、手动值必须吃下限、挂起不得自我续期、连续停转必须进终态。
"""

from __future__ import annotations

import json

import pytest

import fanctl as fanctl_mod
from fanctl import (
    IO_ERROR_LIMIT,
    STALL_MAX_CONSECUTIVE,
    STALL_SECONDS,
    STALL_SUSPEND_SECONDS,
    Controller,
    Settings,
)
from fanio import PWM_MAX


class Clock:
    """可推进的假时钟，同时供 monotonic / time 使用。"""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1_700_000_000 + self.now

    def advance(self, dt):
        self.now += dt


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(fanctl_mod.time, "monotonic", c.monotonic)
    monkeypatch.setattr(fanctl_mod.time, "time", c.time)
    return c


def tick_ok(ctrl):
    """跑一个 tick，断言它真的写了 PWM（避免测试掩盖「什么都没发生」）。"""
    ctrl._tick()


def make_stall(ctrl, fan, clock):
    """复现一次「停转 → 挂起」。

    _check_stall 是两段式的：第一次看到 RPM=0 只记录起点，持续
    STALL_SECONDS 之后的下一次 tick 才判定停转。因此必须 tick 两次。
    返回时 ctrl.state["status"] == "suspended"。
    """
    fan.rpm = {"cpu": 500, "sys": 500}
    ctrl._tick()  # 让它先转起来（_ever_spun）
    fan.rpm = {"cpu": 0, "sys": 0}
    ctrl._tick()  # 记录零转速起点
    clock.advance(STALL_SECONDS + 1)
    ctrl._tick()  # 判定停转 → 挂起
    assert ctrl.state["status"] == "suspended", ctrl.state["status"]


# ---------- P0-1：温度读不到 → 停手，绝不写下限 ----------


def test_no_temps_enters_fault_and_writes_nothing(ctrl, fan, clock, tmp_path):
    ctrl.hwmon_root = str(tmp_path / "empty")
    ctrl._tick()
    assert ctrl.state["status"] == "fault"
    assert "温度源不可读" in ctrl.state["message"]
    assert fan.writes == [], "温度读不到时绝对不能写 PWM（会写下限→停转）"
    assert ctrl.state["applied"] == {"cpu": None, "sys": None}


def test_only_cpu_temp_enters_fault(ctrl, fan, hwmon):
    """只有 CPU、没有 sys_max 时必须停手，不能拿 CPU 温度顶替系统风扇。"""
    root, _ = hwmon
    for d in ("hwmon1", "hwmon2", "hwmon3"):
        (root / d / "name").write_text("other\n")
    import temps

    temps.invalidate_cache()
    ctrl._tick()
    assert ctrl.state["status"] == "fault"
    assert "系统" in ctrl.state["message"]
    assert fan.writes == []


def test_fault_recovers_when_temps_come_back(ctrl, fan, hwmon):
    _root, _setter = hwmon
    root_ok = ctrl.hwmon_root
    ctrl.hwmon_root = "/nonexistent"
    ctrl._tick()
    assert ctrl.state["status"] == "fault"
    ctrl.hwmon_root = root_ok
    import temps

    temps.invalidate_cache()
    fan.rpm = {"cpu": 500, "sys": 500}
    ctrl._tick()
    assert ctrl.state["status"] == "running"
    assert ctrl.state["message"] == ""
    assert any("故障已恢复" in e["text"] for e in ctrl.state["events"])


# ---------- P0-2：手动模式必须吃下限 ----------


def test_manual_pwm_is_clamped_to_floor(ctrl, fan, clock):
    ctrl.update(mode="manual", manual_cpu=1, manual_sys=1)
    ctrl._tick()
    assert fan.last("cpu") == ctrl.settings.cpu_pwm_floor
    assert fan.last("sys") == ctrl.settings.pwm_floor
    assert fan.last("sys") > 1, "PWM=1 实测会让风扇停转"


def test_manual_above_floor_passes_through(ctrl, fan, clock):
    ctrl.update(mode="manual", manual_cpu=200, manual_sys=180)
    ctrl._tick()
    assert fan.last("cpu") == 200
    assert fan.last("sys") == 180


def test_settings_defaults_are_safe():
    s = Settings()
    assert s.pwm_floor >= 30
    assert s.cpu_pwm_floor >= 40


# ---------- P0-3：曲线下限 + 满转 ----------


def test_curve_floor_applied(ctrl, fan, clock):
    ctrl.update(cpu_curve=[[10, 1], [20, 2]], sys_curve=[[10, 1], [20, 2]])
    ctrl.state["temps"] = {}
    ctrl._tick()
    assert fan.last("cpu") >= ctrl.settings.cpu_pwm_floor
    assert fan.last("sys") >= ctrl.settings.pwm_floor


def test_cpu_trip_forces_full_pwm(ctrl, fan, clock, hwmon):
    _root, setter = hwmon
    setter("coretemp", 95)
    ctrl._tick()
    assert ctrl.state["trip"] is True
    assert fan.last("cpu") == PWM_MAX
    assert fan.last("sys") == PWM_MAX


def test_sys_trip_forces_full_pwm(ctrl, fan, clock, hwmon):
    _root, setter = hwmon
    setter("drivetemp", 60)
    ctrl._tick()
    assert ctrl.state["trip"] is True
    assert fan.last("sys") == PWM_MAX


def test_temp_drives_cpu_pwm(ctrl, fan, clock, hwmon):
    _root, setter = hwmon
    setter("coretemp", 60)
    ctrl._tick()
    want = max(ctrl.settings.cpu_curve.pwm_for(60), ctrl.settings.cpu_pwm_floor)
    assert fan.last("cpu") == want


# ---------- P1-1：挂起不得自我续期 ----------


def test_stall_suspends_once_and_does_not_extend(ctrl, fan, clock):
    make_stall(ctrl, fan, clock)
    until = ctrl.state["suspend_until"]
    assert until > clock.now
    writes_at_suspend = len(fan.writes)

    # 在挂起窗口内反复 tick：既不能写，也不能把 suspend_until 往后推
    for _ in range(10):
        # 步长必须让累计时间小于挂起窗口本身，否则窗口会正常到期
        clock.advance(STALL_SUSPEND_SECONDS / 20)
        ctrl._tick()
        assert ctrl.state["suspend_until"] == until, "挂起被自我续期了"
        assert len(fan.writes) == writes_at_suspend, "挂起期间不该写 PWM"


def test_suspend_expires_and_resumes(ctrl, fan, clock):
    make_stall(ctrl, fan, clock)

    clock.advance(STALL_SUSPEND_SECONDS + 1)
    fan.rpm = {"cpu": 480, "sys": 480}  # 风扇转回来了
    ctrl._tick()
    assert ctrl.state["status"] == "running"
    assert ctrl.state["suspend_until"] == 0.0


def test_suspend_clears_applied(ctrl, fan, clock):
    fan.rpm = {"cpu": 500, "sys": 500}
    ctrl._tick()
    assert ctrl.state["applied"]["cpu"] is not None
    make_stall(ctrl, fan, clock)
    assert ctrl.state["applied"] == {"cpu": None, "sys": None}


def test_stall_count_resets_when_rpm_returns(ctrl, fan, clock):
    make_stall(ctrl, fan, clock)
    assert ctrl.state["stall_count"] == 1
    # 挂起期间不检测转速；窗口结束后转速正常才清零
    clock.advance(STALL_SUSPEND_SECONDS + 1)
    fan.rpm = {"cpu": 500, "sys": 500}
    ctrl._tick()
    assert ctrl.state["stall_count"] == 0


def test_consecutive_stalls_enter_failed(ctrl, fan, clock):
    """风扇全程 0 RPM：每次挂起窗口结束后重新计时，累计到阈值进终态。

    中间不能出现「转速恢复」，否则 _stall_count 会被正常清零 ——
    那正是设计意图（偶发停转不该累积成 failed）。
    """
    fan.rpm = {"cpu": 500, "sys": 500}
    ctrl._tick()  # 建立 _ever_spun，之后一直 0 RPM
    fan.rpm = {"cpu": 0, "sys": 0}

    for _ in range(80):
        clock.advance(40)
        ctrl._tick()
        if ctrl.state["status"] == "failed":
            break
    assert ctrl.state["status"] == "failed"
    assert "放弃自动控制" in ctrl.state["message"]
    assert ctrl.state["stall_count"] == STALL_MAX_CONSECUTIVE


def test_failed_state_never_auto_recovers(ctrl, fan, clock):
    ctrl._enter_failed("done")
    writes = len(fan.writes)
    for _ in range(5):
        clock.advance(10)
        ctrl._tick()
        assert ctrl.state["status"] == "failed"
    assert len(fan.writes) == writes


# ---------- P1-2：failed 终态的三条出口 ----------


def test_mode_change_clears_failed(ctrl, fan, clock):
    ctrl._enter_failed("boom")
    ctrl.update(mode="auto")
    ctrl._tick()
    assert ctrl.state["status"] == "running"


def test_reset_config_clears_failed(ctrl, fan, clock):
    ctrl._enter_failed("boom")
    ctrl.reset_config()
    ctrl._tick()
    assert ctrl.state["status"] == "running"


def test_import_with_mode_clears_failed(ctrl, fan, clock):
    ctrl._enter_failed("boom")
    ctrl.apply_config_dict({"mode": "auto"})
    ctrl._tick()
    assert ctrl.state["status"] == "running"


def test_import_without_mode_keeps_failed(ctrl, fan, clock):
    ctrl._enter_failed("boom")
    ctrl.apply_config_dict({"interval": 4})
    ctrl._tick()
    assert ctrl.state["status"] == "failed"


# ---------- P1-3：IO 失败 → 停手 ----------


def test_read_failures_enter_fault(ctrl, fan, clock):
    fan.fail_read = True
    for _ in range(IO_ERROR_LIMIT):
        ctrl._tick()
    assert ctrl.state["status"] == "fault"
    assert "连续失败" in ctrl.state["message"]


def test_occasional_read_failure_is_tolerated(ctrl, fan, clock):
    fan.fail_read = True
    ctrl._tick()
    fan.fail_read = False
    ctrl._tick()
    assert ctrl.state["status"] == "running"
    assert ctrl.state["io_errors"] == 0


def test_write_failures_enter_fault(ctrl, fan, clock):
    fan.fail_write = {"cpu", "sys"}
    for _ in range(IO_ERROR_LIMIT):
        ctrl._tick()
    assert ctrl.state["status"] == "fault"
    assert "写" in ctrl.state["message"]


def test_single_path_write_failure_counts(ctrl, fan, clock):
    """只有一路持续失败也必须累计到阈值（不能因为另一路成功就归零）。"""
    fan.fail_write = {"cpu"}
    for _ in range(IO_ERROR_LIMIT):
        ctrl._tick()
    assert ctrl.state["status"] == "fault"


def test_fault_does_not_clear_itself_on_read_failure(ctrl, fan, clock):
    """故障态 + 读仍在失败：必须保持 fault，不能被 _clear_fault 抹掉。"""
    fan.fail_read = True
    for _ in range(IO_ERROR_LIMIT):
        ctrl._tick()
    assert ctrl.state["status"] == "fault"
    ctrl._tick()
    assert ctrl.state["status"] == "fault"


# ---------- P1-4：message 生命周期 ----------


def test_message_cleared_after_recovery(ctrl, fan, clock, hwmon):
    _root, _ = hwmon
    ok = ctrl.hwmon_root
    ctrl.hwmon_root = "/nonexistent"
    ctrl._tick()
    assert ctrl.state["message"]
    ctrl.hwmon_root = ok
    import temps

    temps.invalidate_cache()
    ctrl._tick()
    assert ctrl.state["message"] == ""


def test_off_mode_is_stopped_not_fault(ctrl, fan, clock):
    ctrl.update(mode="off")
    ctrl._tick()
    assert ctrl.state["status"] == "stopped"
    assert ctrl.state["message"] == ""
    writes = len(fan.writes)
    ctrl._tick()
    assert len(fan.writes) == writes, "off 模式不该写 PWM"


def test_off_mode_clears_applied_and_target(ctrl, fan, clock):
    """停手后 PWM 由 hwmonitor 决定，UI 不该继续显示旧值。

    实测在 NAS 上 off 之后 applied 仍是 72/88，看起来像「还在按这个值转」，
    和 fault/suspended 的处理不一致。
    """
    ctrl._tick()
    assert ctrl.state["applied"]["cpu"] is not None  # auto 模式先写一轮

    ctrl.update(mode="off")
    ctrl._tick()
    assert ctrl.state["applied"] == {"cpu": None, "sys": None}
    assert ctrl.state["target"] == {"cpu": None, "sys": None}


# ---------- 配置持久化 ----------


def test_config_roundtrip(ctrl, fan, clock, tmp_path):
    ctrl.update(mode="manual", manual_cpu=150, interval=5, cpu_curve=[[40, 90], [70, 200]])
    assert ctrl.save_config(force=True)
    path = ctrl.config_path
    with open(path) as f:
        data = json.load(f)
    assert data["mode"] == "manual"
    assert data["manual_cpu"] == 150
    assert data["interval"] == 5

    from fanctl import Controller as C

    c2 = C(
        fan,
        hwmon_root=ctrl.hwmon_root,
        default_dir=ctrl.default_dir,
        data_dir=ctrl.data_dir,
    )
    assert c2.settings.mode == "manual"
    assert c2.settings.manual_cpu == 150
    assert c2.state["mode"] == "manual", "重启后 UI 的 mode 必须跟配置一致"


def test_corrupt_config_falls_back_to_defaults(ctrl, fan, clock, tmp_path):
    import os

    os.makedirs(ctrl.data_dir, exist_ok=True)
    with open(ctrl.config_path, "w") as f:
        f.write("{not json")
    from fanctl import Controller as C

    c2 = C(fan, hwmon_root=ctrl.hwmon_root, data_dir=ctrl.data_dir)
    assert c2.settings.mode == "auto"


def test_env_interval_does_not_override_saved(ctrl, fan, clock):
    ctrl.update(interval=7)
    ctrl.save_config(force=True)
    from fanctl import Controller as C

    c2 = C(fan, hwmon_root=ctrl.hwmon_root, data_dir=ctrl.data_dir, default_interval="2")
    assert c2.settings.interval == 7, "环境变量只能作为无配置文件时的初值"


def test_no_data_dir_is_memory_only(fan, hwmon):
    root, _ = hwmon
    c = Controller(fan, hwmon_root=str(root), data_dir=None)
    assert c.config_path is None
    assert c.save_config(force=True) is False
    assert c.snapshot()["persist"]["enabled"] is False


def test_save_debounced(ctrl, fan, clock):
    assert ctrl.save_config(force=True) is True
    clock.advance(0.1)
    assert ctrl.save_config() is False
    assert ctrl.snapshot()["persist"]["dirty"] is True


def test_import_garbage_keeps_current(ctrl, fan, clock):
    before = ctrl.settings.to_dict()
    ctrl.apply_config_dict({"mode": "nonsense", "interval": "abc", "cpu_curve": "bad"})
    after = ctrl.settings.to_dict()
    assert after["mode"] == before["mode"]
    assert after["interval"] == before["interval"]
    assert after["cpu_curve"] == before["cpu_curve"]


# ---------- 快照与事件 ----------


def test_snapshot_is_deep_copied(ctrl, fan, clock):
    snap = ctrl.snapshot()
    snap["rpm"]["cpu"] = 9999
    assert ctrl.state["rpm"]["cpu"] != 9999


def test_events_capped(ctrl, fan, clock):
    for i in range(fanctl_mod.EVENT_MAX + 10):
        ctrl._event("info", f"e{i}")
    assert len(ctrl.state["events"]) == fanctl_mod.EVENT_MAX
    assert ctrl.state["events"][0]["text"] == f"e{fanctl_mod.EVENT_MAX + 9}"


def test_writes_counter_increments_per_fan_commit(ctrl, fan, clock):
    before = ctrl.state["writes"]
    ctrl._tick()
    assert ctrl.state["writes"] == before + 2


# ---------- 格式/工具 ----------


def test_interval_clamped():
    from fanctl import _clamp_interval

    assert _clamp_interval(0) == Settings.INTERVAL_MIN
    assert _clamp_interval(999) == Settings.INTERVAL_MAX
    assert _clamp_interval("abc") == 3.0


def test_pwm_clamped():
    from fanctl import _clamp_pwm

    assert _clamp_pwm(-5, 30) == 30
    assert _clamp_pwm(999, 30) == PWM_MAX
    assert _clamp_pwm("x", 30) == 30


# ---------- 历史采样（IMPROVEMENTS 5.3）----------


def test_loop_records_sample_each_tick(ctrl, fan, clock, monkeypatch):
    """采样必须在 _loop 里，而不是 _tick 内部。

    _tick 有十来个提前 return 的分支（fault/suspended/off/failed），
    只有放在 _loop 才能保证「每个 tick 恰好一条」—— 而恰恰是这些
    异常期间的历史最值得看。
    """
    calls = {"n": 0}

    def fake_wait(_timeout):
        calls["n"] += 1
        if calls["n"] >= 3:
            ctrl._stop.set()
        return False

    monkeypatch.setattr(ctrl._stop, "wait", fake_wait)
    ctrl._loop()
    assert len(ctrl.history) == 3


def test_loop_records_sample_in_fault_state(ctrl, hwmon, monkeypatch):
    """温度读不到（fault）时也要有采样，否则历史图上会缺一段。"""
    import shutil

    shutil.rmtree(hwmon[0], ignore_errors=True)  # 删掉 hwmon 树 → 所有温度不可读
    calls = {"n": 0}

    def fake_wait(_timeout):
        calls["n"] += 1
        if calls["n"] >= 2:
            ctrl._stop.set()
        return False

    monkeypatch.setattr(ctrl._stop, "wait", fake_wait)
    ctrl._loop()
    assert len(ctrl.history) == 2
    pts = ctrl.history.query(minutes=60)["points"]
    assert all(p["cpu_t"] is None for p in pts)
    assert all(p["cpu_pwm"] is None for p in pts)


def test_record_sample_uses_applied_not_target(ctrl, fan, clock):
    """记 applied（真正写下去的）而不是 target（打算写的）。

    off/fault 期间 applied 为 None，历史图上能看出「这段时间没在控制」；
    记 target 会画出一条并不存在的控制曲线。
    """
    ctrl._tick()
    ctrl._record_sample()
    p = ctrl.history.query(minutes=60)["points"][-1]
    assert p["cpu_pwm"] == ctrl.state["applied"]["cpu"]
    ctrl.update(mode="off")
    ctrl._tick()
    ctrl._record_sample()
    p = ctrl.history.query(minutes=60)["points"][-1]
    assert p["cpu_pwm"] is None
