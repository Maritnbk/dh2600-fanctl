# dh2600-fanctl 改进建议

> 审查对象：`Maritnbk/dh2600-fanctl` @ `30343fb`（2026-10-20，`fix: 手动 PWM 设定值数秒后失效`）
> 审查方式：静态阅读 + 在真实 DH2600（内网地址已隐去，内核 `6.18.15`）上实测
> 结论：**核心思路（持续写入 + 异常即停手）是对的，但安全兜底有几处实际没有生效**。下面按严重度排列。

---

## 0. 摘要

| 级别 | 问题 | 影响 |
|---|---|---|
| **P0** | 温度采集失败时不是「满转」而是写下限 PWM | 挂载异常 → 风扇长期低速/停转，UI 仍显示「运行中」 |
| **P0** | 手动模式完全绕过 PWM 下限 | 滑块拖到 1 → 实测两路风扇 **0 RPM** 停转 |
| **P0** | 硬盘温度根本没被读到（drivetemp 被两处逻辑过滤） | 系统风扇只跟 NVMe/主板走，**硬盘过热不降不转** |
| **P0** | `/healthz` 不看控制状态 | 风扇停转时仍返回 200，Docker 健康检查形同虚设 |
| **P1** | 停转保护在挂起期间会不断续期 | 「停手 5 分钟」实际可变成无限期，且只告警一次 |
| **P1** | `state.message` 永不清除 | 恢复后 UI 一直挂着「风扇停转」横幅 |
| **P1** | 接口读失败仍继续写 PWM | README 承诺的「接口异常 → 停手」未实现 |
| **P1** | 配置无持久化 | 容器重启后曲线/模式/手动值全部丢失 |
| **P2** | `INTERVAL` 环境变量未钳制 | `INTERVAL=0` → 忙循环打满 CPU |
| **P2** | 每个 tick 走 3028 个目录 | 单次采集 ~100ms，纯浪费 |
| **P2** | 无任何测试 / lint / 依赖扫描 | 上述 P0 问题都是可被单测拦住的 |
| **P3** | 曲线编辑器不能增删断点、无 TZ、README 与代码不符 | 体验与可信度 |

**进度**：P0 全部 5 项 + P1 全部 4 项 + `INTERVAL` 钳制已完成（§8 第一批、§9 第二批）；
P2 工程化全部完成（§10 第三批：89 项单测、ruff、CI 门禁、只挂 `/sys`、最小 capability、
`.dockerignore`、`TZ`、依赖哈希、CI 注入面）。
剩余：P3 体验项（曲线增删点、历史持久化、README 同步）。

---

## 1. 验证环境与实测数据

在 NAS 上实测（`<user>@<nas-ip>`，需 root 读 `/proc/it86/fan`）：

```
$ uname -r                     → 6.18.15
$ ls -l /proc/it86/            → --w--w--w- fan        (0222，写不需要 root)
$ cat /proc/it86/fan           → cpufan speed:470 / sysfan1 speed:490
$ lsmod | grep it86            → ug_it86x_sio_dh2600
$ ps aux | grep hwmonitor      → /usr/sbin/hwmonitor   (PID 2400，一直在跑)
```

**关键实测数字**（后续判断都基于这些）：

| 测量项 | 结果 |
|---|---|
| 单次写 `cpu 60` 后 hwmonitor 抢回时间 | **约 20 秒**（RPM 从 1071 掉回 288） |
| CPU 风扇 PWM=1 | **0 RPM**（停转） |
| CPU 风扇 PWM=10 | ~254 RPM |
| 系统风扇 PWM=10 / 20 | **多次读到 0 RPM** |
| 系统风扇 PWM=22–32 | ~400 RPM（稳定） |
| 容器内可见 hwmon | **3 个**：acpitz / coretemp / nvme |
| 宿主机实际 hwmon | **5 个**：+ 2 个 drivetemp（对应 sda/sdb 两块 7.3T 硬盘） |
| `read_temps()` 单次耗时 | ~0.10s（因走了 `os.walk` 兜底，遍历 3028 个目录） |
| 容器内存 / CPU | 40 MiB / 0.25% |
| 镜像大小 | 158 MB |

> README 写的「CPU 风扇约 27 秒」实测是 **约 20 秒**；「系统风扇约 3 分钟」本次未单独复测。

---

## 2. P0：安全兜底实际没生效

### 2.1 温度读不到时写的是下限，不是满转

`app/fanctl.py:203-213`：

```python
target = {
    "cpu": max(self.settings.cpu_curve.pwm_for(temps.get("cpu")), self.settings.cpu_pwm_floor),
    "sys": max(
        self.settings.sys_curve.pwm_for(temps.get("sys_max") or temps.get("max")),
        self.settings.pwm_floor,
    ),
}
```

`Curve.pwm_for(None)` 返回 `PWM_MIN`（`app/curve.py:17-18`），再被 `max(..., floor)` 抬到 40 / 20。

**实测**（模拟所有温度缺失）：

```
J) ALL temps missing -> target: {'cpu': 40, 'sys': 20}  trip: False
```

也就是说：**挂载坏了 → 控制器安静地以 CPU 40 / 系统 20 写下去，永不报警**。而系统风扇在 PWM=20 时实测多次为 0 RPM。

这与项目自己的设计原则（「所有异常路径的终点都是停手」，README 第 5 节）直接冲突。温度是这套闭环的唯一输入，没有输入就等于开环。

**建议**：把「无温度」当最高优先级故障处理。

```python
# fanctl.py
def _tick(self):
    temps = read_temps(self.hwmon_root)
    if temps.get("cpu") is None and temps.get("sys_max") is None:
        self._set(status="error", last_error="所有温度源不可读")
        self._suspend(seconds=300, reason="温度源不可读，停手交由 UGOS")
        return
```

并区分「CPU 温度缺失」与「系统温度缺失」：单路缺失时该路直接满转（或停手），不要用另一路的温度顶替。

### 2.2 系统风扇的兜底会拿 CPU 温度顶替

`app/fanctl.py:209`：`temps.get("sys_max") or temps.get("max")`

`max` 是**含 CPU 在内**的全场最高温（`app/temps.py:61`）。所以一旦 `sys_max` 为 `None`（NVMe 与 acpitz 都读不到），系统风扇会按 CPU 温度转 —— 而系统风扇管的是硬盘，CPU 温度对它毫无意义。更糟的是这个值通常偏高，会让系统风扇**异常狂转**，掩盖了「硬盘温度其实读不到」这个事实。

**建议**：删掉这个 `or`。`sys_max is None` → 走 2.1 的故障路径。

### 2.3 手动模式绕过 PWM 下限

`app/fanctl.py:196-200`：手动分支直接用 `manual_cpu` / `manual_sys`，**没有** `max(..., cpu_pwm_floor)`。下限只在 auto 分支（2.1 那段）生效。

而 API 允许 `manual_cpu: ge=1`（`app/main.py:100`），前端滑块 `min="1"`（`app/static/index.html:423` 的 `#sl-cpu`）。

**实测**：`POST /api/settings {"mode":"manual","manual_cpu":1,"manual_sys":1}` →

```
applied= {'cpu': 1, 'sys': 1}  rpm= {'cpu': 0, 'sys': 0}  status= running
```

**两路风扇直接停转，状态还是 running。** 约 25 秒后停转保护才介入（见 3.1），而且它只是「停手」—— 此时硬盘已经在无风状态下烤了半分钟。

**建议**：下限是硬保护，应该对三种模式统一生效，且应在**入口**钳制而不是在计算时钳制。

```python
def _clamp_manual(self, v: int, floor: int) -> int:
    return max(floor, min(PWM_MAX, int(v)))
```

同时把 `pwm_floor` 默认从 20 抬到 **30**：实测系统风扇在 10–20 区间多次读到 0 RPM，22 以上才稳定在 ~400 RPM。20 正好压在临界线上。

### 2.4 硬盘温度从未被读到

这是最容易被忽略、但实际影响最大的一条。宿主机上明明有两块盘：

```
$ cat /sys/class/hwmon/hwmon3/temp1_input  → 30000  (drivetemp, sda)
$ cat /sys/class/hwmon/hwmon4/temp1_input  → 31000  (drivetemp, sdb)
```

但容器里的控制器只看到 3 个传感器，`sys_max` 永远是 NVMe 的 32°C：

```
$ docker exec fanctl-probe python3 -c "...print(read_temps('/host/hwmon'))"
temps: {'cpu': 57, 'nvme': 32, 'chipset': 28, 'sys_max': 32, ...}
```

