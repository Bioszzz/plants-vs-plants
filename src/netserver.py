# -*- coding: utf-8 -*-
"""
netserver.py —— 联机版服务端（房主运行）

用法：
  python src/netserver.py
      房主控制台模式：在浏览器里配好 人数 / 电脑数 / 开局种子 / 游戏端口 再点「开局」，
      整局都能在控制台看战报和场面（房主只观战、不下场），打完还能直接再开一局。
  python src/netserver.py [人数] [电脑数] [端口] [开局种子]
      立刻按这些参数开局，打完一局就退出（脚本 / 测试用的老用法，行为不变）。
      例：python src/netserver.py 3 1 8080 5   → 3 人局含 1 电脑，2 人连接，开局每人 5 颗种子
  python src/netserver.py --console-port 9000   控制台端口（默认 8090，被占自动往后找）
  python src/netserver.py --no-console          不起控制台（纯命令行）
  python src/netserver.py --rule mult_cap=0     房间规则（可重复）—— 这里 = 倍耗不封顶

其他人运行 netclient.py（控制台版）/ webui.py（网页版）连到这台机器的 IP。

游戏逻辑完全复用 engine.py：每个网络客户端被包装成一个 RemoteController。
★ 房主自己不开客户端 —— 他是【旁观者】（engine.Observer），只收播报不下场，
  所以控制台永远不出现在决策名单里（理由见 engine.py 里 Observer 的注释）。

v0.5 ：决策采集从"逐个轮询"改成"同时下发、收满为止"。
v0.22：房主控制台（自带一个 HTTP 服务，默认 8090）+ 开局种子数（全场统一发牌）。
"""

import hmac
import ipaddress
import json
import os
import queue
import random
import secrets
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler

import httpguard
import netinfo
import netproto
import paths
from bots import make_bot, normalize_bot_level, bot_levels, DEFAULT_BOT_LEVEL
from engine import Controller, Game, Observer, PENDING, UndoRequest, RedoRequest
from replay import (HybridController, ReplayError, new_room_id, room_meta)
from plants_data import (DEFAULT_RULES, normalize_rules, describe_rules,
                         rule_options)

BASE_DIR = paths.BASE_DIR
WEB_DIR = os.path.join(BASE_DIR, "web")   # 控制台页面和后端同仓库，直接复用 web/

# Windows 控制台保险（v0.43 更正）—— ★ 只挂 errors="replace"，【绝不动 encoding】。
#
#   ★★ 为什么绝不能改 encoding（这是 v0.42 亲手制造的 bug）：
#      v0.42 这里跟 webui.py 学了"按 GetConsoleOutputCP() 把编码改成控制台代码页
#      （cmd 下 = cp936）"，以为能治乱码。真机实测恰恰相反 ——
#        · Python 3.6+ 在【真控制台】上，sys.stdout 走的是 UTF-8 + WriteConsoleW
#          （内部自动转 UTF-16 交给控制台），输出本来就是对的，跟控制台代码页无关；
#        · 强行 reconfigure(encoding="cp936") 后，底层仍按 UTF-8 去解释这些 cp936
#          字节 → 中文全变成乱码。
#      实测（真控制台，chcp 936）：改编码前屏幕显示正确，改完全乱。
#      ★ 结论：控制台流别碰 encoding，默认就对。
#
#   保留 errors="replace" 只为兜住一种情况：输出被重定向到文件/管道、而流编码
#   （没设 PYTHONUTF8 时 = 本地 ANSI 代码页）盖不住某个生僻字符时，print 会抛
#   UnicodeEncodeError 把常驻服务直接搞崩 —— 换成 "?" 代替就没事了。
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            if _stream is not None:
                _stream.reconfigure(errors="replace")
        except Exception:
            pass


class RemoteController(Controller):
    """把一个网络客户端包装成引擎的决策接口（服务端视角）。

    后台读线程持续把客户端消息塞进 _inbox，dispatch / poll 因此都是非阻塞的，
    这是"同时问、收满为止"能成立的前提。

    ★【v0.15】一条硬边界：这里的 _dead 指的是【socket 掉了】，不是【玩家出局了】。
      玩家出局（hp<=0）时引擎只是不再问他，连接照旧开着、场面照旧推 ——
      出局的人留在牌桌上观战，将来加复活机制时可以直接回到 alive。
      所以：除了"连接真的断了 / 对局已经结束"，任何地方都不许因为 alive=False
      去关连接或停止推送。这两件事必须始终分开。
    """

    def __init__(self, sock, idx):
        self.sock = sock
        self.idx = idx
        self.name = "player%d" % idx
        # 【v0.43】客户端来源地址（"IP:端口"），只用于控制台的"已连接"提示，
        #   帮房主定位"是不是连错机器 / 连错端口"。连上后由 Room._run 填。
        self.addr = None
        # 【v0.35】玩家自己起的名字（没起就是 None）。
        #   ★ 与 self.name 分开存：name 始终是"当前该显示的名字"（默认值兜底），
        #     custom 用来告诉引擎"这是自定义名 → tag 要补编号"。
        self.custom = None
        # 【v0.86】重连令牌：身份只认服务端发的一次性随机令牌，不再按名字猜。
        #   join 消息里带 token（老客户端仍可只发 name，没有 token 就当新玩家）。
        self.join_token = None
        self.token = None          # 本连接最终拿到的座位令牌（hello 下发）
        self.reclaimed = False     # 这连接是不是凭 token 认回了旧座位
        self.name_locked = False   # 开局快照后名字不再改
        self._join_ev = threading.Event()
        self._reader = netproto.Reader(sock)
        self._inbox = queue.Queue()
        self._actions = queue.Queue()    # 【1.1.0】随时动作（投降 / tb草）
        self._q = None       # 当前待答的问题
        self._dead = False
        self._lost = threading.Event()   # 读线程已见 EOF / 发送失败：连接确实断了
        self._err = None
        # 【v0.83.5】同一 socket 上的并发写串行化（见 _send 的注释）
        self._send_lock = threading.Lock()
        # 【v0.76】玩家选项 —— 连接后随时可改，服务端即时生效：
        #   friendly  = 服务器友好：**不发中文战报**，改由客户端本地跑引擎自算。
        #               （引擎是确定性的，同一串答案重跑得到逐字相同的战报。）
        #   want_rows = 自动录像：把增量答案也推过来，客户端自己存一份录像。
        #   ★ 两者都需要"答案序列"，所以都用 needs_rows 判。
        #     内存里的录制是【永远开】的（几十 KB），否则中途勾选就补不出历史答案。
        self.friendly = False
        self.want_rows = False
        # 【v0.83.4】中途开启友好/录像时，Room 挂这个回调补发当前 head ——
        #   head 只在开局发一次，局中才勾的客户端拿不到 head 会永久卡死。
        self.on_need_head = None
        threading.Thread(target=self._read_loop, daemon=True).start()

    # ---------- 后台读线程 ----------
    def _read_loop(self):
        while True:
            try:
                m = self._reader.recv()
            except (OSError, ValueError):
                m = None
            if m is None:  # 连接关闭 / 收到非法 JSON → 标记为掉线
                self._lost.set()
                self._inbox.put({"type": "conn_lost"})
                return
            # 【v0.35】"起名"是【报到消息】，不是一次决策 —— 就地收下，
            #   别塞进 _inbox 让 poll 去判（poll 只认 answer，会把它当无关消息丢掉）。
            # 【v0.86】新客户端先发 join（name + 可选 token），老客户端只发 name。
            if isinstance(m, dict) and m.get("type") == "join":
                self._set_custom_name(m.get("value", m.get("name")))
                tok = m.get("token")
                if isinstance(tok, str):
                    tok = tok.strip()
                    if 0 < len(tok) <= 128:
                        self.join_token = tok
                self._join_ev.set()
                continue
            if isinstance(m, dict) and m.get("type") == "name":
                self._set_custom_name(m.get("value"))
                self._join_ev.set()
                continue
            # 【v0.76】玩家选项同样是"报到消息"，不是一次决策 ——
            #   塞进 _inbox 会被 poll 当无关消息丢掉。
            if isinstance(m, dict) and m.get("type") == "prefs":
                self.apply_prefs(m)
                continue
            # 【1.1.0】随时动作（投降 / tb草）：不进 _inbox（poll 只认 answer），
            #   由引擎在等答案期间通过 poll_action() 取走。
            if isinstance(m, dict) and m.get("type") == "action":
                act = m.get("action")
                if isinstance(act, dict):
                    self._actions.put(act)
                elif isinstance(act, str):
                    self._actions.put({"type": act})
                continue
            self._inbox.put(m)

    def wait_join(self, timeout):
        """等客户端把 join/name 报到消息送到（最多 timeout 秒）。"""
        self._join_ev.wait(max(0.0, timeout))

    def _set_custom_name(self, value):
        """收下自定义名。★ 只做"够不够干净"的基本处理，不做合法性拒绝 ——
        名字是显示名，叫什么都不影响判定（引擎认人用 idx）。
        空 / 非字符串 / 太长 → 当作没起名（退回默认）。"""
        if self.name_locked:
            return
        if not isinstance(value, str):
            return
        v = value.strip()
        if not v or len(v) > 16:      # 太长会把战报挤爆；16 字够用了
            return
        self.custom = v
        self.name = v

    def apply_prefs(self, m):
        """【v0.76】收下玩家选项。中途改也生效（下一批答案起就按新设置走）。"""
        was = self.needs_rows
        if isinstance(m.get("friendly"), bool):
            self.friendly = m["friendly"]
        if isinstance(m.get("record"), bool):
            self.want_rows = m["record"]
        # 【v0.83.4】needs_rows 由 False→True（局中才勾友好/录像）→ 立刻补发当前 head。
        #   旧实现只置标志：head 只在开局发一次，局中开启的客户端 mirror.data 永远是
        #   None → 后续 rep_rows 全被 webui.rows() 丢弃 → 战报永久卡在第一回合
        #   （用户 2026-12-11 报"多开试玩台本地战报卡死"）。补发带头部+累计答案，
        #   镜像收到即追平到当前回合。重连补报 prefs 也走这条 transition。
        if self.needs_rows and not was and self.on_need_head is not None:
            try:
                self.on_need_head()
            except Exception:          # noqa: BLE001 —— 补发失败不许带崩对局
                pass

    @property
    def needs_rows(self):
        """要不要把答案序列推给他 —— 自算战报 和 自动录像 都要。"""
        return self.friendly or self.want_rows

    # ---------- 发送 ----------
    def is_lost(self):
        """连接是否已经断开（读线程看到 EOF，或发送时发现掉线）。"""
        return self._lost.is_set() or self._dead

    def _mark_dead(self, reason):
        self._dead = True
        self._lost.set()
        if self._err is None:
            self._err = reason

    def _send(self, obj):
        if self._dead:
            raise ConnectionError(self._err or ("player%d 已掉线" % self.idx))
        try:
            # 【v0.83.5】发送加锁：rep_head（连接读线程补发）与 rep_rows / notify
            #   （游戏线程）会同时往同一个 socket 写。netproto.send_msg 内部是
            #   "先发长度再发体"的两段写，两个线程交错就会把帧拼坏，
            #   客户端读到半条 JSON 直接断线 —— 这类崩法看着像网络问题，其实不是。
            with self._send_lock:
                netproto.send_msg(self.sock, obj)
        except OSError:
            self._mark_dead("player%d 掉线" % self.idx)
            raise ConnectionError(self._err)

    def notify(self, text):
        # 【v0.76】服务器友好：中文战报一个字都不发，客户端本地跑引擎自己生成。
        #   ★ 只压 notify —— notify_state 里的结构化场面照发（前端要它画卡片），
        #     而且那每回合就一行，省不下来什么。
        if self.friendly:
            return
        self._send({"type": "msg", "text": text})

    def notify_state(self, text, state):
        """【v0.13】场面消息多带一个结构化 state。

        老客户端（netclient）只读 text，多出来的字段会被忽略，
        所以这是向后兼容的；网页客户端则直接拿 state 渲染卡片，不用解析中文。

        【v0.76】服务器友好：只发 state，不发那行中文 —— 客户端本地跑引擎时
        本来也重新算出了同一份场面（战报文本由它自己出）。
        """
        if self.friendly:
            # 【v0.77】连 state 也不发了 —— 客户端用本地影子引擎自己算出来
            #   （webui.Mirror 把场面推给前端）。服务端一局只剩 rep_rows 那 2~5 KB。
            #   ★ 代价：客户端要么跑得动引擎，要么界面就没有卡片。所以这条只
            #     在"确定对方是新版网页客户端"时才有意义（默认开启靠这个前提）。
            return
        self._send({"type": "msg", "text": text, "state": state})

    def wait_hint(self, text):
        """本轮没他的决策要做 → 让客户端把界面切成"等待他人"，别干瞪着旧面板。"""
        self._send({"type": "wait", "text": text})

    # ---------- 【1.1.0】随时动作 / 结构化事件 ----------
    def poll_action(self):
        try:
            return self._actions.get_nowait()
        except queue.Empty:
            return None

    def event(self, obj):
        """结构化事件（投降提案 / 结果等）：即使服务器友好也照发。"""
        if self._dead:
            return
        try:
            self._send(obj)
        except (OSError, ConnectionError):
            pass

    # ---------- 批量决策协议 ----------
    def dispatch(self, q):
        self._drop_stale_answers()   # 丢掉上一轮残留的重复提交（防连点）
        self._q = q
        self._send(q.msg())          # 发出去就返回，不等答案

    def poll(self):
        if self._dead:
            raise ConnectionError(self._err)
        try:
            m = self._inbox.get_nowait()
        except queue.Empty:
            return PENDING
        if m.get("type") == "conn_lost":
            self._mark_dead("player%d 掉线" % self.idx)
            raise ConnectionError(self._err)
        if m.get("type") != "answer" or self._q is None:
            return PENDING           # 无关消息 → 忽略，继续等
        value = m.get("value")
        # 【2026-12-19】校验器吃的是远端 JSON：畸形类型让它返回 False，不能抛出去
        #   把整局中止/卡死（各题的 validate 已做类型检查，这里再兜一层）。
        try:
            valid = bool(self._q.validate(value))
        except Exception:
            valid = False
        if not valid:
            # 答案不合法：原问题重发（图形客户端只会发合法值，此处兜底）
            self._send({"type": "msg", "text": "输入无效，请重新选择"})
            self._send(self._q.msg())
            return PENDING
        self._q = None
        return value

    def _drop_stale_answers(self):
        """只丢 answer，其它消息（比如掉线标记）塞回队列，避免误吞。"""
        kept = []
        while True:
            try:
                m = self._inbox.get_nowait()
            except queue.Empty:
                break
            if m.get("type") != "answer":
                kept.append(m)
        for m in kept:
            self._inbox.put(m)

    def drop_pending_answers(self):
        """【v0.76】回溯快进前清掉堆积的旧答案。

        ★ 只清 answer：`conn_lost` 那条必须留着 —— poll 靠它判掉线
          （清了就等于把"人已经断了"这件事一起丢掉）。
        """
        self._drop_stale_answers()
        # 【1.1.0】回溯后旧时间线上的即时动作也作废
        while True:
            try:
                self._actions.get_nowait()
            except queue.Empty:
                break


