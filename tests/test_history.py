"""历史缓冲：环形裁剪、时间裁剪、降采样保留峰值。"""

from __future__ import annotations

import time

from history import History, Sample


def mk(ts, cpu_t=50.0, sys_t=40.0, cpu_pwm=100, sys_pwm=90, mode="auto"):
    return Sample(
        ts=ts,
        cpu_t=cpu_t,
        sys_t=sys_t,
        cpu_rpm=1200,
        sys_rpm=900,
        cpu_pwm=cpu_pwm,
        sys_pwm=sys_pwm,
        mode=mode,
    )


def test_empty_query():
    h = History()
    r = h.query(minutes=60)
    assert r["total"] == 0
    assert r["points"] == []
    assert r["downsampled"] is False


def test_add_and_query_keeps_order():
    h = History()
    now = time.time()
    for i in range(5):
        h.add(mk(now - 40 + i * 10, cpu_t=50 + i))
    r = h.query(minutes=60)
    assert r["total"] == 5
    assert [p["cpu_t"] for p in r["points"]] == [50.0, 51.0, 52.0, 53.0, 54.0]


def test_time_window_filters_old_samples():
    h = History(max_age=3600)
    now = time.time()
    h.add(mk(now - 3600))  # 恰好 1 小时前，已在窗口外
    h.add(mk(now - 600))
    h.add(mk(now))
    r = h.query(minutes=30)
    assert r["total"] == 2  # -600 与 0 在 30 分钟内


def test_prune_drops_beyond_max_age():
    h = History(max_age=60)
    now = time.time()
    h.add(mk(now - 120))  # 超过 max_age，add 时就该被裁掉
    assert len(h) == 0
    h.add(mk(now))
    assert len(h) == 1


def test_maxlen_bounds_memory():
    h = History(max_age=1e9, max_points=10)
    now = time.time()
    for i in range(100):
        h.add(mk(now + i))
    assert len(h) == 10


def test_downsample_caps_points():
    h = History(max_age=1e9, max_points=5000)
    now = time.time()
    for i in range(2000):
        h.add(mk(now + i, cpu_t=float(i % 100)))
    r = h.query(minutes=1e9, max_points=100)
    assert r["downsampled"] is True
    assert len(r["points"]) <= 100
    assert r["total"] == 2000


def test_downsample_preserves_peak():
    """降采样必须保留峰值 —— 否则 10 秒的 95°C 尖峰会被均值抹平。"""
    h = History(max_age=1e9, max_points=5000)
    now = time.time()
    for i in range(1000):
        h.add(mk(now + i, cpu_t=50.0))
    # 在中间插一个尖峰
    h.add(mk(now + 500.5, cpu_t=95.0))
    r = h.query(minutes=1e9, max_points=50)
    peaks = [p["cpu_t_peak"] for p in r["points"] if p["cpu_t_peak"] is not None]
    assert max(peaks) == 95.0
    # 同时均值不该被拉到 95
    avgs = [p["cpu_t"] for p in r["points"] if p["cpu_t"] is not None]
    assert max(avgs) < 95.0


def test_none_values_dont_break_aggregation():
    h = History(max_age=1e9, max_points=100)
    now = time.time()
    for i in range(300):
        h.add(mk(now + i, cpu_t=None if i % 3 else 60.0, sys_t=None))
    r = h.query(minutes=1e9, max_points=20)
    assert r["downsampled"] is True
    for p in r["points"]:
        assert p["sys_t"] is None
        assert p["sys_t_peak"] is None


def test_max_points_floor():
    """max_points 传 0/负数不能把 query 弄崩。"""
    h = History()
    h.add(mk(time.time()))
    r = h.query(minutes=60, max_points=0)
    assert r["buckets"] >= 0


def test_sample_dict_shape():
    s = mk(time.time())
    d = s.as_dict()
    assert set(d) == {
        "ts",
        "cpu_t",
        "sys_t",
        "cpu_rpm",
        "sys_rpm",
        "cpu_pwm",
        "sys_pwm",
        "mode",
    }


def test_history_thread_safe_smoke():
    """并发写 + 读不应抛异常（真实场景：控制线程写、HTTP 线程读）。"""
    import threading

    h = History(max_age=1e9, max_points=1000)
    now = time.time()
    errs = []

    def writer():
        try:
            for i in range(500):
                h.add(mk(now + i))
        except Exception as exc:  # pragma: no cover
            errs.append(exc)

    def reader():
        try:
            for _ in range(200):
                h.query(minutes=1e9, max_points=50)
        except Exception as exc:  # pragma: no cover
            errs.append(exc)

    ts = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errs == []


def test_peak_fields_present_in_both_paths():
    """降采样与否，点上的字段集合必须一致。

    否则前端得写两套逻辑：点少时没有 cpu_t_peak、点多了才有，
    峰值填充区会「有时候有、有时候没有」。
    """
    h = History(max_age=1e9, max_points=5000)
    now = time.time()
    for i in range(5):
        h.add(mk(now + i, cpu_t=50 + i))

    raw = h.query(minutes=1e9, max_points=100)
    assert raw["downsampled"] is False
    for p in raw["points"]:
        assert "cpu_t_peak" in p
        assert "sys_t_peak" in p
        # 未降采样时峰值等于自身
        assert p["cpu_t_peak"] == p["cpu_t"]

    for i in range(500):
        h.add(mk(now + 10 + i, cpu_t=float(50 + i % 20)))
    agg = h.query(minutes=1e9, max_points=20)
    assert agg["downsampled"] is True
    for p in agg["points"]:
        assert "cpu_t_peak" in p
        assert "sys_t_peak" in p
    assert set(raw["points"][0]) == set(agg["points"][0])
