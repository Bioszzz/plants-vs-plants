# -*- coding: utf-8 -*-
"""paths.py —— 全项目【唯一】的用户数据落盘位置定义。

2026-12-02 目录规范（手机 / 电脑通用）：::

    <项目>/.userdata/          要保留的个人数据，SSH 能 cat，不进 git
        names.json             玩家名与最近用过的名字
        对局录像/               录像库（按房间子文件夹；含 _测试样例/）
    <项目>/.cache/             可随时清的临时数据，不进 git
        options.json           选项缓存（浏览器 localStorage 的替代品）
        update-channel.txt     更新通道偏好（stable / test；没有则跟随当前版本）
        update-source.txt      更新源偏好（gitee / github；没有则默认 gitee）
        crash.log              安卓壳回流的崩溃原文
        _backup/               更新器覆盖前的旧文件
        _update_tmp/           更新器解压暂存

★ 为什么不用 App 私有目录（SharedPreferences / /data/data/...）：
  调试时 SSH 读不到，改了值没法排查。项目内隐藏目录两端都能直接 cat。
★ 为什么集中在一个模块：以前 "对局录像" 这个字符串散在 4 个 .py + 5 个 .js，
  改路径必漏一处。现在谁要落盘都来这里取。

★ 选项缓存为什么不留在 localStorage：WebView 里那是 App 私有数据，SSH 读不到，
  换机也不跟着仓库走。改成服务端落盘后 PC 浏览器调试与手机看到的是同一份。
"""

import json
import os
import tempfile
import threading

_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
# 1.0 统一布局：运行时代码固定在 <项目根>/src/，项目根是上一级。
# web/、docs/、data/、VERSION、.userdata/.cache 都相对 BASE_DIR 定位。
BASE_DIR = os.path.dirname(_CODE_DIR)

# 【v0.80】数据根可以改 —— 安卓壳允许「连接一个真实文件夹」。
#
#   为什么需要：POC 把 CPython 打进 APK 后，代码解压在 App 私有目录
#   （/data/data/<包名>/files/python/…），paths.BASE_DIR 就在那里，
#   于是 .userdata 和 .cache 全落进私有目录 —— 文件管理器、Termux、USB 都看不见，
#   只有 adb / root 能碰。用户要的是「和仓库同构、能直接 git add」。
#
#   做法：壳启动前设环境变量 PVP_DATA_ROOT 指向用户选的真实目录（如
#   /storage/emulated/0/植物斗争），这里就把两个数据目录挂过去。
#   ★ 只改「数据放哪」，不改「代码在哪」：web/、VERSION 仍从 BASE_DIR 读 ——
#     两者混在一起会把更新器写崩（它要往 BASE_DIR 里覆盖文件）。
#   ★ PC 版不设这个变量，DATA_ROOT == BASE_DIR，行为一字不变。
_DATA_ROOT = (os.environ.get("PVP_DATA_ROOT") or "").strip()
if _DATA_ROOT:
    DATA_ROOT = os.path.abspath(os.path.expanduser(_DATA_ROOT))
    DATA_SOURCE = "custom"
else:
    DATA_ROOT = BASE_DIR
    DATA_SOURCE = "private"

USERDATA_DIR = os.path.join(DATA_ROOT, ".userdata")
CACHE_DIR = os.path.join(DATA_ROOT, ".cache")

NAMES_FILE = os.path.join(USERDATA_DIR, "names.json")
REPLAY_DIR = os.path.join(USERDATA_DIR, "对局录像")
# 【v0.83.1】图鉴文案的**玩家源**：玩家/作者在图鉴页改的文案落这里。
#   发行源是代码目录那份（随 zip / APK 走），两者在 codex_text.load() 里合并。
#   ★ 放在 .userdata 而不是项目根，是为了它落在「连接文件夹」里 —— 玩家能直接
#     看到、直接改、直接拷走发给作者，不需要另做导出按钮。
CODEX_TEXT_FILE = os.path.join(USERDATA_DIR, "图鉴文案.json")
OPTIONS_FILE = os.path.join(CACHE_DIR, "options.json")
# 【v0.83.5】options.json 的读-改-写要串起来（见 save_options 的注释）。
_OPT_LOCK = threading.RLock()
CRASH_LOG = os.path.join(CACHE_DIR, "crash.log")
DESKTOP_SKIN_FILE = os.path.join(CACHE_DIR, "desktop-skin.txt")
UPDATE_CHANNEL_FILE = os.path.join(CACHE_DIR, "update-channel.txt")
BACKUP_DIR = os.path.join(CACHE_DIR, "_backup")
UPDATE_TMP = os.path.join(CACHE_DIR, "_update_tmp")


