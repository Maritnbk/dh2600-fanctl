FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 时区：事件时间戳与 UI 展示都按本地时间读才看得懂。
# 想在 compose 里覆盖就直接设 TZ 环境变量，无需重建镜像。
#
# 不装 tzdata 包：python:3.12-slim 里 /usr/share/zoneinfo 已经齐了（实测
# Asia/Shanghai 存在），而 DH2600 所在网络到 deb.debian.org 不通，
# apt-get update 会卡到超时（实测 >14 分钟仍未完成）。只建两个链接即可。
ARG TZ=Asia/Shanghai
ENV TZ=$TZ
RUN set -eux; \
    test -e "/usr/share/zoneinfo/$TZ"; \
    ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime; \
    echo "$TZ" > /etc/timezone

# PyPI 源。默认走国内镜像（DH2600 所在网络 pypi.org 不通）；
# CI 或其他环境可用 --build-arg 覆盖。
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ARG PIP_TRUSTED_HOST=mirrors.aliyun.com

WORKDIR /app

COPY requirements.txt .

# requirements.txt 由 uv pip compile --generate-hashes 生成：
# 依赖树被完整钉死，且逐个校验哈希 —— 上游被投毒或镜像站被替换都会装失败。
RUN set -eux; \
    if [ -n "$PIP_TRUSTED_HOST" ]; then \
      pip install --no-cache-dir --require-hashes \
        --index-url "$PIP_INDEX_URL" \
        --trusted-host "$PIP_TRUSTED_HOST" \
        -r requirements.txt; \
    else \
      pip install --no-cache-dir --require-hashes \
        --index-url "$PIP_INDEX_URL" \
        -r requirements.txt; \
    fi

# 非 root 用户跑不了：/proc/it86/fan 是 0222，读要求 CAP_DAC_OVERRIDE，
# 而 Docker 在 setuid 到非零 UID 时会清空有效能力集（实测 CapEff=0），
# 也不支持 ambient caps。因此镜像内仍是 uid 0，但配合 compose 里的
# cap_drop: ALL + cap_add: DAC_OVERRIDE，能力集只留一个 —— 实测够用。
COPY --chown=root:root app/ /app/

EXPOSE 2600

# 读接口不可用时启动自检会打 ERROR 日志，但进程仍要起来（否则容器反复重启，
# 用户连 UI 都看不到原因）。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "2600", "--no-access-log"]
