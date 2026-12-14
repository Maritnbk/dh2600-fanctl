"""历史采样环形缓冲。

前端原来把历史存在 `state.hist` 里，刷新页面就清空、最多 80 个点（约 2.6 分钟）。
想看点趋势只能一直开着页面 —— 而这个项目最需要回答的问题恰恰是
「过去一小时有没有过热 / 风扇有没有停转过」。

设计要点：
- 环形缓冲（`deque(maxlen=)`），内存有上界，不会因为长时间运行而涨。
- 同时按**数量**和**时间**裁剪：只按数量裁，改了 interval 之后「1 小时」就变味。
- 查询时服务端降采样。1 小时 @2s = 1800 个点，直接扔给 400px 宽的画布
  既浪费又难看，按桶聚合到 ~360 点。
- 每个桶同时给出均值和峰值：**峰值必须保留**，否则 10 秒的 95°C 尖峰
  会被平均掉，图上看起来一切正常。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass

# 默认保留 1 小时。按 2 秒一次约 1800 条，每条 7 个字段，
# 内存占用在百 KB 量级，对 NAS 无压力。
DEFAULT_MAX_AGE = 3600.0
DEFAULT_MAX_POINTS = 2000
# 返回给前端的最大点数（画布宽度决定了再多也看不出来）
DEFAULT_QUERY_POINTS = 360


@dataclass(slots=True)
class Sample:
    ts: float
    cpu_t: float | None
    sys_t: float | None
    cpu_rpm: int | None
    sys_rpm: int | None
    cpu_pwm: int | None
    sys_pwm: int | None
    mode: str

    def as_dict(self) -> dict:
        return {
            "ts": round(self.ts, 1),
            "cpu_t": self.cpu_t,
            "sys_t": self.sys_t,
            "cpu_rpm": self.cpu_rpm,
            "sys_rpm": self.sys_rpm,
            "cpu_pwm": self.cpu_pwm,
            "sys_pwm": self.sys_pwm,
            "mode": self.mode,
        }


def _avg(vals: list) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def _peak(vals: list) -> float | None:
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


class History:
    """线程安全的采样缓冲。控制线程写，HTTP 线程读。"""

    def __init__(
        self,
        max_age: float = DEFAULT_MAX_AGE,
        max_points: int = DEFAULT_MAX_POINTS,
    ):
        self.max_age = max_age
        self._samples: deque[Sample] = deque(maxlen=max_points)
        self._lock = threading.Lock()

    def add(self, sample: Sample) -> None:
        with self._lock:
            self._samples.append(sample)
            self._prune_locked(time.time())

    def _prune_locked(self, now_ts: float) -> None:
        """按时间裁剪。deque 的 maxlen 只管数量，改 interval 后就不准了。

        `now_ts` 必须是**当前墙上时钟**，不能用新样本的 ts：
        样本是严格按时间递增追加的，用样本 ts 等于「用最老的那条来算过期」，
        一旦有一条时间戳偏早的样本进来，它自己就永远裁不掉。
        """
        cutoff = now_ts - self.max_age
        while self._samples and self._samples[0].ts < cutoff:
            self._samples.popleft()

    def __len__(self) -> int:
        with self._lock:
            return len(self._samples)

    def query(self, minutes: float = 60.0, max_points: int = DEFAULT_QUERY_POINTS) -> dict:
        """返回最近 `minutes` 分钟的数据，降采样到不超过 `max_points` 个点。"""
        max_points = max(2, min(int(max_points), 2000))
        now = time.time()
        cutoff = now - max(0.0, float(minutes)) * 60.0

        with self._lock:
            raw = [s for s in self._samples if s.ts >= cutoff]

        total = len(raw)
        if total <= max_points:
            # 不降采样时也要补上 *_peak 字段。否则客户端得处理两种形状：
            # 点少的时候没有峰值字段、点多了又有 —— 前端画峰值填充区就时有时无。
            # 单点的「桶内峰值」就是它自己。
            points = []
            for s in raw:
                d = s.as_dict()
                d["cpu_t_peak"] = s.cpu_t
                d["sys_t_peak"] = s.sys_t
                points.append(d)
            return {
                "minutes": minutes,
                "total": total,
                "buckets": total,
                "downsampled": False,
                "points": points,
            }

        # 按时间等分桶。用「时间」而不是「条数」分桶，interval 中途改过也不会错位。
        span = raw[-1].ts - raw[0].ts
        width = span / max_points if span > 0 else 1.0
        if width <= 0:
            width = 1.0

        buckets: list[list[Sample]] = []
        for s in raw:
            idx = int((s.ts - raw[0].ts) / width)
            if idx >= max_points:
                idx = max_points - 1
            while len(buckets) <= idx:
                buckets.append([])
            buckets[idx].append(s)

        points = []
        for group in buckets:
            if not group:
                continue
            points.append(
                {
                    "ts": round(group[len(group) // 2].ts, 1),
                    "cpu_t": _avg([s.cpu_t for s in group]),
                    "sys_t": _avg([s.sys_t for s in group]),
                    "cpu_t_peak": _peak([s.cpu_t for s in group]),
                    "sys_t_peak": _peak([s.sys_t for s in group]),
                    "cpu_rpm": _avg([s.cpu_rpm for s in group]),
                    "sys_rpm": _avg([s.sys_rpm for s in group]),
                    "cpu_pwm": _avg([s.cpu_pwm for s in group]),
                    "sys_pwm": _avg([s.sys_pwm for s in group]),
                    "mode": group[-1].mode,
                }
            )
        return {
            "minutes": minutes,
            "total": total,
            "buckets": len(points),
            "downsampled": True,
            "points": points,
        }
