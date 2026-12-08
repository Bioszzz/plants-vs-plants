#!/bin/sh
# 植物斗争 —— 网页版客户端（Termux / Linux 入口，对应 网页版.bat）
# 【2026-12-02】给安卓壳用：壳用 Termux RUN_COMMAND 起的就是这个脚本。
set -u
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
cd "$here" || exit 1

PY=""
for c in "${PVP_PYTHON:-}" python3 python; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1; then PY=$c; break; fi
done
if [ -z "$PY" ]; then
    echo "[错误] 没找到 Python 3。Termux 里先装：pkg install python"
    exit 1
fi

# 安卓壳自己就是浏览器，别再让 webbrowser 弹一个外面打不开的页面
# 【2026-12-02】安卓壳通过 PVP_PORT 指定端口（改过端口的入口要按记录的地址启动）
if [ -n "${PVP_PORT:-}" ]; then
    set -- --port "$PVP_PORT" "$@"
fi

# ★ 不能用 "$# -eq 0" 判断：上面的 PVP_PORT 已经把 $# 变成 1，
#   那样 Termux 下就不加 --no-browser，会去弹一个壳里没用的外部浏览器。
_has_args=0
for _a in "$@"; do _has_args=1; break; done
if [ "$_has_args" -eq 0 ] && [ -n "${TERMUX_VERSION:-}" ]; then
    set -- --no-browser
fi

if command -v termux-wake-lock >/dev/null 2>&1; then
    if termux-wake-lock 2>/dev/null; then
        trap 'termux-wake-unlock 2>/dev/null' EXIT HUP INT TERM
    fi
fi

echo "使用 Python：$PY"
echo "正在启动网页版客户端（本地页面默认 8000，被占自动后移）"
exec "$PY" webui.py "$@"
