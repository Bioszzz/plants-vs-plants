# -*- coding: utf-8 -*-
"""
netclient.py —— 联机版控制台客户端（在终端里玩，没有图形界面）

用法：
    python src/netclient.py                    连本机 127.0.0.1:8091
    python src/netclient.py 1.2.3.4            连这个地址的 8091
    python src/netclient.py 1.2.3.4 8091       连指定地址 + 端口
    python src/netclient.py 1.2.3.4 8091 阿甲   顺手报个名字（战报里显示"阿甲(2号)"）
    python src/netclient.py -h                 看这段说明

    【脚本/桥接模式】供调试器或自动客户端一圈一圈地读题、答题：
    python src/netclient.py 127.0.0.1 8091 阿甲 --bridge .cache/cli-session
        连接常驻在后台，把最新状态和题目写到该目录的 state.json；当前题目里
        有 kind、text（可读版局面+问题）和 raw（服务端原始 JSON）。
    python src/netclient.py --bridge .cache/cli-session --status
        打印当前 state.json。
    python src/netclient.py --bridge .cache/cli-session --answer '种子'
        回答当前问题；数字、true/false、数组、对象按 JSON 解析，其他按字符串。
    python src/netclient.py --bridge .cache/cli-session --quit
        让桥接客户端退出。

★ 端口最容易填错：房主控制台默认的游戏端口是 **8091**，不是 8080。
  端口以房主页面上那个「游戏端口」为准。
  老用法 `python src/netserver.py 3 1`（不传端口）默认仍是 8080，这时要显式写
  `python src/netclient.py 127.0.0.1 8080`。
★ 想要图形界面请用 `python src/webui.py`（浏览器里玩）—— 这个只适合在终端里打。
"""

import argparse
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import uuid

import netproto


def _read_json(path):
    # Windows 上另一进程偶尔正读到一半，我们 rename/replace 会被弹 PermissionError；
    # 读者这边也短暂重试几次，避免把瞬时占用当成文件不存在。
    for i in range(5):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:
            time.sleep(0.01 * (i + 1))
        except (OSError, ValueError):
            return None
    return None


def _atomic_write_json(path, obj):
    """同目录临时文件 + os.replace，避免桥接另一端读到写了一半的 JSON。"""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        # Windows 不允许 replace 一个正被别的进程打开的文件（--status / 测试轮询）。
        # 短暂退避重试，读者读完就放锁了；连续占用超过 1 秒才报错。
        last = None
        for i in range(100):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as e:
                last = e
                time.sleep(0.01 + min(0.05, 0.005 * i))
        raise last
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _send_join(sock, name, token=""):
    """v0.86 join 握手；同时补发 name 兼容只认 name 的旧服务端。"""
    nm = (name or "").strip()
    msg = {"type": "join", "value": nm}
    if token:
        msg["token"] = token
    netproto.send_msg(sock, msg)
    if nm:
        netproto.send_msg(sock, {"type": "name", "value": nm})


def _start_reader(sock):
    q = queue.Queue()
    reader = netproto.Reader(sock)

    def read_loop():
        while True:
            try:
                m = reader.recv()
            except (OSError, ValueError):
                m = None
            if m is None:
                q.put({"type": "conn_lost"})
                return
            # 没带 type 的消息无法处理，按无关消息丢掉（别让主线程 KeyError）
            if not isinstance(m.get("type"), str):
                continue
            q.put(m)

    threading.Thread(target=read_loop, daemon=True).start()
    return q


