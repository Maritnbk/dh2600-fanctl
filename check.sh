#!/bin/sh
# 跑全部检查：Python 测试 + 前端逻辑测试 + lint/格式。
# 用法：./check.sh
set -eu

cd "$(dirname "$0")"

PY=${PYTHON:-python3}
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "需要 Python >= 3.10，当前：$("$PY" -V 2>&1)" >&2
    echo "用 PYTHON=/path/to/python3.12 ./check.sh 指定解释器。" >&2
    exit 1
fi

echo "== Python 测试 =="
"$PY" -m pytest tests -q -p no:cacheprovider

echo
echo "== 前端逻辑测试 =="
if command -v node >/dev/null 2>&1; then
    node tests/fe/ui_test.mjs
else
    echo "跳过：没装 node（前端逻辑测试需要它）"
fi

echo
echo "== lint / 格式 =="
if "$PY" -c 'import ruff' >/dev/null 2>&1 || command -v ruff >/dev/null 2>&1; then
    "$PY" -m ruff check . 2>/dev/null || ruff check .
    "$PY" -m ruff format --check . 2>/dev/null || ruff format --check .
else
    echo "跳过：没装 ruff"
fi

echo
echo "全部通过"