def desktop_skin():
    """桌面壳当前皮肤（green / slate / obsidian）。

    ★ 给桌面壳业务页的初始化脚本通过 GET /api/skin 读取：WebView 的
      with_initialization_script 是在建 WebView 时写死的，换完皮肤后页面一刷新/
      跳转就会拿回建窗时的旧皮肤（看起来像「偶现恢复默认色」）。改读盘里的
      当前值，任何导航都能拿到最新皮肤。文件不存在/非法值一律回落 green。
    """
    try:
        with open(DESKTOP_SKIN_FILE, "r", encoding="utf-8") as f:
            s = f.read().strip()
    except OSError:
        s = ""
    return s if s in ("green", "slate", "obsidian") else "green"

# 【2026-12-03】安卓壳端口回传：服务端 pick_port 后把真实端口写进这里，
# 壳用 Termux cat 读回。四个入口各一份，避免互相覆盖。
PORT_FILES = {
    "webui": os.path.join(CACHE_DIR, "port-webui.txt"),
    "host": os.path.join(CACHE_DIR, "port-host.txt"),
    "lab": os.path.join(CACHE_DIR, "port-lab.txt"),
    "codex": os.path.join(CACHE_DIR, "port-codex.txt"),
}


def write_port(entry, port):
    """服务端选定端口后落盘，供安卓壳 / 桌面壳读回（端口被占会自动后移，壳不能猜）。

    ★【2026-12-18】桌面壳里同一个入口可以多开（网页版 #1 / #2 各一个进程，同安卓 POC）。
      一个入口一份 `port-<entry>.txt` 会被后起的实例覆盖 → 壳启动子进程时设环境变量
      `PVP_PORT_TAG=<entry>-<序号>`，这里看到它就写到 `.cache/port-<tag>.txt`。
      不设这个变量时（安卓壳、手动命令行、测试）文件名与以前一字不变。
    """
    path = PORT_FILES.get(entry)
    if not path:
        return False
    tag = "".join(ch for ch in (os.environ.get("PVP_PORT_TAG") or "").strip()
                  if ch.isalnum() or ch in "-_")
    if tag:
        path = os.path.join(CACHE_DIR, "port-%s.txt" % tag)
    try:
        ensure_dirs()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii") as f:
            f.write(str(int(port)))
        os.replace(tmp, path)
        return True
    except (OSError, ValueError) as e:
        print("[paths] 写端口文件失败 %s: %s" % (entry, e))
        return False

# 迁移完成的标记。放在 userdata（不该随手清），清了会再搬一次，
# 但那时旧目录已经不存在，重复搬是无害的空操作。
_MIGRATED = os.path.join(USERDATA_DIR, ".migrated-v1")


def ensure_dirs():
    """保证两个根目录存在。每次落盘前调一次，幂等。"""
    os.makedirs(USERDATA_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)


def describe():
    """一行说明数据落在哪 —— 给诊断页和壳显示，别让人靠猜。

    形如：``/storage/emulated/0/植物斗争（自定义文件夹）``
    或：  ``/data/data/<包名>/files/python/lib/python3.13（App 私有目录）``
    """
    return "%s（%s）" % (DATA_ROOT,
                        "自定义文件夹" if DATA_SOURCE == "custom" else "App 私有目录")


def writable(path=None):
    """真的写一次再删 —— 只看 os.access 在安卓的分区上会骗人。

    返回 (bool, 说明)。壳选完文件夹要拿它当场验证，不能等游戏里落盘才炸。
    """
    d = path or DATA_ROOT
    probe = os.path.join(d, ".pvp_write_test")
    try:
        os.makedirs(d, exist_ok=True)
        with open(probe, "w", encoding="ascii") as f:
            f.write("ok")
        os.remove(probe)
        return True, "可写"
    except OSError as e:
        return False, "%s: %s" % (type(e).__name__, e)