class ConsoleObserver(Observer):
    """把引擎的播报转给房主控制台（浏览器）。

    【v0.22】它只实现 Observer 的两个方法 —— 引擎永远不会问它要决策，
    这正是 Observer 必须和 Controller 分开的理由（见 engine.Observer）。
    """

    def __init__(self, push):
        self._push = push

    def notify(self, text):
        self._push({"type": "msg", "text": text})

    def notify_state(self, text, state):
        self._push({"type": "msg", "text": text, "state": state})


# ======================================================================
#  控制台的事件总线：SSE 广播 + 回放
# ======================================================================
class ConsoleBus:
    """房主控制台的事件总线（和 webui.Bus 是同一个套路）。

    ★ 为什么必须回放：房主很可能在「开局」之后才打开（或刷新）控制台页面，
      那时前面几十条战报早就推过去了 —— 不回放的话页面一片空白，
      看着像什么都没发生，而服务端其实跑得好好的。这种静默的"看着没反应"
      是最难查的一类问题，所以宁可多存一份历史。

    事件类型：
      status  —— 房间状态（覆盖式，只留最新一条；新连接先收到它）
      msg     —— 战报一行（进历史，全量回放，有上限）
      clear   —— 新的一局：清空历史（自己也广播出去，让开着的页面跟着清屏）
    """

    MAX_HISTORY = 600

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = []
        self._history = []
        self._status = {"type": "status", "state": "idle"}

    def subscribe(self):
        q = queue.Queue()
        with self._lock:
            q.put(dict(self._status))
            for ev in self._history:
                q.put(ev)
            self._listeners.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)

    def push(self, obj):
        """所有事件的唯一入口 —— 先按类型归档，再广播。"""
        t = obj.get("type")
        with self._lock:
            if t == "status":
                self._status = dict(obj)
            elif t == "clear":
                self._history = []          # 新的一局 → 战报从头来
            else:                            # msg：进历史
                self._history.append(obj)
                del self._history[:-self.MAX_HISTORY]
            listeners = list(self._listeners)
        for q in listeners:
            q.put(obj)

    def emit(self, text):
        """推一行战报（ConsoleBus 自己产生的那些，比如"谁连上了"）。"""
        self.push({"type": "msg", "text": text})


def head_payload(game, room=None):
    """【v0.77.1】这一局的"头"：人数 / 名字 / 种子 / 规则 / 牌库 + **已有的答案**。

    ★★ 为什么必须带 answers —— v0.76 这里把 answers 清成了 []，于是：
      回退重建后服务端是"带着前 N 题"重开的（carry），客户端却从空局重算：
      卡面停在上一回合（火西瓜还写着防 16，实际已成[空]）、战报的回合数
      差一整回合，再往后一回合就地题型错位
      （`第 2 题对不上：录像里 1 号答的是【plant】，当前版本问的是【targets】`）。
      2026-11-25 实机撞到，见 开发文档.txt 第十章。

    ★ 头只在【开局 / 回退重建】发一次；之后是 rep_rows 增量。
      带着 carry 发一次不占什么带宽（一局总共才 2~5 KB），却是本地和服务端
      "看到同一局"的唯一办法。
    """
    try:
        data = game.replay_dict()
    except Exception:          # noqa: BLE001
        return None
    if not data:
        return None
    head = dict(data)
    head["answers"] = [dict(r) for r in (data.get("answers") or [])]
    if room is not None:
        try:
            head = room.stamp_replay(head)
        except Exception:      # noqa: BLE001 —— 房间元数据失败不能拦着开局
            pass
    return head