两处独立的 bug 叠加：

**(a) 传感器名白名单里没有 `drivetemp`** —— `app/temps.py:47-52`：

```python
if name == "coretemp":
    cpu_cores.append(celsius)
elif name == "nvme":
    nvme.append(celsius)
elif name in ("acpitz", "k10temp", "zenpower"):
    chipset = celsius if chipset is None else max(chipset, celsius)
# drivetemp 落空，被静默丢弃
```

**(b) `/sys/devices` 遍历的深度上限把 drivetemp 剪掉了** —— `app/temps.py:96`：

```python
if root.count(os.sep) - alt.count(os.sep) > 6:
    subdirs[:] = []
```

drivetemp 的真实路径是 `/sys/devices/pci0000:00/0000:00:17.0/ata1/host0/target0:0:0/0:0:0:0/hwmon/hwmon3`，相对 `/host/devices` 的深度是 **8**（父目录 `hwmon` 是 7），而 `hwmon` 目录里没有 `name` 文件。所以整个分支被剪掉。

**实测对比**：

```
maxdepth=6  -> 3 hwmon: ['acpitz', 'coretemp', 'nvme']
maxdepth=8  -> 5 hwmon: ['acpitz', 'coretemp', 'drivetemp', 'nvme']
```

**后果**：系统风扇曲线（用的是 UGOS 的 `hdd_temp_stop/start/mid0/full/max` 断点，`app/curve.py:67-75`）实际上被喂的是 NVMe 温度。硬盘满载升到 50°C 时，系统风扇依然按 32°C 在转。

**建议**：

1. 把 `drivetemp`（以及 `sata_*`）加入传感器处理，单独归为 `hdd`：

```python
elif name in ("drivetemp", "sata_hdd"):
    hdd.append(celsius)
```

2. 系统风扇温度源改成 `max(hdd, nvme, chipset)`，并**优先用 hdd**（它才是 UGOS 曲线原本针对的对象）。
3. 深度上限改成 `> 10`，或干脆不设限（见 5.2 的性能优化）。
4. 另外：`drivetemp` 默认**没有加载**（`lsmod` 为空，`/etc/modules-load.d/` 也无配置）。需要文档补一句 `modprobe drivetemp`，或让容器启动时提示「未发现硬盘温度源」。

### 2.5 `/healthz` 不看控制状态

`app/main.py:138-144` 只验证 `/proc/it86/fan` 可读，就返回 200。

**实测**：风扇已停转（`rpm: {'cpu': 0, 'sys': 0}`）时：

```
$ curl -s -w " [%{http_code}]\n" http://127.0.0.1:2601/healthz
{"ok":true} [200]
```

于是 `docker-compose.yml:28-33` 的健康检查永远是 healthy，`restart: unless-stopped` 也永远不会被触发。

**建议**：健康 = 接口可读 **且** 控制循环在跑 **且** 未处于 error/suspended（suspended 是「主动停手」，可以算 healthy，但要能区分）。

```python
@app.get("/healthz")
def healthz():
    snap = ctrl.snapshot()
    ok = snap["status"] in ("running", "suspended") and snap["last_error"] == ""
    code = 200 if ok else 503
    return JSONResponse(
        {"ok": ok, "status": snap["status"], "last_error": snap["last_error"]}, status_code=code
    )
```

并考虑给 compose 加一个外部 watchdog（如 `willfarrell/autoheal`），因为容器**进程还活着但控制线程挂了**这种情况，`restart` 策略救不了。

---

## 3. P1：功能缺陷

### 3.1 停转保护会自我续期

`app/fanctl.py:247-270`。触发后 `_rpm_zero_since = None`（第 270 行），但下一轮 tick 里 `_check_stall` 又会在 RPM 仍为 0 时重新计时，30 秒后再触发一次，把 `suspend_until` 再推后 300 秒。

**实测**（模拟 RPM 恒为 0）：

```
C) t=+  0s suspend_until=-1000.0
C) t=+ 35s suspend_until=335.0
C) t=+105s suspend_until=405.0
C) t=+175s suspend_until=475.0     ← 不断续期
```

真实日志里也有这个模式（`2026-11-18 06:50:42` 到 `06:57:16`，7 分钟内触发了 9 次）。

后果：风扇真坏了的时候，「停手 5 分钟」变成**永久停手**，而且只在第一次打 ERROR 日志、只写一次 `message`，之后再没有任何升级动作（无 webhook、无退出、无重启）。

**建议**：

- 挂起期间跳过 `_check_stall`（挂起本来就不写，转速为 0 是预期的）。
- 加计数：连续 N 次挂起 → 进入 `failed` 终态，写一条显眼日志并（可选）发通知。
- 续期本身可能反而是想要的，那就把语义说清楚，别在 README 里写「5 分钟」。

### 3.2 `message` 永不清除

`app/fanctl.py:52` 初始化为 `""`，`:269` 写入告警，**全项目再没有任何地方把它清空**。

**实测**：

```
B) after returning to auto, state['message'] = '风扇停转，已停手 5 分钟交由 UGOS 接管'
```

前端 `app/static/index.html:588-590` 只要 `s.message` 非空就显示黄色横幅。所以风扇恢复正常、切回 auto 之后，UI 会一直挂着「风扇停转」—— 用户无法判断这是当前状态还是历史状态。

**建议**：`message` 应该和状态一起管理。最小改法：在 `_tick` 成功写完后清空；更好的做法是把它换成 `events: [{ts, level, text}]` 最近 N 条事件列表，UI 展示为可折叠的历史。

### 3.3 接口读失败时仍然继续写

`app/fanctl.py:160-164`：

```python
try:
    rpm = self.fan.read()
except FanIOError:
    rpm = {"cpu": None, "sys": None}
```

读失败被吞掉，然后照常往下算目标、照常写。README「安全机制」表格里写的是：

| 接口异常 | 读写连续抛错 | 停手 + UI 告警 |

**实测**（模拟 `read()` 抛异常）：

```
K) fan.read() raises -> writes performed: [('cpu', 40), ('sys', 20)]  status: running
   suspend_until = 0.0   ← 没有停手
```

写失败时同理：`_loop` 只是把 status 设成 `error`，`mode` 仍是 `auto`，下一轮继续尝试。这本身合理（重试），但和文档承诺不符，而且**没有任何重试上限**。

**建议**：读失败计入连续错误计数，超过阈值（比如 3 次）→ 停手。写失败同样计数。计数器在成功时归零。顺便把 `last_error` 在恢复后清空（现在也是永不清除）。

### 3.4 配置无持久化

全项目搜索 `json.dump` / `sqlite` / `pickle` / 写文件，除了 `fanio._write()` 之外没有任何落盘。模式、间隔、手动 PWM、两条曲线**全在内存里**。

后果：`docker compose up -d` 升级一次，用户调好的曲线就没了，回到 `DEFAULT_CPU` / `DEFAULT_SYS`。而且升级后容器默认是 `auto` 模式，会**立刻用默认曲线接管风扇**，用户可能完全没意识到。

**建议**：加一个 `/data/settings.json`（compose 里挂个 named volume），启动时加载、`update()` 后 debounce 保存。同时提供 `GET/PUT /api/settings` 的完整导出导入。

### 3.5 `INTERVAL` 环境变量没钳制

`app/main.py:26,43`：

```python
INTERVAL = float(os.environ.get("INTERVAL", "3"))
...
ctrl.settings.interval = INTERVAL  # 直接赋值，绕过 update() 里的钳制
```

钳制逻辑只存在于 `Controller.update()`（`app/fanctl.py:106`，`max(1.0, min(30.0, ...))`）。

**实测**：

```
D) interval set directly = 0.0 (no clamp)
N) wait(0.0) returned after 0.0000s -> immediate, busy loop
```

`INTERVAL=0` 或拼写错误导致空串 → `ValueError` 直接崩在 import 阶段（更难查）。`INTERVAL=0` → 死循环写 PWM，两路风扇被高频重写，同时 CPU 打满。

**建议**：把钳制下沉到 `Settings` 的 `__post_init__` 或做成 property setter，让所有入口都经过它；`float()` 包 try/except 并回落到默认值 + 一条 WARN 日志。

顺带：`min(30.0, ...)` 的上限 30 秒也偏大 —— 实测 hwmonitor 约 20 秒就抢回 CPU 风扇，`INTERVAL=30` 意味着有 10 秒 CPU 风扇处于 UGOS 控制。上限建议 10。

