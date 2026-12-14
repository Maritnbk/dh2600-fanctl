"""测试公共夹具：把 app/ 加进 sys.path，并提供 StubFan / 临时 hwmon 树。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# 代码用了 3.10+ 的 itertools.pairwise 和 3.10+ 的类型标注语法。
# 版本不对时 pytest 只会报一串 AttributeError（21 个用例一起红），
# 看不出根因 —— 这里直接给出可读的结论。
# ruff 的 UP036 认为 py312 目标下这个检查是死代码，但它存在的意义正是
# 服务 py312 之下的环境，所以保留（不是漏改）。
if sys.version_info < (3, 12):  # noqa: UP036
    raise RuntimeError(
        f"需要 Python 3.12+（当前 {sys.version.split()[0]}）。"
        "低版本会在 curve.py 报 itertools.pairwise 缺失。"
    )

APP_DIR = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP_DIR))

from fanio import FanIOError  # noqa: E402


class StubFan:
    """假的 /proc/it86/fan。

    - `rpm` 可随时改，`read()` 返回它的副本。
    - `writes` 记录 (cmd, pwm) 列表，用来断言控制循环写了什么。
    - `fail_read` / `fail_write` 让下一次调用抛 FanIOError。
    """

    def __init__(self, cpu: int = 480, sys: int = 0):
        self.rpm = {"cpu": cpu, "sys": sys}
        self.writes: list[tuple[str, int]] = []
        self.fail_read = False
        self.fail_write: set[str] = set()

    def read(self) -> dict:
        if self.fail_read:
            raise FanIOError("stub read failed")
        return dict(self.rpm)

    def set_cpu(self, pwm: int) -> None:
        if "cpu" in self.fail_write:
            raise FanIOError("stub cpu write failed")
        self.writes.append(("cpu", pwm))

    def set_sys(self, pwm: int) -> None:
        if "sys" in self.fail_write:
            raise FanIOError("stub sys write failed")
        self.writes.append(("sys", pwm))

    def last(self, key: str) -> int | None:
        for k, v in reversed(self.writes):
            if k == key:
                return v
        return None


@pytest.fixture
def fan() -> StubFan:
    return StubFan()


@pytest.fixture
def hwmon(tmp_path):
    """造一棵最小的 hwmon 树：coretemp + drivetemp + nvme + acpitz。

    返回 (root, setter)，setter(name, celsius) 修改某个传感器的温度。
    """
    root = tmp_path / "hwmon"
    root.mkdir()
    spec = {
        "hwmon0": ("coretemp", 45),
        "hwmon1": ("drivetemp", 38),
        "hwmon2": ("nvme", 41),
        "hwmon3": ("acpitz", 32),
    }
    for d, (name, temp) in spec.items():
        p = root / d
        p.mkdir()
        (p / "name").write_text(name + "\n")
        (p / "temp1_input").write_text(str(temp * 1000) + "\n")

    def setter(name: str, celsius: int, index: int = 1):
        for d, (n, _) in spec.items():
            if n == name:
                (root / d / f"temp{index}_input").write_text(str(celsius * 1000) + "\n")
                return
        raise KeyError(name)

    return root, setter


@pytest.fixture(autouse=True)
def _clear_hwmon_cache():
    """hwmon 目录缓存是模块级的，每个用例之间必须清掉。"""
    import temps

    temps.invalidate_cache()
    yield
    temps.invalidate_cache()


@pytest.fixture
def ctrl(fan, hwmon, tmp_path):
    """一个不启动线程的 Controller：hwmon 指向临时树，配置落盘到 tmp。"""
    from fanctl import Controller

    root, _ = hwmon
    c = Controller(
        fan,
        hwmon_root=str(root),
        default_dir=str(tmp_path / "nodefault"),
        data_dir=str(tmp_path / "data"),
    )
    return c