# ======================================================================
#  房间：一局对局的状态机
# ======================================================================
class Room:
    """一局对局的房间 —— 控制台的一切都落在它身上。

    状态机：
      idle    还没开局，等房主在控制台点「开局」
      waiting 已开局，正在等客户端连进来（人数没满）
      playing 人齐了，引擎正在跑
      ended   结束（分出胜负 / 有人掉线 / 房主停掉），可以再开一局

    ★ 为什么"开局"要另起一个线程：控制台的 HTTP 服务必须一直活着
      （房主要用浏览器看完这一整局，而且打完还要能再开一局），
      所以游戏只能在后台线程里跑；主线程留给控制台。

    ★ 端口是【同步 bind】的：start() 里就把游戏端口绑好，
      绑不上立刻返回错误。要是丢给后台线程去绑，房主点「开局」只会看到
      "已开局"，然后永远等不到人 —— 错误藏在后台线程里，最难查。
    """

    def __init__(self, bus, host_ip="127.0.0.1", room_label="房间"):
        self.bus = bus
        self.host_ip = host_ip
        self._room_label = str(room_label or "房间").strip() or "房间"
        self._lock = threading.Lock()
        self.state = "idle"
        self.total = 2
        self.bots = 0
        self.bot_level = DEFAULT_BOT_LEVEL   # 人机强度：初级 / 随机（bots.py）
        # 电脑显示名（可选；None = 沿用默认 playerN）。目前由 --bot-name 从 CLI 写入，
        # 玩法/判定完全不受影响，只是让引擎战报与界面里显示成指定名字（如道馆馆主）。
        self.bot_name = None
        self.start_seeds = 0
        # 【v0.43】游戏端口的默认值 = 控制台端口 + 1（main() 起了控制台后回填）。
        #   旧默认 8080 与控制台的 8090 并列摆着，房主一眼看着"不一致"；
        #   改成"紧挨着控制台"就没这个困惑了 —— 反正房主也能自己改。
        self.game_port = 8080
        # 【v0.43】控制台自己的端口（http://IP:console_port/）。只用于在页面上
        #   把"控制台端口 / 游戏端口"两个数分开讲清楚。
        self.console_port = None
        # 【v0.25】房间规则集（"每套房间一套规则"）。与 人数/种子 一样，
        #   是【房主的设置】——开局时定下，整局不变。默认值见 plants_data.DEFAULT_RULES。
        self.rules = dict(DEFAULT_RULES)
        self.joined = 0
        self.winner = None
        # 【v0.45】获胜者名单（"同一连通分图 → 全体获胜"）：单人时 = [那一个]，
        #   多人共同获胜时长度 >1；平局 / 中止 = 空表。控制台按它写结局文案。
        self.winners = []
        self.error = ""
        self._srv = None
        self._thread = None
        self._stop = False
        self._controllers = []
        # 【2026-12-14】同机多开时"进行中"录像不能共用一个文件名：
        #   以前固定叫 进行中.json，先结束的一局会把另一局正在写的覆盖/删掉。
        #   每个 Room 一个短标签；局末只删自己那一份。
        self._replay_tag = secrets.token_hex(3)
        # 【2026-12-20】一次开房（一个 Room 生命周期）一个子文件夹；「再来一局」
        #   仍然写进同一间，方便按房间看录像 / 算胜率。时间 + 来源 + tag 防同秒撞名。
        self.room_id = new_room_id(self._room_label, self._replay_tag)
        self._running_replay = self.room_id + "/进行中.json"
        # ================= 【v0.63】重赛（服务端不退出）=================
        # 用户 2026-10-23："这个后面的是一个需求……'再来一局'时，需要重启服务器，
        #   这其实是很麻烦的，再来一局干脆就不要重启服务器，保留名字，座位等等
        #   一系列信息。甚至可以加个统计胜率和胜局的功能（同一次不重启服务器时）"。
        # 实现：跑完一局不关监听口，回到"等人"状态；客户端点「再来一局」重连
        #   同一个端口就是下一局。座位名、战绩都留在这个 Room 对象里。
        self.once = False            # True = 打完一局就退出（自动化测试用 --once）
        self.seat_names = []         # 上一局的座位名（按 idx-1 存；仅凭 token 认回时才沿用）
        self.seat_tokens = {}        # 座位号 -> 重连令牌（同一个 Room 生命周期内有效）
        self.wins = {}               # 玩家名 -> 胜场（同一个进程内累计，不落盘）
        self.games = 0               # 这个房间一共打了多少局
        self.last_summary = ""       # 上一局的结局（一行字，给控制台和结束面板看）
        self.history = []            # 最近几局的结局（控制台展示用，最多留 10 条）
        # 【v0.76】录像：当前这一局的 Game 对象（打完也不清，留着导出）。
        #   ★ 只在游戏线程写、HTTP 线程读；读时允许"少最后几条"，但不会崩
        #     —— 所以不为它加锁（引擎每回合要写几十次，加锁得不偿失）。
        self.game = None
        # 【v0.76】续玩：拿一份录像当前缀（None = 正常开局）。开局时由 start() 填。
        self.resume = None
        # 【v0.76】录像落盘开关（内存录制不受它影响）。
        # 【v0.77.1】record_default 是"这个进程默认要不要落盘"（`--no-record` 设它），
        #   控制台点「开局」走的那条路不传 record，就得靠它 —— 否则测试起的
        #   netserver 还是会把每一局写进 对局录像/。
        self.record = True
        self.record_default = True
        # 【v0.76】局终回退：刚打完那一局的赢家名单（撤战绩时按名字减回去）
        self._last_win_names = []
        # 【v0.77.1】重做点（Ctrl+Y）：每次回退之前，把"完整的那串答案"压进来。
        #   回退把答案截短了，这一份就是"原来有多长"的凭据 —— 重做时拿它重建。
        #   ★ 一旦有人答了新题（_push_rows 收到新行）就整摞清掉：
        #     那时"未来"已经变了，重做回去等于放出另一条时间线。
        self._undo_stack = []
        self._undo_actions_stack = []

    def request_undo(self, at=None):
        """【v0.76】请把这一局退回「第 at 回合开始」（at=None = 本回合，0 = 从开局重来）。

        ★ 只是打个招呼：真正的动作在引擎【等答案】那一刻发生
          （那里抛 UndoRequest，_play_one 接住后重建）。所以这里返回 True
          只代表"要求已记下"，不代表已经退回去了。
        """
        with self._lock:
            g, st = self.game, self.state
        if g is None or st != "playing":
            return False, "现在没有正在进行的对局"
        # 【v0.76】"上一回合"由服务端算，别让前端去猜：界面上那个回合数
        #   可能比引擎慢一拍（状态是上一阶段推下去的），差 1 就退错地方。
        if isinstance(at, str) and at.strip().lower() in ("prev", "-1", "上一回合"):
            at = max(0, g.round - 1)
        g.request_undo(at)
        return True, None

    def request_redo(self):
        """【v0.77.1】把上一次回退重做回来（Ctrl+Y）。

        和 request_undo 一样只是打招呼：真正的重建在 _play_one 接住
        RedoRequest 之后发生，喂的是压栈时存下的"完整那串答案"。

        ★ 什么时候不能重做：
          · 没有对局在跑（局终那条路走 playtest 的 resume，见 Lab.request_redo）；
          · 栈是空的（没回退过，或者已经重做完了）；
          · 回退之后有人答了新题 → _push_rows 已经把栈清空（"未来"变了）。
        """
        with self._lock:
            g, st = self.game, self.state
            rows = list(self._undo_stack[-1]) if self._undo_stack else None
            actions = None
            if rows is not None:
                if self._undo_actions_stack:
                    actions = list(self._undo_actions_stack[-1])
                else:
                    actions = []
        if g is None or st != "playing":
            return False, "现在没有正在进行的对局"
        if not rows:
            return False, "没有可以重做的回退（回退之后已经有人答过新题，就没法重做了）"
        if not g.request_redo(rows, actions):
            return False, "重做请求没被引擎收下（答案为空？）"
        return True, None

    def rewind_stats(self):
        """【v0.76】局终回退：把刚打完那一局从战绩里撤掉。

        否则"回退 → 又打一遍 → 又算一局"，控制台上的「共 N 局 / 胜场」会虚高。
        平局那局没有赢家，只撤局数与历史，不用动胜场。
        """
        with self._lock:
            if self.games <= 0:
                return
            self.games -= 1
            for nm in self._last_win_names:
                if nm in self.wins:
                    self.wins[nm] -= 1
                    if self.wins[nm] <= 0:
                        del self.wins[nm]
            self._last_win_names = []
            if self.history:
                self.history.pop()
            self.last_summary = self.history[-1] if self.history else ""

    # ---------- 【v0.76】对局录像 ----------
    def _current_game_no(self):
        """当前这局在房间里的序号（1 起）：已正常结束取 games，否则取下一局编号。"""
        with self._lock:
            st, games, err = self.state, self.games, self.error
        if st == "ended" and not err and games > 0:
            return games
        return games + 1

    def stamp_replay(self, data, game_no=None, aborted=False):
        """给录像 / head 补本房间的元数据（调用方负责 copy，不改原 dict）。"""
        if not isinstance(data, dict):
            return data
        extra = {"aborted": True} if aborted else None
        return room_meta(
            data,
            room_id=self.room_id,
            room_label=self._room_label,
            game_no=self._current_game_no() if game_no is None else game_no,
            extra=extra,
        )

    def _send_head_to(self, c):
        """【v0.83.4】给【单个】客户端补发当前 head（中途开启友好/录像时用）。

        ★ 与 _push_head 同一份 head_payload（带累计答案）—— 客户端收到就把本地
          累积替换成这一份，从同一串答案重算，立刻追平到当前回合。
        ★ 还没开局（self.game is None）就什么都不发：开局时 _push_head 会统一发。
        """
        with self._lock:
            g = self.game
        if g is None:
            return
        head = head_payload(g, self)
        if not head:
            return
        try:
            c._send({"type": "rep_head", "data": head})
        except (OSError, ConnectionError):
            pass

    def _push_head(self, game):
        """【v0.76】把"这一局的头部"发给要自己跑引擎的客户端。

        头部 = 人数 / 名字 / 开局种子 / 房间规则 / 牌库 / duel_auto
             + **已经答过的那些题**（见 head_payload 的说明）。

        ★ 回退 / 续玩会重建 Game，这里会再发一次 —— 客户端收到 head 就
          【用这一份替换掉本地累积的答案】。别清成空表：清掉之后本地是从
          第 0 回合重算的，而服务端已经从回退点接着跑了。
        """
        head = head_payload(game, self)
        if not head:
            return
        with self._lock:
            cs = list(self._controllers or [])
        for c in cs:
            if isinstance(c, RemoteController) and c.needs_rows:
                try:
                    c._send({"type": "rep_head", "data": head})
                except (OSError, ConnectionError):
                    pass

    def _push_rows(self, rows):
        """【v0.76】增量答案 → 推给「服务器友好 / 自动录像」的客户端。

        挂的是 `game.on_answers`（引擎每收完一批答案回调一次）。
        ★ 带宽账：一局答案序列约 2~5 KB，而中文战报是 50~300 KB —— 差一个数量级。
        ★ 吞异常：推不到某个客户端，绝不许把这一局带崩。
        """
        with self._lock:
            cs = list(self._controllers or [])
            # 【v0.77.1】有人答了新题 → 重做点整摞作废："未来"已经变了，
            #   再把旧的那串还回去等于放出另一条时间线（Ctrl+Z 之后打字，
            #   Ctrl+Y 就该失效 —— 同一个道理）。
            #   ★ 快进背出来的历史答案不会走到这里（引擎只把"真正新记下来的"给钩子），
            #     所以重做本身不会把自己的栈清掉。
            if rows and self._undo_stack:
                self._undo_stack = []
                self._undo_actions_stack = []
        targets = [c for c in cs
                   if isinstance(c, RemoteController) and c.needs_rows]
        if not targets:
            return
        for c in targets:
            try:
                c._send({"type": "rep_rows", "rows": rows})
            except (OSError, ConnectionError):
                pass

    def _push_action(self, actions):
        """【1.1.0】即时动作增量 → 推给需要自己算的客户端（镜像 / 自动录像）。"""
        if not actions:
            return
        with self._lock:
            cs = list(self._controllers or [])
            if self._undo_stack:
                self._undo_stack = []
                self._undo_actions_stack = []
        for c in cs:
            if isinstance(c, RemoteController) and c.needs_rows:
                for a in actions:
                    try:
                        c._send({"type": "rep_action", "action": dict(a)})
                    except (OSError, ConnectionError):
                        pass

    def _save_replay(self, game, running=False, aborted=False):
        """把这一局的录像写到 `.userdata/对局录像/<room_id>/`，返回相对路径（失败返回 None）。

        running=False（局末）：写 `第NN局_<时间>_<人数>人局.json`（中止加 `_中止`），
                               并删掉自己房间里的「进行中.json」。
        running=True （每回合）：覆盖写 `<room_id>/进行中.json`，**不播报**。
        ★ 为什么每局一个房间子文件夹：同一间「再来一局」都归在一起，按房间看录像
          / 统计胜率方便；房间目录用时间+来源+短 tag，同机多开不会互相覆盖。
        ★ 为什么要「进行中」：对局中途崩了 / 房主强杀进程，局末那次根本不会执行。
          有了它，最坏情况也只丢最后半回合 —— 而且这份文件本身就能 `src/replay.py` 重放。

        为什么落盘而不是让玩家从网页点下载：
          · 本机局是 webui 起的【子进程】，进程里的 Game 对象网页端根本够不着；
          · 落成文件两头都能拿 —— 玩家去文件夹，或者网页那边点「导出录像」。
        录像只有几 KB（3 回合 ≈ 2 KB），存着不心疼。
        """
        try:
            data = game.replay_dict()
            if not data:
                return None
            if running:
                gno = self.games + 1
                data = self.stamp_replay(data, game_no=gno)
            else:
                gno = (self.games + 1) if aborted else max(1, self.games)
                data = self.stamp_replay(data, game_no=gno, aborted=aborted)
            d = paths.REPLAY_DIR
            if not os.path.isdir(d):
                os.makedirs(d)
            room_dir = os.path.join(d, self.room_id)
            if not os.path.isdir(room_dir):
                os.makedirs(room_dir)
            if running:
                fn = "进行中.json"
                full = os.path.join(room_dir, fn)
                nm = self.room_id + "/" + fn
            else:
                ts = time.strftime("%Y%m%d_%H%M%S")
                base = "第%02d局_%s_%d人局" % (gno, ts, len(game.players))
                if aborted:
                    base += "_中止"
                fn = base + ".json"
                full = os.path.join(room_dir, fn)
                k = 2
                while os.path.exists(full):
                    fn = "%s-%d.json" % (base, k)
                    full = os.path.join(room_dir, fn)
                    k += 1
                nm = self.room_id + "/" + fn
            with open(full, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            if running:
                return nm
            # 局末：正式的落好了，把「进行中」那份撤掉（只删自己房间这一份）
            try:
                os.remove(os.path.join(d, self._running_replay))
            except OSError:
                pass
            self.bus.emit("—— 本局录像已保存：.userdata/对局录像/%s（重放：python src/replay.py %s）——"
                          % (nm, nm))
            return nm
        except Exception as e:       # noqa: BLE001 —— 录像失败绝不能影响对局本身
            print("[录像] 保存失败：%s: %s" % (type(e).__name__, e))
            return None

    def _autosave(self, game):
        """每回合结束的回调（引擎 on_round_end 调）。安静、覆盖写。"""
        self._save_replay(game, running=True)

    # ---------- 控制台端口回填 ----------
    def set_console_port(self, port):
        """【v0.43】控制台起好后回填它自己的端口，并顺手把"从没动过"的默认
        游戏端口调成 控制台端口 + 1。

        ★ 为什么：房主在 cmd 里看到"控制台默认 8090"，进了页面又看到"游戏端口
          8080"，两个数并列摆着像对不上。改成紧挨着控制台端口（8090 → 8091）就
          顺眼多了；而且房主随时能自己改，这里只在"还没被改过"时兜个默认。"""
        with self._lock:
            self.console_port = port
            if self.game_port == 8080 and self.state == "idle":
                self.game_port = min(65535, (port or 8080) + 1)
        self._emit()

    # ---------- 给控制台看的状态 ----------
    def status(self):
        with self._lock:
            # 【v0.43】已连接的真人客户端（编号 + 名称 + 来源 IP）。
            #   房主"连了好几个却没见能开局"时，靠这一行就能看出到底收没收到人、
            #   收的是谁、从哪台机器连的（连错端口/连错机器的情形一眼就露馅）。
            joined_names = []
            for c in self._controllers:
                if isinstance(c, RemoteController) and not c.is_lost():
                    joined_names.append({
                        "idx": c.idx,
                        "name": getattr(c, "custom", None) or ("player%d" % c.idx),
                        "addr": getattr(c, "addr", None)})
            return {"state": self.state,
                    "total": self.total, "bots": self.bots,
                    "bot_level": self.bot_level,
                    "bot_levels": bot_levels(),
                    "humans": max(0, self.total - self.bots),
                    "joined": len(joined_names),
                    "joined_names": joined_names,
                    "start_seeds": self.start_seeds,
                    "rules": dict(self.rules),   # 【v0.25】房间规则（控制台回显用）
                    # 【v0.49】可选规则集的元数据 —— 控制台照它【动态生成】勾选框，
                    #   以后加一条规则只改 plants_data.RULE_OPTIONS，界面不用动。
                    "rule_options": rule_options(),
                    # 默认规则值：前端靠它判断"服务端这份是不是全默认"——
                    #   全默认就不该拿它覆盖浏览器里缓存的上次勾选。
                    "rules_default": dict(DEFAULT_RULES),
                    "game_port": self.game_port,
                    "console_port": self.console_port,   # 【v0.43】控制台自己的端口
                    "host_ip": self.host_ip,
                    # 【v0.86】联机地址候选（Wi-Fi/校园网优先，虚拟网卡标出）
                    "host_ips": netinfo.candidates(),
                    "winner": self.winner, "error": self.error,
                    "winners": list(self.winners),   # 【v0.45】多人共同获胜靠它
                    # 控制台按钮靠它决定「开局」可不可点
                    "can_start": self.state in ("idle", "ended"),
                    "busy": self.state in ("waiting", "playing"),
                    # 【v0.63】重赛相关的三样：战绩、上一局结局、座位名。
                    #   ★ 服务端不退出 ⇒ 这些在"同一个房间"里一直累计，
                    #     控制台和结束面板都靠它们显示"本服战绩"。
                    "games": self.games,
                    "wins": dict(self.wins),
                    "last_summary": self.last_summary,
                    "history": list(self.history[-10:]),
                    "seat_names": list(self.seat_names),
                    # 打完一局后服务端仍然开着 ⇒ 这一局是"等下一批人"，语气不一样
                    "replay_ready": bool(self.games and self.state == "waiting")}

    def _emit(self):
        """推一份房间状态。★ 必须在【不持锁】时调用（status() 自己要拿锁）。"""
        self.bus.push({"type": "status", **self.status()})

    # ---------- 保存设置（只改"下次开局"用的参数，不开局）----------
    def set_config(self, total=None, bots=None, start_seeds=None,
                   game_port=None, rules=None, bot_level=None):
        """【v0.43】房主点「确定（保存设置）」时调用 —— 把参数与规则落到房间上，
        但【不开局】。

        ★ 为什么单独有这么个动作：旧版参数只在「开局」那一刻才被读走，房主在
          界面上勾了规则 / 改了端口，界面没有任何回执，"到底存下没有"只能靠猜。
          现在「确定」= 立刻存进房间，服务端再把折好的结果原样回显（status），
          房主一眼就能看到"生效的到底是哪几条规则"。

        ★ 校验口径与 start() 完全一致（同一套 _as_int + normalize_rules），
          保证"存下去的"和"开局时真正用的"是同一份东西。
        """
        with self._lock:
            if self.state in ("waiting", "playing"):
                return False, "对局进行中，先「停止」再改设置"
            cur_total, cur_bots = self.total, self.bots
            cur_seeds, cur_port = self.start_seeds, self.game_port
            cur_bot_level = self.bot_level
        total = cur_total if total is None else _as_int(total, cur_total)
        bots = cur_bots if bots is None else _as_int(bots, cur_bots)
        start_seeds = cur_seeds if start_seeds is None else _as_int(start_seeds, cur_seeds)
        game_port = cur_port if game_port is None else _as_int(game_port, cur_port)
        rules = normalize_rules(rules)
        bot_level = cur_bot_level if bot_level is None else normalize_bot_level(bot_level)
        if total < 2:
            return False, "人数至少 2 人"
        if bots < 0 or bots > total:
            return False, "电脑数要在 0 ~ 人数 之间"
        if not (1 <= game_port <= 65535):
            return False, "游戏端口要在 1 ~ 65535 之间"
        if start_seeds < 0:
            start_seeds = 0
        with self._lock:
            self.total, self.bots = total, bots
            self.start_seeds, self.game_port = start_seeds, game_port
            self.rules = rules
            self.bot_level = bot_level
            self.error = ""
        self._emit()
        return True, None

    # ---------- 开局 ----------
    def start(self, total=2, bots=0, start_seeds=0, game_port=8080, rules=None,
              resume=None, record=None, bot_level=None):
        # 【v0.63】服务端打完一局【不退出】，此时 state 还是 waiting（replay_ready）——
        #   房主改完参数点「开局」时，必须先把那个"等下一局"的循环收掉：
        #   端口还被他占着，不先关就 bind 不上。
        with self._lock:
            replay = bool(self.games and self.state == "waiting")
        if replay:
            self.stop()
        with self._lock:
            if self.state in ("waiting", "playing"):
                return False, "已经有一局在跑了（%s）" % self.state
        # 控制台是给人手填的，脏数据必须在【这里】挡住，
        # 别让它一路漏到引擎里去 —— 那边只该看到合法的开局参数。
        total = _as_int(total, 2)
        bots = _as_int(bots, 0)
        start_seeds = _as_int(start_seeds, 0)
        game_port = _as_int(game_port, 8080)
        # 【v0.25】房间规则一样先折好再进引擎（脏数据退回默认，见 normalize_rules）。
        rules = normalize_rules(rules)
        bot_level = normalize_bot_level(self.bot_level if bot_level is None else bot_level)
        # 【v0.76】续玩：拿一份录像当开局 —— 人数 / 种子 / 规则都以录像为准
        #   （否则"同一串输入"会跑出另一局），玩家只要负责连接和以后的决策。
        open_data = dict(resume) if isinstance(resume, dict) else None
        if open_data:
            if not isinstance(open_data.get("rng_seed"), int):
                return False, "这份录像没记下随机种子，没法续玩（请用新版本重新导一份）"
            total = _as_int(open_data.get("players"), total)
            start_seeds = _as_int(open_data.get("start_seeds"), start_seeds)
            rules = normalize_rules(open_data.get("rules") or {})
        if total < 2:
            return False, "人数至少 2 人"
        if bots < 0 or bots > total:
            return False, "电脑数要在 0 ~ 人数 之间"
        if not (1 <= game_port <= 65535):
            return False, "游戏端口要在 1 ~ 65535 之间"
        if start_seeds < 0:
            start_seeds = 0

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # ★ Windows 的 SO_REUSEADDR 允许两个进程同时绑在同一端口（谁收连接不确定）：
        #   两个不同目录的桌面试玩台各开一局时会都挑中 8100 且都 bind 成功，座位页
        #   连到另一边的房间，表现就是座位 / 电脑没连上。改用独占绑定，端口被占就让
        #   bind 直接失败（上层自动挑端口会跳过真正在监听的端口）。
        if sys.platform == "win32":
            ex = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if ex is not None:
                srv.setsockopt(socket.SOL_SOCKET, ex, 1)
            else:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        else:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("", game_port))
            srv.listen(total)
        except OSError as e:
            try:
                srv.close()
            except OSError:
                pass
            return False, "游戏端口 %d 起不来：%s" % (game_port, e)
        srv.settimeout(0.5)      # accept 要有超时，stop() 才能打断它

        with self._lock:
            self._stop = False
            self._srv = srv
            self.total, self.bots = total, bots
            self.start_seeds, self.game_port = start_seeds, game_port
            self.rules = rules
            self.bot_level = bot_level
            self.resume = open_data          # None = 正常开局
            # 【v0.76】要不要把录像【落盘】。内存里的录制永远开（回退依赖它），
            #   这个开关只管"局末/每回合写不写文件"。
            #   record=None（没传）= 用本进程的默认值（`--no-record` 时是 False）。
            self.record = bool(self.record_default if record is None else record)
            # 【v0.77.1】新的一局开始 → 上一局的重做点全作废（答案串已经换了）
            self._undo_stack = []
            self._undo_actions_stack = []
            self.joined = 0
            self.winner, self.error = None, ""
            self.winners = []
            self.state = "waiting"
        self.bus.push({"type": "clear"})      # 新的一局 → 控制台战报清屏
        self._emit()
        self._thread = threading.Thread(target=self._run, args=(srv,), daemon=True)
        self._thread.start()
        return True, None

    # ---------- 停掉 ----------
    def stop(self):
        with self._lock:
            if self.state not in ("waiting", "playing"):
                return False, "现在没有在跑的对局"
            self._stop = True
            srv = self._srv
            ctrls = list(self._controllers)
        # 关掉监听口 + 所有客户端连接：引擎正卡在等答案，
        # 连接一断 poll() 就抛 ConnectionError，_run 会走中止收尾。
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        for c in ctrls:
            sock = getattr(c, "sock", None)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        # 【v0.43】等后台游戏线程把收尾跑完（它才会把 state 置成 ended）。
        #   不等的话，HTTP 回包里的 status 还是旧的 "waiting"，控制台页面会先显示
        #   "还在等人连接"、过一下才跳到"已结束" —— 房主会以为"停止没按上"。
        #   ★ 不持锁地 join：_finish() 自己要拿锁，持锁 join 会死锁。
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)
        return True, None

    def wait(self):
        t = self._thread
        if t is not None:
            t.join()

    # ---------- 游戏线程 ----------
    def _accept(self, srv, timeout=None):
        """等一个客户端。被 stop() 打断 / 监听口被关 → 返回 (None, None)。

        【v0.43】连 addr 一起返回 —— 控制台要把"谁从哪台机器连过来的"显示出来，
        帮房主判断是不是客户端连错了机器 / 连错了端口。
        timeout 不为 None 时，等不到就在本轮返回 (None, None)，让调用方先回收
        等待阶段已经断掉的旧连接（否则僵尸座位会一直占着 1/2）。"""
        if timeout is not None:
            try:
                srv.settimeout(timeout)
            except OSError:
                return None, None
        while not self._stop:
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                if timeout is not None:
                    return None, None
                continue
            except OSError:
                return None, None
            return conn, addr
        return None, None

    def _run(self, srv):
        """【v0.63】房间生命周期：一局 → 回到"等人" → 下一局（服务端【不退出】）。

        ★ 为什么改成循环：用户 2026-10-23 的反馈是"再来一局要重启服务器，
          这其实是很麻烦的"。老版本打完一局就 `srv.close()` + 线程结束 ——
          客户端点「再来一局」只能连到一个已经没人听的空端口，
          座位名与战绩也跟着那个进程一起没了。
        ★ 现在：跑完一局只把房间状态置回 waiting、把这一局的控制器清掉，
          **监听口一直开着**。客户端重连同一个端口 = 下一局开始。
        ★ `self.once=True`（`--once`）= 打完一局就退出 —— 自动化测试要的语义。
        """
        try:
            while True:
                self._play_one(srv)
                if self._stop or self.once:
                    break
                # 全是电脑的局没人会「再来一局」：不自动无限重开，停在 ended
                # 等房主点「开局」换配置（以前会立刻自己开下一局，房主 0.1s
                # 内没点到就被「已经有一局在跑了（playing）」挡下）。
                if self.total - self.bots <= 0:
                    break
                with self._lock:
                    self.state = "waiting"
                    self.joined = 0
                    self._controllers = []
                    self.winner = None
                    self.winners = []
                    self.error = ""
                self.bus.emit("—— 本局结束。服务端【不关】：直接在客户端点"
                              "「再来一局」就是下一局（人数 / 规则 / 开局种子 / "
                              "座位名全部沿用）——")
                self._emit()
        finally:
            try:
                srv.close()
            except OSError:
                pass

    def _play_one(self, srv):
        """跑完【一局】：等人 → 开局 → 打完。结束时【不关】监听口（见 _run）。"""
        with self._lock:
            total, bots, seeds = self.total, self.bots, self.start_seeds
            rules = dict(self.rules)          # 【v0.25】房间规则随开局参数一起冻结
            resume = dict(self.resume) if self.resume else None
            bot_level = self.bot_level
        humans = total - bots

        self.bus.emit("房间已开：%d 人局（%d 个真人 + %d 个电脑）" % (total, humans, bots))
        if bots:
            label = dict(bot_levels()).get(bot_level, bot_level)
            self.bus.emit("电脑强度：%s" % label)
        if seeds:
            self.bus.emit("开局种子：每人 %d 颗" % seeds)
        if resume:
            self.bus.emit("从录像续玩：先快进 %d 条答案，之后由真人接手"
                          % len(resume.get("answers") or []))
        # 【v0.25】房间规则也播一条：不播的话，非默认规则只有房主自己知道。
        for line in describe_rules(rules):
            self.bus.emit("房间规则：%s" % line)
        self.bus.emit("请让玩家连接 %s:%d ……" % (self.host_ip, self.game_port))

        controllers = []
        taken = set()
        new_tokens = {}
        old_tokens = dict(self.seat_tokens)
        # 【v0.86】身份只认重连令牌：
        #   · 连上后等这一位的 join/name（最多 1.0s；客户端连上就发，老客户端发 name）；
        #   · token 对得上 → 认回原座位（并沿用原名，如果这次没报名字）；
        #   · 没 token / 对不上 → 当新玩家坐空位，名字只用他自己报的（没有就默认名），
        #     绝不继承旧座位名，同名也不能抢旧座位。
        #   ★ 每位连上就发 hello（带 token），不再等所有人连齐才通知。
        def _player_label(ctrl):
            """控制台播报用的名字：有自定义名用名字（补座位号），没有才退回 playerN。"""
            if ctrl.custom:
                return "%s(%d号)" % (ctrl.custom, ctrl.idx)
            return "player%d" % ctrl.idx

        def _broadcast_sys(text, exclude=None):
            """【1.1.0】把连接类消息广播给房间里所有已连上的玩家（结构化事件，
            服务器友好模式下也不会被压掉）。失败吞掉，绝不许带崩房间。"""
            for c in list(controllers):
                if c is exclude or not isinstance(c, RemoteController):
                    continue
                if c.is_lost():
                    continue
                try:
                    c.event({"type": "sysmsg", "text": text})
                except Exception:       # noqa: BLE001
                    pass

        def drop_waiting(ctrl):
            """等待阶段断开的客户端：立刻释放座位、更新人数，别留僵尸占位。"""
            try:
                ctrl.sock.close()
            except OSError:
                pass
            if ctrl in controllers:
                controllers.remove(ctrl)
            taken.discard(ctrl.idx)
            if new_tokens.get(ctrl.idx) == ctrl.token:
                new_tokens.pop(ctrl.idx, None)
            with self._lock:
                self._controllers = list(controllers)
                self.joined = len(controllers)
            self.bus.emit("%s 已断开（%d/%d）" % (
                _player_label(ctrl), len(controllers), humans))
            _broadcast_sys("—— %s 已断开（%d/%d）——" % (
                _player_label(ctrl), len(controllers), humans), exclude=ctrl)
            self._emit()

        try:
            while True:
                # 先回收等待阶段已经断掉的旧连接：不回收的话它们会一直占着
                # 「已连接 1/2」，新客户端还可能被塞进已满的座位、开局即中止。
                for c in list(controllers):
                    if c.is_lost():
                        drop_waiting(c)
                if len(controllers) >= humans:
                    break
                conn, addr = self._accept(srv, timeout=0.25)
                if conn is None:
                    if self._stop:
                        return self._finish(error="房主停掉了对局")
                    continue
                free_idx = next((n for n in range(1, humans + 1)
                                 if n not in taken), 1)
                ctrl = RemoteController(conn, free_idx)
                # 【v0.83.4】挂"中途开启友好→补发 head"回调（见 apply_prefs）。
                ctrl.on_need_head = lambda c=ctrl: self._send_head_to(c)
                ctrl.addr = ("%s:%d" % (addr[0], addr[1])) if addr else None
                ctrl.wait_join(1.0)
                if ctrl.is_lost():
                    try:
                        ctrl.sock.close()
                    except OSError:
                        pass
                    continue

                tok = ctrl.join_token
                claimed = False
                if tok:
                    for seat, stok in old_tokens.items():
                        if (1 <= seat <= humans and seat not in taken
                                and hmac.compare_digest(stok, tok)):
                            ctrl.idx = seat
                            ctrl.reclaimed = True
                            claimed = True
                            taken.add(seat)
                            break
                if not claimed:
                    if ctrl.idx in taken:
                        for n in range(1, humans + 1):
                            if n not in taken:
                                ctrl.idx = n
                                break
                    taken.add(ctrl.idx)
                old = old_tokens.get(ctrl.idx)
                if (ctrl.reclaimed and old and ctrl.join_token
                        and hmac.compare_digest(old, ctrl.join_token)):
                    seat_tok = old
                else:
                    # 新玩家（或旧令牌失效）占了这个座位：旧令牌立刻作废
                    seat_tok = secrets.token_urlsafe(18)
                ctrl.token = seat_tok
                new_tokens[ctrl.idx] = seat_tok
                if ctrl.reclaimed and not ctrl.custom:
                    prev = (self.seat_names[ctrl.idx - 1]
                            if ctrl.idx - 1 < len(self.seat_names) else None)
                    if prev:
                        ctrl.custom = prev
                        ctrl.name = prev

                controllers.append(ctrl)
                controllers.sort(key=lambda c: c.idx)
                try:
                    netproto.send_msg(ctrl.sock, {"type": "hello", "idx": ctrl.idx,
                                                  "total": total, "token": ctrl.token})
                except OSError:
                    ctrl._mark_dead("player%d 掉线" % ctrl.idx)
                with self._lock:
                    self._controllers = list(controllers)
                    self.joined = len(controllers)
                # 【v0.43】把来源也播出来：房主"连了人却没见能开局"时，
                #   这行能直接看出收没收到、收到的是哪台机器。
                self.bus.emit("%s 已连接（%d/%d）%s" % (
                    _player_label(ctrl), len(controllers), humans,
                    ("· 来自 " + ctrl.addr) if ctrl.addr else ""))
                _broadcast_sys("—— %s %s（%d/%d）——" % (
                    _player_label(ctrl),
                    "重新连接" if ctrl.reclaimed else "已连接",
                    len(controllers), humans), exclude=ctrl)
                self._emit()
        except OSError:
            return self._finish(error="监听被中断")
        self.seat_tokens = {k: v for k, v in new_tokens.items()
                            if 1 <= k <= humans}

        # 【v0.63】重赛认领之后，controllers 可能不是按 idx 排的；引擎按
        #   "列表第 i 个 = i+1 号玩家"建人，所以这里必须按座位号排回来。
        controllers.sort(key=lambda c: c.idx)

        for _ in range(bots):
            _bc = make_bot(bot_level)
            # 给电脑一个显示名（--bot-name）：引擎的 player_names 取 controller.custom，
            # 有名字后引擎会自动按"名字(编号)"格式显示；默认 None 时一切照旧。
            if getattr(self, "bot_name", None):
                _bc.custom = self.bot_name
                _bc.name = self.bot_name
            controllers.append(_bc)
        # ★ 引擎按"列表第 i 个 = i+1 号玩家"建人；而 BotController 本身没有 idx，
        #   回退 / 续玩却要按 idx 把录像分给对应的人 —— 这里按列表位置补齐。
        #   （真人那边 idx 是认领出来的座位号，排序后正好等于位置，不动它。）
        for _i, _c in enumerate(controllers, 1):
            if getattr(_c, "idx", None) is None:
                _c.idx = _i
        with self._lock:
            self._controllers = list(controllers)

        # 【v0.76】连接收齐之后再读一次 resume —— "局终回退"就是这条路径：
        #   玩家在【打完一局之后】按回退，试玩台把上一局截断成"续玩前缀"塞进
        #   self.resume，然后再把各座位连回来。那个动作发生在 _accept 期间，
        #   函数开头那次读取是看不到的。
        #   ★ 用完就清：resume 只对"下一局"生效，不清的话以后每次重赛都会从头快进。
        with self._lock:
            late = self.resume
            self.resume = None
        if late:
            resume = dict(late)
            seeds = _as_int(resume.get("start_seeds"), seeds)
            rules = normalize_rules(resume.get("rules") or {})
            self.bus.emit("—— 局终回退：先快进 %d 条答案，回到第 %d 回合 ——"
                          % (len(resume.get("answers") or []),
                             max([r.get("r", 0) for r in (resume.get("answers") or [])] or [0]) + 1))

        for c in controllers:
            if isinstance(c, RemoteController):
                try:
                    c.notify("====== %d 人已到齐，游戏开始！ ======" % total)
                    c.notify("说明：出牌 / 释放 / 充能 / 选目标 都是全员的【同时】进行，"
                             "答完的人请等待其他人，收齐后才会进入下一步。")
                except (OSError, ConnectionError):
                    pass

        # 【v0.86】报到已经由 join/name 事件等到位，不再靠固定 sleep 赌落地。
        # 名字快照在开局这一刻锁定；后来到的 name 消息本局、本连接都不再生效。

        # 【v0.35】座位表：谁报过名就播一条，让大家知道"几号位是谁"。
        #   ★ 走【每个客户端的 notify】（不是 bus.emit）—— 座位表是给【玩家】看的，
        #     bus 那条只到房主控制台，玩家看不到。
        #   ★ 只播【有人起了名】的情况：全默认时一个字都不多（老战报不变）。
        named = [c for c in controllers
                 if isinstance(c, RemoteController) and c.custom]
        if named:
            seat = "座位表：%s" % "、".join(
                "%d号位 %s" % (c.idx, c.custom or ("player%d" % c.idx))
                for c in controllers
                if isinstance(c, RemoteController))
            self.bus.emit(seat)          # 房主控制台也看一份
            for c in controllers:
                if isinstance(c, RemoteController):
                    try:
                        c.notify(seat)
                    except (OSError, ConnectionError):
                        pass

        # 房主作为旁观者进局：只收播报，不进决策名单。
        # 【v0.35】玩家名随建房快照一次：谁报过名、谁没报，此刻定下来。
        #   ★ 为什么不"边打边认名字"：局开到一半名字突然变，战报前后对不上号，
        #     队友也会看懵。所以后来才到的 name 消息【本局不生效】（下一局再说）——
        #     而 connect 后紧接着就报名，正常根本不会晚到。
        # 【v0.63】★ 重赛时沿用上一次的座位名：客户端万一没及时报到（重连比
        #   首次连接更容易抢跑），也不能让战报里忽然全是 playerN。
        # 【v0.86】只用自己的名字；没 token 的新连接绝不回填旧座位名。
        names = []
        for i, c in enumerate(controllers):
            nm = getattr(c, "custom", None)
            if isinstance(c, RemoteController):
                c.name_locked = True
            names.append(nm)
        self.seat_names = names
        player_names = names
        # ==========================================================
        # 【v0.76】回溯循环
        # ----------------------------------------------------------
        # 玩家按「回退」→ 引擎在【等答案那一刻】抛 UndoRequest（唯一合法打断点）
        # → 我们截断录像 → 让客户端清空战报 → 用「混合控制器」重开一局：
        #     前 K 题背录像（瞬间过完，等于快进），第 K+1 题起重新问真人。
        # socket 全程不动，座位 / 名字 / 连接一个都不变。
        # ★ 必须用同一个 rng 种子重建，否则快进出来的是另一局。
        # ==========================================================
        undo_rows = None       # None = 从头开始；list = 快进用的录像
        undo_actions = None    # 【1.1.0】快进段里的即时动作（投降 / tb草）
        replay_seed = None
        # 【v0.77.1】None = "由房间规则「全神贯注」决定"（新开一局一律如此）；
        #   续玩老录像时才用录像里那个值，否则当年锁定的局重放不出来。
        duel_auto = None
        playable = None
        if resume:
            # 【v0.76】续玩 = "把整份录像当回退目标"：同一套快进逻辑，
            #   只是 carry 是全部答案，所以快进到录像截止处就轮到真人。
            undo_rows = [dict(r) for r in (resume.get("answers") or [])]
            undo_actions = [dict(r) for r in (resume.get("actions") or [])]
            replay_seed = int(resume["rng_seed"])
            # ★ 老录像（v0.77 及以前）没有 focus 规则，只有 duel_auto 这个字段
            #   —— 它记的正是当年那个值，原样交回去才对得上。
            duel_auto = resume.get("duel_auto")
            import replay as _replay
            playable = _replay.clean_playable(resume.get("playable"))
        game = None
        while True:
            ctrls = controllers
            if undo_rows is not None:
                ctrls = [HybridController(c, [], None) for c in controllers]
            # ★ 种子必须【显式】交回去（rng_seed=），不能只传 Random(seed) 对象：
            #   对象里读不出 seed，录出来的录像 rng_seed 会是 None —— 那份录像
            #   永远重放不出来（用另一个随机数跑，几条答案之后就错位）。
            game = Game(ctrls, observers=[ConsoleObserver(self.bus.push)],
                        start_seeds=seeds, rules=rules, player_names=player_names,
                        duel_auto=duel_auto, playable=playable,
                        rng_seed=replay_seed)
            # 【v0.76】把"保留的历史答案"直接带进新录像，并让录制跳过它们 ——
            #   不跳过就会把快进的那批再记一遍，每回退一次录像翻一倍，
            #   快进时又吃翻倍的答案 → 回合数 1-2-4-8 地往后跳。
            game.start_record(carry=undo_rows, carry_actions=undo_actions)
            if undo_rows is not None:
                game._history_actions = [dict(r) for r in (undo_actions or [])]
                game._history_action_i = 0
            # 【v0.76】每回合自动存一次（覆盖写「进行中.json」）——
            #   崩溃 / 强杀进程时局末那次不会执行，靠它兜住，最坏只丢半回合。
            #   ★ 关掉落盘时这里也不挂：钩子一挂就会写文件。
            if self.record:
                game.on_round_end = self._autosave
            # 【v0.76】增量答案 → 推给「服务器友好 / 自动录像」的客户端。
            game.on_answers = self._push_rows
            game.on_actions = self._push_action
            if replay_seed is None:
                replay_seed = game.rng_seed        # 第一局：把生成的种子记下来
            if undo_rows is not None:
                for h in ctrls:
                    h.players = game.players
                    h.rows = [r for r in undo_rows if r.get("who") == h.real.idx]
                    h.i = 0
                    h.fed = 0
            with self._lock:
                self.game = game        # 给 /api/host/replay 读
                self.state = "playing"
            # 【v0.76】把"这一局的头部"（人数 / 名字 / 种子 / 规则 / 牌库）发给
            #   需要自己算战报或自己存录像的客户端。重建（回退/续玩）时也会重发，
            #   客户端收到 head 就把本地累积的答案清空重来。
            self._push_head(game)
            self._emit()

            aborted = False
            try:
                game.run()
                break
            except UndoRequest as _u:
                # 【v0.77.1】两种请求走同一条重建通道，只有"喂哪串答案"不同：
                #   回退 = 截断后的前缀（r < N）；重做 = 回退之前那一整串。
                _is_redo = isinstance(_u, RedoRequest)
                if _is_redo:
                    undo_rows = [dict(r) for r in _u.rows]
                    undo_actions = [dict(r) for r in (_u.actions or [])]
                    with self._lock:
                        if self._undo_stack:
                            self._undo_stack.pop()      # 这个重做点用掉了
                            if self._undo_actions_stack:
                                self._undo_actions_stack.pop()
                    _target = int(undo_rows[-1].get("r", 1) or 1) if undo_rows else 0
                else:
                    # 算"退到哪"：目标是"第 N 回合开始" → 只留 r < N 的答案。
                    #   ★ 以前固定用 game.round（只能退本回合）；现在玩家可以指定
                    #     任意回合，甚至 0（= 从开局重来），所以以请求里的 at 为准。
                    _target = getattr(_u, "at", None)
                    if not isinstance(_target, int):
                        _target = game.round
                    _target = max(0, min(_target, game.round))
                    rows = game.record.get("answers") or []
                    acts = game.record.get("actions") or []
                    keep = [r for r in rows if r.get("r", 0) < _target]
                    keep_acts = [a for a in acts if a.get("r", 0) < _target]
                    # 【v0.77.1】真截掉了东西才记重做点（没截 = 本来就在本回合开始）
                    if len(keep) < len(rows):
                        with self._lock:
                            self._undo_stack.append([dict(r) for r in rows])
                            self._undo_actions_stack.append(
                                [dict(a) for a in acts])
                    undo_rows = keep
                    undo_actions = keep_acts
                # 客户端手里那段战报已经播出去了（没法撤回）→ 索性清空重播。
                # 重播走的是同一条广播通道，只是速度快得多（没人等待）。
                if _is_redo:
                    _text = "—— 已重做（第 %d 回合），战报重新播放 ——" % _target
                elif _target > 0:
                    _text = "—— 已回退到第 %d 回合开始，战报重新播放 ——" % _target
                else:
                    _text = "—— 已回到开局（第 0 回合），战报重新播放 ——"
                _reset = {"type": "reset", "text": _text}
                for c in controllers:
                    if isinstance(c, RemoteController):
                        try:
                            c._send(dict(_reset))
                        except (OSError, ConnectionError):
                            pass
                        c.drop_pending_answers()      # 倒掉快进期间的旧答案
                if _is_redo:
                    self.bus.emit("—— 重做：恢复 %d 条答案，接着往下打 ——"
                                  % len(undo_rows))
                else:
                    self.bus.emit("—— 回退：重跑前 %d 条答案，回到第 %d 回合 ——"
                                  % (len(undo_rows), _target))
                continue
            except (ConnectionError, OSError) as e:
                aborted = True
                self.bus.emit("—— 对局中止：%s ——" % e)
                # 【1.1.0】把断开消息广播给还在线的其他人
                for c in list(controllers):
                    if (isinstance(c, RemoteController) and not c.is_lost()
                            and getattr(c, "idx", None) is not None
                            and ("player%d" % c.idx) not in str(e)):
                        try:
                            c.event({"type": "sysmsg",
                                     "text": "—— 有玩家断开连接，对局中止：%s ——" % e})
                        except Exception:       # noqa: BLE001
                            pass
                break
            except Exception as e:      # noqa: BLE001 —— 兜底见下面的说明
                # 【v0.46】★★ 引擎里任何非 IO 异常都【不许让游戏线程静默死掉】。
                #   以前这里只捕 ConnectionError/OSError，别的异常一路冒到线程顶，
                #   客户端从此收不到任何消息 → 界面上只剩"断联"（用户 2026-10-18
                #   报的正是这个观感，真凶其实是引擎里的 AttributeError）。
                #   现在：完整 traceback 打到控制台，并把"对局中止：<异常>"发给所有人。
                # ★ 回溯循环里必须 break —— 不 break 会一直重建、一直崩。
                aborted = True
                traceback.print_exc()
                self.bus.emit("—— 对局中止：引擎异常 %s: %s ——"
                              % (type(e).__name__, e))
                break

        # 【v0.45】结局：winners 可能不止一个人（同一队友链共同获胜）。
        #   winner 保留为"恰好一人获胜时的那个 idx"（老客户端的读法不变）。
        winners = list(getattr(game, "winners", []) or [])
        if aborted:
            winner_idx, end_text = None, "对局中止"
        elif len(winners) == 1:
            winner_idx, end_text = winners[0].idx, "%s 获胜" % winners[0].tag
        elif winners:
            winner_idx = None
            end_text = "%s 共同获胜（同一队友链）" % "、".join(w.tag for w in winners)
        else:
            winner_idx, end_text = None, "平局"
        self.bus.emit("=== %s ===" % end_text)
        try:
            final_state = game.state_json()
        except Exception:
            final_state = None

        # 【v0.63】战绩累计 —— 键用【玩家名】（不带编号），这样重赛换座位也能对上。
        #   ★ 局数【所有打完的局都算】（平局也是打了一局），胜场只记有赢家的。
        #   ★ 中止（有人掉线 / 房主停掉）不算一局。
        if not aborted:
            self.games += 1
            _names = []
            for w in winners:
                nm = w.name or ("player%d" % w.idx)
                self.wins[nm] = self.wins.get(nm, 0) + 1
                _names.append(nm)
            self._last_win_names = _names      # 局终回退时要按名字把胜场撤回去
            self.last_summary = end_text
            self.history.append("%s（第 %d 局）" % (end_text, self.games))
        record = {"games": self.games, "wins": dict(self.wins),
                  "last": self.last_summary}
        # 【v0.76】这一局打完，把录像存下来（中止的也存 —— 中止往往才是最想复盘的）。
        #   `record=False` 时跳过（试玩台可以关掉自动落盘，手动「⭳ 录像」仍然能用）。
        if self.record:
            self._save_replay(game, aborted=aborted)

        # 【v0.15】结束消息带上"谁赢了"和最终场面：前端要拿它渲染结束面板，
        #   光有一段中文文本，界面只能反过来解析字符串。老客户端只读 text。
        for c in controllers:
            if isinstance(c, RemoteController):
                try:
                    c._send({"type": "end", "text": "游戏结束：" + end_text,
                             "winner": winner_idx,
                             # 【v0.45】获胜者名单（多人共同获胜时才有意义的多个）
                             "winners": [w.idx for w in winners],
                             # 【v0.63】本服战绩（服务端不重启就一直累计）
                             "record": record,
                             "state": final_state})
                except (OSError, ConnectionError):
                    pass
        # 先让缓冲区把这些消息真正推出去，再关 socket。
        # 直接 send 完就 close，如果对面刚好有没读走的数据，OS 可能发 RST，
        # 把刚写进去的"游戏结束"一起丢掉 —— 结果客户端只看到断线，看不到结局。
        time.sleep(0.25)
        for c in controllers:
            if isinstance(c, RemoteController):
                try:
                    c.sock.close()
                except OSError:
                    pass
        # ★【v0.63】这里【不再关 srv】—— 由 _run 的循环决定什么时候收摊
        #   （打一局就退：--once；否则回到"等人"，客户端重连即下一局）。

        self._finish(winner=winner_idx, error=("有人掉线，对局中止" if aborted else ""),
                     winners=[w.idx for w in winners])

    def _finish(self, winner=None, error="", winners=None):
        with self._lock:
            self.state = "ended"
            self._srv = None
            self.winner = winner
            self.winners = list(winners or [])   # 【v0.45】多人共同获胜的名单
            self.error = error
        self._emit()