---

## 4. P2：健壮性与工程化

### 4.1 计时用 `time.time()` 而不是 `time.monotonic()`

`app/fanctl.py:158`（`now = time.time()`）、`:267`（`suspend_until = now + 300`）。

NAS 会做 NTP 校时，系统时间跳变会让「停手 5 分钟」瞬间失效或延长到几小时。应该用 `time.monotonic()` 做所有间隔/超时计算，只在展示时用 `time.time()`。

### 4.2 每个 tick 走 3028 个目录

`app/temps.py:73-98` 的 `_iter_hwmon_dirs`：只要 `glob('/host/hwmon/hwmon*')` 拿不到可用目录，就退化成遍历整个 `/host/devices`。

而 `/sys/class/hwmon` 挂进来的是**相对符号链接**（实测容器内 `os.path.isdir()` 全部为 False），所以**每一轮都会走兜底分支**：

```
run0 0.100s   ← 每 2 秒一次，永远如此
```

**建议**：目录列表可以缓存（hwmon 拓扑只在加载/卸载模块时变化），或者干脆换个挂载方式 —— 实测**只挂 `/sys` 一个目录就能解析符号链接**：

```
/host/sys/class/hwmon/hwmon0 resolves=True acpitz
/host/sys/class/hwmon/hwmon3 resolves=True drivetemp   ← 而且 drivetemp 也能看到
```

这样 `read_temps` 变成纯 glob，耗时降到微秒级，顺便解决 2.4(b)。代价是容器里多看到一堆 sysfs，但都是只读。

### 4.3 没有任何测试

项目零测试、零 lint 配置、零类型检查。上面 P0 里的 2.1 / 2.2 / 2.3 / 3.1 / 3.2 / 3.5 **每一条都能被一个 20 行的单测拦住**。

建议最小起步：

- `pytest` + 一个 `StubFan`（读返回固定 RPM，写记录调用），对 `Controller._tick()` 断言目标 PWM。
- 关键用例：温度全缺失 → 应满转/停手（而不是 40/20）；手动 PWM=1 → 应被抬到下限；`suspend` 期间 RPM=0 → 不应续期。
- `ruff` 做 lint + format。
- CI 里跑 `pytest` + `ruff check`，别只 build 镜像。

### 4.4 CI 有 shell 注入面

`.github/workflows/docker.yml:47-51`：

```yaml
REF_TYPE="${{ github.ref_type }}"
REF_NAME="${{ github.ref_name }}"
```

GitHub 表达式直接插进 `run:` 脚本。分支名/标签名允许包含 `$(...)`、反引号等字符，虽然本仓库只有自己推送，但这是标准的 Actions 注入模式。应改成通过 `env:` 传入（环境变量不参与 shell 解析）：

```yaml
env:
  REF_TYPE: ${{ github.ref_type }}
  REF_NAME: ${{ github.ref_name }}
```

另外：

- `docker/build-push-action` 未固定 digest，`latest` 默认跟随，生产环境建议同时发布 `sha-<short>` 标签并支持按 digest 固定。
- 没有镜像漏洞扫描（Trivy / Grype）和 SBOM。
- PR 触发时 `permissions` 仍给了 `packages: write`，可以收紧。

### 4.5 容器以 root + 全 capability 运行

`Dockerfile:32-33` 注释说明「读转速需要 CAP_DAC_OVERRIDE」，这个判断是对的，但结论过头了 —— **只需要这一个 capability，不需要 root**。

**实测**（保留 `dac_override` 降到 uid 1000）：

```
$ docker run --cap-add DAC_OVERRIDE ... setpriv --reuid=1000 ... python3 -c "print(open('/it86/fan').read())"
cpufan speed:460
sysfan1 speed:404        ← 成功
```

建议：

```yaml
user: "1000:1000"
cap_drop: [ALL]
cap_add: [DAC_OVERRIDE]
read_only: true
tmpfs: [/tmp]
security_opt: [no-new-privileges:true]
```

注意要同步改 README 里「用 `-u 1000:1000` 会读不到转速」那段 —— 缺的是 capability，不是 uid。

### 4.6 其它

- **无 `.dockerignore`**：构建上下文把 `.git/`（含完整历史）一起发给 daemon，慢且不必要。
- **pip 未做哈希校验**：`requirements.txt` 只有版本号，没有 `--require-hashes`。供应链风险，虽然小。
- **`on_event` 已废弃**：`app/main.py:48,60` 用的 `@app.on_event` 在新版 FastAPI 里是 deprecated，应换成 `lifespan`。
- **鉴权用 `!=` 比较**（`app/main.py:36`）：非常量时间，理论上有计时侧信道。用 `secrets.compare_digest`。
- **SSE 的 token 走 query 参数**（`app/main.py:78-81`）：虽然 `--no-access-log` 关掉了访问日志，但浏览器历史、代理日志、Referer 都可能泄露。可以考虑用短期一次性 ticket 换 SSE 连接。
- **`snapshot()` 是浅拷贝**（`app/fanctl.py:76-77`）：`rpm` / `applied` / `temps` 都是共享引用，控制线程正在改，`json.dumps` 时可能序列化出撕裂的数据（比如 `rpm` 里 cpu 是新的、sys 是旧的）。建议 `copy.deepcopy` 或用不可变快照。
- **`state["applied"]` 在挂起后不更新**：实测挂起时 UI 仍显示 `applied={'cpu':1,'sys':1}`，而风扇实际由 hwmonitor 控制在别的转速。建议挂起时把 `applied` 置 `None`，UI 显示「已交还」。
- **写入计数语义混乱**：`state["writes"]` 每次 tick 加 2（两路风扇各一次），UI 标签是「写入次数」。要么改成 tick 计数，要么改标签。
- **`docker-compose.yml` 里没有 `TZ`**：容器日志实测是 UTC（`2026-10-30 03:11:18`），和 NAS 本地时间差 8 小时，排查时很容易看错。加 `TZ=Asia/Shanghai`。
- **`restart: unless-stopped` 救不了进程内挂死**：健康检查不可信（见 2.5），需要外部 watchdog。

---

## 5. P3：UI / 文档

### 5.1 曲线编辑器功能不全 — ✅ 已修复（§11.1）

`app/static/index.html:660-674` 的 `renderCurves()` 只渲染已有的断点，**没有增删按钮**。默认曲线是 5 个点，用户就只能有 5 个点。

其它小问题：

- 输入时只置 `state.editing = true`，没有任何「未保存」提示，误刷新就丢了。
- `readCurve()`（`app/static/index.html:676-686`）静默丢弃非法值，用户填错了没有任何反馈。
- 保存前不做校验：可以保存空曲线（实测 `{"cpu_curve":[]}` 返回 200），之后 `pwm_for()` 返回 `PWM_MIN`，又回到 2.1 那个问题。
- 曲线断点没有「至少 2 个点」「温度严格递增」的约束，重复温度点行为未定义（`Curve.pwm_for` 遇到 `t1 == t0` 时返回 `p1`，`app/curve.py:26-27`）。

### 5.2 仪表盘量程写死

`app/static/index.html:475`：`const SCALE = { cpu: 4600, sys: 2100 };`

实测 CPU 风扇最高约 3800–4300 RPM，系统风扇约 1900。写死量程意味着换风扇/换机型后仪表盘失真。建议由后端在 `snapshot()` 里提供 `rpm_scale`，或按运行期观测到的最大值自适应。

### 5.3 历史曲线不持久 — ✅ 已修复（§11.2）

`state.hist` 存在前端内存里，刷新页面就清空，最多 80 个点（约 2.6 分钟）。想看点历史趋势只能一直开着页面。建议后端保留环形缓冲区（比如 1 小时），通过 `/api/history` 提供。

### 5.4 README 与实现不符

| README 说法 | 实际 |
|---|---|
| 「接口异常 → 读写连续抛错 → 停手 + UI 告警」 | 只设 `status=error`，**不停止写入**（见 3.3） |
| 「停手 5 分钟，交给 UGOS」 | 挂起期间会不断续期（见 3.1） |
| 「`INTERVAL` 默认 2 秒」 | `docker-compose.yml` 是 2，但代码默认 3（`app/main.py:26`） |
| 「CPU 风扇约 27 秒」抢占周期 | 实测约 **20 秒** |
| 「系统风扇钳到 20」 | 实测 PWM=20 时系统风扇多次为 0 RPM，20 偏低（见 2.3） |
| 「用 `-u 1000:1000` 跑容器会导致读不到转速」 | 这条本身是对的，但**原因**不是缺 cap：非 root 时 Docker 会把能力集清空，加 `--cap-add` 也没用（见 §10.2 实测表） |
| 「所有异常路径的终点都是停手」 | 温度缺失 / 读失败两条路径都不停手（见 2.1、3.3） |

