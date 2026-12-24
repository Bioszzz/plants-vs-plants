# -*- coding: utf-8 -*-
"""httpguard.py —— 本地 HTTP 服务的同源 / JSON / 并发守卫。

为什么单独拎出来：
    webui.py、playtest.py、codex_server.py、netserver.py 的控制台都是「本机
    网页调本地 Python」的同一种结构。以前每个 Handler 各写一份 _read_json：
    没有来源检查（别的网站也能 POST 过来）、没有大小上限、Content-Length
    写个 abc 就能把请求线程打崩。四家各修一遍迟早漏一家，所以规则放这里。

这里是「最小守卫」，不是通用 Web 框架：
    · Host 只认回环（localhost / 127.0.0.1 / ::1）；房主控制台允许多一条
      「IP 字面量」（局域网用 http://192.168.x.x:端口 访问，不能是域名，
      防的是 DNS rebinding 把自己的域名解析到 127.0.0.1）。
    · Origin（没有则看 Referer）必须和 Host 同源；Origin: null 一律拒绝。
    · POST 必须是 application/json —— 跨站表单只能发三种简单类型，发不出这个。
    · 请求体上限 MAX_BODY，只收 JSON 对象，深度 / 节点数都有上限。
    · HttpServer 给同时处理的请求数封顶，免得一堆慢连接把线程数撑爆。

用法：
    在 do_GET / do_POST 开头写：
        if not httpguard.guard(self, allow_lan=...): return
        try:
            body = httpguard.read_json(self)
        except httpguard.BadRequest as e:
            return self._json({"ok": False, "err": str(e)}, code=e.status)
★ 被拒绝的响应带 Connection: close 并关连接：没读走的请求体不能留在
  长连接里，否则会被当成下一个请求。
"""

import ipaddress
import json
import os
import socket
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_BODY = 256 * 1024        # 请求体上限（256 KiB，最大的 /api/options 远用不到）
MAX_DEPTH = 32               # JSON 容器嵌套上限
MAX_NODES = 20000            # JSON 值节点总数上限
MAX_HANDLERS = 64            # 同时处理的 HTTP 请求上限（含 SSE 长连接）


class BadRequest(Exception):
    """请求不合法 —— 调用方转成 {"ok": False, "err": ...} 回给页面。"""

    def __init__(self, msg, status=400):
        Exception.__init__(self, msg)
        self.status = status


def discard_body(handler, limit=None):
    """在提前拒绝（没走 read_json）前，把不大的请求体读掉。

    ★ 不读直接关的话，Windows 上客户端明明已经发出 body，服务端关连接会回
      RST，浏览器只看到“连接被中止”，拿不到我们写的 403/415 JSON。
      只读声明合法且不超过 limit 的部分；超大 / chunked 直接放弃（本就要拒）。
    """
    if limit is None:
        limit = MAX_BODY
    if handler.headers.get("Transfer-Encoding"):
        return
    raw = handler.headers.get_all("Content-Length") or []
    if len(raw) != 1 or not raw[0].strip().isdigit():
        return
    n = int(raw[0].strip())
    if 0 < n <= limit:
        try:
            handler.rfile.read(n)
        except (OSError, ValueError):
            pass