def _as_int(v, default):
    """控制台递来的值可能是数字、字符串、空串、"abc" —— 一律折算成 int。

    脏数据退回 default，绝不抛异常：一个填错的输入框不该把整局开局搞崩。
    """
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def lan_ip():
    """本机默认联机地址 —— 优先 Wi-Fi/以太网，不再只信默认出口路由。

    【v0.86】校园网 172.16~172.31 很常见，手机连校园 Wi-Fi + 开流量时默认路由
    可能走蜂窝；枚举网卡（netinfo）能正确挑出 wlan0 的地址。没有候选才退回
    老的 UDP 出口探测（不真的发包）；再不行 127.0.0.1。
    """
    return netinfo.default_ip()


# ======================================================================
#  控制台的 HTTP 层
# ======================================================================
MIME = {".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png"}


# 【v0.78】控制台页「关闭房间」按钮用：置位后 main 的等待循环退出。
#   ★ 不能用 os._exit —— 安卓 POC 里整个进程还挂着别的服务实例。
# ★★【v0.83.5】这个全局停止位曾经是"一个房主点退出，同进程所有房主一起关"的
#   根源：`_exit_self` 置它，所有实例的 `while not _STOP.wait(0.5)` 同时醒。
#   现在每个实例有自己的停止位（见 `_STOP_EVENTS` / main 里的 stop_ev），
#   `_STOP` 只留作"整个进程都停"的兼容入口（request_stop(None)）。
_STOP = threading.Event()
# 控制台真实端口 -> 该实例的停止位
_STOP_EVENTS = {}
# ★★ 端口 -> 请求时间：给"实例还没起来就点了停止"兜底。
#   安卓 POC 里 start 之后立刻点「停止」是常态，而那时 netserver 的 main
#   还没走到登记那一步 → request_stop 说"找不到" → 实例起完就永远没人叫停
#   （实测：立刻 stop 之后线程一直卡在 stop_ev.wait，8 秒也不退）。
#   现在先记一笔"待停"，等该端口登记时立刻兑现。超过 TTL 作废 ——
#   免得"上一个实例的停止请求"误杀之后复用同一端口的新实例。
_STOP_PENDING = {}
_STOP_PENDING_TTL = 10.0