README 的整体质量很高（这是这个项目最大的优点之一），正因为如此，**这些不一致比没有文档更危险** —— 用户会基于文档假设自己有保护。

> 前三批实施过程中已逐条把 README 改到与实现一致：异常路径、挂起语义、`manual` 下限、
> 抢占周期、`INTERVAL` 默认值与钳制、capability 配置、`/sys` 挂载、镜像大小与标签规则、
> 本地开发与测试流程、常见问题排查顺序。剩余的是随第四批一起收尾的小项。

---

## 6. 建议的实施顺序

**第一批（安全）— ✅ 已完成，见 §8**

1. 温度缺失 → 停手 + 报警（2.1、2.2）
2. 手动模式套用 PWM 下限，`pwm_floor` 20 → 30（2.3）
3. 系统风扇接入 `drivetemp`，修掉深度剪枝（2.4）
4. `/healthz` 纳入控制状态（2.5）
5. `INTERVAL` 钳制下沉（3.5）

**第二批（可观测性）— ✅ 已完成，见 §9**

6. 挂起不续期 + 连续失败进终态（3.1）
7. `message` / `last_error` 生命周期（3.2、3.3）
8. 读失败计数 → 停手（3.3）
9. 配置持久化（3.4）

**第三批（工程化）— ✅ 已完成，见 §10**

10. 单测 + ruff + CI（4.3、4.4）
11. 只挂 `/sys` 替掉 `os.walk`，顺便降 CPU（4.2）
12. 最小 capability（4.5）
13. `.dockerignore`、`TZ`、依赖哈希（4.6）

> **4.5 的原始结论已被实测推翻**：原文说「只需要一个 capability，不需要 root」，
> 但 DH2600 上实测非 root 时 Docker 会清空有效能力集（`CapEff=0`），
> 加 `DAC_OVERRIDE` 也不生效 —— 非零 UID 下能力不可用。可行方案是
> **root + `cap_drop: ALL` + `cap_add: DAC_OVERRIDE`**。详见 §10.2。

**第四批（体验）— ✅ 已完成，见 §11**

14. 曲线增删点 + 校验 + 未保存提示（5.1）
15. 历史持久化（5.3）
16. 收尾 README 剩余小项（5.4，大部分已随前三批同步）

> 5.2 的「自适应量程」已在第三批把仪表盘部分做掉；历史曲线仍用固定量程，随 15 一起处理。

---

## 7. 附：几处可以直接套用的改动

**温度采集（`app/temps.py`）**

```python
hdd: list[int] = []
...
elif name in ("drivetemp", "sata_hdd"):
    hdd.append(celsius)
...
hdd_max = max(hdd) if hdd else None
# 系统风扇优先跟硬盘；没有硬盘温度时用 NVMe，绝不用 CPU
sys_candidates = [v for v in (hdd_max, nvme_max, chipset) if v is not None]
```

**目标计算（`app/fanctl.py:196-213`）**

```python
if mode == "manual":
    target = {
        "cpu": max(self.settings.manual_cpu, self.settings.cpu_pwm_floor),
        "sys": max(self.settings.manual_sys, self.settings.pwm_floor),
    }
else:
    cpu_t, sys_t = temps.get("cpu"), temps.get("sys_max")
    if cpu_t is None or sys_t is None:
        self._suspend(300, "温度源缺失")
        return
    target = {
        "cpu": max(self.settings.cpu_curve.pwm_for(cpu_t), self.settings.cpu_pwm_floor),
        "sys": max(self.settings.sys_curve.pwm_for(sys_t), self.settings.pwm_floor),
    }
```

**间隔钳制（`app/fanctl.py`）**

```python
@dataclass
class Settings:
    interval: float = 3.0

    def __post_init__(self):
        self.interval = max(1.0, min(10.0, float(self.interval)))
```

（`main.py` 里改成 `Controller(fan, interval=INTERVAL)`，不要再直接赋值 `ctrl.settings.interval`。）

---

## 8. 第一批实施记录（已完成）

实施时间：2026-12-13。改动文件：`app/fanctl.py`、`app/main.py`、`app/temps.py`、
`app/static/index.html`、`docker-compose.yml`、`README.md`。

### 8.1 逐项对照

| 项 | 改动位置 | 做法 |
|---|---|---|
| 温度缺失 → 停手（2.1、2.2） | `app/fanctl.py` `_tick` / `_enter_fault` / `_clear_fault` | 新增 `fault` 状态：CPU 或 `sys_max` 任一为 `None` 就**一个 PWM 都不写**，清空 `applied`/`target`，UI 红色横幅说明缺哪一路。删掉了 `temps.get("sys_max") or temps.get("max")` 的 CPU 顶替。 |
| 手动模式下限（2.3） | `app/fanctl.py` `_clamp_pwm` / `update` / `_tick`；`app/static/index.html` | 入口（`update()`）与计算时双重钳制，auto/manual 统一生效；`pwm_floor` 20 → 30；滑块 `min` 改为跟随后端返回的 floor，文案同步。 |
| 硬盘温度（2.4） | `app/temps.py` | 传感器白名单加 `drivetemp`/`sata_hdd`，新增 `hdd`/`hdd_all` 字段；`sys_max = max(hdd, nvme, chipset)`；`os.walk` 深度上限 6 → 10，devices 根改为从 `hwmon_root` 推导；加 TTL 缓存。UI 温度区新增「硬盘」一格。 |
| `/healthz`（2.5） | `app/main.py` `healthz`；`app/fanctl.py` `is_alive` | 接口可读 + 线程存活 + 状态非 `fault` 三条全满足才 200，否则 503 并在 `reasons` 列出原因。 |
| `INTERVAL` 钳制（3.5） | `app/fanctl.py` `_clamp_interval` / `Settings.INTERVAL_MIN/MAX` / `__post_init__`；`app/main.py` | 钳制下沉到 `Settings`，`main.py` 改走 `ctrl.update(interval=...)`；非法值回落默认并打 WARN；上限 30 → 10。 |

顺带修掉的三处相邻问题：

- `snapshot()` 改深拷贝，避免序列化时读到撕裂的中间状态。
- `_check_stall` 在故障态直接跳过 —— 停手时转速为 0 是预期结果，不该再叠一层停转告警把真正原因盖掉。
- UI 横幅文案走 `esc()` 转义（`message`/`last_error` 来自后端，原来直接拼进 `innerHTML`）。
- token 比较改 `hmac.compare_digest`（常量时间），SSE 路径一并统一。

### 8.2 实测验证（NAS，内核 6.18.15）

**硬盘温度接入** —— 宿主机 5 个 hwmon 全部识别：

```
read_temps('/sys/class/hwmon') → {'cpu': 52, 'hdd': 38, 'hdd_all': [38, 38],
  'nvme': 35, 'chipset': 28, 'sys_max': 38, 'max': 52}
```

对比修复前容器内只能看到 3 个传感器、`sys_max` 恒为 NVMe 的 32°C。

**扫描耗时** —— 冷扫 0.39 ms（5 个 hwmon），缓存命中后 `read_temps` 约 20 ms/call
（其中 NVMe 传感器单次 5.15 ms 是主要开销，属内核 sysfs 读取固有成本）。
修复前容器内每 tick 0.1 s 全花在遍历 3028 个目录上。

**手动下限** —— `POST {"mode":"manual","manual_cpu":1,"manual_sys":1}`：

```
settings: 40 30          ← 入口即被抬升
applied:  {'cpu': 40, 'sys': 30}   rpm: {'cpu': 556, 'sys': 366}
```

修复前是 `applied: {'cpu': 1, 'sys': 1}  rpm: {'cpu': 0, 'sys': 0}`（两路停转）。

**温度缺失停手** —— 不挂 hwmon 的容器：

```
status: fault
message: 所有温度源不可读，已停手交由 UGOS（风扇将按 UGOS 曲线运行）
applied: {'cpu': None, 'sys': None}   writes: 0
```