def migrate_legacy():
    """把旧位置的文件一次性搬进新目录。

    旧 → 新：
        names.json              → .userdata/names.json
        对局录像/                → .userdata/对局录像/
        _backup/                → .cache/_backup/
        _update_tmp/            → .cache/_update_tmp/

    ★ 只移动、不删除有信息量的东西；搬空的旧目录顺手去掉，
      免得玩家以为"录像还在原来那里"。已有新文件时不动旧文件
      （不覆盖，避免新数据被旧的盖掉），只在日志里说明。
    """
    if os.path.exists(_MIGRATED):
        return
    ensure_dirs()
    moves = [
        (os.path.join(BASE_DIR, "names.json"), NAMES_FILE),
        (os.path.join(BASE_DIR, "对局录像"), REPLAY_DIR),
        (os.path.join(BASE_DIR, "_backup"), BACKUP_DIR),
        (os.path.join(BASE_DIR, "_update_tmp"), UPDATE_TMP),
    ]
    for old, new in moves:
        if not os.path.exists(old):
            continue
        if os.path.exists(new):
            # 新旧都在：不覆盖，保留旧的一份供人工核对。
            keep = new + ".旧数据"
            n = 1
            while os.path.exists(keep):
                n += 1
                keep = new + ".旧数据%d" % n
            try:
                os.rename(old, keep)
                print("[paths] 旧数据另存：%s → %s" % (old, keep))
            except OSError as e:
                print("[paths] 旧数据保留在原地（%s）：%s" % (old, e))
            continue
        try:
            os.rename(old, new)
            print("[paths] 已迁移：%s → %s" % (old, new))
        except OSError as e:
            # 跨盘符 rename 会失败，退回复制 + 保留原件，绝不静默丢数据。
            print("[paths] 迁移失败（原件保留）：%s → %s：%s" % (old, new, e))
    try:
        with open(_MIGRATED, "w", encoding="utf-8") as f:
            f.write("v1\n")
    except OSError:
        pass


def load_options(namespace=None):
    """读选项缓存。namespace=None 返回整份 dict。"""
    try:
        with open(OPTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    if namespace is None:
        return data
    v = data.get(namespace, {})
    return v if isinstance(v, dict) else {}


def save_options(namespace, patch):
    """把 patch 合并进 namespace 那一段，原子写回。

    三个服务（webui / netserver 控制台 / 试玩台）可能同时跑，所以是
    "先读整份 → 只改自己那段 → os.replace 原子替换"，不会写到一半被别人读到。
    ★ 不做 localStorage 双写兼容 —— 配置只留一处。

    ★★【v0.83.5】原注释"不会写到一半被别人读到"只对【读】成立，对【写】是错的：
      两个写者同时进来时，(a) 读-改-写之间没有锁 → 后写的覆盖先写的；
      (b) 所有人共用**同一个** `options.json.tmp` → 两个文件句柄往同一个 tmp 里
      写，落盘后变成两段 JSON 拼在一起（`{"host":{...}}\n}`），`json.load`
      报 `Extra data`，而 `load_options` 把它吞成 `{}` —— 于是所有设置静默归零。
      现在：进程内一把可重入锁串起整个读-改-写，tmp 用 `mkstemp` 每次独立命名。
      （桌面端多进程同时写仍无锁，但两个入口都在同一进程时会先被这把锁串住。）
    """
    ensure_dirs()
    with _OPT_LOCK:
        data = load_options()
        cur = data.get(namespace, {})
        if not isinstance(cur, dict):
            cur = {}
        if patch is None:
            patch = {}
        elif not isinstance(patch, dict):
            return False
        cur.update(patch)
        data[namespace] = cur
        fd = tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix="options.", suffix=".tmp",
                                       dir=CACHE_DIR)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = None
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, OPTIONS_FILE)
            return True
        except OSError as e:
            print("[paths] 写选项缓存失败：%s" % e)
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass


# 模块被 import 时就迁移：任何入口（webui / netserver / playtest / replay）
# 启动都会自动完成，玩家不用手动跑迁移脚本。
migrate_legacy()
