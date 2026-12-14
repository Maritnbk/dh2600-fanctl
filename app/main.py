"""FastAPI 入口。"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from curve import CurveError
from fanctl import Controller
from fanio import FanIO, FanIOError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("fanctl.web")

TOKEN = os.environ.get("TOKEN", "").strip()
# INTERVAL 的钳制由 Controller.Settings 统一负责（见 _clamp_interval），
# 这里只做类型解析，避免两处逻辑漂移。
STATIC = Path(__file__).parent / "static"

bearer = HTTPBearer(auto_error=False)


def _token_ok(given: str | None) -> bool:
    """常量时间比较，避免通过响应时间逐字节猜 token。"""
    if not TOKEN:
        return True
    return given is not None and hmac.compare_digest(given, TOKEN)


def auth(cred: HTTPAuthorizationCredentials | None = Depends(bearer)):
    """TOKEN 未设置则不做鉴权（仅建议在内网且明确知晓时使用）。"""
    if not _token_ok(cred.credentials if cred else None):
        raise HTTPException(status_code=401, detail="unauthorized")
    return True


fan = FanIO(os.environ.get("FAN_PATH", "/it86/fan"))
# DATA_DIR 为空 → 纯内存模式（重启丢配置），/api/status 的 persist.enabled
# 会如实告诉 UI，而不是假装持久化了。
#
# INTERVAL 只作为「没有配置文件时的初值」：用户从 UI 改过并落盘后，
# 重启应该恢复用户的值，而不是被环境变量再覆盖回去。
ctrl = Controller(
    fan,
    data_dir=os.environ.get("DATA_DIR", "/data") or None,
    default_interval=os.environ.get("INTERVAL", "3"),
    # 推荐挂载：/sys -> /host/sys；旧的 /sys/class/hwmon -> /host/hwmon
    # 仍然可用（temps.py 会自动尝试 <前缀>/sys/class/hwmon 并保留兜底）。
    hwmon_root=os.environ.get("HWMON_ROOT", "/host/hwmon"),
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动自检：读不到转速说明权限不对（需要 root + CAP_DAC_OVERRIDE，见 README）
    try:
        rpm = fan.read()
        log.info("fan interface OK: %s", rpm)
    except FanIOError as exc:
        log.error("fan interface NOT readable: %s", exc)
        log.error("读 /it86/fan 需要 CAP_DAC_OVERRIDE（见 README「为什么容器内是 root」）")
    ctrl.start()
    yield
    ctrl.stop()


app = FastAPI(title="DH2600 Fan Control", docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------- 页面 ----------
@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


# ---------- API ----------
@app.get("/api/status")
def status(_=Depends(auth)):
    return ctrl.snapshot()


@app.get("/api/history")
def history(
    minutes: float = 60.0,
    points: int = 360,
    _=Depends(auth),
):
    """最近 `minutes` 分钟的历史采样，服务端已降采样。

    刷新页面不再丢历史；默认 1 小时，降采样到 ~360 点（画布够用且体积可控）。
    """
    # minutes 上限跟缓冲容量对齐，防止有人传 1e9 让服务端白算一遍
    minutes = max(1.0, min(float(minutes), ctrl.history.max_age / 60.0))
    return ctrl.history.query(minutes=minutes, max_points=points)


@app.get("/api/stream")
async def stream(request: Request, token: str | None = None):
    # EventSource 无法携带 Authorization 头，token 走 query 参数
    if not _token_ok(token):
        raise HTTPException(status_code=401, detail="unauthorized")

    async def gen():
        while True:
            if await request.is_disconnected():
                break
            yield f"data: {json.dumps(ctrl.snapshot(), ensure_ascii=False)}\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.exception_handler(CurveError)
async def _curve_error(_req: Request, exc: CurveError):
    """曲线校验失败 → 400，且把原因原样回给前端。

    前端拿到 detail 直接显示在编辑器下方；比 500 或静默保存有用得多。
    """
    return JSONResponse(status_code=400, content={"detail": str(exc)})


class UpdateReq(BaseModel):
    mode: str | None = Field(default=None, pattern="^(auto|manual|off)$")
    interval: float | None = None
    manual_cpu: int | None = Field(default=None, ge=1, le=255)
    manual_sys: int | None = Field(default=None, ge=1, le=255)
    cpu_curve: list[list[float]] | None = None
    sys_curve: list[list[float]] | None = None


@app.post("/api/settings")
def update_settings(req: UpdateReq, _=Depends(auth)):
    data = {k: v for k, v in req.model_dump().items() if v is not None}
    ctrl.update(**data)
    return ctrl.snapshot()


class PresetReq(BaseModel):
    name: str


@app.post("/api/preset")
def preset(req: PresetReq, _=Depends(auth)):
    if not ctrl.apply_preset(req.name):
        raise HTTPException(status_code=400, detail="unknown preset")
    return ctrl.snapshot()


@app.post("/api/ugos-curve")
def ugos_curve(_=Depends(auth)):
    if not ctrl.load_ugos_curve():
        raise HTTPException(status_code=404, detail="/host/default/dh2600.conf 不可读")
    return ctrl.snapshot()


@app.post("/api/handback")
def handback(_=Depends(auth)):
    """停手，把控制权交还 UGOS hwmonitor。"""
    ctrl.update(mode="off")
    return ctrl.snapshot()


@app.get("/api/config")
def export_config(_=Depends(auth)):
    """导出当前配置（可直接存成 settings.json 用）。"""
    return ctrl.settings.to_dict()


@app.put("/api/config")
def import_config(req: dict, _=Depends(auth)):
    """导入配置：整体替换，逐字段校验，坏值保持原样。"""
    ctrl.apply_config_dict(req)
    return ctrl.snapshot()


@app.post("/api/config/reset")
def reset_config(_=Depends(auth)):
    """恢复默认配置（不动风扇，只重置参数）。"""
    ctrl.reset_config()
    return ctrl.snapshot()


@app.get("/healthz")
def healthz():
    """/healthz 必须能反映「控制是否真的在工作」。

    旧实现只做 fan.read()：控制线程死掉、温度读不到、故障停手时它依然
    返回 200 {"ok": true}，容器编排与监控会被彻底骗过。
    """
    body = {"ok": True, "status": None, "alive": None, "mode": None, "reasons": []}

    try:
        fan.read()
    except FanIOError as exc:
        body["reasons"].append(f"fan interface unreadable: {exc}")

    alive = ctrl.is_alive()
    snap = ctrl.snapshot()
    body["alive"] = alive
    body["status"] = snap.get("status")
    body["mode"] = snap.get("settings", {}).get("mode")

    if not alive:
        body["reasons"].append("control thread not running")
    # fault 与 failed 都是「已停手、不在控制风扇」，健康检查必须报不健康。
    if snap.get("status") in ("fault", "failed"):
        body["reasons"].append(snap.get("message") or "control in fault state")

    body["ok"] = not body["reasons"]
    if body["ok"]:
        return body
    return JSONResponse(body, status_code=503)