连续 30 秒采样 `writes` 恒为 0，RPM 在 1369–1896 间自由波动（hwmonitor 接管），
确认控制器没有写入任何 PWM。

**`/healthz`** —— 故障态返回 `503`，`reasons` 含中文原因；正常态返回
`{"ok":true,"status":"running","alive":true,"mode":"auto","reasons":[]}`。

**`INTERVAL`** —— `INTERVAL=0` → `interval: 1.0`；`INTERVAL=abc` →
`interval: 3.0` 且日志有 `WARNING invalid INTERVAL 'abc', falling back to 3.0s`。

**鉴权** —— 无 token / 错 token → 401，正确 token → 200，SSE 两条路径一致。

**停转保护未被破坏** —— 单元级模拟仍按 30 秒阈值触发挂起。

### 8.3 未做（留给后续批次）

- `drivetemp` 仍需宿主机手动 `modprobe`（README 已补说明，但没做自动加载 —— 属 4.5/部署范畴）。
- 停转挂起仍会续期（3.1）、`last_error` 仍不清空（3.2、3.3）、无持久化（3.4）。→ **第二批已修，见 §9**
- 温度源缓存用 TTL 而非 inotify，模块热插拔后最多 5 分钟才重新发现。

---

## 9. 第二批实施记录（已完成）

实施时间：2026-12-13。改动文件：`app/fanctl.py`、`app/main.py`、
`app/static/index.html`、`docker-compose.yml`、`README.md`。

### 9.1 逐项对照

| 项 | 改动位置 | 做法 |
|---|---|---|
| 挂起不续期（3.1） | `app/fanctl.py` `_tick` / `_check_stall` | 挂起期内**不再调用** `_check_stall`，直接 `return`。原实现每个 tick 都重算 `now + 300`，只要转速不恢复就永远续期，「停 5 分钟」实际是「停到天荒地老」。 |
| 连续停转进终态（3.1） | `_check_stall` / `_enter_failed` / `update` | 新增 `STALL_MAX_CONSECUTIVE = 3` 与 `failed` 终态：第 3 次挂起后彻底停手、一个 PWM 都不写，`/healthz` 返回 503。**转速恢复时 `_stall_count` 清零**，所以只有真正连续 3 次才进终态。解除方式是切一次模式（`update` 里清 `_failed`）或重启容器。 |
| `message` 生命周期（3.2） | `_tick` / `_enter_failed` | `message` 改为「当前仍在生效的告警」：挂起到期、故障恢复、正常运行时都显式置空。原来只有 `_set` 会写、从不清，风扇早恢复了横幅还挂着「风扇停转」。 |
| `last_error` 生命周期（3.2） | `_io_ok` / `_io_failed` | 新增一对计数器：任一 tick 读写都成功 → `_io_ok()` 清零 `io_errors` 与 `last_error`。原来 `last_error` 一旦写入永不归零，UI 上会看到几天前的报错。 |
| 读失败计数 → 停手（3.3） | `_tick` / `_apply` / `_io_failed` | `IO_ERROR_LIMIT = 3`：读或写连续失败 3 次 → `_enter_fault`。原来读失败只记 `last_error` 继续拿旧值写，等于对着空气控制。计数按 **tick** 记一次而不是按单次写记，否则两路同时失败时 2 个 tick 就到阈值。 |
| 配置持久化（3.4） | `Settings.to_dict/load_dict`、`_load_config`、`save_config`、`Controller.__init__` | 模式/间隔/手动 PWM/两条曲线写到 `$DATA_DIR/settings.json`。原子写（`mkstemp` + `fsync` + `os.replace`），2 秒 debounce，失败只 WARN 不抛。加载在 env 解析**之后**，保证落盘值优先于 `INTERVAL` 环境变量。 |
| 配置导入导出（3.4 附带） | `main.py` 三个新路由；`apply_config_dict` / `reset_config` | `GET /api/config` 导出、`PUT /api/config` 整体导入（逐字段校验）、`POST /api/config/reset` 恢复默认（保留 interval）。 |
| 可观测性（3.2 附带） | `state["events"]`、`_event()`、UI「事件历史」卡 | 保留最近 50 条事件（时间/级别/文本）。原来「刚才到底发生过什么」只能翻 `docker logs`。 |

### 9.2 实施中发现并修掉的 5 个真实 bug

这些都是改完之后**跑测试才暴露**的，不是设计阶段想到的：

1. **死锁**。`update()` 在 `with self._lock:` 内调 `_event()`，而 `_event()` 又要取同一把
   `threading.Lock`（不可重入）→ 永久挂起。表现是测试脚本 60 秒无任何输出。
   修法：用局部变量记下「需要记事件」，**出锁之后**再调。
2. **`_io_ok()` 位置错**。原本每次单路写成功就清零，导致「只有 sys 一路持续失败」时
   计数永远归零、永远到不了阈值。修法：`_apply()` 返回整体布尔，`_tick` 里
   `if read_ok and write_ok: self._io_ok()`。
3. **故障态被自己清掉**。读失败触发 `_enter_fault` 后，同一 tick 继续往下走到
   `_clear_fault()`（此时温度源是好的）又把故障清了，「连续失败→停手」永不生效。
   修法：rpm 读完后立即 `if self._fault is not None and not read_ok: return`。
4. **新触发的挂起被覆盖**。`_check_stall` 移到挂起检查之后，本 tick 刚设的
   `suspend_until` 会在函数末尾被 `_set(status="running", message="")` 冲掉，
   挂起形同虚设（而且白写一轮 PWM）。修法：`_check_stall` 之后再查一次并提前 `return`。
5. **终态出口不完整**。`update()` 切模式能解除 `failed`，但 `reset_config()`
   （UI 的「恢复默认」）和 `apply_config_dict()`（导入配置）不会 —— 用户明确要求
   从头来，风扇却还在停手、UI 却显示 `auto`。修法：两条路径同样清 `_failed` 并记事件；
   导入时只有在数据里带 `mode` 才算「人工意图」，否则不擅自解除。

第 4 条是重构时引入的回归，`/tmp/t7.py` 的 A 项断言直接抓到 —— 这也说明
「只测函数不测 tick 全路径」会漏掉这类问题。

### 9.3 实测验证（NAS，内核 6.18.15）

**挂起不续期** —— 真实 `_tick` 路径，可控时钟推进：

```
t=5000 归零起点 → t=5031 触发挂起  suspend_until=5331.0  status=suspended
挂起期内每 30 秒一个 tick，共 9 次（4.5 分钟）后：
  suspend_until=5331.0   ← 纹丝不动（旧实现会每次 +300）
  stall_count=1          ← 未因挂起期内 RPM=0 而累加
到期后: suspend_until=0.0  status=running
```

**连续停转进终态**：

```
第 1 次 → status=suspended, message='CPU风扇停转，已停手 5 分钟交由 UGOS 接管（第 1/3 次，超过将停止自动控制）'
第 2 次 → stall_count=2
第 3 次 → status=failed, message='CPU风扇连续 3 次停转，已放弃自动控制。请检查风扇/供电后重启容器或切换模式'
failed 期间 tick 写入增量 = 0
update(mode='auto') → failed=None status=running stall_count=0，下个 tick 恢复写入
转速恢复但未满 3 次 → stall_count 立即清零（不会「攒」到终态）
```

**`message` 生命周期** —— 挂起触发时 message 有内容，到期后变 `''`，事件列表里仍能查到：

```
events: ['挂起结束，恢复控制', 'CPU风扇停转，已停手 5 分钟交由 UGOS 接管（第 1/3 次…）']
```

**读/写失败 → 停手**：

```
读失败 3 次:  io_errors=3  status=fault  message='/proc/it86/fan 读连续失败 3 次，已停手交由 UGOS'
停手后 5 个 tick 写入增量 = 0
写失败 3 次:  同上，message 换成「写连续失败」
单路 sys 持续失败: 第 3 次即停手（修复前计数被 cpu 路的成功清零，永远不触发）
读恢复后:     status=running  fault=None  io_errors=0
              events: ['故障已恢复，重新接管控制', ...]
偶发失败:     失败 1 次 io_errors=1 → 成功后 io_errors=0 last_error=''
```

**配置持久化** —— 实机改配置后重启容器：

```
改之前:  POST /api/settings {"mode":"manual","manual_cpu":123,"manual_sys":99,"interval":4}
落盘:    /data/settings.json 内容完全正确
重启后:  mode=manual  cpu=123  sys=99  interval=4.0
         state.mode=manual  applied={'cpu':123,'sys':99}  rpm={'cpu':2472,'sys':789}
         persist={'enabled':True,'path':'/data/settings.json','dirty':False}
```