def request_stop(port=None):
    """【v0.83.5】从外部叫停某个实例 —— 安卓 POC 的「停止」按钮走这里。

    ★ 为什么需要它：`httpd.shutdown()` 只停 HTTP 服务，控制台模式的 main
      还在自己的等待位上常驻（就是这个函数要叫醒的东西）。只 shutdown 的话
      线程 3 秒后仍在，POC 会把状态假装成 stopped，再「重开」就返回 4。
    port = 那一实例控制台的真实端口；None = 全都停（老行为）。
    返回是否找到并叫醒（找不到返回 False，调用方据此如实报错，别假装停成功）。
    """
    if port is None:
        _STOP.set()
        for ev in list(_STOP_EVENTS.values()):
            ev.set()
        return True
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    ev = _STOP_EVENTS.get(p)
    if ev is None:
        # 实例正在启动、还没登记停止位：记一笔"待停"，登记那一刻兑现
        _STOP_PENDING[p] = time.time()
        return True
    ev.set()
    return True


def _register_stop(port, ev):
    """登记某端口的停止位；若之前有人对同一端口点过「停止」，立刻兑现。"""
    if not port:
        return
    port = int(port)
    _STOP_EVENTS[port] = ev
    want = _STOP_PENDING.pop(port, None)
    if want is not None and (time.time() - want) <= _STOP_PENDING_TTL:
        ev.set()


