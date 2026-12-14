"""HTTP 层：鉴权、/healthz 语义、SSE、配置导入导出。

用 FastAPI TestClient。lifespan 会被触发，所以必须先替换 main.ctrl，
否则会真的起一个去读 /host/hwmon、/it86/fan 的控制线程。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(fan, hwmon, tmp_path, monkeypatch):
    """返回 (client, ctrl)。每例一个干净实例，TOKEN 默认不设。"""
    import main
    from fanctl import Controller

    root, _ = hwmon
    c = Controller(
        fan,
        hwmon_root=str(root),
        default_dir=str(tmp_path / "nodefault"),
        data_dir=str(tmp_path / "data"),
    )
    # 不启动真实线程：测试直接调 _tick，避免后台轮询干扰断言
    monkeypatch.setattr(c, "start", lambda: None)
    monkeypatch.setattr(c, "stop", lambda: None)
    # 线程既然没起，is_alive() 自然为 False；但 /healthz 的「线程存活」
    # 分支会因此恒 503，测不到我们想测的东西。默认伪装成存活，
    # 需要测「线程死了」的用例单独覆盖。
    monkeypatch.setattr(c, "is_alive", lambda: True)
    monkeypatch.setattr(main, "ctrl", c)
    monkeypatch.setattr(main, "fan", fan)
    with TestClient(main.app) as client:
        yield client, c


def test_status_ok(api):
    client, _c = api
    r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["settings"]["mode"] == "auto"
    assert "persist" in body
    assert body["persist"]["enabled"] is True


def test_index_served(api):
    client, _ = api
    r = client.get("/")
    assert r.status_code == 200
    assert "DH2600" in r.text


def test_healthz_ok_when_running(api, fan):
    client, c = api
    c._tick()
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["status"] == "running"


def test_healthz_503_when_thread_dead(api, monkeypatch):
    client, c = api
    monkeypatch.setattr(c, "is_alive", lambda: False)
    r = client.get("/healthz")
    assert r.status_code == 503
    assert "control thread not running" in r.json()["reasons"]


def test_healthz_503_in_fault(api, monkeypatch, tmp_path):
    client, c = api
    monkeypatch.setattr(c, "hwmon_root", str(tmp_path / "nope"))
    c._tick()
    r = client.get("/healthz")
    assert r.status_code == 503
    assert r.json()["status"] == "fault"


def test_healthz_503_in_failed(api):
    client, c = api
    c._enter_failed("boom")
    r = client.get("/healthz")
    assert r.status_code == 503
    assert r.json()["status"] == "failed"


def test_healthz_503_when_fan_unreadable(api, fan):
    client, _ = api
    fan.fail_read = True
    r = client.get("/healthz")
    assert r.status_code == 503
    assert any("unreadable" in x for x in r.json()["reasons"])


def test_settings_update(api, fan):
    client, _c = api
    r = client.post("/api/settings", json={"mode": "manual", "manual_cpu": 120})
    assert r.status_code == 200
    assert r.json()["settings"]["mode"] == "manual"
    assert r.json()["settings"]["manual_cpu"] == 120


def test_settings_rejects_bad_mode(api):
    client, _ = api
    assert client.post("/api/settings", json={"mode": "turbo"}).status_code == 422


def test_settings_rejects_out_of_range_pwm(api):
    client, _ = api
    assert client.post("/api/settings", json={"manual_cpu": 0}).status_code == 422
    assert client.post("/api/settings", json={"manual_cpu": 300}).status_code == 422


def test_preset(api):
    client, _ = api
    r = client.post("/api/preset", json={"name": "silent"})
    assert r.status_code == 200
    assert r.json()["settings"]["mode"] == "manual"
    assert client.post("/api/preset", json={"name": "nope"}).status_code == 400


def test_handback(api):
    client, _ = api
    r = client.post("/api/handback")
    assert r.status_code == 200
    assert r.json()["settings"]["mode"] == "off"


def test_ugos_curve_missing_returns_404(api):
    client, _ = api
    assert client.post("/api/ugos-curve").status_code == 404


def test_ugos_curve_ok(api, tmp_path, monkeypatch):
    client, c = api
    d = tmp_path / "ugos"
    d.mkdir()
    (d / "dh2600.conf").write_text("cpu_temp_max=88\nfan_pwm_CPU_max=222\n")
    monkeypatch.setattr(c, "default_dir", str(d))
    r = client.post("/api/ugos-curve")
    assert r.status_code == 200
    assert r.json()["settings"]["cpu_curve"][-1] == [88, 222]


def test_config_export_import(api):
    client, _c = api
    client.post("/api/settings", json={"mode": "manual", "manual_sys": 111})
    cfg = client.get("/api/config").json()
    assert cfg["manual_sys"] == 111

    client.post("/api/settings", json={"mode": "auto", "manual_sys": 90})
    assert client.put("/api/config", json=cfg).status_code == 200
    assert client.get("/api/status").json()["settings"]["manual_sys"] == 111


def test_config_import_garbage_is_survivable(api):
    client, _c = api
    before = client.get("/api/config").json()
    assert client.put("/api/config", json={"mode": "bad", "interval": []}).status_code == 200
    assert client.get("/api/config").json()["mode"] == before["mode"]


def test_config_reset(api):
    client, _c = api
    client.post("/api/settings", json={"manual_cpu": 200, "interval": 8})
    r = client.post("/api/config/reset")
    assert r.status_code == 200
    body = r.json()
    assert body["settings"]["manual_cpu"] == 110
    assert body["settings"]["interval"] == 8, "interval 是用户对节奏的选择，reset 应保留"


async def _first_frame(main, request, token=None):
    """取 SSE 的第一帧，然后主动关闭生成器。

    生成器是无限循环（每 2 秒推一次快照），走 TestClient 的
    `client.stream()` 会在关闭时卡在等待流结束上；直接驱动生成器
    才能既验证首帧、又不阻塞。
    """
    response = await main.stream(request, token=token)
    assert response.media_type == "text/event-stream"
    gen = response.body_iterator
    try:
        return await gen.__anext__()
    finally:
        await gen.aclose()


class FakeRequest:
    async def is_disconnected(self):
        return False


def test_stream_emits_snapshot(api):
    import asyncio

    import main

    _client, _c = api
    resp = asyncio.run(_first_frame(main, FakeRequest()))
    assert resp.startswith("data: ")
    assert json.loads(resp[6:])["settings"]["mode"] == "auto"


# ---------- 鉴权 ----------


def test_token_required_when_configured(api, monkeypatch):
    import main

    client, _c = api
    monkeypatch.setattr(main, "TOKEN", "s3cret")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert client.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_token_not_required_when_empty(api, monkeypatch):
    import main

    client, _ = api
    monkeypatch.setattr(main, "TOKEN", "")
    assert client.get("/api/status").status_code == 200


def test_stream_accepts_query_token(api, monkeypatch):
    import asyncio

    import main

    client, _ = api
    monkeypatch.setattr(main, "TOKEN", "s3cret")
    assert client.get("/api/stream?token=bad").status_code == 401
    # 正确 token 时不该被 401 挡住；分帧细节由 test_stream_emits_snapshot 覆盖
    resp = asyncio.run(_first_frame(main, FakeRequest(), token="s3cret"))
    assert resp.startswith("data: ")


def test_healthz_needs_no_token(api, monkeypatch):
    """编排系统的健康检查不能要求鉴权，否则容器永远 unhealthy。"""
    import main

    client, _ = api
    monkeypatch.setattr(main, "TOKEN", "s3cret")
    assert client.get("/healthz").status_code == 200


def test_token_compare_is_constant_time(api, monkeypatch):
    import main

    monkeypatch.setattr(main, "TOKEN", "abc")
    assert main._token_ok("abc") is True
    assert main._token_ok("abd") is False
    assert main._token_ok(None) is False
    monkeypatch.setattr(main, "TOKEN", "")
    assert main._token_ok(None) is True


# ---------- 历史接口（IMPROVEMENTS 5.3）----------


def test_history_empty(api):
    client, _ = api
    r = client.get("/api/history")
    assert r.status_code == 200
    body = r.json()
    assert body["points"] == []
    assert body["total"] == 0


def test_history_records_after_tick(api):
    """_tick 之后历史里应该有数据 —— 采样点在 _loop 里，测试直接调 _record_sample。"""
    client, c = api
    c._tick()
    c._record_sample()
    body = client.get("/api/history").json()
    assert body["total"] == 1
    p = body["points"][0]
    assert p["cpu_t"] is not None
    assert p["cpu_pwm"] is not None


def test_history_records_none_when_stopped(api):
    """off 模式下 applied 为 None，历史要如实反映「没在控制」。"""
    client, c = api
    c.update(mode="off")
    c._tick()
    c._record_sample()
    p = client.get("/api/history").json()["points"][0]
    assert p["cpu_pwm"] is None
    assert p["sys_pwm"] is None


def test_history_minutes_clamped(api):
    client, _ = api
    r = client.get("/api/history", params={"minutes": 1e9})
    assert r.status_code == 200
    # 上限被钳到缓冲容量（3600s = 60min）
    assert r.json()["minutes"] <= 60.0


def test_history_points_param(api):
    client, c = api
    for _ in range(50):
        c._record_sample()
    body = client.get("/api/history", params={"points": 5}).json()
    assert len(body["points"]) <= 5
    assert body["downsampled"] is True


# ---------- 曲线校验的 HTTP 语义（IMPROVEMENTS 5.1）----------


def test_empty_curve_rejected_with_400(api):
    """实测旧实现：空曲线返回 200，之后 pwm_for 恒返回 PWM_MIN。"""
    client, c = api
    r = client.post("/api/settings", json={"cpu_curve": []})
    assert r.status_code == 400
    assert "至少需要" in r.json()["detail"]
    # 配置不能被改掉
    assert len(c.settings.cpu_curve.points) == 5


def test_duplicate_temp_rejected(api):
    client, _ = api
    r = client.post("/api/settings", json={"cpu_curve": [[50, 100], [50, 200]]})
    assert r.status_code == 400
    assert "重复" in r.json()["detail"]


def test_bad_curve_does_not_partially_apply(api):
    """CPU 合法、系统非法时，CPU 不能已经被改掉。"""
    client, c = api
    before = c.settings.cpu_curve.as_list()
    r = client.post(
        "/api/settings",
        json={"cpu_curve": [[40, 80], [70, 200]], "sys_curve": [[30, 70]]},
    )
    assert r.status_code == 400
    assert c.settings.cpu_curve.as_list() == before


def test_valid_curve_saved(api):
    client, c = api
    r = client.post("/api/settings", json={"cpu_curve": [[40, 80], [70, 200]]})
    assert r.status_code == 200
    assert c.settings.cpu_curve.as_list() == [[40, 80], [70, 200]]