关键点：compose 里仍是 `INTERVAL=2`，但重启后 interval 是 4.0 —— 落盘值优先于 env，
符合「env 只是首次初值」的设计。

**debounce** —— 连续快速改动：

```
set 3 → dirty=False  int=3.0    （首次立即写）
set 5 → dirty=True   int=5.0
set 6 → dirty=True   int=6.0
set 8 → dirty=True   int=8.0
4 秒后 dirty=False，落盘 interval=8.0
```

**导入导出 / 恢复默认**：

```
GET  /api/config → {"mode":"manual","interval":4.0,"manual_cpu":123,...,"cpu_curve":[[45.0,60],...]}
POST /api/config/reset → mode=auto cpu=110 interval=4.0（interval 按设计保留）events=['恢复默认配置']
PUT  /api/config 好数据 → mode=manual cpu=200 curve=[[40.0,70],[80.0,220]]
PUT  /api/config 坏数据 {"mode":"bogus","interval":"abc","manual_cpu":-999,"cpu_curve":[]}
     → mode=manual interval=4.0 cpu=40 curve_pts=2   （全部被钳制/保留，不失控）
```

**事件历史** —— UI 实机：

```
22:52:35 [info] 导入配置
22:52:35 [info] 导入配置
22:52:28 [info] 恢复默认配置
```

**`/healthz`** —— `HTTP 200 {"ok":true,"status":"running","alive":true,"mode":"manual","reasons":[]}`；
`fault` / `failed` 两种终态均返回 503。

### 9.4 本地测试覆盖

`/tmp/t6.py`（控制器级）+ `/tmp/t7.py`（真实 `_tick` 全路径），共 20 组断言全部通过：

- 挂起不续期、连续 3 次进 failed、failed 解除（切模式 / 导入含 mode 的配置 /
  恢复默认三条出口）、转速恢复清零
- message 生命周期、事件列表增删与 50 条上限
- 读失败/写失败/单路失败/偶发失败四种路径
- 配置落盘、debounce、损坏 JSON、只读目录、env 优先级
- 导入坏数据、恢复默认、导出
- `/healthz` 四种情形（线程未起/正常/故障/接口异常）

`python3 -m py_compile app/*.py` 通过；`index.html` 内联 JS 用 `new Function()` 校验语法通过。

### 9.5 未做（留给后续批次）

- 事件历史只在内存里，重启即清空（属 5.3 历史持久化范畴）。
- `failed` 终态只能靠切模式或重启解除，没有自动重试退避。
- 配置文件没有版本号字段，将来加字段时无法做迁移（当前靠 `load_dict` 逐字段容错兜住）。

## 10. 第三批实施记录（已完成）

### 10.1 逐项对照

| 项 | 原文判断 | 实际做法 | 状态 |
|---|---|---|---|
| 4.1 | `time.time()` 做间隔判断 | 全部改 `time.monotonic()`；仅 `last_write` 展示值用 `time.time()` | ✅ |
| 4.2 | 每 tick 走 3028 个目录 | 挂整个 `/sys`，链接可解析，纯 glob；深搜只作兜底 | ✅ |
| 4.3 | 没有任何测试 | 89 个用例，4 个文件，全部走真实 `_tick`/HTTP 层 | ✅ |
| 4.4 | CI 有 shell 注入面 | ref 改走 `env:`，并加白名单校验；新增 test + scan job | ✅ |
| 4.5 | 「只需要一个 capability，不需要 root」 | **原文结论错误**，见 §10.2 | ✅（方案已修正） |
| 4.6 | 缺 `.dockerignore` / `TZ` / 依赖哈希 | 全部补齐，依赖用 `--require-hashes` 安装 | ✅ |
| 5.2 | 仪表盘量程写死 | **只做了仪表盘**：读数超量程自动放大（`gaugeScale`）；历史曲线量程已在第四批改为自适应（§11.2） | ◐ |

### 10.2 4.5 的结论被实测推翻：非 root 在 DH2600 上不可行

原文（§4.5）认为「读写 `/proc/it86/fan` 只需要 `CAP_DAC_OVERRIDE`，不需要 root」。
在真机上逐项实测：

| 配置 | 读 `/it86/fan` | `CapEff` |
|---|---|---|
| `--user 1000:1000` | `EACCES` ✗ | `0x0` |
| `--user 1000:1000 --cap-add DAC_READ_SEARCH` | `EACCES` ✗ | `0x0` |
| `--user 1000:1000 --cap-add DAC_OVERRIDE` | `EACCES` ✗ | **`0x0`** |
| root（默认全能力） | ✓ | 默认集 |
| **root + `cap_drop: ALL` + `cap_add: DAC_OVERRIDE`** | **✓** | **`0x2`** |

根因：Docker 在 `setuid` 到非零 UID 时会**清空有效能力集**（`CapEff` 归零），
且不支持 ambient capabilities，所以非 root 进程手上是空能力集 —— 加 `--cap-add`
写进了 bounding set（`CapBnd` 有值）但 `CapPrm`/`CapEff` 依然是 0，`open()` 照样
`EACCES`。这不是配置写法问题，是 Linux 能力模型 + Docker 启动顺序的限制。

**最终方案**：镜像内保持 uid 0，但 compose 里

```yaml
cap_drop: [ALL]
cap_add: [DAC_OVERRIDE]
security_opt: [no-new-privileges:true]
```

能力集从默认 ~14 个压到**只剩 1 个**，且禁止提权。实测可正常读写两路风扇：

```
CPU-WRITE-OK / SYS-WRITE-OK
cpufan speed:3835   sysfan1 speed:1513
```

这比 `privileged: true` 和「root + 全套默认能力」都小得多，是这个场景能达到的最小权限。
README 已同步改写（原「为什么容器要 root」一节换成带实测表格的说明）。

### 10.3 4.2 的挂载方式：整体挂 `/sys`

`/sys/class/hwmon/hwmonN` 全是指向 `../../devices/...` 的**相对符号链接**。
只挂 `/sys/class/hwmon` 到容器，链接目标不在挂载范围内，`os.path.isdir()` 为 False，
采集退化成在 `/sys/devices` 里深搜（每 tick 数千目录）。

改为 `- /sys:/host/sys:ro` + `HWMON_ROOT=/host/sys/class/hwmon` 后实测：

```
/host/sys/class/hwmon/hwmon0 -> /host/sys/devices/virtual/thermal/thermal_zone0/hwmon0  name=acpitz
/host/sys/class/hwmon/hwmon1 -> /host/sys/devices/pci0000:00/.../nvme1/hwmon1             name=nvme
/host/sys/class/hwmon/hwmon2 -> /host/sys/devices/platform/coretemp.0/hwmon/hwmon2        name=coretemp
```

`temps.hwmon_roots()` 同时返回 `$HWMON_ROOT` 和 `<前缀>/sys/class/hwmon`，所以
**新旧两种挂法都能跑**，老用户不必改 compose。

### 10.4 4.4 CI 改造与注入面实测

原写法把 `${{ github.ref_name }}` 直接插进 `run:` 脚本。改法：一律走 `env:` 传值
（环境变量不参与 shell 解析），并对分支名做字符白名单清洗、对标签名做格式校验。

本地跑了三种注入载荷，确认都无效（分支名被当作普通字符串）：

```
REF_NAME='a$(touch /tmp/PWNED)'  → 标签 ...:atouch--tmp-PWNED  ✅ 未创建文件
REF_NAME='x`touch /tmp/PWNED2`'  → 标签 ...:xtouch--tmp-PWNED2  ✅ 未创建文件
REF_NAME='x;touch /tmp/PWNED3'   → 标签 ...:xtouch--tmp-PWNED3  ✅ 未创建文件
REF_NAME='v1.0;rm -rf /'         → ::error::非法的标签名   ✅ 直接失败
```

> 顺便记一笔踩过的坑：第一次测这条时「注入成功」的假象，是因为**测试脚本自己的
> `echo "=== ... 'a$(touch /tmp/PWNED)' ==="` 用了双引号**，命令替换由测试命令本身
> 执行了，跟被测逻辑无关。重写测试后才得到上面的结果。

CI 现在的结构：