def _reject(handler, status, msg):
    """回一份 JSON 错误并关连接。"""
    discard_body(handler)
    data = json.dumps({"ok": False, "err": msg}, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(data)
    except OSError:
        pass
    handler.close_connection = True
    return False


def _parse_host(text):
    """Host 头 → (主机名小写, 端口或 None)；不合法返回 None。"""
    text = (text or "").strip()
    if not text or any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        name = text[1:end]
        rest = text[end + 1:]
        if rest.startswith(":"):
            port_s = rest[1:]
        elif rest == "":
            port_s = ""
        else:
            return None
    else:
        if text.count(":") > 1:
            return None            # IPv6 必须带方括号
        name, _, port_s = text.partition(":")
    if not name:
        return None
    port = None
    if port_s:
        if not port_s.isdigit():
            return None
        port = int(port_s)
        if not 1 <= port <= 65535:
            return None
    return (name.lower(), port)


def _ip_literal(name):
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _host_allowed(name, allow_lan):
    if name in ("localhost", "127.0.0.1", "::1"):
        return True
    return bool(allow_lan) and _ip_literal(name)


def _same_origin(value, host_name, host_port):
    """value 是 Origin 或 Referer，必须与 Host 同主机同端口。"""
    if not value:
        return False
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or u.username is not None or u.password is not None:
        return False
    hp = _parse_host(u.netloc)
    if hp is None:
        return False
    if port is None:
        port = 80 if u.scheme == "http" else 443
    return hp[0] == host_name and port == host_port


def guard(handler, allow_lan=False):
    """同源 + JSON 内容类型检查。通过返回 True；否则已回错误并返回 False。"""
    hosts = handler.headers.get_all("Host") or []
    if len(hosts) != 1:
        return _reject(handler, 403, "缺少 Host")
    host = _parse_host(hosts[0])
    if host is None or not _host_allowed(host[0], allow_lan):
        return _reject(handler, 403, "Host 不被允许")
    name, port = host
    server_port = getattr(handler.server, "server_port", None)
    if port is None:
        port = 80
    if server_port and port != server_port:
        return _reject(handler, 403, "Host 端口不对")

    origins = handler.headers.get_all("Origin") or []
    if len(origins) > 1:
        return _reject(handler, 403, "Origin 不合法")
    origin = origins[0] if origins else None
    if origin is not None:
        if not _same_origin(origin, name, port):
            return _reject(handler, 403, "跨源请求被拒绝")
    elif handler.command in ("POST", "PUT", "DELETE", "PATCH"):
        referers = handler.headers.get_all("Referer") or []
        if referers and not _same_origin(referers[0], name, port):
            return _reject(handler, 403, "跨源请求被拒绝")

    if handler.command == "POST":
        ctype = (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return _reject(handler, 415, "只接受 application/json")
    return True


def read_json(handler, max_bytes=MAX_BODY):
    """读一个 JSON 对象；不合法抛 BadRequest（调用方回 code=e.status）。"""
    if handler.headers.get("Transfer-Encoding"):
        raise BadRequest("不支持分块传输", 400)
    raw = handler.headers.get_all("Content-Length") or []
    if len(raw) != 1 or not raw[0].strip().isdigit():
        raise BadRequest("缺少或非法的 Content-Length", 411)
    n = int(raw[0].strip())
    if n > max_bytes:
        raise BadRequest("请求体太大", 413)
    if n == 0:
        return {}
    try:
        body = handler.rfile.read(n)
        if len(body) != n:
            raise BadRequest("请求体不完整", 400)
        obj = json.loads(body.decode("utf-8"))
    except BadRequest:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise BadRequest("不是合法的 JSON", 400)
    if not isinstance(obj, dict):
        raise BadRequest("JSON 顶层必须是对象", 400)
    # 迭代检查嵌套深度和节点数：递归写法自己会先被深嵌套打爆
    stack = [(obj, 1)]
    nodes = 0
    while stack:
        val, depth = stack.pop()
        nodes += 1
        if nodes > MAX_NODES:
            raise BadRequest("JSON 节点太多", 400)
        if isinstance(val, dict):
            if depth >= MAX_DEPTH:
                raise BadRequest("JSON 嵌套太深", 400)
            for child in val.values():
                stack.append((child, depth + 1))
        elif isinstance(val, list):
            if depth >= MAX_DEPTH:
                raise BadRequest("JSON 嵌套太深", 400)
            for child in val:
                stack.append((child, depth + 1))
    return obj


def connect_host_ok(host):
    """网页版「连接房主」允许的主机：localhost 或任意 IP 字面量（局域网/公网均可）。

    ★ 为什么不让填任意域名：域名能被 DNS rebinding 指到内网/云元数据地址。
    ★ 169.254.0.0/16 是链路本地（含 169.254.169.254 云元数据）；
      IPv4 映射的 IPv6（::ffff:169.254.169.254）先拆回 IPv4 再判。
    ★ 公网 IP 必须放行：云房客户端本来就要连接公网服务器；只拦链路本地、
      未指定、组播、保留段。
    """
    host = (host or "").strip()
    if host.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return True
    return not (addr.is_link_local or addr.is_unspecified
                or addr.is_multicast or addr.is_reserved)


class HttpServer(ThreadingHTTPServer):
    """带并发上限的 ThreadingHTTPServer。

    ★ 为什么默认类不够：ThreadingHTTPServer 每来一个连接就开一个线程，
      慢连接 / SSE 长连接可以无限攒。这里用一个信号量给同时在处理的请求
      封顶，满了就直接关掉新连接（不排队、不无限建线程）。
    """

    daemon_threads = True
    # ★ Windows 上 SO_REUSEADDR 允许两个进程同时监听同一端口（后开的会把连接分走），
    #   本地 HTTP 服务不能用它；改用 SO_EXCLUSIVEADDRUSE，被占就直接 bind 失败。
    #   POSIX 仍保留 SO_REUSEADDR（TIME_WAIT 后可立刻重绑）。
    allow_reuse_address = (os.name != "nt")
    request_queue_size = 64
    max_handlers = MAX_HANDLERS

    def server_bind(self):
        if os.name == "nt":
            opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if opt is not None:
                try:
                    self.socket.setsockopt(socket.SOL_SOCKET, opt, 1)
                except OSError:
                    pass
        ThreadingHTTPServer.server_bind(self)

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(self.max_handlers)
        ThreadingHTTPServer.__init__(self, *args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(self, request, client_address)
        finally:
            self._slots.release()
