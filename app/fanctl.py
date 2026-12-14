"""控制循环 —— 持续写入以维持设定值；任何异常都退化为「停手」。"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field

from curve import DEFAULT_CPU, DEFAULT_SYS, PRESETS, Curve, from_ugos, validate_points
from fanio import PWM_MAX, FanIO, FanIOError
from history import History, Sample
from temps import read_temps, read_ugos_curve

log = logging.getLogger("fanctl")

# 停转保护参数
STALL_SECONDS = 30.0  # 转速为 0 持续多久判定停转
STALL_SUSPEND_SECONDS = 300.0  # 单次挂起时长
STALL_MAX_CONSECUTIVE = 3  # 连续这么多次挂起 → 进入 failed 终态

# 接口读写连续失败多少次后停手（README 承诺的是「连续抛错 → 停手」）
IO_ERROR_LIMIT = 3

# 事件环形缓冲长度
EVENT_MAX = 50

# 配置落盘
SAVE_DEBOUNCE = 2.0  # 变更后最多每 2 秒写一次盘（滑块拖动会连发）


def _clamp_interval(v, default: float = 3.0) -> float:
    """把任意来源的写入间隔钳到合法区间；非法值回落默认。"""
    try:
        return max(Settings.INTERVAL_MIN, min(Settings.INTERVAL_MAX, float(v)))
    except (TypeError, ValueError):
        log.warning("invalid INTERVAL %r, falling back to %.1fs", v, default)
        return default


def _clamp_pwm(v, floor: int) -> int:
    """把 PWM 钳到 [floor, PWM_MAX]。floor 是防停转的硬下限。"""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return floor
    return max(floor, min(PWM_MAX, v))


@dataclass
class Settings:
    mode: str = "auto"  # auto | manual | off
    interval: float = 3.0  # 写入间隔（秒）
    manual_cpu: int = 110
    manual_sys: int = 90
    cpu_curve: Curve = field(default_factory=lambda: Curve(DEFAULT_CPU.as_list()))
    sys_curve: Curve = field(default_factory=lambda: Curve(DEFAULT_SYS.as_list()))
    # 安全阈值
    cpu_trip: float = 85.0  # CPU 超过即满转
    sys_trip: float = 55.0  # 硬盘/机箱超过即满转
    pwm_floor: int = 30  # 曲线下限，防停转（实测 20 时系统风扇会 0 RPM）
    cpu_pwm_floor: int = 40  # CPU 风扇下限更高

    # 写入间隔的合法范围。实测 hwmonitor 约 20 秒抢回 CPU 风扇，
    # 上限取 10 秒才有余量；下限 1 秒避免忙循环。
    INTERVAL_MIN = 1.0
    INTERVAL_MAX = 10.0

    def __post_init__(self):
        self.interval = _clamp_interval(self.interval)

    # ---------- 序列化（配置持久化用） ----------
    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "interval": self.interval,
            "manual_cpu": self.manual_cpu,
            "manual_sys": self.manual_sys,
            "cpu_curve": self.cpu_curve.as_list(),
            "sys_curve": self.sys_curve.as_list(),
            "cpu_trip": self.cpu_trip,
            "sys_trip": self.sys_trip,
            "pwm_floor": self.pwm_floor,
            "cpu_pwm_floor": self.cpu_pwm_floor,
        }

    def load_dict(self, data: dict) -> None:
        """从磁盘配置恢复。字段逐个校验，坏值保持当前默认，绝不整体失败。"""
        if not isinstance(data, dict):
            return
        if data.get("mode") in ("auto", "manual", "off"):
            self.mode = data["mode"]
        if "interval" in data:
            self.interval = _clamp_interval(data["interval"], self.interval)
        if "manual_cpu" in data:
            self.manual_cpu = _clamp_pwm(data["manual_cpu"], self.cpu_pwm_floor)
        if "manual_sys" in data:
            self.manual_sys = _clamp_pwm(data["manual_sys"], self.pwm_floor)
        for key, attr in (("cpu_curve", "cpu_curve"), ("sys_curve", "sys_curve")):
            pts = data.get(key)
            if isinstance(pts, list) and pts:
                c = Curve.from_list(pts)
                # 空曲线会让 pwm_for 恒返回 PWM_MIN，等于失控，宁可保留默认。
                if c.points:
                    setattr(self, attr, c)


class Controller:
    def __init__(
        self,
        fan: FanIO,
        hwmon_root="/host/hwmon",
        default_dir="/host/default",
        data_dir: str | None = None,
        default_interval=None,
    ):
        self.fan = fan
        self.hwmon_root = hwmon_root
        self.default_dir = default_dir
        # 配置落盘路径。data_dir 为 None 或不可写时退化为纯内存（不崩）。
        self.data_dir = data_dir
        self.config_path = os.path.join(data_dir, "settings.json") if data_dir else None

        self.settings = Settings()
        # 环境变量只作为「没有配置文件时的初值」：用户从 UI 改过并落盘后，
        # 重启应当恢复用户的值，不能被 compose 里的 INTERVAL 再覆盖回去。
        if default_interval is not None:
            self.settings.interval = _clamp_interval(default_interval)
        self._load_config()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.state = {
            "mode": "auto",
            "rpm": {"cpu": None, "sys": None},
            "temps": {},
            # applied 仅记录「上次写入的 PWM」，用于展示；
            # 不作为「值已生效」的判断依据（hwmonitor 会抢回）。
            "applied": {"cpu": None, "sys": None},
            "target": {"cpu": None, "sys": None},
            # running | suspended | error | stopped | fault | failed
            "status": "starting",
            # 当前仍在生效的告警文案（只在状态持续期间非空，恢复即清）
            "message": "",
            "trip": False,
            "suspend_until": 0.0,
            "last_write": 0.0,
            "last_error": "",
            "writes": 0,
            "started_at": time.time(),
            # 最近 N 条事件（时间倒序），用于回答「刚才发生过什么」
            "events": [],
            # 连续 IO 失败计数（读或写任一失败即累加，成功归零）
            "io_errors": 0,
            # 连续停转挂起次数（用于升级到 failed）
            "stall_count": 0,
        }

        # 启动时的 mode 要跟随已加载的配置，否则 UI 显示 auto 而实际是 manual
        self.state["mode"] = self.settings.mode

        # RPM 停转检测。zero_since 用 monotonic 时基（间隔判断不受 NTP 校时
        # 跳变影响）；last_write 用 time.time()（UI 展示的是墙上时钟时刻）。
        self._rpm_zero_since: float | None = None
        self._ever_spun = {"cpu": False, "sys": False}

        # 故障态：非 None 表示当前处于「已停手」状态，值为原因。
        # 停手期间一个 PWM 都不写，把控制权完整交还 hwmonitor/UGOS。
        self._fault: str | None = None

        # 终态：非 None 表示已放弃自动恢复，必须人工介入（重启容器或切模式）
        self._failed: str | None = None

        # 连续 IO 失败计数与停转计数（受 _lock 保护）
        self._io_errors = 0
        self._stall_count = 0

        # 配置保存的 debounce 状态（monotonic 时基，NTP 校时不会造成
        # 「刚存过又立刻存」或「永远不补写」）
        self._dirty = False
        self._last_save = 0.0

        # 历史采样缓冲（1 小时环形）。刷新页面不再丢历史，见 history.py。
        self.history = History()

    # ---------- 配置持久化 ----------
    def _load_config(self):
        """启动时恢复上次的配置。文件不存在/损坏都不影响启动。"""
        if not self.config_path:
            return
        try:
            with open(self.config_path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            # 损坏的配置不能导致起不来：风扇停控比丢配置危险得多。
            log.warning("config %s unreadable, using defaults: %s", self.config_path, exc)
            return
        try:
            self.settings.load_dict(data)
            log.info(
                "config restored from %s (mode=%s interval=%.1fs)",
                self.config_path,
                self.settings.mode,
                self.settings.interval,
            )
        except Exception:
            log.exception("failed to apply config from %s, keeping defaults", self.config_path)

    def save_config(self, force: bool = False) -> bool:
        """把当前配置写盘。原子写（临时文件 + rename），避免半截文件。"""
        if not self.config_path:
            return False
        now = time.monotonic()
        if not force and now - self._last_save < SAVE_DEBOUNCE:
            # 记下待写标记，由 _loop 在 debounce 到期后补写
            self._dirty = True
            return False

        with self._lock:
            payload = self.settings.to_dict()
        tmp = None
        try:
            os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(self.config_path), prefix=".settings-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.config_path)  # 同目录 rename 是原子的
            tmp = None
            self._last_save = now
            self._dirty = False
            return True
        except OSError as exc:
            log.warning("failed to save config to %s: %s", self.config_path, exc)
            return False
        finally:
            if tmp and os.path.exists(tmp):
                with contextlib.suppress(OSError):
                    os.unlink(tmp)

    # ---------- 生命周期 ----------
    def start(self):
        self._thread = threading.Thread(target=self._loop, name="fanctl", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def is_alive(self) -> bool:
        """控制线程是否还活着。供 /healthz 判断「进程活着但循环已死」。"""
        return self._thread is not None and self._thread.is_alive()

    # ---------- 对外 ----------
    def snapshot(self) -> dict:
        with self._lock:
            # 深拷贝可变字段，避免调用方（尤其后台线程序列化时）与主循环
            # 共享同一份 dict/list 而读到撕裂的中间状态。
            return {
                **{k: copy.deepcopy(v) for k, v in self.state.items()},
                "settings": {
                    "mode": self.settings.mode,
                    "interval": self.settings.interval,
                    "manual_cpu": self.settings.manual_cpu,
                    "manual_sys": self.settings.manual_sys,
                    "cpu_curve": self.settings.cpu_curve.as_list(),
                    "sys_curve": self.settings.sys_curve.as_list(),
                    "pwm_floor": self.settings.pwm_floor,
                    "cpu_pwm_floor": self.settings.cpu_pwm_floor,
                    "cpu_trip": self.settings.cpu_trip,
                    "sys_trip": self.settings.sys_trip,
                },
                "presets": PRESETS,
                "uptime": round(time.time() - self.state["started_at"]),
                # 配置是否真的落盘了：没有 data_dir 时是纯内存，
                # UI 要能看出来「重启会丢」，而不是假装持久化了。
                "persist": {
                    "enabled": self.config_path is not None,
                    "path": self.config_path,
                    "dirty": self._dirty,
                },
            }

    def update(self, **kwargs) -> None:
        cleared = False
        with self._lock:
            s = self.settings
            if "mode" in kwargs and kwargs["mode"] in ("auto", "manual", "off"):
                s.mode = kwargs["mode"]
                self.state["mode"] = s.mode
                # 人工切模式是 failed 终态的唯一出口：用户看到了告警、
                # 处理完风扇问题后，切一次模式就重新开始。
                if self._failed is not None:
                    log.info("failed state cleared by user mode change -> %s", s.mode)
                    self._failed = None
                    self._stall_count = 0
                    self._io_errors = 0
                    self.state["stall_count"] = 0
                    self.state["io_errors"] = 0
                    self.state["message"] = ""
                    cleared = True
                # 从 off 恢复时清掉挂起
                if s.mode != "off":
                    self.state["suspend_until"] = 0.0
                    # 故障态下不要谎报 running：温度源还是读不到，
                    # 下一个 tick 会重新进入 fault。
                    self.state["status"] = "fault" if self._fault else "running"
            if "interval" in kwargs:
                s.interval = _clamp_interval(kwargs["interval"], s.interval)
            # 手动值同样受下限约束：下限是硬保护，不能因为「用户手动」就失效。
            # 实测 manual=1 会让两路风扇直接 0 RPM 停转。
            if "manual_cpu" in kwargs:
                s.manual_cpu = _clamp_pwm(kwargs["manual_cpu"], s.cpu_pwm_floor)
            if "manual_sys" in kwargs:
                s.manual_sys = _clamp_pwm(kwargs["manual_sys"], s.pwm_floor)
            # 曲线先全部校验完再赋值：否则 CPU 合法、系统曲线非法时，
            # CPU 已经被改掉才抛错，用户会看到「报错了但配置变了一半」。
            new_curves = {}
            if "cpu_curve" in kwargs:
                # 用户输入走严格校验：非法就抛 CurveError（→ HTTP 400），
                # 不能像磁盘恢复那样宽容丢弃 —— 否则用户填错后保存成功，
                # 实际生效的却是被静默裁剪过的曲线。
                new_curves["cpu_curve"] = Curve(validate_points(kwargs["cpu_curve"], "CPU 曲线"))
            if "sys_curve" in kwargs:
                new_curves["sys_curve"] = Curve(
                    validate_points(kwargs["sys_curve"], "系统风扇曲线")
                )
            for attr, curve in new_curves.items():
                setattr(s, attr, curve)
        # _event 自己会拿 _lock，不能在持锁时调用（Lock 不可重入 → 死锁）。
        if cleared:
            self._event("info", f"人工切换模式到 {kwargs.get('mode')}，已解除终态")
        self.save_config()

    def apply_preset(self, name: str) -> bool:
        p = PRESETS.get(name)
        if not p:
            return False
        with self._lock:
            self.settings.mode = "manual"
            self.settings.manual_cpu = p["cpu"]
            self.settings.manual_sys = p["sys"]
            self.state["mode"] = "manual"
            self.state["suspend_until"] = 0.0
            self.state["status"] = "running"
        self._event("info", f"应用预设 {p.get('label', name)}")
        self.save_config()
        return True

    def load_ugos_curve(self) -> bool:
        conf = read_ugos_curve(self.default_dir)
        if not conf:
            return False
        cpu, sysc = from_ugos(conf)
        with self._lock:
            self.settings.cpu_curve = cpu
            self.settings.sys_curve = sysc
        self._event("info", "载入 UGOS 曲线")
        self.save_config()
        return True

    def apply_config_dict(self, data: dict) -> None:
        """整体导入配置。逐字段校验，坏值保持原样，不会因半截数据失控。"""
        cleared = False
        with self._lock:
            self.settings.load_dict(data)
            self.state["mode"] = self.settings.mode
            self.state["suspend_until"] = 0.0
            # 导入里带了模式就算一次「人工切换」：与 update() 一致，
            # 否则用户在终态下导入配置会以为恢复了、实际仍在停手。
            if self._failed is not None and "mode" in data:
                self._failed = None
                self._stall_count = 0
                self._io_errors = 0
                self.state["stall_count"] = 0
                self.state["io_errors"] = 0
                self.state["message"] = ""
                cleared = True
            if self._failed is None:
                self.state["status"] = "fault" if self._fault else "running"
        self._event("info", "导入配置")
        if cleared:
            self._event("info", "导入配置已解除终态")
        self.save_config(force=True)

    def reset_config(self) -> None:
        """恢复默认参数。保留 interval —— 那是用户对轮询节奏的选择，与安全无关。"""
        cleared = False
        with self._lock:
            interval = self.settings.interval
            self.settings = Settings()
            self.settings.interval = interval
            self.state["mode"] = self.settings.mode
            # 恢复默认等于用户要求「从头来」，终态必须一并解除，
            # 否则点完「恢复默认」风扇还在停手，UI 却说已回到 auto。
            if self._failed is not None:
                self._failed = None
                self._stall_count = 0
                self._io_errors = 0
                self.state["stall_count"] = 0
                self.state["io_errors"] = 0
                self.state["message"] = ""
                cleared = True
            if self._failed is None:
                self.state["status"] = "fault" if self._fault else "running"
        self._event("info", "恢复默认配置")
        if cleared:
            self._event("info", "恢复默认配置已解除终态")
        self.save_config(force=True)

    # ---------- 主循环 ----------
    def _loop(self):
        log.info("control loop started, interval=%.1fs", self.settings.interval)
        while not self._stop.is_set():
            interval = self.settings.interval
            try:
                self._tick()
            except FanIOError as exc:
                log.warning("fan io error: %s", exc)
                self._set(status="error", last_error=str(exc))
            except Exception:
                log.exception("unexpected error in control loop")
                self._set(status="error", last_error="unexpected error")
            # 采样放在 _tick 之后、而不是 _tick 内部：_tick 有十来个提前
            # return 的分支（故障、挂起、off、failed…），只有在这里才能保证
            # 「每个 tick 都恰好记一条」—— 而恰恰是故障/停手期间的历史最有用。
            self._record_sample()
            # debounce 到期的配置补写盘（拖动滑块会连发 update，不必每次都写）
            if self._dirty and time.monotonic() - self._last_save >= SAVE_DEBOUNCE:
                self.save_config(force=True)
            self._stop.wait(interval)

    def _record_sample(self) -> None:
        """把本 tick 的观测值压进历史缓冲。

        记录的是 **applied**（真正写下去的值）而不是 target：故障/停手/挂起
        期间 applied 为 None，历史图上就能看出「这段时间没在控制」，
        如果记 target 会画出一条并不存在的控制曲线。
        """
        with self._lock:
            temps = dict(self.state.get("temps") or {})
            rpm = dict(self.state.get("rpm") or {})
            applied = dict(self.state.get("applied") or {})
            mode = self.settings.mode
        self.history.add(
            Sample(
                ts=time.time(),
                cpu_t=temps.get("cpu"),
                sys_t=temps.get("sys_max"),
                cpu_rpm=rpm.get("cpu"),
                sys_rpm=rpm.get("sys"),
                cpu_pwm=applied.get("cpu"),
                sys_pwm=applied.get("sys"),
                mode=mode,
            )
        )

    def _tick(self):
        # 间隔/超时判断一律用 monotonic；wall 时钟只用于展示 last_write。
        now = time.monotonic()

        temps = read_temps(self.hwmon_root)

        # 读失败不再静默吞掉：计入连续错误计数，超过阈值就停手。
        # 旧实现 read() 失败后照常往下算目标、照常写，与 README 承诺不符。
        read_ok = True
        try:
            rpm = self.fan.read()
        except FanIOError as exc:
            rpm = {"cpu": None, "sys": None}
            self._io_failed("读", str(exc))
            read_ok = False

        with self._lock:
            self.state["temps"] = temps
            self.state["rpm"] = rpm

        # 读失败已累计到阈值 → 本 tick 立即停手，不能继续往下写。
        # 否则后面 _clear_fault() 会把刚设的故障态清掉（温度源此时是好的），
        # 于是「连续失败 → 停手」永远不生效。
        if self._fault is not None and not read_ok:
            self._set(status="fault", message=self._fault)
            return

        with self._lock:
            suspend_until = self.state["suspend_until"]
            mode = self.settings.mode

        # 终态：必须人工介入（切模式或重启容器）才会解除，绝不自动恢复。
        if self._failed is not None:
            self._set(status="failed", message=self._failed)
            return

        # 挂起期间完全不写、也不再做停转检测。
        # 旧实现里 _check_stall 在挂起期间仍然运行，RPM 一直为 0 就每 30 秒把
        # suspend_until 再推后 300 秒 ——「停手 5 分钟」变成永久停手，
        # 而且只在第一次打 ERROR 日志，之后再没有任何升级动作。
        if suspend_until and now < suspend_until:
            # 挂起期间 PWM 由 UGOS 接管，之前写过的值不再代表现状。
            # 置空 applied，UI 才会显示「已交还」而不是继续展示旧 PWM。
            self._set(status="suspended", applied={"cpu": None, "sys": None})
            return
        if suspend_until and now >= suspend_until:
            with self._lock:
                self.state["suspend_until"] = 0.0
            self._rpm_zero_since = None
            log.info("suspend window over, resuming")
            self._event("info", "挂起结束，恢复控制")

        self._check_stall(rpm, now)
        if self._failed is not None:
            self._set(status="failed", message=self._failed)
            return
        # 本 tick 刚触发挂起：必须立即返回。
        # 否则继续往下走会在函数末尾把 status 改回 running、把 message 清空，
        # 挂起形同虚设（而且下一 tick 才生效，等于白写一轮 PWM）。
        with self._lock:
            suspend_until = self.state["suspend_until"]
        if suspend_until and now < suspend_until:
            self._set(status="suspended", applied={"cpu": None, "sys": None})
            return

        if mode == "off":
            # 主动停手不是故障，别把故障横幅留在 UI 上。
            self._fault = None
            # 停手后 PWM 由 hwmonitor 接管，之前写过的值不再代表现状 —— 和
            # fault/suspended 一样要清掉，否则 UI 会显示「运行中」的旧 PWM，
            # 让人以为风扇还按那个值在转（实测 off 后 applied 仍为 72/88）。
            self._set(
                status="stopped",
                message="",
                trip=False,
                applied={"cpu": None, "sys": None},
                target={"cpu": None, "sys": None},
            )
            return

        # 温度是这套闭环的唯一输入：读不到就等于开环，必须停手而不是猜。
        # 不能退回「写下限 PWM」—— 实测系统风扇 PWM=20 时转速为 0，
        # 那样会在无风状态下静默运行，UI 还显示 running。
        cpu_t, sys_t = temps.get("cpu"), temps.get("sys_max")
        if cpu_t is None and sys_t is None:
            self._enter_fault("所有温度源不可读，已停手交由 UGOS（风扇将按 UGOS 曲线运行）")
            return
        if cpu_t is None or sys_t is None:
            # 单路缺失：仍可闭环，但要把缺的那一路说清楚，别让用户以为在受控。
            missing = "CPU" if cpu_t is None else "系统（硬盘/NVMe/机箱）"
            self._enter_fault(f"{missing}温度源不可读，已停手交由 UGOS")
            return
        self._clear_fault()

        # 计算目标
        if self._tripped(temps):
            target = {"cpu": PWM_MAX, "sys": PWM_MAX}
            self._set(trip=True)
        else:
            self._set(trip=False)
            if mode == "manual":
                # 手动值也套下限：下限是防停转的硬保护，不因「手动」而失效。
                target = {
                    "cpu": max(self.settings.manual_cpu, self.settings.cpu_pwm_floor),
                    "sys": max(self.settings.manual_sys, self.settings.pwm_floor),
                }
            else:
                target = {
                    "cpu": max(
                        self.settings.cpu_curve.pwm_for(cpu_t),
                        self.settings.cpu_pwm_floor,
                    ),
                    "sys": max(
                        self.settings.sys_curve.pwm_for(sys_t),
                        self.settings.pwm_floor,
                    ),
                }

        with self._lock:
            self.state["target"] = target

        write_ok = self._apply(target, now)
        # 整个 tick 全部成功才算「连续成功」，计数归零。
        # 若按单次写成功就归零，只有一路持续失败时计数永远到不了阈值。
        if read_ok and write_ok:
            self._io_ok()
        if self._fault is not None or self._failed is not None:
            return
        # 一切正常：清掉遗留的告警文案（旧实现里 message 写入后再没人清，
        # 风扇早恢复了 UI 还一直挂着「风扇停转」）。
        self._set(status="running", message="")

    def _apply(self, target: dict, now: float) -> bool:
        """每 tick 无条件重写两路 PWM。返回本轮是否全部成功。

        不能做「值不变就跳过」的优化：hwmonitor 会在温度漂移时抢回控制权，
        而它的重写不改变我们的目标值，一旦缓存命中就再也不会重写，
        导致手动模式下设定值几秒后就被覆盖且无法恢复。
        """
        ok = True
        err = ""
        for key, setter in (("cpu", self.fan.set_cpu), ("sys", self.fan.set_sys)):
            want = target.get(key)
            if want is None:
                continue
            try:
                setter(want)
            except FanIOError as exc:
                ok = False
                err = str(exc)
                continue
            with self._lock:
                self.state["applied"][key] = want
                self.state["writes"] += 1
                self.state["last_write"] = time.time()
        # 计数按 tick 记，不按单次写记：一个 tick 里两路都失败仍只算 1 次，
        # 否则 IO_ERROR_LIMIT=3 实际会在一两个 tick 内就触发。
        if not ok:
            self._io_failed("写", err)
        return ok

    def _tripped(self, temps: dict) -> bool:
        cpu = temps.get("cpu")
        sys_hot = temps.get("sys_max")
        if cpu is not None and cpu >= self.settings.cpu_trip:
            return True
        return bool(sys_hot is not None and sys_hot >= self.settings.sys_trip)

    def _check_stall(self, rpm: dict, now: float):
        """转速为 0 持续 30 秒（且曾经转过）→ 挂起 5 分钟，让 UGOS 接管。

        连续 STALL_MAX_CONSECUTIVE 次挂起说明不是偶发，进入 failed 终态：
        不再自动恢复，等人工介入。否则「停手 5 分钟」在风扇真坏时
        会变成永久静默停手，只留一行没人看的日志。
        """
        # 故障停手期间我们本来就不写 PWM，转速掉到 0 是预期结果，
        # 不该再叠加一层「停转告警」把真正的故障原因盖掉。
        if self._fault is not None:
            self._rpm_zero_since = None
            return

        for k in ("cpu", "sys"):
            if rpm.get(k):
                self._ever_spun[k] = True

        zero = any(rpm.get(k) == 0 and self._ever_spun[k] for k in ("cpu", "sys"))

        if not zero:
            self._rpm_zero_since = None
            # 转速恢复说明之前的停转是偶发，清零计数，避免历史累积误判。
            if self._stall_count:
                self._stall_count = 0
                self._set(stall_count=0)
            return

        if self._rpm_zero_since is None:
            self._rpm_zero_since = now
            return

        if now - self._rpm_zero_since < STALL_SECONDS:
            return

        self._rpm_zero_since = None
        self._stall_count += 1
        stuck = [k for k in ("cpu", "sys") if rpm.get(k) == 0 and self._ever_spun[k]]
        detail = "、".join("CPU" if k == "cpu" else "系统" for k in stuck)

        if self._stall_count >= STALL_MAX_CONSECUTIVE:
            reason = (
                f"{detail}风扇连续 {self._stall_count} 次停转，已放弃自动控制。"
                f"请检查风扇/供电后重启容器或切换模式"
            )
            self._enter_failed(reason)
            return

        log.error(
            "fan stall detected (rpm=%s), suspending %.0fs (第 %d/%d 次)",
            rpm,
            STALL_SUSPEND_SECONDS,
            self._stall_count,
            STALL_MAX_CONSECUTIVE,
        )
        with self._lock:
            self.state["suspend_until"] = now + STALL_SUSPEND_SECONDS
            self.state["status"] = "suspended"
            self.state["stall_count"] = self._stall_count
        self._set(
            message=(
                f"{detail}风扇停转，已停手 {STALL_SUSPEND_SECONDS / 60:.0f} 分钟交由 UGOS 接管"
                f"（第 {self._stall_count}/{STALL_MAX_CONSECUTIVE} 次，超过将停止自动控制）"
            )
        )
        self._event("error", f"{detail}风扇停转（第 {self._stall_count} 次），挂起并交还 UGOS")

    # ---------- IO 失败计数 ----------
    def _io_ok(self):
        """任一次读写成功就清零：连续失败才停手，偶发错误不打断控制。"""
        if self._io_errors:
            self._io_errors = 0
            self._set(io_errors=0, last_error="")

    def _io_failed(self, what: str, err: str):
        self._io_errors += 1
        self._set(io_errors=self._io_errors, last_error=f"{what}失败：{err}")
        if self._io_errors >= IO_ERROR_LIMIT:
            self._enter_fault(
                f"/proc/it86/fan {what}连续失败 {self._io_errors} 次，已停手交由 UGOS"
            )

    def _enter_fault(self, reason: str):
        """进入故障停手态：不写任何 PWM，把风扇完全交给 hwmonitor。

        温度读不到时绝不能「猜一个安全值」继续写 —— 实测写下限 PWM 会让
        系统风扇直接停转，那是比不控制更危险的状态。
        """
        first = self._fault is None
        self._fault = reason
        if first:
            log.error("entering fault state, hands off to UGOS: %s", reason)
        with self._lock:
            self.state["status"] = "fault"
            self.state["message"] = reason
            # 停手后 PWM 由 hwmonitor 决定，之前写过的值不再代表现状，
            # 继续展示会让人误以为风扇仍按那个值在转。
            self.state["applied"] = {"cpu": None, "sys": None}
            self.state["target"] = {"cpu": None, "sys": None}
        if first:
            self._event("error", reason)

    def _enter_failed(self, reason: str):
        """进入终态：停止一切写入，且不再自动恢复，等人工介入。"""
        log.error("entering FAILED state: %s", reason)
        self._failed = reason
        with self._lock:
            self.state["status"] = "failed"
            self.state["message"] = reason
            self.state["suspend_until"] = 0.0
            self.state["stall_count"] = self._stall_count
            self.state["applied"] = {"cpu": None, "sys": None}
            self.state["target"] = {"cpu": None, "sys": None}
        self._event("error", reason)

    def _event(self, level: str, text: str):
        """记一条事件。事件是历史，不会被自动清除；message 才代表当前状态。"""
        with self._lock:
            self.state["events"].insert(
                0,
                {
                    "ts": time.time(),
                    "level": level,
                    "text": text,
                },
            )
            del self.state["events"][EVENT_MAX:]

    def _clear_fault(self):
        if self._fault is None:
            return
        log.info("fault cleared, resuming control: %s", self._fault)
        self._fault = None
        with self._lock:
            self.state["message"] = ""
        self._event("info", "故障已恢复，重新接管控制")

    def _set(self, **kwargs):
        with self._lock:
            self.state.update(kwargs)