| job | 内容 |
|---|---|
| `test` | ruff check + ruff format --check + pytest（`--require-hashes` 装依赖） |
| `build` | 原构建逻辑；新增 `sha-<short>` 标签、输出 digest 到 step summary |
| `scan` | Trivy 扫 `@<digest>`（不是 `latest`）→ SARIF 上传 CodeQL |

`scan` 用 `needs.build.outputs.digest`，避免扫到 `latest` 漂移后的其他层。

### 10.5 依赖哈希（4.6）

`requirements.in` 只写三个直接依赖，`requirements.txt` 由

```bash
uv pip compile requirements.in \
  --python-platform x86_64-manylinux_2_28 --python-version 3.12 --generate-hashes
```

生成：17 个 pin、每个带 sha256。连跑两次输出**逐字节一致**（可复现）。
Dockerfile 用 `pip install --require-hashes`，上游被投毒或镜像站被替换都会装失败。

### 10.6 实机端到端验证（NAS，内核 6.18.15）

镜像构建 → 以最小能力集启动 → 全流程验证：

**启动**（最小能力集，读接口正常）：

```
INFO [fanctl.web] fan interface OK: {'cpu': 0, 'sys': 486}
INFO [fanctl] control loop started, interval=2.0s
```

**温度**（`modprobe drivetemp` 后重启容器）：

```
启用前 {"cpu":55,"hdd":null,"nvme":33,"chipset":28,"sys_max":33}
启用后 {"cpu":48,"hdd":36,"hdd_all":[36,31],"nvme":33,"chipset":28,"sys_max":36}
```

`hdd` 从 `null` 变成 36，`sys_max` 随之从 33 抬到 36 —— 系统风扇第一次真正跟硬盘温度走。
（`drivetemp` 是内核现成模块，UGOS 只是没自动加载。加载是可逆的，`rmmod drivetemp` 即可。）

**安全阈值与模式**：

```
手动拖到 1      → applied={'cpu':40,'sys':30}   ⇐ 下限抬升生效，不是 1
手动 255        → applied={'cpu':255,'sys':255}  rpm=4530/1599
mode=bogus      → HTTP 422
pwm=999         → HTTP 422
auto            → applied={'cpu':72,'sys':88}  rpm=1638/1268
off             → status=stopped，applied={'cpu':null,'sys':null}
```

**持久化** —— `/data/settings.json` 落盘，重启后 interval 保持用户值。

**UI** —— `GET /` 返回 200 / 33333 字节。

### 10.7 实机测出的新 bug：`off` 模式没清 `applied`

上面那轮 e2e 里发现「off」之后 `applied` 仍是 `{'cpu':72,'sys':88}`，UI 会显示成
「还在按这个值控制」，但实际上 PWM 已经交给 `hwmonitor` 了。

这和第二批修的「挂起态不清 `applied`」是同一类问题：**状态转变后，旧的写入值就不再
代表现状**。已在 `app/fanctl.py` 的 `off` 分支一并清空 `applied` / `target`，并补了
`test_off_mode_clears_applied_and_target` 回归用例。

修复后实机：

```
auto:  applied= {'cpu': 63, 'sys': 91} status= running
off:   applied= {'cpu': None, 'sys': None} target= {'cpu': None, 'sys': None} status= stopped
```

### 10.8 测试与 lint

```
$ ruff check .                    → All checks passed!
$ ruff format --check .           → 12 files already formatted
$ python -m pytest -q             → 89 passed in 0.29s
```

**在 Python 3.12 + 与生产完全一致的依赖版本**上跑的（`fastapi 0.115.6` /
`pydantic 2.10.4` / `starlette 0.41.3`），不是随手一个环境。

四个测试文件的分工：

| 文件 | 用例数 | 覆盖 |
|---|---|---|
| `tests/test_temps.py` | 13 | 温度分组（`sys_max` 绝不含 CPU）、缓存、两种挂载方式、UGOS conf |
| `tests/test_curve.py` | 14 | 插值边界、乱序、重复温度点不除零、预设形状 |
| `tests/test_fanctl.py` | 39 | 停转两段式检测、挂起不续期、`failed` 三条出口、IO 失败、配置持久化 |
| `tests/test_api.py` | 23 | 设置校验、鉴权、`/healthz` 四种 503、SSE 首帧 |

SSE 那个测试有个坑值得记：`TestClient.stream()` 打开一个**无限**生成器后，
`iter_lines()` 会永久阻塞（生成器每 2 秒推一次、永不结束）。改成直接驱动
`main.stream()` 的 `body_iterator`，取一帧后 `aclose()`：

```python
response = await main.stream(request, token=None)
gen = response.body_iterator
try:
    return await gen.__anext__()
finally:
    await gen.aclose()
```

### 10.9 测试环境的三条坑（已在文档里固化）

**坑 1：README 原来的本地安装命令在 macOS 上装不动。**
`requirements.txt` 是用 `--python-platform x86_64-manylinux_2_28` 生成的，哈希只对应
Linux wheel。在 macOS 上 pip 找不到匹配 wheel 会退化成源码构建，实测直接失败：

```
PermissionError: [Errno 1] Operation not permitted: '/Users/martin/Library/Caches/puccinialin'
  （pydantic-core 的 Rust 构建链被沙箱挡住）
```

改成 `pip install -r requirements.in`（同一批直接依赖的未钉死版本）后一次装成，
实测 `fastapi 0.115.6 / pydantic 2.10.4`，89 个用例全绿。README 已按此改写。

**坑 2：Python 3.9 下测试报的是假错误。**
项目目标 3.12，但 macOS 自带 3.9。在 3.9 下跑 pytest 得到的是：

```
21 failed, 45 passed, 23 errors
E   AttributeError: module 'itertools' has no attribute 'pairwise'   app/curve.py:25
```

根因是 `curve.py` 用了 3.10+ 的 `itertools.pairwise`，但表象是「21 个用例一起红」，
很容易被误判成自己的改动坏了代码（我第一眼就怀疑刚加的 off 分支）。
已在 `tests/conftest.py` 加前置检查，版本不够直接给一句人话：

```
RuntimeError: 需要 Python 3.12+（当前 3.9.6）。低版本会在 curve.py 报 itertools.pairwise 缺失。
```

（ruff 的 UP036 会认为 py312 目标下这是死代码，已带 `# noqa: UP036` 与注释说明：
这个检查存在的意义正是服务 py312 之下的环境。）

**坑 3：想「用容器跑测试」也不行。**
`.dockerignore` 排除了 `tests/`，镜像里也没装 pytest。README 里那句
`docker compose run --rm fanctl python -m pytest` 是错的，已删掉并注明原因。

### 10.10 CI 里一个会让 scan job 永远失败的问题

`scan` job 的 `image-ref` 原本写 `ghcr.io/${{ github.repository }}@<digest>`，
而 `github.repository` 是 `Maritnbk/dh2600-fanctl` —— **含大写**。
GHCR 的仓库路径必须全小写，`build` job 里已经做了 `tr '[:upper:]' '[:lower:]'`，
scan 却没有，结果会是 Trivy 去拉一个不存在的仓库、直接 401/404。

修法：新增 `Resolve image ref` step，用与 build 完全相同的规则小写化后经
`$GITHUB_OUTPUT` 传出，`image-ref: ${{ steps.ref.outputs.image }}@<digest>`。
这种 bug 不会在 PR 里暴露（PR 不 push、scan 被 `if` 跳过），只有真实发布时才炸 ——
属于「本地看不出、上线才炸」的一类，记在这里备查。

### 10.11 未做（→ 已移入第四批）

- 曲线编辑器仍不能增删断点、无未保存提示（5.1）。→ §11.1 已修
- 历史曲线刷新即清空（5.3）。→ §11.2 已修
- `failed` 终态仍无自动重试退避。→ 仍未做，见 §11.5
- 镜像体积未优化（实测 159MB，其中 python:3.12-slim 基础层占 119MB，可换多阶段构建但收益有限）。
  → 仍未做，见 §11.5

---

## 11. 第四批实施记录（已完成）

对应 §5 的体验项。三件事：曲线编辑器补全、历史采样后端化、README 收尾。

### 11.1 曲线编辑器：从「只能改 5 个点」到可增删 + 带校验

**改前**（`app/static/index.html:660-686`）：

- `renderCurves()` 只渲染已有断点，没有增删按钮 —— 默认 5 个点，用户就只能有 5 个。
- 输入时只置 `state.editing = true`，没有「未保存」提示，误刷新就丢。
- `readCurve()` 静默丢弃非法值（`Number.isNaN` 直接 `continue`），用户填错了没有任何反馈。
- 保存前不校验：实测 `{"cpu_curve":[]}` 返回 **200**，之后 `pwm_for()` 恒返回 `PWM_MIN`。
  这等于把 §2.1 的坑从后端搬到了 UI 层。

