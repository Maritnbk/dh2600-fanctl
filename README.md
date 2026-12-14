# DH2600 Fan Control

通过 `/proc/it86/fan`（厂商内核模块 `ug_it86x_sio_dh2600` 暴露的接口）控制绿联 DH2600 的两路风扇。

- **读** → 实时转速（RPM）
- **写** → 任意 PWM（1–255），CPU / 系统风扇独立
- **不需要** `--privileged`、`SYS_RAWIO`、`/dev/port`、内核模块编译
- **不需要** 停用 UGOS `hwmonitor`（它继续运行，作为失效兜底）

![version](https://img.shields.io/badge/version-1.2-blue)
![license](https://img.shields.io/badge/license-MIT-green)

---

## 快速开始

默认 `docker-compose.yml` 已经配置为使用预构建镜像，直接启动即可：

```bash
# 可选：设置访问令牌（留空则不鉴权，仅限纯内网）
export FANCTL_TOKEN=$(openssl rand -hex 16)

docker compose up -d
docker compose logs -f
```

访问 `http://<NAS-IP>:2600`。

### 升级

镜像 tag 固定为 `latest`，**升级不需要改动 `docker-compose.yml`**：

```bash
docker compose pull
docker compose up -d
```

### 锁定版本

如果不想跟随 `latest`，把 `docker-compose.yml` 里的 `image:` 改成具体版本：

```yaml
image: ghcr.io/maritnbk/dh2600-fanctl:1.2
```

### 本地构建（开发用）

改代码后想自己构建，加 `--build` 并指定 `build` 上下文：

```bash
docker compose up -d --build
```

或在 `docker-compose.yml` 里恢复：

```yaml
services:
  fanctl:
    build:
      context: .
      dockerfile: Dockerfile
    image: dh2600-fanctl:latest
```

### 开发与测试

**需要 Python 3.12**（与容器一致）。用 3.9 会直接报
`AttributeError: module 'itertools' has no attribute 'pairwise'` —— 代码里用了 3.10+
才有的 `itertools.pairwise` 和 `X | Y` 类型标注。

不需要 NAS、不需要 root：温度采集和风扇接口在测试里都是桩（`tests/conftest.py`），
所有用例都能在普通开发机上跑。

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.in       # macOS/Windows 本地开发用这个
pip install pytest httpx ruff

./check.sh                           # 一次跑完下面三项
```

`check.sh` 依次执行：

| 项 | 命令 | 覆盖 |
|---|---|---|
| Python 测试 | `python -m pytest tests -q` | 125 例：曲线插值、温度采集、控制循环、HTTP 接口、历史缓冲 |
| 前端逻辑 | `node tests/fe/ui_test.mjs` | 59 条断言：曲线校验、保存流程、历史图渲染 |
| 静态检查 | `ruff check . && ruff format --check .` | |

前端测试不依赖浏览器：它把 `index.html` 里那段 `<script>` 抽出来，在最小 DOM 桩
上执行，直接断言 `checkCurve()` 的返回值、保存时发出的 POST body、以及 SVG 输出里
有没有 `NaN` 坐标。只要求装了 node（≥18），没有任何 npm 依赖。

> **本地不要直接装 `requirements.txt`**：它是用
> `--python-platform x86_64-manylinux_2_28` 生成的，哈希只对应 Linux 的 wheel。
> 在 macOS 上 pip 找不到匹配的 wheel 会退化成源码构建（`pydantic-core` 要装 Rust），
> 实测直接失败。`requirements.in` 是同一批直接依赖的未钉死版本，装得动、也够跑测试。
> （镜像里没有 pytest，`tests/` 也被 `.dockerignore` 排除了，所以别指望在容器里跑测试。）

依赖是钉死 + 哈希校验的（`requirements.txt` 里 17 个 pin，每个带 sha256）。
要升版本，改 `requirements.in` 后重新编译：

```bash
uv pip compile requirements.in \
  --python-platform x86_64-manylinux_2_28 --python-version 3.12 --generate-hashes \
  -o requirements.txt
```

`--python-platform` 必须指定成镜像用的平台，否则会解析出 macOS 的 wheel 哈希 ——
那样 CI 和镜像构建都会因为「找不到匹配 hash」而失败。

CI（`.github/workflows/docker.yml`）跑同样的 lint + test，通过后才构建镜像。

---

## 镜像

| 项 | 值 |
|---|---|
| 镜像地址 | `ghcr.io/maritnbk/dh2600-fanctl` |
| 默认 tag | `latest`（跟随最新发布） |
| 固定版本 | `1.2` |
| 架构 | `linux/amd64` |
| 基础镜像 | `python:3.12-slim` |
| 大小 | 159 MB |

```bash
# 跟随最新（默认）
docker pull ghcr.io/maritnbk/dh2600-fanctl:latest

# 固定到具体版本
docker pull ghcr.io/maritnbk/dh2600-fanctl:1.2
```

镜像由 GitHub Actions 在打 tag 时自动构建发布，见 `.github/workflows/docker.yml`。
版本标签统一使用**不带 `v` 前缀**的形式（如 `1.2`）；若推 `v1.2` 也会自动规范化为 `1.2`。
标签规则：

| Git 标签 | 生成的镜像标签 |
|---|---|
| `1.2` | `1.2`、`sha-xxxxxxx`、`latest` |
| `1.2.3` | `1.2.3`、`sha-xxxxxxx`、`1.2`、`1`、`latest` |
| `main` 分支推送 | `main`、`sha-xxxxxxx`、`latest` |

每个镜像都附带 `sha-<短提交>` 标签；推送后构建日志里会输出 **digest**，需要完全可复现时
可以按 digest 拉取：

```bash
docker pull ghcr.io/maritnbk/dh2600-fanctl@sha256:...
```

推送到仓库的镜像会自动跑 Trivy 扫描（CRITICAL/HIGH），结果进 GitHub 的
Security → Code scanning。


---

## 配置

`docker-compose.yml`：

| 项 | 值 | 说明 |
|---|---|---|
| 网络 | `bridge` | 默认桥接网络 |
| 端口 | `2600:2600` | Web UI |
| 卷 | `/proc/it86:/it86:rw` | 风扇接口 |
| 卷 | `/sys:/host/sys:ro` | 温度源（整体挂载，符号链接可解析） |
| 卷 | `/etc/default:/host/default:ro` | UGOS 曲线参数 |
| 卷 | `fanctl-data:/data` | 配置持久化（曲线/模式/手动 PWM） |
| 环境 | `INTERVAL=2` | 写入间隔（秒），合法范围 **1–10**，超出会被钳制并记 WARN 日志 |
| 环境 | `DATA_DIR=/data` | 配置落盘目录，设空串则退化为纯内存 |
| 环境 | `TOKEN=...` | 访问令牌，留空则不鉴权 |
| 能力 | `cap_drop: ALL` + `cap_add: DAC_OVERRIDE` | 读 `/proc/it86/fan` 的最小权限，见下文 |
| 环境 | `HWMON_ROOT=/host/sys/class/hwmon` | 配合整体挂载 `/sys` |

### 配置持久化

模式、间隔、手动 PWM、两条曲线都会写到 `/data/settings.json`（named volume，
`docker compose up -d` 升级不会丢）。写入是原子的（临时文件 + `rename`）。

- `INTERVAL` 环境变量只是**首次启动的初值**：一旦从 UI 改过并落盘，重启恢复用户的值。
- 配置文件损坏 / 目录不可写都不会导致起不来，只记一条 WARN 并回落默认值。
- 想强制回到默认：删掉 volume（`docker volume rm dh2600-fanctl_fanctl-data`）或调
  `POST /api/config/reset`。
- UI「运行状态」里的**配置**一栏会显示 `已持久化` / `待写入` / `仅内存（重启丢失）`，
  不会假装持久化。


### 为什么容器内是 root（但仍然只有一个能力）

`/proc/it86/fan` 权限是 `0222`：

- **写**（设 PWM）→ 任何用户都能写
- **读**（看转速）→ 需要 `CAP_DAC_OVERRIDE` 绕过缺失的读位

「降权到非 root 就更安全」在这里行不通，**实测过**：

| 配置 | 读转速 |
|---|---|
| `--user 1000:1000` | EACCES ✗ |
| `--user 1000:1000 --cap-add DAC_READ_SEARCH` | EACCES ✗ |
| `--user 1000:1000 --cap-add DAC_OVERRIDE` | EACCES ✗（`CapEff` 为 `0000000000000000`） |
| root（默认全能力） | ✓ |
| **root + `cap_drop: ALL` + `cap_add: DAC_OVERRIDE`** | **✓（推荐，compose 默认）** |

原因：Docker 在 `setuid` 到非零 UID 时会清空进程的有效能力集，且不支持 ambient
capabilities，所以非 root 进程拿到的是空能力集。

因此镜像内保持 `uid 0`，但 compose 里用 `cap_drop: ALL` + `cap_add: DAC_OVERRIDE`
把能力集压到**只剩一个**，并加 `no-new-privileges:true`。这比 `privileged: true`
和默认的全能力集都小得多。

不需要 `--privileged`、`SYS_RAWIO`、`--device`。

---

## 工作模式

| 模式 | 行为 |
|---|---|
| **auto**（曲线自动） | 按温度查曲线算 PWM，持续写入 |
| **manual**（手动固定） | 固定 PWM，持续写入 |
| **off**（停手） | 停止写入，UGOS `hwmonitor` 在数十秒内自动接管 |

**关键设计**：所有异常路径的终点都是「停手」。因为 `hwmonitor` 一直在跑，停手就等于回到安全状态。

---

## 为什么需要"持续写入"

`hwmonitor` 的 `setFanLimit()` 在温度漂移、目标 PWM 变化时会重新写入 `/proc/it86/fan`，覆盖外部设定。

实测（`mode 2`，容器停止状态下手工写入）：

| 风扇 | 保持时间 |
|---|---|
| CPU 风扇（`cpu N`） | 约 **20 秒**（CPU 温度波动剧烈，抢占最快） |
| 系统风扇（`set N`） | 约 **3 分钟** |

因此控制器**每个 tick 都无条件重写两路 PWM**，不做「值没变就跳过」的优化——
因为 `hwmonitor` 的重写不会改变我们的目标值，一旦跳过就再也不会重写，
手动模式下设定值会在几秒后失效且无法恢复。

`INTERVAL` 默认 2 秒，远小于实测最短抢占周期（约 20 秒），留足余量。
合法范围 1–10 秒，超出会被钳到边界并打一条 WARN 日志。

这不是缺陷——容器崩了，`hwmonitor` 自动接管，等于免费的安全网。

---

## 安全机制

| 机制 | 判据 | 动作 |
|---|---|---|
| 超温强制 | CPU ≥ 85°C 或存储侧 ≥ 55°C | 两路 PWM → 255 |
| **温度源不可读** | CPU 或存储侧温度任一读不到 | **立即停手**（一个 PWM 都不写），UI 红色横幅说明缺哪一路 |
| 停转保护 | RPM 为 0 持续 30 秒（且曾转过） | 停手 5 分钟，交给 UGOS；**连续 3 次**则进入 `failed` 终态 |
| 接口异常 | 读或写连续失败 **3 次** | 停手，UI 红色横幅说明是读还是写 |
| PWM 下限 | 曲线值或手动值低于下限 | CPU 钳到 **40**，系统钳到 **30**（三种模式统一生效） |
| 一键回退 | UI「停手」按钮 | 停止写入 |

温度源不可读时**不会**退回「写一个保守的下限值」：实测系统风扇 PWM=20 时转速为 0，
那样会在无风状态下静默运行、UI 还显示「控制中」。停手让 `hwmonitor` 接管才是安全状态。

`/healthz` 会同时检查接口可读、控制线程存活、控制状态是否为 `fault` / `failed`，
任一不满足返回 503（详见 API 一节）。

### 状态与终态

`status` 字段的取值：

| 值 | 含义 | 会自愈吗 |
|---|---|---|
| `running` | 正常控制中 | — |
| `suspended` | 停转保护触发，挂起 5 分钟交还 UGOS | 是，到期自动恢复 |
| `stopped` | 用户主动停手（`off` 模式） | 切回 auto/manual 即可 |
| `fault` | 温度源不可读或接口连续失败，已停手 | 是，条件恢复后自动接管 |
| `failed` | 连续 3 次停转挂起，**已放弃自动控制** | **否**，需人工处理 |

进入 `failed` 后一个 PWM 都不写，风扇完全由 UGOS `hwmonitor` 按自己的曲线控制。
确认风扇/供电正常后，以下任一操作即可解除终态：

- 切一次模式（auto / manual / off 任意切换）
- 「恢复默认」（`POST /api/config/reset`）
- 导入一份带 `mode` 字段的配置（`PUT /api/config`）
- 重启容器

只导入不带 `mode` 的配置（例如只改曲线）**不会**解除终态 —— 那没有表达人工意图。

挂起期间不会重复做停转检测，所以「停手 5 分钟」就是 5 分钟，不会无限续期。

### 事件历史

UI「事件历史」面板保留最近 50 条事件（时间、级别、内容），用于回答
「刚才到底发生过什么」。`message` 字段只代表**当前**仍在生效的告警，
状态恢复即清空 —— 不会出现风扇早恢复了、横幅还挂着「风扇停转」的情况。

### 温度源

| 传感器 | 用途 |
|---|---|
| `coretemp` | CPU 风扇曲线（各核取最大） |
| `drivetemp` | **系统风扇主温度源**（SATA 硬盘） |
| `nvme` | 系统风扇温度源之一 |
| `acpitz` | 系统风扇温度源之一（机箱） |

系统风扇取 `max(drivetemp, nvme, acpitz)`，**不含 CPU**（CPU 有独立那一路风扇和更高阈值）。

`drivetemp` 是内核模块，UGOS 默认**没有加载**。不加载时读不到硬盘温度，
系统风扇会退化为按 NVMe/机箱温度控制：

```bash
modprobe drivetemp
echo drivetemp > /etc/modules-load.d/drivetemp.conf   # 开机自动加载
```

加载后 `/sys/class/hwmon/hwmonN/name` 会出现 `drivetemp`，UI 温度区会多出「硬盘」一格。

> 不加载 `drivetemp` 时，**系统风扇实际只按 NVMe/机箱温度调节**，硬盘本身没有温度参与。
> DH2600 上 `drivetemp.ko` 在内核里是现成的（`/lib/modules/$(uname -r)/kernel/drivers/hwmon/`），
> 只是 UGOS 没自动加载。

#### 挂载 `/sys` 而不是只挂 `/sys/class/hwmon`

`/sys/class/hwmon/hwmonN` 全是指向 `../../devices/...` 的**相对符号链接**。只挂
`/sys/class/hwmon` 到容器后，链接指向的目标不在挂载范围内，解析失败，采集会退化成
在 `/sys/devices` 树里深搜（每 tick 遍历数千目录、耗时随设备增多而增长）。

所以 compose 挂的是整个 `/sys`（只读），链接能正常解析，采集是纯
`glob + 读文件`。代码对两种挂法都兼容：`temps.hwmon_roots()` 会按顺序尝试
`$HWMON_ROOT` 及其同级的 `sys/class/hwmon`，都为空才走深搜兜底。

---

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | Web UI |
| GET | `/api/status` | 完整状态快照 |
| GET | `/api/stream?token=` | SSE，2 秒推一次 |
| GET | `/api/history?minutes=60&points=360` | 历史采样，见下 |
| POST | `/api/settings` | 改模式 / 间隔 / 手动 PWM / 曲线 |
| POST | `/api/preset` | `{"name":"silent\|balanced\|performance"}` |
| POST | `/api/ugos-curve` | 载入 UGOS 当前曲线参数 |
| POST | `/api/handback` | 停手，交还 UGOS |
| GET | `/api/config` | 导出配置（可直接存成 `settings.json`） |
| PUT | `/api/config` | 导入配置，整体替换、逐字段校验 |
| POST | `/api/config/reset` | 恢复默认参数（保留写入间隔） |
| GET | `/healthz` | 健康检查，见下 |

`/healthz` 的判定：

```json
{"ok": true, "status": "running", "alive": true, "mode": "auto", "reasons": []}
```

同时满足三条才返回 200：接口可读、控制线程存活、状态不是 `fault` / `failed`。
不满足则返回 503，并在 `reasons` 里列出具体原因，可直接给 `docker` healthcheck / 监控用。

### 历史采样

后端保留最近 **1 小时**的环形缓冲（默认上限 2000 条，`INTERVAL=2` 时约 66 分钟），
重启容器即清空 —— 它只用于画趋势图，不落盘。

```json
GET /api/history?minutes=15&points=360
{"minutes":15,"total":450,"buckets":360,"downsampled":true,"points":[
  {"ts":1797254123.8,"cpu_t":49.5,"sys_t":34.0,"cpu_t_peak":54,"sys_t_peak":35,
   "cpu_rpm":1436.0,"sys_rpm":648.0,"cpu_pwm":72.0,"sys_pwm":82.0,"mode":"auto"}]}
```

`minutes` 超过缓冲容量（默认 60 分钟）会被钳到实际值；`points` 合法范围 2–2000。
无论是否降采样，`points` 里每个对象的字段集合都相同（未降采样时 `*_peak` 等于自身），
客户端不需要为两种形状写两套逻辑。

几个约定：

- **降采样按时间等分桶**，不是按条数。中途改过 `INTERVAL` 也不会让图错位。
- 每个桶除均值外还给 `cpu_t_peak` / `sys_t_peak`（该桶内最高温）。**峰值不能丢** ——
  否则一个持续 10 秒的 95°C 尖峰在 1 小时视图里会被均值抹平成 70°C，看起来什么都没发生。
- `cpu_pwm` / `sys_pwm` 记的是**实际写下去的值**（applied），不是目标值。`off` / `fault`
  期间它们是 `null`，图上一眼能看出「这段时间没在控制」。
- 采样在控制循环里做，每个 tick 一条 —— 包括 `fault`、`suspended`、`off`。恰恰是这些
  时段的历史最有用（事后复盘「为什么那会儿风扇突然满转」）。

配置导入导出示例：

```bash
# 备份
curl -H "Authorization: Bearer $TOKEN" http://nas:2600/api/config > backup.json
# 恢复
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d @backup.json http://nas:2600/api/config
```

鉴权：`Authorization: Bearer <TOKEN>`。SSE 用 query 参数（EventSource 限制）。

---

## 排查

```bash
# 接口在不在
ls -l /proc/it86/
cat /proc/it86/fan

# 模块加载了吗
lsmod | grep it86

# 容器状态
docker compose ps
docker compose logs --tail 50

# 容器内能否读
docker exec dh2600-fanctl python -c "from fanio import FanIO; print(FanIO().read())"

# 手动写（宿主机）
echo set 120 > /proc/it86/fan
echo cpu 80  > /proc/it86/fan
```

### 常见问题

**UI 上 RPM 显示 `—`**
读不到 `/proc/it86/fan`。按顺序查：

1. compose 里有没有被加回 `user:` —— 非零 UID 下能力集会被清空（见上文实测表），
   必须保持 root + `cap_add: DAC_OVERRIDE`；
2. `cap_add` 有没有被删掉（只有 root 但没有 `DAC_OVERRIDE` 也可能不满足，
   取决于内核 `/proc` 掩码）；
3. 容器内自查：`docker exec dh2600-fanctl python -c "from fanio import FanIO; print(FanIO().read())"`。

**温度一栏全是 `—` 或「硬盘」不显示**
`/sys` 没挂或挂成了 `/sys/class/hwmon`。用整体挂载：

```yaml
volumes:
  - /sys:/host/sys:ro
environment:
  - HWMON_ROOT=/host/sys/class/hwmon
```

「硬盘」一格需要 `modprobe drivetemp`（见上文「温度源」）。

**PWM 设了但转速不变**
1. 看 `docker compose logs` 有没有写入错误
2. 宿主机直接 `echo set 200 > /proc/it86/fan` 试
3. 确认 `/proc/it86/fan` 存在

**`/proc/it86/` 不存在**（UGOS 升级后）
```bash
grep -n "DH2600" /usr/sbin/ug-load-drive.sh
find /lib/modules/$(uname -r) -name "*it86*"
modprobe ug_it86x-sio-dh2600
```

**风扇转速过高/过低**
调曲线，或切手动模式直接拖滑块。降噪优先动 **CPU 风扇**（4.3k RPM vs 系统风扇 1.9k，噪音主要来自前者）。

---

## UGOS 升级后

```bash
uname -r
ls -l /proc/it86/
md5sum /lib/modules/$(uname -r)/kernel/drivers/ugreen/dh2600/ug_it86x-sio-dh2600.ko
```

若接口消失，容器会自动停手并告警（不会把风扇锁死在错误值）。

---

## 卸载

```bash
docker compose down
docker rmi ghcr.io/maritnbk/dh2600-fanctl:latest
rm -rf /volume1/docker/fanctl
```

无需恢复 `hwmonitor`——它从没被停过。
