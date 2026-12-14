"""曲线引擎 —— 温度 → PWM（两路风扇独立曲线）。"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from fanio import PWM_MAX, PWM_MIN

# 校验用常量。温度上限按 DH2600 的实际量程放宽：机箱/硬盘很少超过 70，
# CPU 满载可以到 95 左右，留到 120 只为挡住明显的单位错误（比如填了华氏度）。
TEMP_MIN = -20.0
TEMP_MAX = 120.0
MIN_POINTS = 2
MAX_POINTS = 16


class CurveError(ValueError):
    """曲线不合法。消息直接给用户看，所以要说清楚是哪个点错了。"""


@dataclass
class Curve:
    """分段线性曲线。points = [(temp_c, pwm), ...]，按 temp 升序。"""

    points: list[tuple[float, int]] = field(default_factory=list)

    def pwm_for(self, temp: float | None) -> int:
        if temp is None or not self.points:
            return PWM_MIN
        pts = sorted(self.points)
        if temp <= pts[0][0]:
            return _clamp(pts[0][1])
        if temp >= pts[-1][0]:
            return _clamp(pts[-1][1])
        for (t0, p0), (t1, p1) in itertools.pairwise(pts):
            if t0 <= temp <= t1:
                if t1 == t0:
                    return _clamp(p1)
                ratio = (temp - t0) / (t1 - t0)
                return _clamp(round(p0 + (p1 - p0) * ratio))
        return _clamp(pts[-1][1])

    def as_list(self) -> list[list[float]]:
        return [[t, p] for t, p in sorted(self.points)]

    @classmethod
    def from_list(cls, data) -> Curve:
        pts = []
        for item in data or []:
            try:
                t, p = item
                pts.append((float(t), int(p)))
            except (TypeError, ValueError):
                continue
        return cls(points=sorted(pts))


def _clamp(v: int) -> int:
    return max(PWM_MIN, min(PWM_MAX, int(v)))


def validate_points(data, label: str = "曲线") -> list[tuple[float, int]]:
    """严格校验一条曲线，返回规范化后的点。

    与 `Curve.from_list` 的区别：`from_list` 是**宽容**的（丢坏点、排序、不报错），
    用于从磁盘恢复配置 —— 那里宁可少一个点也不能启动失败。
    本函数用于**用户输入**：填错了必须明确报错，不能静默丢弃后保存出一条
    比用户以为的更低的曲线。

    规则（对应 IMPROVEMENTS.md 5.1）：
    - 至少 2 个点：1 个点的曲线等于常量，丢掉「随温度升高而升速」的语义；
    - 温度严格递增：重复温度点会让插值除零（`pwm_for` 里 `t1 == t0`），
      排序后仍重复说明用户确实填重了；
    - 温度在 [-20, 120]：挡住华氏度/千位误输入；
    - PWM 在 [PWM_MIN, PWM_MAX]。
    """
    if not isinstance(data, (list, tuple)):
        raise CurveError(f"{label}：必须是 [[温度, PWM], ...] 形式的列表")
    if len(data) < MIN_POINTS:
        raise CurveError(f"{label}：至少需要 {MIN_POINTS} 个断点（当前 {len(data)} 个）")
    if len(data) > MAX_POINTS:
        raise CurveError(f"{label}：最多 {MAX_POINTS} 个断点（当前 {len(data)} 个）")

    pts: list[tuple[float, int]] = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise CurveError(f"{label} 第 {i} 个断点：必须是 [温度, PWM] 两个数")
        try:
            t = float(item[0])
            p = float(item[1])
        except (TypeError, ValueError):
            raise CurveError(f"{label} 第 {i} 个断点：温度和 PWM 都必须是数字") from None
        if t != t or p != p:  # NaN
            raise CurveError(f"{label} 第 {i} 个断点：不能是 NaN")
        if not (TEMP_MIN <= t <= TEMP_MAX):
            raise CurveError(
                f"{label} 第 {i} 个断点：温度 {t:g}°C 超出 {TEMP_MIN:g}–{TEMP_MAX:g}°C"
            )
        if not (PWM_MIN <= p <= PWM_MAX):
            raise CurveError(f"{label} 第 {i} 个断点：PWM {p:g} 超出 {PWM_MIN}–{PWM_MAX}")
        pts.append((t, round(p)))

    pts.sort()
    for (t0, _), (t1, _) in itertools.pairwise(pts):
        if t1 == t0:
            raise CurveError(f"{label}：温度 {t0:g}°C 出现了重复断点，请合并或改一个")
    return pts


# 默认曲线：参考 UGOS /etc/default/dh2600.conf 的断点，但下限抬高防停转。
DEFAULT_CPU = Curve([(45, 60), (55, 90), (70, 140), (80, 190), (90, 235)])
DEFAULT_SYS = Curve([(30, 70), (40, 100), (48, 150), (55, 200), (60, 235)])


def from_ugos(conf: dict) -> tuple[Curve, Curve]:
    """用 UGOS 的配置参数构造曲线。缺失项用默认值。"""
    cpu = Curve(
        [
            (conf.get("cpu_temp_stop", 42), conf.get("fan_pwm_CPU_start", 80)),
            (conf.get("cpu_temp_start", 50), conf.get("fan_pwm_CPU_start", 80)),
            (conf.get("cpu_temp_mid0", 70), conf.get("fan_pwm_CPU_mid0", 140)),
            (conf.get("cpu_temp_full", 78), conf.get("fan_pwm_CPU_full", 200)),
            (conf.get("cpu_temp_max", 90), conf.get("fan_pwm_CPU_max", 230)),
        ]
    )
    sysc = Curve(
        [
            (conf.get("hdd_temp_stop", 30), conf.get("fan_pwm_SYS_start", 90)),
            (conf.get("hdd_temp_start", 40), conf.get("fan_pwm_SYS_start", 90)),
            (conf.get("hdd_temp_mid0", 46), conf.get("fan_pwm_SYS_mid0", 150)),
            (conf.get("hdd_temp_full", 52), conf.get("fan_pwm_SYS_full", 200)),
            (conf.get("hdd_temp_max", 55), conf.get("fan_pwm_SYS_max", 235)),
        ]
    )
    return cpu, sysc


# 三个预设档位（对应 UGOS 三档的近似效果）
PRESETS = {
    "silent": {
        "label": "静音",
        "cpu": 64,
        "sys": 70,
    },
    "balanced": {
        "label": "均衡",
        "cpu": 110,
        "sys": 90,
    },
    "performance": {
        "label": "性能",
        "cpu": 230,
        "sys": 235,
    },
}
