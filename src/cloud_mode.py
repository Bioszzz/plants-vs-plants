# -*- coding: utf-8 -*-
"""云服务模式 —— 房主控制台里的"一键开云房"。

做的事（全部后台，不让房主面对黑窗口）：
  1. 向云上的发号服务要一个端口（POST http://<服务器>:7001/api/new）
  2. 在同一个 7001 端口上把连接升级成反向隧道（POST /api/tunnel?port=N）：
     云替房主在 0.0.0.0:N 监听，玩家连进来 → 服务端发 OPEN 帧 → 本机连 127.0.0.1:游戏端口，
     之后 DATA 帧双向原样搬运。玩家拿到的字节流和直连本机游戏端口完全一样。
  3. 每 15 秒发一个 PING 报活（服务端 90 秒没动静就回收号）
  4. 停止时把隧道和心跳一起收掉，并把号还给云

★ 【2026-12-19 换掉 SSH】以前用 `ssh -R` + tunnel 用户密码，安卓端没有 ssh.exe 也建不了
  隧道；现在纯 Python 标准库 socket，Windows 和安卓内嵌壳同一份代码，不要 ssh / askpass；
  但**沿用“开云房要输密码”**：控制台填「云房密码」（= 原 tunnel 密码），作为 X-Token
  发给发号服务校验（错密码 403），不再把 token 打进 APK。

★ 零第三方依赖：urllib / socket / struct / threading，全是标准库。
★ 不碰 engine.py / netserver.py 的游戏逻辑，只是一个被控制台调用的工具模块。
"""

import re
import socket
import struct
import threading
import urllib.error
import urllib.request

CLOUD_API_PORT = 7001        # 云上发号服务（同时承载隧道升级）的端口
ROOM_PORT_START = 37080      # 号池（只用于提示，实际由服务端分配）
ROOM_PORT_END = 37089
KEEP_INTERVAL = 15           # PING 间隔（秒）；服务端 90 秒没动静回收

# 隧道帧：1 字节类型 + 4 字节 conn_id + 4 字节 payload 长度（大端）+ payload
F_OPEN, F_DATA, F_CLOSE, F_PING, F_PONG = 1, 2, 3, 4, 5
HDR = struct.Struct("!BII")
MAX_PAYLOAD = 1 << 20
CHUNK = 16384
MAX_CONNS = 64               # 一条云房隧道最多同时转发多少个玩家连接
_SERVER_RE = re.compile(r"[A-Za-z0-9.-]+")


def _valid_server(server):
    """云服务器地址只能是 IPv4 或域名（不能带协议 / 端口 / 路径 / 头注入字符）。"""
    if not isinstance(server, str) or not (1 <= len(server) <= 253):
        return False
    if _SERVER_RE.fullmatch(server) is None:
        return False
    return not (server.startswith((".", "-")) or server.endswith((".", "-")) or ".." in server)


def _valid_token(token):
    """云房密码要进 X-Token 请求头：不许含控制字符（防 CRLF 注入），长度封顶。"""
    if not isinstance(token, str) or not (1 <= len(token) <= 128):
        return False
    return not any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in token)


def _pack(ftype, cid=0, payload=b""):
    return HDR.pack(ftype, cid, len(payload)) + payload


