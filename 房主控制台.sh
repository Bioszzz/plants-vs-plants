#!/bin/sh
# 植物斗争 —— 房主控制台（Termux / Linux 入口，对应 房主控制台.bat）
# 【2026-12-02】给安卓壳用：壳的「开房」入口起的就是这个脚本。
#   · 游戏端口默认 8080（别的手机连它）
#   · 控制台端口默认 8090（房主自己观战，壳 WebView 打开的就是这个）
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

if command -v termux-wake-lock >/dev/null 2>&1; then
    if termux-wake-lock 2>/dev/null; then
        trap 'termux-wake-unlock 2>/dev/null' EXIT HUP INT TERM
    fi
fi

echo "使用 Python：$PY"
# 【2026-12-02】安卓壳通过 PVP_PORT 指定控制台端口（游戏端口固定 8080）
if [ -n "${PVP_PORT:-}" ]; then
    set -- --console-port "$PVP_PORT" "$@"
fi
echo "正在启动房主控制台（游戏 8080 / 控制台 8090，被占自动后移）"
# --keep：打完一局回到等人，重连就能再来一局（手机壳里不会有人去点 bat）
# 位置参数 3 0：默认 3 人局、0 电脑，房主可在页面里改
exec "$PY" netserver.py 3 0 8080 7 --keep "$@"