**改后**：

- 每行带删除按钮（`×`，少于 2 点时自动禁用），每组带「+ 添加断点」。
  新点插在**最大间隔**处、温度取中点、PWM 取线性插值 —— 默认落在原曲线上，
  不会因为「加了个 0/0」把曲线拽下去。间隔 <2°C 时往右端外推 5°C。
- 前后端**同一套规则**（`app/curve.py:validate_points` ↔ `checkCurve()`）：
  2–16 点、温度严格递增（重复即报「温度 50°C 有重复断点」）、温度 −20–120°C、PWM 1–255。
- 非法输入当场标红（`input.bad`），错误文案写在卡片下方，不是 `alert()`。
- 未保存时标题旁亮一个黄点，`保存` 按钮置灰；新增「放弃修改」回滚到服务端值。
- 保存失败时把后端 `detail` 原文显示出来。

**这一步抓到的两个真实 bug**（都是先写测试才发现的）：

1. **错误提示被自己覆盖。** 保存失败后 `catch` 写了错误文案，但紧跟着的
   `finally { updateCurveChrome() }` 会无条件重写提示区，把它覆盖成
   「有未保存的修改。」—— 用户永远看不到真正的原因。
   修法：把服务端错误单独存进 `state.curveError`，`updateCurveChrome()` 按
   「本地校验 > 服务端错误 > 未保存 > 空」的优先级渲染，`markDirty()` 时清空。
2. **`NaN` 会渲染进输入框。** 清空温度框 → `parseFloat('')` 得 `NaN` → 存进编辑态 →
   下次 `paintCurve()` 写成 `value="NaN"`。用户看到字面上的「NaN」，而且 number 输入框
   对它是非法值，改都改不回来。修法：渲染时 `Number.isFinite(v) ? v : ''`。

### 11.2 历史采样：后端 1 小时环形缓冲

**改前**：`state.hist` 在前端内存里，刷新即清空，最多 80 点（约 2.6 分钟）。
想看点趋势只能一直开着页面 —— 而最需要回答的问题恰恰是「过去一小时有没有过热 / 停转过」。

**改后**：新增 `app/history.py`（`Sample` + `History`）与 `GET /api/history`。

几个刻意的设计选择：

| 选择 | 理由 |
|---|---|
| 降采样**按时间等分桶**，不按条数 | 中途改过 `INTERVAL` 后按条数分桶会让图错位 |
| 每桶额外给 `cpu_t_peak` / `sys_t_peak` | 只有均值会把 10 秒的 95°C 尖峰抹平成 70°C，图上看起来一切正常 |
| 记 **applied** 而非 target | `off` / `fault` 期间 applied 为 `None`，图上一眼看出「这段时间没在控制」 |
| 采样放在 `_loop()` 而非 `_tick()` | `_tick` 有十来个提前 return 分支，而 `fault` / `suspended` / `off` 的历史最有用 |
| 裁剪基准用**当前墙上时钟** | 见下 |

**这一步抓到的三个真实 bug：**

1. **补写的早期样本永远裁不掉。** `_prune_locked()` 初版用 `sample.ts` 做基准：
   样本按时间递增追加时看起来没问题，但一旦写入一条时间戳偏早的样本，
   `cutoff = 该样本.ts - max_age` 就会让它自己永远满足不了条件。
   测试 `test_prune_drops_beyond_max_age` 直接抓到（`assert 1 == 0`）。
   改为 `time.time()`。
2. **两条返回路径字段不一致。** 未降采样时直接返回 `as_dict()`，没有 `*_peak`；
   降采样路径有。前端画峰值填充区时就会「点少的时候没有、点多了才有」。
   实测 NAS 上 `keys` 缺 `cpu_t_peak` 才发现的。改为两条路径都补齐
   （未降采样时峰值 = 自身），并加测试锁定「两种形状的字段集合必须相同」。
3. **`Curve.from_list` 与用户输入不能共用一套校验。** 前者从磁盘恢复，
   宁可少一个点也不能让容器起不来；后者是用户手填，填错必须报错。
   拆成宽容的 `from_list` 与严格的 `validate_points`。
4. **「6 时」按钮在骗人。** 缓冲只保留 3600 秒，点 6 小时窗口后端会把
   `minutes` 钳到 60 分钟 —— 请求成功、不报错、画出来的还是 1 小时的数据。
   这类「静默降级」比报错更难发现。删掉按钮，并加测试断言
   「所有 `data-win` 都不超过缓冲容量」，以后再加窗口就得先加容量。

### 11.3 测试从 125 → 126 + 前端 59 条断言

- `tests/test_history.py`（12 例）：环形裁剪、时间窗口、降采样、峰值保留、
  `None` 不污染聚合、并发读写、两种路径字段一致。
- `tests/test_fanctl.py`（+3 例）：`_loop` 每 tick 一条采样、
  `fault` 期间也有采样、记 applied 不记 target。
- `tests/test_api.py`（+8 例）：`/api/history` 四种情形 + 曲线校验的 HTTP 语义
  （含「CPU 合法、sys 非法时 CPU 不能被改掉一半」）。
- `tests/fe/ui_test.mjs`（**新增**，59 条断言）：把 `index.html` 的 `<script>`
  抽出来在最小 DOM 桩上跑，覆盖曲线校验 9 种输入、加断点的插值/上限/拥挤分支、
  保存流程（排序、非法不发请求、400 detail 透传）、历史图（有/无峰值、空数据、
  单点、坐标不含 `NaN`）。零 npm 依赖，只要 node。
- 新增 `check.sh`：一条命令跑完 Python 测试 + 前端测试 + ruff。

### 11.4 实测验证（NAS，内核 6.18.15）

镜像重建后在 2601 端口起了个旁路容器（与生产容器共用 `/proc/it86`、`/sys`）：

```
$ curl -s 'http://127.0.0.1:2601/api/history?minutes=15&points=360'
{"minutes":15.0,"total":19,"buckets":19,"downsampled":false,"points":[
  {"ts":1797254677.1,"cpu_t":52,"sys_t":37,"cpu_rpm":1175,"sys_rpm":725,
   "cpu_pwm":81,"sys_pwm":91,"mode":"auto","cpu_t_peak":52,"sys_t_peak":37}, ...]}

$ curl -s -X POST .../api/settings -d '{"sys_curve":[[30,70]]}'
{"detail":"系统风扇曲线：至少需要 2 个断点（当前 1 个）"}      # 400，不再是 200

$ curl -s 'http://127.0.0.1:2601/api/history?minutes=15&points=5'
{"downsampled":true,"total":43,"buckets":5,"points":[
  {"ts":1797254752.8,"cpu_t":46.8,"cpu_t_peak":53,"sys_t_peak":38}, ...]}
  # 均值 46.8 / 峰值 53 —— 峰值确实没被抹平
```

曲线保存 → 读取 → 恢复默认全链路也验过：
`[[40,70],[70,200]]` 落盘后 `/api/status` 读回 `[[40.0,70],[70.0,200]]`，
`/api/config/reset` 后回到默认 5 点曲线。

### 11.5 未做

- **`failed` 终态仍无自动重试退避。** 现在进 `failed` 后必须人工干预（切模式 / 导入配置）。
  加退避需要定义「什么算恢复」，且要防止在硬盘真故障时反复重试 —— 值得单开一批。
- **历史不落盘。** 重启即清空。落盘要考虑写入放大（NAS 的盘很贵）和
  「历史文件损坏了要不要阻止启动」，暂缓。
- **仪表盘 `SCALE` 仍是出厂估计值。** 第三批已加运行期自适应（`SCALE_SEEN`），
  但初始量程还是写死的。要彻底解决得由后端按机型给 `rpm_scale`，需要更多机型实测数据。
- **镜像体积 159MB**，其中 `python:3.12-slim` 基础层占 119MB。换多阶段构建收益有限
  （应用层本身只有几 MB），换 Alpine 会引入 musl 兼容问题，不划算。

---

*本文档基于真实设备实测，所有 RPM / 耗时数字均为 NAS 上直接测量所得。测量期间 hwmonitor 同时在写 `/proc/it86/fan`，因此个别 RPM 读数存在竞争噪声，已在对应位置注明。*
