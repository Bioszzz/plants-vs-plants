# -*- coding: utf-8 -*-
"""
电系道馆 Demo 启动器 —— 把 2D 大世界原型和真实的《植物斗争》Python 引擎接起来

它做的事（只用标准库，不改进游戏本体一行代码）：
  1. 起一个很小的本地网页服务，把同目录的 index.html（像素大世界）发给浏览器；
  2. 玩家在道馆里和馆主对话 → 网页请求 POST /api/challenge；
  3. 这里在后台起一对真正的游戏进程：
        python src/netserver.py 2 1 <游戏端口> 0 --no-console --keep --bot-name 馆主·雷藤
        python src/webui.py --port <页面端口> --server 127.0.0.1:<游戏端口> --no-browser
     也就是「你 vs 内置初级人机（默认 novice）」的标准本地局，规则判定全在原版 Python 引擎里；
  4. 把 webui 的地址交给网页，网页用全窗口 iframe 把原版对战页盖在大世界上；
  5. 点「离开道馆」→ 网页请求 /api/leave → 这里结束这两个子进程，回到大世界。

用法：
  python start_demo.py              起服务并自动打开浏览器（默认端口 8820）
  python start_demo.py --port 8830  换端口
  python start_demo.py --no-browser 不自动开浏览器
  python start_demo.py --no-engine  只当静态页服务器（挑战按钮会提示离线）

依赖：本脚本在游戏本体的 新手教程/ 目录下，默认把上一级目录（含 src/、web/ 的包根）当游戏本体；
      单独搬走时用环境变量 PVSP_REPO 指定。
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = os.path.normpath(os.path.join(HERE, ".."))
REPO = os.path.abspath(os.environ.get("PVSP_REPO") or DEFAULT_REPO)
SRC = os.path.join(REPO, "src")
INDEX_HTML = os.path.join(HERE, "index.html")

if sys.platform == "win32":
    for _s in (sys.stdout, sys.stderr):
        try:
            if _s is not None:
                _s.reconfigure(errors="replace")
        except Exception:
            pass

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

BAT = {
    "lock": threading.Lock(),
    "net": None,
    "web": None,
    "game_port": 0,
    "ui_port": 0,
    "url": None,
}


def _free_port(start, host="127.0.0.1", tries=60):
    for p in range(start, start + tries):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, p))
        except OSError:
            s.close()
            continue
        s.close()
        return p
    return 0


def _kill(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except Exception:
                proc.kill()
    except Exception:
        pass


def _stop_battle_locked():
    _kill(BAT.get("web"))
    _kill(BAT.get("net"))
    BAT.update({"net": None, "web": None, "game_port": 0, "ui_port": 0, "url": None})


def stop_battle():
    with BAT["lock"]:
        _stop_battle_locked()


def _wait_http_connected(port, timeout=12.0):
    """轮询 webui 的 /api/status，直到它连上了 netserver（connected=true）。"""
    deadline = time.time() + timeout
    url = "http://127.0.0.1:%d/api/status" % port
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as r:
                if r.status == 200 and json.loads(r.read().decode("utf-8")).get("connected"):
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def _drain(proc, ready_evt=None, key=None):
    """把子进程 stdout 读干（防管道写满），顺便等 netserver 的「服务端已启动」。"""
    try:
        for line in iter(proc.stdout.readline, ""):
            if ready_evt is not None and key and key in line:
                ready_evt.set()
    except Exception:
        pass


def start_battle():
    """开一局「你 vs 初级人机」并返回对战页 URL。失败返回 (None, 错误信息)。"""
    if not os.path.isfile(os.path.join(SRC, "netserver.py")) or \
       not os.path.isfile(os.path.join(SRC, "webui.py")):
        return None, "找不到游戏本体：%s（请检查 PVSP_REPO 或目录位置）" % REPO
    if not os.path.isfile(INDEX_HTML):
        return None, "找不到 index.html"

    with BAT["lock"]:
        _stop_battle_locked()
        game_port = _free_port(18830)
        if not game_port:
            return None, "找不到空闲端口"
        ui_port = _free_port(game_port + 1)
        if not ui_port:
            return None, "找不到空闲端口"

        py = sys.executable or "python"
        ready = threading.Event()
        try:
            net = subprocess.Popen(
                # 不加 --bot-level：netserver 默认就是 novice（内置初级人机）
                # --bot-name：让对局页里的电脑显示成道馆馆主，而不是默认的 player2
                [py, os.path.join(SRC, "netserver.py"), "2", "1", str(game_port), "0",
                 "--no-console", "--keep", "--bot-name", "馆主·雷藤"],
                cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=NO_WINDOW,
            )
        except OSError as e:
            return None, "启动 netserver 失败：%s" % e
        threading.Thread(target=_drain, args=(net, ready, "服务端已启动"), daemon=True).start()
        ready.wait(timeout=8.0)

        try:
            web = subprocess.Popen(
                [py, os.path.join(SRC, "webui.py"), "--port", str(ui_port),
                 "--server", "127.0.0.1:%d" % game_port, "--no-browser"],
                cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        except OSError as e:
            _kill(net)
            return None, "启动 webui 失败：%s" % e

        ok = _wait_http_connected(ui_port, timeout=12.0)
        if not ok:
            _kill(web)
            _kill(net)
            return None, "对战引擎没有在预期时间内就绪"

        url = "http://127.0.0.1:%d/" % ui_port
        BAT.update({"net": net, "web": web, "game_port": game_port,
                    "ui_port": ui_port, "url": url})
        return url, None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_HTML, "rb") as f:
                    data = f.read()
            except OSError:
                return self._json({"ok": False, "err": "index.html missing"}, 500)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/ping":
            return self._json({"ok": True, "battle": bool(BAT.get("url"))})
        return self._json({"ok": False, "err": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        # 读干请求体，保持 HTTP 连接干净
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 0:
                self.rfile.read(n)
        except Exception:
            pass
        if path == "/api/challenge":
            url, err = start_battle()
            if url:
                return self._json({"ok": True, "url": url})
            return self._json({"ok": False, "err": err or "启动失败"})
        if path == "/api/leave":
            stop_battle()
            return self._json({"ok": True})
        return self._json({"ok": False, "err": "not found"}, 404)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    port = 8820
    open_browser = True
    engine = True
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                print("--port 后面要跟数字")
                return 1
            i += 1
        elif a == "--no-browser":
            open_browser = False
        elif a == "--no-engine":
            engine = False
        elif a in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print("不认识的参数：%s（--help 查看用法）" % a)
            return 1
        i += 1

    port = _free_port(port)
    if not port:
        print("找不到空闲端口")
        return 1

    if not engine:
        global start_battle
        def start_battle():
            return None, "已用 --no-engine 关闭对战引擎"

    print("电系道馆 Demo 已启动：http://127.0.0.1:%d/" % port)
    print("  · 游戏本体：%s" % REPO)
    print("  · 进入道馆、看完四株电系植物后找馆主对话，即可开打（你 vs 初级人机）。")
    print("  · Ctrl+C 退出。")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open("http://127.0.0.1:%d/" % port)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已关闭。")
    finally:
        stop_battle()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())