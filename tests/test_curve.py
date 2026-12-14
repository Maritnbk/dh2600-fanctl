"""曲线引擎：分段线性插值、边界、钳制、容错。"""

from __future__ import annotations

import pytest

from curve import (
    DEFAULT_CPU,
    DEFAULT_SYS,
    PRESETS,
    TEMP_MAX,
    TEMP_MIN,
    Curve,
    CurveError,
    from_ugos,
    validate_points,
)
from fanio import PWM_MAX, PWM_MIN


def test_none_temp_returns_min():
    assert Curve([(40, 100)]).pwm_for(None) == PWM_MIN


def test_empty_curve_returns_min():
    assert Curve([]).pwm_for(50) == PWM_MIN


def test_below_first_and_above_last():
    c = Curve([(40, 80), (60, 200)])
    assert c.pwm_for(30) == 80
    assert c.pwm_for(40) == 80
    assert c.pwm_for(60) == 200
    assert c.pwm_for(90) == 200


def test_linear_interpolation():
    c = Curve([(40, 80), (60, 200)])
    assert c.pwm_for(50) == 140


def test_unsorted_points_are_sorted():
    c = Curve([(60, 200), (40, 80)])
    assert c.pwm_for(50) == 140
    assert c.as_list() == [[40, 80], [60, 200]]


def test_duplicate_temp_does_not_divide_by_zero():
    """重复温度点不能触发 ZeroDivisionError。

    当前实现的取法是「第一个命中的分段」，即重复点里较小的 PWM 生效
    （先被 `temp <= pts[0][0]` 或前一段接住）。这里只锁住「不崩 + 结果来自
    这两个点之一」，避免把实现细节写死。
    """
    for pts in (
        [(50, 100), (50, 190)],
        [(40, 80), (50, 100), (50, 190), (60, 200)],
    ):
        v = Curve(pts).pwm_for(50)
        assert v in (100, 190)


def test_pwm_clamped_into_kernel_range():
    assert Curve([(40, -50)]).pwm_for(40) == PWM_MIN
    assert Curve([(40, 9999)]).pwm_for(40) == PWM_MAX


def test_from_list_tolerates_garbage():
    c = Curve.from_list([[40, 80], "bad", [None, 1], ["x", "y"], [60]])
    assert c.as_list() == [[40, 80]]


def test_from_list_none_and_empty():
    assert Curve.from_list(None).points == []
    assert Curve.from_list([]).points == []


def test_from_list_accepts_strings():
    c = Curve.from_list([["40", "80"], [60.5, 200.9]])
    assert c.as_list() == [[40, 80], [60.5, 200]]


def test_default_curves_monotonic():
    for curve in (DEFAULT_CPU, DEFAULT_SYS):
        pts = curve.as_list()
        assert pts == sorted(pts)
        pwms = [p for _, p in pts]
        assert pwms == sorted(pwms), "默认曲线 PWM 必须随温度单调不减"


def test_from_ugos_uses_conf_values():
    conf = {
        "cpu_temp_stop": 40,
        "cpu_temp_start": 50,
        "cpu_temp_mid0": 70,
        "cpu_temp_full": 78,
        "cpu_temp_max": 90,
        "fan_pwm_CPU_start": 70,
        "fan_pwm_CPU_mid0": 150,
        "fan_pwm_CPU_full": 200,
        "fan_pwm_CPU_max": 240,
        "hdd_temp_start": 38,
        "hdd_temp_max": 52,
        "fan_pwm_SYS_start": 60,
        "fan_pwm_SYS_full": 190,
        "fan_pwm_SYS_max": 230,
    }
    cpu, sysc = from_ugos(conf)
    assert cpu.pwm_for(40) == 70
    assert cpu.pwm_for(90) == 240
    assert sysc.pwm_for(52) == 230


def test_from_ugos_defaults_when_missing():
    cpu, sysc = from_ugos({})
    assert cpu.pwm_for(90) == 230
    assert sysc.pwm_for(55) == 235


def test_presets_shape():
    for name, p in PRESETS.items():
        assert PWM_MIN <= p["cpu"] <= PWM_MAX, name
        assert PWM_MIN <= p["sys"] <= PWM_MAX, name
        assert isinstance(p["label"], str)


# ---------- 用户输入校验（IMPROVEMENTS 5.1）----------
# 与 from_list 的宽容恢复不同，用户输入必须严格：填错要报错，
# 不能静默裁剪后保存出一条比用户以为更低的曲线。


def test_validate_rejects_empty():
    with pytest.raises(CurveError, match="至少需要 2 个断点"):
        validate_points([])


def test_validate_rejects_single_point():
    with pytest.raises(CurveError, match="至少需要 2 个断点"):
        validate_points([[50, 100]])


def test_validate_accepts_minimal_pair():
    assert validate_points([[40, 80], [70, 200]]) == [(40.0, 80), (70.0, 200)]


def test_validate_sorts_points():
    assert validate_points([[70, 200], [40, 80]]) == [(40.0, 80), (70.0, 200)]


def test_validate_rejects_duplicate_temp():
    with pytest.raises(CurveError, match="重复断点"):
        validate_points([[40, 80], [40, 120]])


def test_validate_rejects_out_of_range_temp():
    with pytest.raises(CurveError, match="超出"):
        validate_points([[40, 80], [999, 200]])


def test_validate_rejects_out_of_range_pwm():
    with pytest.raises(CurveError, match="PWM"):
        validate_points([[40, 0], [70, 999]])


def test_validate_rejects_nan():
    with pytest.raises(CurveError, match="NaN"):
        validate_points([[40, float("nan")], [70, 200]])


def test_validate_rejects_non_numeric():
    with pytest.raises(CurveError, match="必须是数字"):
        validate_points([[40, "abc"], [70, 200]])


def test_validate_rejects_bad_shape():
    with pytest.raises(CurveError, match="两个数"):
        validate_points([[40, 80, 1], [70, 200]])


def test_validate_rejects_too_many_points():
    pts = [[i, 100] for i in range(40, 40 + 20)]
    with pytest.raises(CurveError, match="最多"):
        validate_points(pts)


def test_validate_rejects_non_list():
    with pytest.raises(CurveError, match="必须是"):
        validate_points({"a": 1})


def test_validate_accepts_boundaries():
    # 边界值本身合法（含端点）
    pts = validate_points([[TEMP_MIN, PWM_MIN], [TEMP_MAX, PWM_MAX]])
    assert pts == [(TEMP_MIN, PWM_MIN), (TEMP_MAX, PWM_MAX)]