class ConsoleHandler(BaseHTTPRequestHandler):
    """房主控制台的接口。页面本身是 web/host.html（复用同一套 style.css）。"""

    bus = None
    room = None
    # 【v0.83.5】控制台绑的是 0.0.0.0（房主可能从另一台机器/手机看战报）。
    #   ★ 之前【所有】接口都没有任何凭据：局域网里谁都能 POST /__exit 把房间关掉、
    #     改设置、点开局（实测 http://局域网IP:8090/__exit 返回 ok）。
    #   现在：本机回环（App 里的 WebView、自己电脑上的浏览器）照旧免口令；
    #   非回环来源的【写操作】必须带口令 —— 口令每个实例随机生成，
    #   启动信息里会连同带口令的局域网地址一起打印出来。
    auth_token = None

    def _peer_is_local(self):
        try:
            host = (self.client_address or ("", 0))[0]
        except Exception:                        # noqa: BLE001
            return False
        return host in ("127.0.0.1", "::1")

    def _cookie_token(self):
        """只读 Cookie 里的 pvp_k；没有就返回空串。

        ★ 单独抽出来，是因为 _issue_cookie 需要比较“旧 cookie 是不是当前口令”，
          不能只看“有没有 pvp_k=” —— 那正是 B3 的根因。
        """
        for part in (self.headers.get("Cookie") or "").split(";"):
            part = part.strip()
            if part.startswith("pvp_k="):
                return urllib.parse.unquote(part[len("pvp_k="):])
        return ""

    def _given_token(self):
        q = self.path.split("?", 1)
        if len(q) == 2:
            for kv in q[1].split("&"):
                if kv.startswith("k="):
                    return urllib.parse.unquote(kv[2:])
        hdr = self.headers.get("X-PVP-Token")
        if hdr:
            return hdr
        # 【v0.83.6】页面用 ?k= 打开一次之后，后续的静态文件 / 接口 / 战报流
        #   不会再带查询串 —— 靠这一枚 cookie 认人（同源请求浏览器自动带）。
        return self._cookie_token()

    def _authorized(self):
        want = self.auth_token
        if not want or self._peer_is_local():
            return True
        return hmac.compare_digest(self._given_token(), want)

    # 【v0.83.6】给这一条响应补头用（目前只用来下发口令 cookie）
    _extra_headers = ()

    def end_headers(self):
        for k, v in self._extra_headers:
            self.send_header(k, v)
        BaseHTTPRequestHandler.end_headers(self)

    def _issue_cookie(self, path):
        """页面带着口令打开成功 → 下发 cookie，后续同源请求自动带口令。

        ★ 为什么用 cookie 而不是让前端每条请求都拼 `?k=`：
          页面一旦打开，静态文件、`/api/…`、战报流（SSE）都是浏览器自己发的，
          拼参数要改四五个页面；cookie 是同源自动带的，前端一行都不用动。
        ★ 只在"页面本身"这条响应上下发：接口请求带不带都由浏览器决定，
          少发几次、日志也干净。
        """
        self._extra_headers = ()
        if not self.auth_token or self._peer_is_local():
            return
        if path not in ("/", "/index.html", "/host.html"):
            return
        # ★【B3】不能“只要带着 pvp_k 就 return”：房主重启后 token 变了，
        #   浏览器拿的还是旧 cookie，静态文件/SSE 会继续 403。
        #   正确判据是【旧 cookie 的值 == 当前 token】；不相等就让下面的
        #   Set-Cookie 把它刷新掉（本次请求能走到这里，说明 ?k=/X-PVP-Token
        #   已经通过 _authorized）。
        old = self._cookie_token()
        if old and hmac.compare_digest(old, self.auth_token):
            return
        if not hmac.compare_digest(self._given_token(), self.auth_token):
            return
        self._extra_headers = (
            ("Set-Cookie",
             "pvp_k=%s; Path=/; SameSite=Strict; HttpOnly"
             % urllib.parse.quote(self.auth_token, safe="")),)

    def _need_key_page(self):
        """没有口令就打开首页 → 给一句人话，不要扔 JSON 让人猜。"""
        body = ("<!doctype html><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<style>body{background:#141414;color:#e8e8e8;font-family:sans-serif;"
                "padding:28px;line-height:1.7}code{color:#9fe8c9}</style>"
                "<h2>这个控制台要口令</h2>"
                "<p>为了不让同一个 Wi-Fi 下的人看到你们的战报、也不让人乱点按钮，"
                "控制台地址带了一段口令。</p>"
                "<p>请用<b>房主那边打印出来的那条完整地址</b>打开"
                "（形如 <code>http://192.168.x.x:端口/?k=口令</code>）。</p>"
                "<p>如果你就是房主、只是在自己这台机器上："
                "用 <code>http://127.0.0.1:端口/</code> 打开即可，本机不需要口令。</p>")
        data = body.encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass              # 默认日志太吵，关掉

    def handle_one_request(self):
        """浏览器读完响应就关连接，Windows 下这次读取会抛 ConnectionAbortedError
        （WinError 10053），socketserver 会当成"处理请求时出错"往控制台打一大段
        traceback —— 看着像崩了，其实什么事都没有。直接吞掉。"""
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except OSError:
            self.close_connection = True

    # ---------- GET ----------
    def do_GET(self):
        # 【2026-12-19】控制台绑 0.0.0.0：先过同源守卫（Host 只认回环或 IP 字面量、
        #   Origin/Referer 必须同源），口令仍是另一道关，见 _authorized。
        if not httpguard.guard(self, allow_lan=True):
            return
        path = self.path.split("?")[0]
        # 【v0.83.6】读也要口令：只挡写的话，局域网里任何人打开这个网址就能看
        #   "你们打到哪一回合、谁在场、最近几十条战报"，还有玩家名。
        #   ★ 页面用 ?k= 打开一次就够了：下面 _issue_cookie 把它写进 cookie，
        #     之后的静态文件 / 接口 / 战报流都自动带上（前端一行不用改）。
        if not self._authorized():
            if path in ("/", "/index.html", "/host.html"):
                return self._need_key_page()
            return self._json({"ok": False,
                               "err": "这个控制台要口令：用带 ?k=… 的地址打开"},
                              code=403)
        self._issue_cookie(path)
        if path in ("/", "/index.html", "/host.html"):
            return self._file("host.html")
        if path == "/host.js":
            return self._file("host.js")
        if path == "/options.js":
            return self._file("options.js")
        if path == "/exit.js":
            # 【v0.78】服务自退出按钮的共用逻辑（四个页面同一份文件）
            return self._file("exit.js")
        if path == "/style.css":
            return self._file("style.css")
        if path == "/api/host/status":
            return self._json(self.room.status())
        if path == "/api/host/ips":
            # 【v0.86】重新枚举一次联机地址候选（控制台「重新检测」按钮）
            return self._json({"ok": True, "current": self.room.host_ip,
                               "items": netinfo.candidates()})
        if path == "/api/options":
            # 【2026-12-02】控制台的勾选项落 .cache/options.json（与玩家页共用一份）
            ns = self.path.split("ns=", 1)[1].split("&")[0] if "ns=" in self.path else None
            return self._json({"ok": True, "data": paths.load_options(ns)})
        if path == "/api/skin":
            # 桌面壳业务页初始化脚本同步读当前皮肤（防换肤后刷新回退到旧皮肤）
            return self._json({"skin": paths.desktop_skin()})
        # 【云服务模式】云房间状态（地址 / 是否已开）
        if path == "/api/cloud/status":
            import cloud_mode
            return self._json(cloud_mode.ROOM.status())
        # 【v0.76】导出这一局的录像（回放包）。前端拿到后自己存成 .json 文件。
        if path == "/api/host/replay":
            g = getattr(self.room, "game", None)
            if g is None:
                return self._json({"ok": False, "err": "这一局还没开始"})
            data = self.room.stamp_replay(g.replay_dict())
            if data is None:
                return self._json({"ok": False, "err": "这一局没有开录制"})
            return self._json({"ok": True, "data": data})
        if path == "/api/host/events":
            return self._sse()
        self.send_error(404)

    # ---------- POST ----------
    def do_POST(self):
        if not httpguard.guard(self, allow_lan=True):
            return
        path = self.path.split("?")[0]
        self._extra_headers = ()
        # 【v0.83.5】写操作要先过口令（本机回环免口令，见 _authorized 的注释）。
        #   ★ 为什么要挡：这个控制台绑 0.0.0.0，以前局域网里谁都能关房间/改设置。
        if not self._authorized():
            # 没读 body 就关连接，Windows 会把已发出的 body 变成 RST，页面拿不到这份 403。
            httpguard.discard_body(self)
            return self._json({"ok": False,
                               "err": "这个控制台只接受带口令的请求（口令在服务端启动信息里）"},
                              code=403)
        # 【v0.78】关闭房间：页面按钮打到这里。★ 要把主循环一起叫醒 ——
        #   只 shutdown 控制台的话，main 还在 while 里等，线程永不退出。
        if path == "/__exit":
            return self._exit_self()
        try:
            body = httpguard.read_json(self)
        except httpguard.BadRequest as e:
            return self._json({"ok": False, "err": str(e)}, code=e.status)

        if path == "/api/options":
            ns = body.get("ns")
            if not isinstance(ns, str) or not ns:
                return self._json({"ok": False, "err": "缺少 ns"})
            ok = paths.save_options(ns, body.get("data"))
            return self._json({"ok": ok,
                               "err": None if ok else "写 .cache/options.json 失败"})

        if path == "/api/crash":
            # 【2026-12-02】安卓壳把崩溃原文交给网页，网页 POST 到这里，
            # 由能写文件的 Python 服务落进 .cache/crash.log（SSH 可读）。
            text = str(body.get("text") or "")[:4000]
            if not text:
                return self._json({"ok": False, "err": "空内容"})
            try:
                os.makedirs(os.path.dirname(paths.CRASH_LOG), exist_ok=True)
                with open(paths.CRASH_LOG, "a", encoding="utf-8", newline="\n") as f:
                    f.write(text.rstrip() + "\n")
                return self._json({"ok": True})
            except OSError as e:
                return self._json({"ok": False, "err": str(e)})

        if path == "/api/host/ip":
            # 【v0.86】房主手选 / 手填联机地址；只接受合法 IPv4（或 IPv6 字面量）
            ip = str(body.get("ip") or "").strip()
            try:
                ipaddress.IPv4Address(ip)
            except ValueError:
                try:
                    ipaddress.IPv6Address(ip)
                except ValueError:
                    return self._json({"ok": False, "err": "IP 地址格式不对"})
            with self.room._lock:
                self.room.host_ip = ip
            self.room.bus.emit("联机地址已改为 %s:%d" % (ip, self.room.game_port))
            self.room._emit()
            return self._json({"ok": True, "status": self.room.status()})

        if path == "/api/host/config":
            # 【v0.43】「确定（保存设置）」：只存参数与规则，不开局。
            ok, err = self.room.set_config(
                body.get("total"), body.get("bots"),
                body.get("start_seeds"), body.get("game_port"),
                body.get("rules"), body.get("bot_level"))
            return self._json({"ok": ok, "err": err, "status": self.room.status()})

        if path == "/api/host/start":
            ok, err = self.room.start(
                _as_int(body.get("total"), 2),
                _as_int(body.get("bots"), 0),
                _as_int(body.get("start_seeds"), 0),
                _as_int(body.get("game_port"), 8080),
                body.get("rules"),       # 【v0.25】房间规则（脏数据由 normalize_rules 折）
                bot_level=body.get("bot_level"))
            return self._json({"ok": ok, "err": err, "status": self.room.status()})

        # 【v0.76】回退：要求把这一局退回本回合开始。
        #   ★ 这里只是"打个招呼"就返回 —— 真正的动作发生在引擎等答案那一刻。
        if path == "/api/host/undo":
            ok, err = self.room.request_undo()
            return self._json({"ok": ok, "err": err, "status": self.room.status()})

        # 【v0.77.1】重做（Ctrl+Y）：把上一次回退还回去。同样是"打个招呼"。
        if path == "/api/host/redo":
            ok, err = self.room.request_redo()
            return self._json({"ok": ok, "err": err, "status": self.room.status()})

        if path == "/api/host/stop":
            ok, err = self.room.stop()
            return self._json({"ok": ok, "err": err, "status": self.room.status()})

        # 【云服务模式】开云房：要号 + 在 7001 上升级反向隧道（纯 socket，密码校验）
        # 密码由控制台手输，作为 X-Token 发给发号服务；APK 里不带任何密钥。
        if path == "/api/cloud/start":
            import cloud_mode
            ok, err, st = cloud_mode.ROOM.start(
                body.get("server"), body.get("password"), self.room.game_port)
            return self._json({"ok": ok, "err": err, "cloud": st})

        # 【云服务模式】关云房：收隧道 + 还号
        if path == "/api/cloud/stop":
            import cloud_mode
            return self._json(cloud_mode.ROOM.stop())

        self.send_error(404)

    # ---------- 工具 ----------
    def _exit_self(self):
        """关【这一个】房间：置本实例的停止位 + 延时 shutdown 控制台。

        ★ 房间本身（玩家连接、游戏线程）由 main 的 finally 里 room.stop() 收尾，
          在这里再调一次会把还没发出去的终局广播掐断。
        ★★【v0.83.5】只置【本实例】的停止位（`self.stop_event`，由 start_console
          给每个控制台单独生成）。以前置模块级 `_STOP`，多开两个房主时
          点 #1 的「退出」会把 #2 一起关掉（真机多实例下必现）。
        """
        ev = getattr(self, "stop_event", None) or _STOP
        ev.set()
        server = self.server

        def _later():
            time.sleep(0.2)
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

        threading.Thread(target=_later, daemon=True).start()
        return self._json({"ok": True})

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if code >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _file(self, name):
        path = os.path.join(WEB_DIR, name)
        if not os.path.isfile(path):
            return self.send_error(404)
        with open(path, "rb") as f:
            data = f.read()
        ctype = MIME.get(os.path.splitext(name)[1], "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # 静态文件不许缓存：改了页面立刻能看到（同 webui.py 的理由）
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = self.bus.subscribe()
        try:
            while True:
                try:
                    obj = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")   # 心跳，防代理掐连接
                    self.wfile.flush()
                    continue
                data = json.dumps(obj, ensure_ascii=False)
                self.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.bus.unsubscribe(q)


def start_console(preferred_port, bus, room, tries=12, stop_event=None):
    """起控制台的 HTTP 服务（后台守护线程）。端口被占就顺着往后找。

    为什么绑 0.0.0.0 而不是 127.0.0.1：这是【服务端】的控制台，房主可能
    在另一台机器/手机上看着方便 —— 和游戏端口本身对局域网开放是一个道理。
    控制台不能做什么危险的事，只有「开局」和「停止」两个动作。

    ★★【v0.83.5】每个控制台用它**自己的** Handler 子类（bus / room /
      stop_event 都挂在这个子类上）。原来把 bus/room 写在 `ConsoleHandler`
      的类属性上，同进程开第二个房主就覆盖第一个：#2 改人数，#1 的页面
      跟着变；在 #1 点开局，作用在 #2 的房间（真机多实例必现）。
    """
    cls = type("ConsoleHandler_%d" % id(room), (ConsoleHandler,), {
        "bus": bus,
        "room": room,
        "stop_event": stop_event or _STOP,
        # 【v0.83.5】每个实例一个随机口令：非回环来源的写操作要带它（见 _authorized）
        "auth_token": secrets.token_urlsafe(12),
    })
    for p in range(preferred_port, preferred_port + tries):
        try:
            httpd = httpguard.HttpServer(("", p), cls)
        except OSError:
            continue
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, p
    return None, None


def _console_token(console):
    """取某个控制台实例各自的口令（只用于把带口令的地址打印给房主）。"""
    try:
        return getattr(console.RequestHandlerClass, "auth_token", "") or ""
    except Exception:                            # noqa: BLE001
        return ""


# ======================================================================
#  启动
def _rules_usage_lines():
    """【v0.52】--rule 的帮助文本按 `rule_options()` 动态生成。

    ★ 为什么改成动态：老写法在这里**手写**了 mult_cap / charge_seg_var 两行，
      v0.49 加"丝瓜万岁"、v0.51 加"生命之神"时都没跟上 —— 房主敲 `-h`
      看到的还是两年前的帮助，压根不知道后两个开关存在。
      （与 main.py 是同一个病：界面各写一份元数据 → 必漂移。）
    """
    out = ["房间规则（v0.25 起；每套房间可以有自己的规则集，没写的用默认值）："]
    for o in rule_options():
        dv = DEFAULT_RULES[o["key"]]
        out.append("  %s=N  「%s」%s" % (o["key"], o["name"], o["desc"]))
        out.append("      默认 %d（勾选框默认%s）；勾上 = %d，不勾 = %d"
                   % (dv, "勾着" if o["default_on"] else "不勾",
                      o["on"], o["off"]))
    out.append("★ 勾选框式的 on/off 由数据层说了算，命令行直接给数值即可。")
    return out


# ======================================================================
USAGE = """用法：
  python src/netserver.py                          房主控制台模式（浏览器里配参数开局）
  python src/netserver.py --open                   同上，并自动打开浏览器（双击 bat 走这条）
  python src/netserver.py [人数] [电脑数] [端口] [开局种子]
                                               立刻开局，打完就退出
  python src/netserver.py ... --keep               同上，但打完【不退出】：客户端重连
                                               同一端口就是下一局（座位名/战绩保留）
  python src/netserver.py --console-port 9000      控制台端口（默认 8090，被占自动往后找）
  python src/netserver.py --no-console             不起控制台
  python src/netserver.py --no-record              【测试用】不往 对局录像/ 落盘
                                               （内存录制照旧，回退仍然能用）
  python src/netserver.py --rule mult_cap=0        房间规则（可重复；这里 = 丝瓜王朝不封顶）
  python src/netserver.py --bot-level random       电脑强度：novice（默认，初级）/ random（随机）
  python src/netserver.py --bot-name 馆主·雷藤      给电脑起显示名（1~16 字；不写就沿用 playerN）

""" + "\n".join(_rules_usage_lines())

POS_NAMES = ["人数", "电脑数", "端口", "开局种子"]


def parse_args(argv):
    opt = {"total": None, "bots": 0, "port": 8080, "seeds": 0,
           "console": True, "console_port": 8090, "open": False, "rules": {},
           "bot_level": DEFAULT_BOT_LEVEL, "bot_level_set": False,
           "bot_name": None,
           # 【v0.63】带位置参数时默认"打完一局就退出"（脚本/测试依赖这条）；
           #   --keep 改成"打完回到等人、客户点重连就下一局"。
           "keep": False,
           # 【v0.77.1】要不要把录像落盘。测试里关掉：八道测试每跑一轮会往
           #   .userdata/对局录像/ 里丢十几份 player1/player2 的局，把玩家的真局淹掉
           #   （2026-11-25：176 份里 172 份是测试产生的）。
           #   ★ 只关"落盘"，内存里的录制照旧 —— 回退靠它。
           "record": True}
    pos = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--no-console":
            opt["console"] = False
        elif a == "--no-record":
            opt["record"] = False
        elif a == "--bot-level" and i + 1 < len(argv):
            i += 1
            raw = argv[i].strip().lower()
            valid = {v for v, _lab in bot_levels()}
            if raw not in valid:
                print("--bot-level 只认：%s" % " / ".join(sorted(valid)))
                return None
            opt["bot_level"] = raw
            opt["bot_level_set"] = True
        elif a == "--bot-name" and i + 1 < len(argv):
            i += 1
            raw = argv[i].strip()
            if not raw or len(raw) > 16:
                print("--bot-name 要 1~16 个字")
                return None
            opt["bot_name"] = raw
        elif a == "--rule" and i + 1 < len(argv):
            # 【v0.25】房间规则：--rule 键=值（可重复）。值一律当数字（本版只有
            #   数值型开关）；写坏的键/值不在这里报错 —— 交给 normalize_rules
            #   折成合法值（与 total/seeds 同一套"挡住脏数据"的思路）。
            i += 1
            raw = argv[i]
            if "=" not in raw:
                print("--rule 要写成 键=值 的形式，例如 --rule mult_cap=0")
                return None
            k, v = raw.split("=", 1)
            opt["rules"][k.strip()] = v.strip()
        elif a == "--keep":
            # 【v0.63】打完一局【不退出】：服务端回到"等人"，客户端重连同一个
            #   端口就是下一局（座位名 / 战绩留在进程里）。webui.py 的本机局走这条。
            opt["keep"] = True
        elif a == "--open":
            # 只给"双击 bat"那条路用：控制台端口被占时会往后挪，
            # 所以浏览器必须由【真正拿到端口的那个人】去开，不能写死在 bat 里。
            opt["open"] = True
        elif a == "--console-port" and i + 1 < len(argv):
            i += 1
            try:
                opt["console_port"] = int(argv[i])
            except ValueError:
                print("--console-port 后面要跟数字")
                return None
        elif a in ("-h", "--help"):
            print(USAGE)
            return None
        elif a.startswith("-"):
            print("不认识的参数：%s\n%s" % (a, USAGE))
            return None
        else:
            pos.append(a)
        i += 1

    if len(pos) > 4:
        print("位置参数最多 4 个（%s）\n%s" % ("、".join(POS_NAMES), USAGE))
        return None
    vals = []
    for name, raw in zip(POS_NAMES, pos):
        try:
            vals.append(int(raw))
        except ValueError:
            print("%s 必须是数字：%r" % (name, raw))
            return None
    if vals:
        opt["total"] = vals[0]
        opt["bots"] = vals[1] if len(vals) > 1 else 0
        opt["port"] = vals[2] if len(vals) > 2 else 8080
        opt["seeds"] = vals[3] if len(vals) > 3 else 0
        # 只校验最要命的那个：人数。电脑数的边界留给 Room.start 统一判。
        if opt["total"] < 2:
            print("参数不对：人数>=2，0<=电脑数<=人数")
            return None
    return opt


def main(argv=None):
    opt = parse_args(sys.argv[1:] if argv is None else argv)
    if opt is None:
        return 1

    bus = ConsoleBus()
    room = Room(bus, host_ip=lan_ip(), room_label="房主")
    room.bot_name = opt.get("bot_name")
    # 【v0.77.1】`--no-record`：本进程所有开局都不往 对局录像/ 落盘
    #   （测试起服务端时用；控制台点「开局」那条路也走这个默认值）。
    room.record_default = bool(opt["record"])

    console, console_port = None, None
    # 【v0.83.5】本实例的停止位：每次 main 都新建一个，天然是"停干净"的状态
    #   （以前用模块级 _STOP + 手动 clear，复用时容易沿用上一次的位）。
    stop_ev = threading.Event()
    stop_keys = set()
    if opt["console"]:
        # ★ 先用【请求的】端口登记一次：安卓 POC 里 start 之后马上点「停止」是常态，
        #   而真实端口要等 start_console 返回后才知道。不先登记的话，
        #   request_stop(请求端口) 会说"找不到" → 线程没人叫醒，这个实例就停不掉了
        #   （check_poc 的 check-host 实测：19602 刚起就停 → 8 秒没退出）。
        _register_stop(opt["console_port"], stop_ev)
        stop_keys.add(opt["console_port"])
        console, console_port = start_console(opt["console_port"], bus, room,
                                              stop_event=stop_ev)
        if console_port:
            paths.write_port("host", console_port)  # 安卓壳读回真实端口
            # ★ 登记：外部（安卓 POC 的「停止」）按控制台端口叫醒本实例
            _register_stop(console_port, stop_ev)
            stop_keys.add(console_port)
        if console is None:
            print("控制台端口从 %d 起连续 %d 个都被占用了 —— 用 --console-port 换一个。"
                  % (opt["console_port"], 12))
            for k in stop_keys:          # 起不来就别留登记（否则停止按钮打空气）
                _STOP_EVENTS.pop(k, None)
            if opt["total"] is None:
                return 1     # 控制台模式没控制台 = 没事可做
    if console_port:
        # 【v0.43】把控制台端口回填进房间：页面要显示它，默认游戏端口也要跟着它走。
        room.set_console_port(console_port)

    if console_port and opt["open"]:
        # 稍等再开：HTTP 服务还在另一个线程里起步，抢在前面开浏览器只会看到"拒绝连接"。
        threading.Timer(0.4, lambda: webbrowser.open(
            "http://127.0.0.1:%d/" % console_port)).start()

    # 【v0.83.9】控制台模式也要认 `--rule`。
    #   以前这条分支根本没有 —— `--rule` 解析进 opt["rules"] 后，只有下面
    #   "带位置参数立刻开局"那条路把它交给 room.start()；控制台模式（不带位置
    #   参数）解析完就丢了，`/api/host/status` 里永远是默认规则，房主以为设上了。
    #   这里补一句「不开局、只写进房间」的 set_config（与页面「确定（保存设置）」
    #   同一条路，校验口径也一样）。
    if opt["total"] is None and (opt["rules"] or opt["bot_level_set"]):
        cfg_kw = {}
        if opt["rules"]:
            cfg_kw["rules"] = opt["rules"]
        if opt["bot_level_set"]:
            cfg_kw["bot_level"] = opt["bot_level"]
        ok, err = room.set_config(**cfg_kw)
        if not ok:
            print("[错误] 房间设置没写进房间：%s" % err)
            return 1
        if opt["rules"]:
            print("  --rule 已写进房间（开机后就是这个规则集）：")
            print(describe_rules(room.rules))
        if opt["bot_level_set"]:
            print("  --bot-level 已写进房间：%s" % opt["bot_level"])

    # ---- 老用法：带参数 = 立刻开局，打完就退出（脚本 / 测试依赖这条）----
    if opt["total"] is not None:
        ok, err = room.start(opt["total"], opt["bots"], opt["seeds"], opt["port"],
                             opt["rules"], bot_level=opt["bot_level"])
        if not ok:
            print("[错误] %s" % err)
            return 1
        # 【v0.63】--keep = 打完一局不退出（回到等人，重连即下一局）
        room.once = not opt["keep"]
        print("服务端已启动：端口 %d，等待 %d 名玩家客户端连接（另有 %d 个电脑）……"
              % (opt["port"], opt["total"] - opt["bots"], opt["bots"]))
        if console_port:
            print("房主控制台（只观战）：http://%s:%d/?k=%s"
                  % (room.host_ip, console_port, _console_token(console)))
        if room.once:
            print("（打完一局就退出；想让玩家连打，加 --keep）")
        else:
            print("（打完一局【不退出】：客户端点「再来一局」重连本端口即可接着打）")
        room.wait()
        print("对局结束，服务端关闭。")
        if console is not None:
            console.shutdown()
        for k in stop_keys:
            _STOP_EVENTS.pop(k, None)
        return 0

    # ---- 控制台模式：常驻，等房主在浏览器里点「开局」----
    if console is None:
        print("既没有开局参数、又没开控制台 —— 没事可做。\n%s" % USAGE)
        return 1
    print("《植物斗争》房主控制台已启动：")
    print("  本机打开   http://127.0.0.1:%d/" % console_port)
    print("  局域网     http://%s:%d/?k=%s"
          % (room.host_ip, console_port, _console_token(console)))
    print("  ★ 局域网那个地址后面那串 k=… 是口令：从别的机器看战报/点开局必须带着它。")
    print("    本机（127.0.0.1）不用带。")
    # 【v0.43】把"两个端口"讲清楚：控制台端口 = 你自己看战报的页面；
    #   游戏端口 = 玩家客户端连的那个（页面里能改，默认紧挨着控制台）。
    print("  · 这是【控制台端口 %d】—— 你自己看战报用的页面。" % console_port)
    print("  · 玩家连的是【游戏端口】（默认 %d，可在控制台页面里改）：" % room.game_port)
    print("      netclient.py / webui.py 连 %s:游戏端口。"
          % room.host_ip)
    print("  · 在控制台里配好 人数 / 电脑数 / 开局种子 / 游戏端口，点「确定」保存、再点「开局」。")
    print("  · Ctrl+C 退出。")
    try:
        # 【v0.83.5】只等【本实例】的停止位 —— 别的房主点「退出」不再连坐。
        while not stop_ev.wait(0.5):
            pass
    except KeyboardInterrupt:
        print("\n正在关闭……")
    finally:
        room.stop()
        if console is not None:
            try:
                console.shutdown()
            except Exception:
                pass
        for k in stop_keys:
            _STOP_EVENTS.pop(k, None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