def _build_parser():
    p = argparse.ArgumentParser(
        description=__doc__.strip(),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("host_pos", nargs="?", default="127.0.0.1")
    p.add_argument("port_pos", nargs="?", type=int, default=8091)
    p.add_argument("name_pos", nargs="?", default="")
    p.add_argument("--name", dest="name_opt", default="",
                   help="玩家显示名（也可用第 3 个位置参数）")
    p.add_argument("--token", default="", help="重连令牌（留空按新玩家）")
    p.add_argument("--token-file", default="", help="从文件读/写入重连令牌")
    p.add_argument("--bridge", metavar="DIR", default="",
                   help="非交互桥接模式；state.json / events.log 写到 DIR")
    p.add_argument("--answer", metavar="VALUE", default=None,
                   help="配合 --bridge：回答当前问题")
    p.add_argument("--status", action="store_true",
                   help="配合 --bridge：打印 state.json")
    p.add_argument("--quit", action="store_true",
                   help="配合 --bridge：让桥接客户端退出")
    p.add_argument("--timeout", type=float, default=5.0,
                   help="--answer / --quit 等待桥接确认的秒数（默认 5）")
    return p


def _read_token(path):
    if not path or not os.path.isfile(path):
        return ""
    try:
        return open(path, "r", encoding="utf-8").read().strip()
    except OSError:
        return ""


def _write_token(path, token):
    if not path or not token:
        return
    try:
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(token)
    except OSError:
        pass


def _parse_answer_text(raw):
    """命令行答案：能当 JSON 解析就用 JSON，否则当普通字符串（植物名）。"""
    s = (raw or "").strip()
    try:
        return json.loads(s)
    except ValueError:
        return s


def _format_cand(c):
    if not isinstance(c, dict):
        return "  - %s" % c
    bits = ["生命%s" % c.get("hp", c.get("hp_text", "?"))]
    if c.get("plant") is not None:
        bits.append("植物%s(防%s)" % (c.get("plant"), c.get("fang", "?")))
    if "hp_units" in c:
        bits.append("半命%d" % c["hp_units"])
    if "seeds" in c:
        bits.append("种子%s" % c["seeds"])
    if "water" in c:
        bits.append("水滴%s" % c["water"])
    if c.get("ally"):
        bits.append("已是队友")
    if c.get("merge"):
        bits.append("连上必触发反馈")
    if "devour" in c:
        bits.append("可噬魂=%s" % c["devour"])
    if "n" in c:
        bits.append("默认%d颗" % c["n"])
    if "died_round" in c:
        bits.append("死于第%s回合" % c["died_round"])
    return "  - %s. %s｜%s" % (
        c.get("idx", "?"), c.get("name_tag") or c.get("name", "?"),
        "｜".join(bits))


def _format_state(st, my_idx=None):
    if not isinstance(st, dict):
        return ""
    out = ["—— 第 %s 回合 ——" % st.get("round", "?")]
    for p in st.get("players") or []:
        if not isinstance(p, dict):
            continue
        tag = p.get("name_tag") or p.get("name") or ("player%s" % p.get("idx"))
        if my_idx is not None and p.get("idx") == my_idx:
            tag += " [我]"
        plant = p.get("plant")
        if isinstance(plant, dict):
            flags = []
            if plant.get("broken"):
                flags.append("破")
            if plant.get("inert"):
                flags.append("未释放")
            if plant.get("cut_gone"):
                flags.append("已消除")
            ps = "%s(防%s%s)" % (
                plant.get("name"), plant.get("fang"),
                " " + "/".join(flags) if flags else "")
        else:
            ps = "无植物"
        extra = []
        if p.get("water"):
            extra.append("水滴%s" % p["water"])
        if p.get("fire"):
            extra.append("火%s" % p["fire"])
        if p.get("super_def"):
            extra.append("超防%s" % p["super_def"])
        if p.get("immune_turns"):
            extra.append("免疫%s" % p["immune_turns"])
        out.append("  %s. %s｜生命 %s｜种子 %s｜%s%s" % (
            p.get("idx"), tag, p.get("hp_text", p.get("hp", "?")),
            p.get("seeds", "?"), ps,
            ("｜" + "、".join(extra)) if extra else ""))
    if len(st.get("teams") or []) > 1:
        out.append("  队伍：%s" % st["teams"])
    if st.get("tag_marks"):
        out.append("  标记：%s" % json.dumps(st["tag_marks"], ensure_ascii=False))
    return "\n".join(out)


def _describe_ask(m, state=None, my_idx=None):
    """给桥接 state.json 用的人可读题目；完整字段仍在 raw 里。"""
    lines = []
    if state:
        lines.append(_format_state(state, my_idx))
    kind = m.get("kind", "?")
    lines.append("【轮到你回答：%s】" % kind)
    own = m.get("own")
    if isinstance(own, dict):
        if own.get("proxy"):
            lines.append("★ %s" % own["proxy"])
        head = []
        if own.get("from") or own.get("plant"):
            head.append("来自 %s 的【%s】" % (
                own.get("from") or "你", own.get("plant") or "?"))
        for k, label in (("hp", "生命"), ("seeds", "种子"),
                         ("water", "水滴"), ("fang", "防御")):
            if k in own:
                head.append("%s%s" % (label, own[k]))
        if head:
            lines.append("  " + "｜".join(head))
        if own.get("hint"):
            lines.append("  说明：%s" % own["hint"])

    if kind == "plant":
        lines.append("可选植物：")
        for item in m.get("catalog") or []:
            lines.append("  - %s" % (item.get("line") if isinstance(item, dict) else item))
    elif kind == "release":
        lines.append("  要释放【%s】吗？答 true/y 或 false/n" % m.get("plant", "?"))
    elif kind == "target":
        if m.get("shot"):
            lines.append("  连击第 %s/%s 发" % (m.get("shot"), m.get("shots")))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "targets":
        lines.append("  要选 %s 个不同目标%s" % (
            m.get("count", "?"), "（可全选，也可空目标）" if m.get("default_all") else ""))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "burst_split":
        lines.append("  连击共 %s 发；答案格式 [[玩家编号, 发数], ...]，合计必须等于发数"
                     % m.get("shots", "?"))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "charge":
        lines.append("  充能：输入要消耗的种子数（现有 %s 颗；0 = 不充能）"
                     % (own or {}).get("seeds", "?"))
    elif kind == "water_hp":
        lines.append("  用 1 个水滴抵掉【%s】的半条命代价吗？答 true/false"
                     % m.get("plant", "?"))
    elif kind == "water_def":
        lines.append("  花几个水滴加固？1 个水滴 = +1 防御（现有 %s，当前防 %s）"
                     % ((own or {}).get("water", "?"), (own or {}).get("fang", "?")))
    elif kind in ("splash", "flash"):
        tgt = m.get("target") or {}
        lines.append("  目标：%s%s" % (
            tgt.get("name_tag") or tgt.get("name", "?"),
            "（闪电链）" if kind == "flash" else "（溅射）"))
        for c in m.get("sides") or []:
            lines.append(_format_cand(c))
    elif kind == "cut_target":
        lines.append("  要消除谁？（回车 = 不切、保留防御）")
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "cut_mode":
        tgt = m.get("target") or {}
        lines.append("  目标 %s 的【%s】；答 single 或 all" % (
            tgt.get("name_tag") or tgt.get("name", "?"), tgt.get("plant", "?")))
        for s in m.get("same") or []:
            lines.append(_format_cand(s))
    elif kind == "cut_half":
        lines.append("  切一半(true) 还是全切(false)？")
        for c in m.get("targets") or []:
            lines.append(_format_cand(c))
    elif kind == "cut_help":
        lines.append("  要帮谁免疫？编号列表，空列表 = 不帮")
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "absorb":
        lines.append("  勾取/聚电：pick_count=%s group_by=%s none=%s" % (
            m.get("pick_count", 0), m.get("group_by", ""), m.get("none_label", "不勾")))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "cat_split":
        lines.append("  猫尾草 %s 发；答案 [左发数, 右发数]" % m.get("shots", "?"))
        lines.append("  左：" + _format_cand(m.get("left") or {}).strip())
        lines.append("  右：" + _format_cand(m.get("right") or {}).strip())
    elif kind == "friend":
        lines.append("  队友连接；答案 {\"target\": 编号或null, \"gate\": 编号或null}")
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
        if m.get("gates"):
            lines.append("  猪笼草候选：" + "、".join(
                "%s(%s)" % (g.get("name_tag") or g.get("idx"), g.get("idx"))
                for g in m["gates"]))
    elif kind == "seed_heir":
        lines.append("  种子瓜分，共 %s 颗；答案 [[编号, 颗数], ...]，合计必须等于总数"
                     % m.get("total", "?"))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "revive":
        lines.append("  加血: {\"mode\":\"heal\"}；复活: {\"mode\":\"revive\",\"target\":编号}；"
                     "自身加血 %s" % m.get("heal", "?"))
        for c in m.get("cands") or []:
            lines.append(_format_cand(c))
    elif kind == "law_pick":
        lines.append("  [法则审判] 二选一：\"double\"（种子×2，现有 %s → %s）"
                     " 或 \"grow\"（现在 +%s、下局结束回合再 +%s）"
                     % (m.get("seeds", 0), (m.get("seeds") or 0) * 2,
                        m.get("gain", 2), m.get("gain", 2)))
    else:
        lines.append("  未知题型，请直接根据 raw 提交答案：")
        lines.append("  " + json.dumps(m, ensure_ascii=False))
    return "\n".join(lines)


def _control_command(bridge_dir, cmd, value=None, timeout=5.0):
    os.makedirs(bridge_dir, exist_ok=True)
    cid = uuid.uuid4().hex
    obj = {"id": cid, "cmd": cmd}
    if cmd == "answer":
        obj["value"] = value
    _atomic_write_json(os.path.join(bridge_dir, "cmd.json"), obj)
    ack_path = os.path.join(bridge_dir, "ack.json")
    deadline = time.time() + max(0.1, timeout)
    while time.time() < deadline:
        ack = _read_json(ack_path)
        if isinstance(ack, dict) and ack.get("id") == cid:
            print(json.dumps(ack, ensure_ascii=False))
            return 0 if ack.get("ok") else 1
        time.sleep(0.05)
    print(json.dumps({"id": cid, "ok": False,
                      "err": "桥接客户端未响应（--bridge 进程是否在跑？）"},
                     ensure_ascii=False))
    return 1


def run_interactive(ip, port, name, token="", token_file=""):
    sock = socket.create_connection((ip, port))
    _send_join(sock, name, token)
    print("已连接 %s:%d，等待其他玩家……" % (ip, port))
    q = _start_reader(sock)
    try:
        while True:
            m = q.get()
            t = m["type"]
            if t == "hello":
                if m.get("token"):
                    _write_token(token_file, m["token"])
                print("你是 player%d（共 %d 人）" % (m["idx"], m["total"]))
            elif t == "msg":
                print(m["text"])
            elif t == "ask":
                handle_ask(sock, m)
            elif t == "wait":
                print(m.get("text", "等待其他玩家……"))
            elif t == "end":
                print("*** %s ***" % m["text"])
                break
            elif t == "conn_lost":
                print("与服务端的连接断开")
                break
    finally:
        sock.close()


def run_bridge(ip, port, name, token, bridge_dir):
    os.makedirs(bridge_dir, exist_ok=True)
    state_path = os.path.join(bridge_dir, "state.json")
    events_path = os.path.join(bridge_dir, "events.log")
    cmd_path = os.path.join(bridge_dir, "cmd.json")
    ack_path = os.path.join(bridge_dir, "ack.json")
    token_path = os.path.join(bridge_dir, "token.txt")
    if not token:
        token = _read_token(token_path)

    st = {
        "ok": True, "pid": os.getpid(),
        "host": ip, "port": port, "name": (name or "").strip(),
        "connected": False, "ended": False, "error": "",
        "idx": None, "total": None, "token": token or "",
        "state": None, "ask": None, "waiting": "",
        "result": "", "messages": [], "updated": time.time(),
    }

    def save():
        st["updated"] = time.time()
        _atomic_write_json(state_path, st)

    def log(text):
        if not text:
            return
        line = "%s %s" % (time.strftime("%H:%M:%S"), str(text))
        st["messages"].append(line)
        if len(st["messages"]) > 400:
            del st["messages"][:-400]
        try:
            with open(events_path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def ack(cid, ok, err="", **extra):
        obj = {"id": cid, "ok": ok, "err": err}
        obj.update(extra)
        _atomic_write_json(ack_path, obj)

    save()
    try:
        sock = socket.create_connection((ip, port), timeout=5.0)
        sock.settimeout(None)
    except OSError as e:
        st["ok"] = False
        st["error"] = "连接失败：%s" % e
        log(st["error"])
        save()
        print(json.dumps({"ok": False, "err": st["error"]}, ensure_ascii=False))
        return 1
    try:
        _send_join(sock, name, token)
    except OSError as e:
        sock.close()
        st["ok"] = False
        st["error"] = "发送 join 失败：%s" % e
        log(st["error"])
        save()
        print(json.dumps({"ok": False, "err": st["error"]}, ensure_ascii=False))
        return 1

    st["connected"] = True
    log("已连接 %s:%d，等待其他玩家……" % (ip, port))
    save()
    q = _start_reader(sock)
    ask_seq = 0
    quit_requested = False

    def handle_control():
        nonlocal quit_requested
        if not os.path.isfile(cmd_path):
            return
        cmd = _read_json(cmd_path)
        try:
            os.remove(cmd_path)
        except OSError:
            pass
        if not isinstance(cmd, dict):
            return
        cid, c = cmd.get("id"), cmd.get("cmd")
        if c == "answer":
            if st.get("ask") is None:
                log("控制：当前没有待回答的问题")
                save()
                ack(cid, False, "当前没有待回答的问题")
                return
            v = cmd.get("value")
            try:
                netproto.send_msg(sock, {"type": "answer", "value": v})
            except OSError as e:
                st["connected"] = False
                st["error"] = "发送答案失败：%s" % e
                log(st["error"])
                save()
                ack(cid, False, st["error"])
                quit_requested = True
                return
            akind = st["ask"].get("kind")
            aid = st["ask"].get("id")
            st["ask"] = None
            st["waiting"] = "已提交，等待其他玩家……"
            log("已提交答案（题 #%s %s）：%s" % (
                aid, akind, json.dumps(v, ensure_ascii=False)))
            save()
            ack(cid, True, "", ask_id=aid)
        elif c == "quit":
            log("控制：退出")
            st["closed"] = True
            quit_requested = True
            save()
            ack(cid, True, "")
        elif c == "status":
            ack(cid, True, "", pid=os.getpid())
        else:
            ack(cid, False, "未知命令：%s" % c)

    try:
        while not quit_requested:
            handle_control()
            if quit_requested:
                break
            try:
                m = q.get(timeout=0.05)
            except queue.Empty:
                continue
            t = m["type"]
            if t == "hello":
                st["idx"] = m.get("idx")
                st["total"] = m.get("total")
                if m.get("token"):
                    st["token"] = m["token"]
                    _write_token(token_path, m["token"])
                log("你是 player%s（共 %s 人）" % (st["idx"], st["total"]))
                save()
            elif t == "msg":
                if m.get("state") is not None:
                    st["state"] = m["state"]
                text = m.get("text") or ""
                if text:
                    log(text)
                save()
            elif t == "ask":
                ask_seq += 1
                st["waiting"] = ""
                st["ask"] = {
                    "id": ask_seq, "kind": m.get("kind"),
                    "text": _describe_ask(m, st.get("state"), st.get("idx")),
                    "raw": m,
                }
                log("【轮到你】%s（题 #%d）" % (m.get("kind"), ask_seq))
                save()
            elif t == "wait":
                st["ask"] = None
                st["waiting"] = m.get("text", "等待其他玩家……")
                log(st["waiting"])
                save()
            elif t == "end":
                st["ended"] = True
                st["ask"] = None
                st["waiting"] = ""
                st["result"] = m.get("text", "")
                st["state"] = m.get("state", st.get("state"))
                log("*** %s ***" % st["result"])
                save()
                break
            elif t == "conn_lost":
                st["connected"] = False
                st["error"] = "与服务端的连接断开"
                st["ask"] = None
                log(st["error"])
                save()
                break
    except KeyboardInterrupt:
        st["error"] = "用户中断"
        log("已中断")
        save()
    finally:
        try:
            sock.close()
        except OSError:
            pass
        st["connected"] = False
        if quit_requested:
            st["waiting"] = "客户端已退出"
        save()
    return 0 if (st.get("ended") or quit_requested) and not st.get("error") else 1


def main():
    parser = _build_parser()
    args = parser.parse_args()
    ip = args.host_pos
    port = args.port_pos
    name = args.name_opt or args.name_pos
    token = args.token or _read_token(args.token_file)

    if args.bridge:
        if args.status:
            st = _read_json(os.path.join(args.bridge, "state.json"))
            if st is None:
                print(json.dumps({"ok": False, "err": "找不到 state.json"},
                                 ensure_ascii=False))
                return 1
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        if args.answer is not None:
            return _control_command(args.bridge, "answer",
                                    _parse_answer_text(args.answer), args.timeout)
        if args.quit:
            return _control_command(args.bridge, "quit", None, args.timeout)
        return run_bridge(ip, port, name, token, args.bridge)

    if args.answer is not None or args.status or args.quit:
        parser.error("--answer / --status / --quit 需要同时指定 --bridge DIR")
    return run_interactive(ip, port, name, token, args.token_file)


def send_answer(sock, value):
    netproto.send_msg(sock, {"type": "answer", "value": value})
    print("（已提交，等待其他玩家……）")


# 【v0.72】题头 —— 用户 2026-10-27："光从这张图里，玩家没有足够的信息知道
#   现在自己是在为哪个植物做攻击选择；你应该报告这是来源于 xx 的 xx 植物的 xx 行为"。
#   ★ 与网页端 app.js 的 qfrom()/qproxy() 同一口径：own.from = 那株植物的主人，
#     own.plant = 植物名，own.proxy = "若是替别人答的"那句说明。
_QFROM_KINDS = ("target", "targets", "burst_split", "charge", "absorb", "flash",
                # 【v0.72】勾取者的"代答"扩到全部轮询 —— 这些题的 own 里
                # 也带着"你勾取的 X 的【Y】：…"，命令行端同样要印出来。
                "cut_target", "cut_mode", "cut_half", "cut_help",
                "cat_split", "friend", "revive", "law_pick")


def _print_qfrom(m, own):
    if m.get("kind") not in _QFROM_KINDS:
        return
    plant = own.get("plant")
    if plant:
        frm = own.get("from")
        print("—— %s【%s】——" % ("来自 %s 的" % frm if frm else "你的", plant))
    if own.get("proxy"):
        print("★ " + own["proxy"])


def handle_ask(sock, m):
    kind = m["kind"]
    if kind == "plant":
        own = m["own"]
        print("【轮到你出牌】生命%s条命｜种子%d" % (own["hp"], own["seeds"]))
        for item in m["catalog"]:
            print("  " + item["line"])
        send_answer(sock, input("要出的植物名：").strip())
    elif kind == "release":
        v = input("要释放【%s】吗？(y/n)：" % m["plant"]).strip().lower()
        send_answer(sock, v in ("y", "yes", "1", "是"))
    elif kind == "target":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.9】连击逐发分配：写清"第几发"
        shot, shots = m.get("shot", 0), m.get("shots", 0)
        if shot:
            print("连击第 %d/%d 发 —— 这一发给谁（可重复选同一人）；可选："
                  % (shot, shots))
        else:
            print("可选目标：")
        for c in m["cands"]:
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        try:
            v = int(input("目标序号(输入玩家编号)：").strip())
        except ValueError:
            v = -1
        send_answer(sock, v)
    elif kind == "targets":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.8】散连击：一次选 count 个不同的人
        # 【v0.77.1】群攻（default_all）：默认全选、可逐个取消，**也可以一个都不选** ——
        #   直接回车 = 空目标（这一击不打人；它别的效果照常结算）。
        n = m["count"]
        group = bool(m.get("default_all"))
        if group:
            print("群攻：候选 %d 人（默认全选）。输入要打的人；直接回车 = 空目标" % n)
        else:
            print("散连击：请选出 %d 个不同的目标（每人挨 1 击）" % n)
        for c in m["cands"]:
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        while True:
            if group:
                s = input("输入玩家编号（空格或逗号隔开；回车=空目标）：").strip()
                if not s:
                    v = []
                    break
            else:
                s = input("输入 %d 个玩家编号，空格或逗号隔开：" % n).strip()
            parts = [x for x in s.replace(",", " ").replace("，", " ").split() if x]
            lo, hi = (1, n) if group else (n, n)
            if lo <= len(parts) <= hi and all(x.lstrip("-").isdigit() for x in parts):
                v = [int(x) for x in parts]
                if len(set(v)) == len(v):
                    break
                print("不能选同一个人两次。")
            else:
                print("要输入 1~%d 个不同的数字编号。" % n if group
                      else "要正好输入 %d 个数字编号。" % n)
        send_answer(sock, v)
    elif kind == "burst_split":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.44】连击发数分配：一次把 shots 发分给各目标
        shots = m.get("shots", 1)
        cands = m.get("cands", [])
        print("【%s】连击 %d 发 —— 请分配每发打谁（可全压一人、可分散）"
              % (m.get("plant", "连击"), shots))
        for c in cands:
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        while True:
            s = input("按上面顺序输入每个目标的发数（%d 个数字，空格分隔，合计=%d）："
                      % (len(cands), shots)).strip()
            parts = [x for x in s.replace(",", " ").replace("，", " ").split() if x]
            if len(parts) != len(cands) or not all(x.isdigit() for x in parts):
                print("要给【每个】目标各填一个非负整数发数。")
                continue
            counts = [int(x) for x in parts]
            if sum(counts) != shots:
                print("合计必须是 %d 发，你填的是 %d 发。" % (shots, sum(counts)))
                continue
            v = [[cands[i]["idx"], counts[i]] for i in range(len(cands)) if counts[i] > 0]
            break
        send_answer(sock, v)
    elif kind == "charge":
        # 【v0.70】own.proxy 非空 = 这一株是别人[勾取]给我的，由我代答
        own = m["own"]
        _print_qfrom(m, own)
        try:
            v = int(input("充能：输入要消耗的种子数（现有%d颗，溢出视为没有充能）："
                          % m["own"]["seeds"]).strip())
        except ValueError:
            v = -1
        send_answer(sock, v)
    elif kind == "water_hp":
        # 【v0.10】用 1 个水滴抵掉喷菇的半条命代价
        s = input("用 1 个水滴抵掉【%s】的半条命代价吗？（现有水滴%d，生命%s）(y/n)："
                  % (m["plant"], m["own"]["water"], m["own"]["hp"])).strip().lower()
        send_answer(sock, s in ("y", "yes", "1", "是"))
    elif kind == "water_def":
        # 【v0.10】花 x 个水滴 → 防御 +x（1:1）
        try:
            v = int(input("水滴加固：1个水滴=+1防御（现有%d，当前防%d），花几个："
                          % (m["own"]["water"], m["own"]["fang"])).strip())
        except ValueError:
            v = 0
        send_answer(sock, v)
    elif kind == "splash":
        # 【v0.27 补漏】溅射声明：向两侧分别勾选（可都不勾）。
        #   ★ 这个分支 v0.27 加 kind 时漏了本文件 —— 当时溅射随即被隐藏
        #     （41/51 的 splash=0），所以从没暴露；刀叶类落地时一并补齐。
        who = (m.get("target") or {}).get("name_tag") or (m.get("target") or {}).get("name", "目标")
        print("若对 %s 造成伤害 → 要向两侧溅射吗？（每侧0.5条命·暴2，可都不勾）" % who)
        sides = m.get("sides", [])
        for i, s in enumerate(sides, 1):
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (i, (s.get("name_tag") or s["name"]), s["hp"], s["plant"], s["fang"]))
        s = input("要溅射的序号（空格隔开，回车=都不溅）：").strip()
        parts = [x for x in s.replace(",", " ").replace("，", " ").split() if x]
        v = [sides[int(x) - 1]["idx"] for x in parts
             if x.isdigit() and 1 <= int(x) <= len(sides)]
        send_answer(sock, v)
    # ---- 【v0.32】刀叶类的三个口 ----
    elif kind == "cut_target":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        print("刀类：要消除谁？（%s）" % (own.get("hint", "")))
        for c in m["cands"]:
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        # 【v0.44】空输入 = 不切任何人（保留防御）
        s = input("要消除的玩家编号（回车=不切、保留防御）：").strip()
        try:
            v = int(s) if s else None
        except ValueError:
            v = None
        send_answer(sock, v)
    elif kind == "cut_mode":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        tgt = m.get("target") or {}
        same = m.get("same", [])
        print("连切：%s 的【%s】—— 场上同名卡共 %d 株："
              % (tgt.get("name_tag") or tgt.get("name", "?"), tgt.get("plant", "?"), len(same)))
        for i, s in enumerate(same, 1):
            print("  %d. %s 的【%s】" % (i, (s.get("name_tag") or s["name"]), s["plant"]))
        v = input("1=只切这一株；2=全切同名卡：").strip()
        send_answer(sock, "all" if v == "2" else "single")
    elif kind == "cut_half":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        names = "、".join("%s 的【%s】" % ((t.get("name_tag") or t["name"]), t["plant"])
                         for t in m.get("targets", []))
        v = input("对 %s 要『切一半』还是『全切』？（y=切一半 / n=全切）："
                  % names).strip().lower()
        send_answer(sock, v == "y")
    elif kind == "cut_help":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        print("【%s】要帮谁免疫该植物的负面效果？（可多选，含自己；不选=直接回车）"
              % m.get("plant", "刀叶类"))
        for c in m.get("cands", []):
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        s = input("要帮的玩家编号（空格/逗号分隔）：").strip()
        v = []
        if s:
            for x in s.replace(",", " ").split():
                if x.isdigit():
                    v.append(int(x))
        send_answer(sock, v)
    # ---- 【v0.38】电系：勾人 ／ 【v0.57】103 牛角菱：勾取 ----
    elif kind == "absorb":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.62】勾取的约束（恰好 pick_count 株、且同名）由服务端发下来；
        #   旧版这里自由多选 → 交上去判非法 → 服务端回"输入无效"重发原题 → 卡死。
        need = int(m.get("pick_count") or 0)
        gby = m.get("group_by")
        # ★【v0.67】"不勾"叫什么由服务端给（none_label），别在客户端复述规则 ——
        #   网页端一直读这个字段，命令行走自己的固定文案，两端口径会分岔。
        none_hint = m.get("none_label") or "不勾"
        if need:
            print("勾取：%s 选中 %d 株【同名】植物（%s）"
                  % (m.get("plant", ""), need, none_hint))
            print("  ★ %s" % (m.get("own") or {}).get("hint", ""))
        else:
            # 【v0.70】57 的这个动作从此叫【聚电】（与牛角菱的[勾取]分开）；
            #   own.proxy 非空 = 这一株是别人勾给我的，由我代答
            _px = (m.get("own") or {}).get("proxy") or ""
            if _px:
                print("★ " + _px)
            print("聚电：%s 要聚电谁？（%s；%s）"
                  % (m.get("plant", "聚电蓝莓"), (m.get("own") or {}).get("hint", ""),
                     none_hint))
        for c in m["cands"]:
            print("  %d. %s｜生命%s｜场上：%s(防%d)"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"], c["fang"]))
        by_idx = {c["idx"]: c for c in m["cands"]}
        while True:
            s = input("要聚电的玩家编号（空格/逗号分隔）：").strip()
            v = []
            if s:
                for x in s.replace(",", " ").split():
                    if x.isdigit():
                        v.append(int(x))
            if not v:
                break
            bad = [x for x in v if x not in by_idx]
            if bad:
                print("  编号不存在：%s" % "、".join(str(x) for x in bad))
                continue
            if need:
                names = {by_idx[x].get(gby or "plant") for x in v}
                if len(v) != need or len(names) != 1:
                    print("  勾取必须恰好 %d 株【同名】植物（现在 %d 株、%d 种），重新输入"
                          % (need, len(v), len(names)))
                    continue
            break
        send_answer(sock, v)
    elif kind == "flash":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.67 修】payload 的键是 **sides**（和 splash 同一套"两侧"语义），
        #   这里原来读的是 "cands" —— 和 app.js 的 renderFlash 是同一个 bug。
        #   v0.66 只修了网页端，命令行端漏掉了：sides 恒为空 → 一道选项都不打印，
        #   玩家只能直接回车（不弹），闪电链永远打不出来。
        tgt = m.get("target") or {}
        print("闪电一击：对 %s 造成伤害后 → 闪电链向哪一侧弹出？（不弹=直接回车）"
              % (tgt.get("name_tag") or tgt.get("name", "目标")))
        sides = m.get("sides") or []
        if not sides:
            print("  （场上没有可弹的两侧目标 —— 这一发不会有闪电链）")
        for i, c in enumerate(sides, 1):
            print("  %s %d. %s｜生命%s｜场上：%s(防%d)"
                  % (("[前一侧]" if i == 1 else "[后一侧]") if len(sides) > 1
                     else "[唯一一侧]",
                     c["idx"], c.get("name_tag") or c["name"], c["hp"],
                     c["plant"], c["fang"]))
        s = input("要弹向的玩家编号：").strip()
        try:
            v = int(s) if s else None
        except ValueError:
            v = None
        send_answer(sock, v)
    elif kind == "cat_split":
        # 【v0.39】猫尾草：连击 shots 发分配到左右两侧 → 答案 [左发数, 右发数]
        own = m.get("own") or {}
        _print_qfrom(m, own)
        shots = m.get("shots", 1)
        left = m.get("left") or {}
        right = m.get("right") or {}
        print("猫尾草：连击 %d 发 → 左右两侧分配各打几发" % shots)
        print("  左：%s｜生命%s｜场上：%s(防%d)"
              % (left.get("name_tag") or left.get("name", "?"), left.get("hp", "?"),
                 left.get("plant", "?"), left.get("fang", "?")))
        print("  右：%s｜生命%s｜场上：%s(防%d)"
              % (right.get("name_tag") or right.get("name", "?"), right.get("hp", "?"),
                 right.get("plant", "?"), right.get("fang", "?")))
        s = input("左侧打几发（0~%d，右侧自动补足；0=全打右侧，回车=全打左侧）："
                  % shots).strip()
        lc = int(s) if s.isdigit() and 0 <= int(s) <= shots else shots
        send_answer(sock, [lc, shots - lc])
    elif kind == "friend":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.45】队友连接（107 番茄）：答案 = {"target":.., "gate":..}
        #   ★ 每加一种决策类型，这里必须跟着加一条 —— 漏了就会回 None →
        #     服务端判非法 → 原问题重发 → 死循环（v0.27 溅射踩过这个坑）。
        #   ★★【v0.61】"是否改触发[反馈逻辑]"已删 —— 反馈是强制的，不用问。
        cands = m.get("cands", [])
        gates = m.get("gates", [])
        print("队友连接：%s" % ((m.get("own") or {}).get("hint", "")))
        for c in cands:
            print("  %d. %s｜生命%s｜场上：%s(防%d)%s%s"
                  % (c["idx"], c.get("name_tag") or c["name"], c["hp"], c["plant"],
                     c["fang"], "（已是队友）" if c.get("ally") else "",
                     "　⚠连上必触发[反馈逻辑]" if c.get("merge") else ""))
        s = input("要连接的玩家编号（回车=空目标：不连人、也不加防）：").strip()
        try:
            t = int(s) if s else None
        except ValueError:
            t = None
        if t is None and not m.get("allow_empty", True):
            t = cands[0]["idx"] if cands else None   # 被猪笼草逼着、不能空目标
        g = None
        if gates:
            g = gates[0]["idx"]
            if len(gates) > 1:
                for i, x in enumerate(gates, 1):
                    print("  %d. 猪笼草：%s" % (i, x.get("name_tag") or x["idx"]))
                s2 = input("若猪笼草生效，偏移到哪一株的编号（回车=第一株）：").strip()
                try:
                    g = int(s2) if s2 else g
                except ValueError:
                    pass
        send_answer(sock, {"target": t, "gate": g})
    elif kind == "seed_heir":
        # 【v0.48】死亡时的种子瓜分：答案 = [[编号, 颗数], ...]，合计必须 = total。
        #   ★ 默认值就是引擎算好的平均方案，直接回车即接受。
        total = m.get("total", 0)
        cands = m.get("cands", [])
        dflt = {x["idx"]: x["n"] for x in (m.get("defaults") or [])}
        print("种子瓜分：你留下 %d 颗种子 —— 默认这样分（合计必须 = %d）："
              % (total, total))
        for c in cands:
            print("  %d. %s +%d 颗"
                  % (c["idx"], c.get("name_tag") or c["name"],
                     dflt.get(c["idx"], 0)))
        s = input("直接回车 = 接受默认；输入 y = 逐项修改：").strip().lower()
        pairs = [[c["idx"], dflt.get(c["idx"], 0)] for c in cands]
        if s in ("y", "yes", "1", "是"):
            pairs, left = [], total
            for c in cands:
                raw = input("  %d. %s 分几颗？（默认 %d，还剩 %d）："
                            % (c["idx"], c.get("name_tag") or c["name"],
                               dflt.get(c["idx"], 0), left)).strip()
                try:
                    k = int(raw) if raw else dflt.get(c["idx"], 0)
                except ValueError:
                    k = dflt.get(c["idx"], 0)
                k = max(0, min(k, left))
                pairs.append([c["idx"], k])
                left -= k
            if pairs and left > 0:
                pairs[-1][1] += left          # 没分完的都给最后一个
        send_answer(sock, pairs)
    elif kind == "revive":
        own = m.get("own") or {}
        _print_qfrom(m, own)
        # 【v0.51】161 生命之花：加血 / 复活二选一。
        #   答案 = {"mode": "heal"} 或 {"mode": "revive", "target": 编号}。
        #   ★ 又一种新决策类型 —— 这里漏写就会回 None → 判非法 → 原题重发 → 死循环。
        cands = m.get("cands", [])
        print("【%s】二选一（只能选一个）：" % m.get("plant", "生命之花"))
        print("  1. 自己 +%s 条命" % m.get("heal", "?"))
        for i, c in enumerate(cands, 2):
            print("  %d. 复活 %s｜恢复%s条命 · 取回%d颗种（死于%d回合）"
                  % (i, c.get("name_tag") or c.get("name", "?"), c.get("hp", "?"),
                     c.get("seeds", 0), c.get("died_round", 0)))
        s = input("选 1 = 加血；选 2~%d = 复活对应的人（回车 = 加血）："
                  % (len(cands) + 1)).strip()
        if s.isdigit() and 2 <= int(s) <= len(cands) + 1:
            send_answer({"mode": "revive", "target": cands[int(s) - 2]["idx"]})
        else:
            send_answer({"mode": "heal", "target": None})
    elif kind == "law_pick":
        # 【未发版】98 酒稞草：[法则审判] 二选一 → "double" / "grow"
        own = m.get("own") or {}
        _print_qfrom(m, own)
        s = m.get("seeds", 0)
        g = m.get("gain", 2)
        print("【%s】[法则审判] 二选一（现有 %s 颗种子）：" % (m.get("plant", "酒稞草"), s))
        print("  1. 所拥有种子数×2 → %s 颗" % (s * 2))
        print("  2. +%s 颗种子（下局结束回合再 +%s 颗）" % (g, g))
        sel = input("选 1 = 种子×2；选 2 = +2（回车 = 种子×2）：").strip()
        send_answer("grow" if sel == "2" else "double")
    else:
        # 新增题型忘了补分支时的兜底：不能让服务端一直等一个永远不发的答案。
        print("【未知的决策类型：%s】" % kind)
        print(json.dumps(m, ensure_ascii=False, indent=2))
        raw = input("请输入 JSON 答案（直接回车 = null）：").strip()
        try:
            v = json.loads(raw) if raw else None
        except ValueError as e:
            print("JSON 解析失败：%s" % e)
            v = None
        send_answer(sock, v)


if __name__ == "__main__":
    sys.exit(main())