class CloudRoom:
    """一个云房间 = 一条反向隧道（7001 长连接）+ 一个 PING 线程。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.server = ""        # 云服务器 IP
        self.port = None        # 云分配的端口
        self.game_port = None   # 本机游戏端口
        self.token = ""         # 云房密码（开云房时手输，作为 X-Token 校验）
        self.sock = None        # 7001 隧道长连接
        self.alive = False
        self.err = ""
        self._send_lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._conns = {}        # conn_id -> 连本机游戏端口的 socket（已连上）
        self._opening = set()   # 已收到 OPEN、本地连接还在建立的 conn_id
        self._pending = {}      # conn_id -> [DATA payload]，本地未连上前先攒着（保序）
        self._stop_beat = threading.Event()

    # ---------- 状态 ----------
    def status(self):
        with self.lock:
            alive = bool(self.alive and self.sock is not None)
            return {
                "on": alive,
                "server": self.server,
                "port": self.port,
                "game_port": self.game_port,
                "address": ("%s:%d" % (self.server, self.port)) if (alive and self.port) else "",
                "err": self.err,
            }

    # ---------- 与云通信 ----------
    def _api(self, path, method="GET"):
        url = "http://%s:%d%s" % (self.server, CLOUD_API_PORT, path)
        req = urllib.request.Request(url, method=method)
        if self.token:
            req.add_header("X-Token", self.token)
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.read().decode("utf-8", "replace").strip()

    def request_port(self):
        """向云要一个号。返回 (port, err)。"""
        try:
            ans = self._api("/api/new", "POST")
        except urllib.error.HTTPError as e:
            if e.code == 403:
                return None, "云房密码不对（发号服务拒绝了）"
            if e.code == 429:
                return None, "请求太频繁（云回了 TOO_FAST），等几秒再试"
            return None, "发号服务返回 HTTP %d：%s" % (e.code, e.reason)
        except Exception as e:
            return None, "连不上云的发号服务：%s（查服务器地址 / 安全组 TCP 7001）" % e
        if ans == "DENIED":
            return None, "云房密码不对（发号服务回了 DENIED）"
        if ans == "FULL":
            return None, "号码池 %d~%d 满了，等 90 秒再试" % (ROOM_PORT_START, ROOM_PORT_END)
        try:
            port = int(ans)
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            return None, "云返回了看不懂的端口：%r" % ans
        return port, ""

    def _release(self, port):
        try:
            self._api("/api/release?port=%d" % port, "POST")
        except Exception:
            pass

    # ---------- 隧道握手 ----------
    def _open_tunnel(self, port):
        """连 7001 并把连接升级成隧道。失败抛 RuntimeError（人话）。"""
        s = socket.create_connection((self.server, CLOUD_API_PORT), timeout=8)
        try:
            s.settimeout(8)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            host = ("%s:%d" % (self.server, CLOUD_API_PORT)).encode("utf-8")
            req = (b"POST /api/tunnel?port=" + str(port).encode("ascii") + b" HTTP/1.1\r\n"
                   b"Host: " + host + b"\r\n"
                   b"X-Token: " + self.token.encode("utf-8") + b"\r\n"
                   b"Upgrade: pvtunnel/1\r\n"
                   b"Connection: Upgrade\r\n"
                   b"Content-Length: 0\r\n\r\n")
            s.sendall(req)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(1024)
                if not chunk:
                    raise RuntimeError("隧道握手时服务端关闭了连接")
                buf += chunk
                if len(buf) > 16384:
                    raise RuntimeError("隧道握手响应太长")
            head, _, rest = buf.partition(b"\r\n\r\n")
            first = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
            parts = first.split(" ", 2)
            code = parts[1] if len(parts) > 1 else "?"
            if code != "101":
                body = rest[:200].decode("utf-8", "replace").strip()
                if code == "403":
                    raise RuntimeError("云房密码不对（发号服务拒绝了）")
                if code == "409":
                    raise RuntimeError("房号 %d 隧道没建起来：%s" % (port, body or "端口被占"))
                raise RuntimeError("隧道握手失败：%s %s" % (code, body))
            s.settimeout(None)
            return s
        except Exception:
            try:
                s.close()
            except Exception:
                pass
            raise

    # ---------- 开房 ----------
    def start(self, server, password, game_port):
        with self.lock:
            if self.alive and self.sock is not None:
                return False, "云房间已经开着（端口 %s）" % self.port, self.status()

            server = (server or "").strip() if isinstance(server, str) else ""
            if not server:
                return False, "请先填云服务器地址", self.status()
            if not _valid_server(server):
                self.err = "云服务器地址只填 IP 或域名（不要带 http:// / 端口 / 空格）"
                return False, self.err, self.status()
            self.server = server
            self.token = password.strip() if isinstance(password, str) else ""
            try:
                self.game_port = int(game_port)
            except Exception:
                self.game_port = 0
            self.err = ""
            if not self.game_port or not (1 <= self.game_port <= 65535):
                self.err = "还没开局（本机游戏端口未知）"
                return False, self.err, self.status()
            if not self.token:
                self.err = "请先填云房密码"
                return False, self.err, self.status()
            if not _valid_token(self.token):
                self.err = "云房密码最长 128 个字符，且不能含换行等控制字符"
                return False, self.err, self.status()

            # 1. 要号
            port, err = self.request_port()
            if err:
                self.err = err
                return False, err, self.status()
            # 2. 建隧道
            try:
                s = self._open_tunnel(port)
            except Exception as e:
                self._release(port)
                self.err = "建隧道失败：%s" % e
                return False, self.err, self.status()

            self.port = port
            self.sock = s
            self.alive = True
            self._stop_beat.clear()
            threading.Thread(target=self._recv_loop, daemon=True).start()
            threading.Thread(target=self._beat_loop, daemon=True).start()
            return True, "", self.status()

    # ---------- 心跳（PING 顺带让服务端续命） ----------
    def _beat_loop(self):
        while not self._stop_beat.wait(KEEP_INTERVAL):
            if not self.alive or self.sock is None:
                break
            try:
                self._send(F_PING, 0)
            except Exception as e:
                self._tunnel_dead("心跳发不出去，隧道已断开：%s" % e)
                break

    # ---------- 帧收发 ----------
    def _send(self, ftype, cid=0, payload=b""):
        with self._send_lock:
            s = self.sock
            if s is None:
                raise OSError("隧道已关闭")
            s.sendall(_pack(ftype, cid, payload))

    def _recv_exact(self, n):
        s = self.sock
        if s is None:
            return None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = s.recv(n - len(buf))
            except OSError:
                return None
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def _recv_loop(self):
        reason = "隧道已断开"
        try:
            while self.alive and self.sock is not None:
                hdr = self._recv_exact(HDR.size)
                if hdr is None:
                    break
                ftype, cid, ln = HDR.unpack(hdr)
                if ln > MAX_PAYLOAD:
                    reason = "服务端发来异常数据（帧长 %d）" % ln
                    break
                payload = self._recv_exact(ln) if ln else b""
                if payload is None:
                    break
                try:
                    self._dispatch(ftype, cid, payload)
                except Exception:
                    pass
        except Exception as e:
            reason = "隧道断开：%s" % e
        self._tunnel_dead(reason)

    def _dispatch(self, ftype, cid, payload):
        if ftype == F_OPEN:
            full = False
            with self._conn_lock:
                if cid in self._conns or cid in self._opening:
                    return
                if len(self._conns) + len(self._opening) >= MAX_CONNS:
                    full = True
                else:
                    self._opening.add(cid)
            if full:
                # 玩家连接数封顶：满了直接让服务端回 CLOSE，不再开线程连本机
                try:
                    self._send(F_CLOSE, cid)
                except Exception:
                    pass
                return
            threading.Thread(target=self._open_local, args=(cid,), daemon=True).start()
        elif ftype == F_DATA:
            bad = False
            with self._conn_lock:
                ls = self._conns.get(cid)
                if ls is None:
                    # ★ 本地连接可能还没连上（玩家手快，OPEN 后立刻发数据）：
                    #   先按到达顺序攒着，连上后补发；不然第一条消息会静默丢。
                    if cid in self._opening:
                        buf = self._pending.setdefault(cid, [])
                        if sum(len(x) for x in buf) < MAX_PAYLOAD:
                            buf.append(payload)
                    return
                # ★ 在锁里 sendall：保证“补发的积压包”和“后来新到的包”不乱序
                try:
                    ls.sendall(payload)
                except OSError:
                    bad = True
            if bad:
                self._drop_conn(cid, notify=True)
        elif ftype == F_CLOSE:
            self._drop_conn(cid, notify=False)
        elif ftype == F_PING:
            try:
                self._send(F_PONG, 0)
            except Exception:
                pass
        # F_PONG 等其余类型忽略

    # ---------- 本地游戏端口那一半 ----------
    def _open_local(self, cid):
        """收到 OPEN：连本机游戏端口，然后把它的回包搬回隧道。"""
        try:
            ls = socket.create_connection(("127.0.0.1", int(self.game_port)), timeout=6)
        except Exception:
            with self._conn_lock:
                self._opening.discard(cid)
                self._pending.pop(cid, None)
            try:
                self._send(F_CLOSE, cid)
            except Exception:
                pass
            return
        if not self.alive:
            try:
                ls.close()
            except Exception:
                pass
            return
        try:
            ls.settimeout(None)
            ls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        with self._conn_lock:
            if cid not in self._opening:       # 连接建立期间服务端已经 CLOSE
                cancelled = True
                pending = []
            else:
                cancelled = False
                self._opening.discard(cid)
                old = self._conns.get(cid)
                if old is not None:
                    try:
                        old.close()
                    except Exception:
                        pass
                self._conns[cid] = ls
                pending = self._pending.pop(cid, [])
                try:
                    for data in pending:       # 锁里补发，和后面到的 DATA 保序
                        ls.sendall(data)
                except OSError:
                    self._conns.pop(cid, None)
                    try:
                        ls.close()
                    except Exception:
                        pass
                    return
        if cancelled:
            try:
                ls.close()
            except Exception:
                pass
            return
        try:
            while self.alive:
                data = ls.recv(CHUNK)
                if not data:
                    break
                self._send(F_DATA, cid, data)
        except Exception:
            pass
        self._drop_conn(cid, notify=True)

    def _drop_conn(self, cid, notify=False):
        with self._conn_lock:
            self._opening.discard(cid)
            self._pending.pop(cid, None)
            ls = self._conns.pop(cid, None)
        if ls is None:
            return
        try:
            ls.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            ls.close()
        except OSError:
            pass
        if notify and self.alive:
            try:
                self._send(F_CLOSE, cid)
            except Exception:
                pass

    def _close_all_conns(self):
        with self._conn_lock:
            items = list(self._conns.values())
            self._conns.clear()
            self._opening.clear()
            self._pending.clear()
        for ls in items:
            try:
                ls.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                ls.close()
            except OSError:
                pass

    def _tunnel_dead(self, reason):
        with self.lock:
            if not self.alive:
                return
            self.alive = False
            s = self.sock
            self.sock = None
            self.err = reason
            self._stop_beat.set()
            self._close_all_conns()
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass

    # ---------- 关房 ----------
    def stop(self):
        with self.lock:
            self._stop_beat.set()
            self.alive = False
            s = self.sock
            self.sock = None
            port = self.port
            self._close_all_conns()
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
            self.port = None
            self.err = ""
            if port and self.server:
                self._release(port)
            return {"ok": True, "status": self.status()}


# 全局单例（一个 netserver 进程只开一个云房）
ROOM = CloudRoom()