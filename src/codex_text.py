# -*- coding: utf-8 -*-
"""codex_text.py —— 图鉴的「说法」（两个源，读的时候合并）

== 这个文件是什么 ==
图鉴（web/codex.html）里每株植物的两段文本：
    flavor —— 风味吐槽，**1~5 句**（每句 ≤ 30 字）；第一句是主句，其余是"还有 N 句"里的
    story  —— 背景 / 彩蛋 / 牢骚（50~90 字）

★ 【v0.83.10】flavor 可以是**一句**，也可以是**多句**：
    存成字符串   = 只有一句（老格式，一个字都不用改）
    存成数组     = 多句，顺序即"主句在前"
  读的时候一律归一成**句子列表**（`flavor_lines()`），所以下游只管"这是一个列表"；
  写回去的时候一句仍然存成字符串（`pack_flavor()`）—— 这样老条目在 git diff 里
  不会莫名其妙整文件翻掉。

★ 【v0.83.1 起】文案有**两个源**，本文件负责"怎么读、怎么合"：

    发行源  SEED_PATH  = 项目 `data/图鉴文案.json`（随 zip / APK 走，作者定稿）
    玩家源  TEXT_PATH  = `<数据目录>/.userdata/图鉴文案.json`（玩家 / 作者改的）

    load()          发行源打底，玩家源**按字段**覆盖  ← 图鉴读的就是它
    origin()        只看发行源（合并 diff 要拿它当"旧值"）
    overlay()       只看玩家源（编辑器读它，不是读合并结果）
    changed_keys()  玩家改过、且与发行源确实不同的株（列表打小点）
    merged()        旧名字保留，= load()

== 为什么是两个源，不是一个 ==
v0.76 是两层（.py 里的默认值 + json 覆盖层），毛病是**没人负责合** ——
作者的改动躺在覆盖层里，玩家永远看不到。
v0.83 走了另一个极端（json 当唯一真源、只有一份），于是玩家的改动和
发行内容抢同一个文件：装新版就被冲掉。
两个源是这两者的正解：
  · 玩家源只存**改过的字段** → 发行源更新其他字段时仍能透过来；
  · 玩家源在 `.userdata` → 落在「连接文件夹」里，玩家能看、能改、能拷走；
  · 原本是作者的改动，靠图鉴页的「合并」按钮并回发行源（先看 diff，绿加红减）。

== 它不是什么（很重要）==
★ 这里【只存说法，不存数值，也不存机制判定】。
  耗种 / 攻 / 防 / 效果全部由 plants_data 现读，图鉴页面渲染时自己去取
  （见 webui.py 的 /api/catalog 与 codex.js）。
  所以规则一改，图鉴的机制段自动跟着变 —— 永远不会出现
  「图鉴说 A、卡片说 B」这种两个口径打架的事。

★ 写文案时的一条硬边界：**不许与规则冲突**。
  可以吐槽、可以自嘲、可以玩机制梗，但不能写出一个错的机制主张
  （例如不能写「木盾能挡下一切」）。拿不准就别写那句。

== 加一株植物怎么办 ==
  1. plants_data.py 里加 PlantSpec；
  2. 在图鉴页点「改这两段」写（写的是玩家源），或者直接改发行源；
  3. 漏了不会崩 —— 页面显示「这株还没写故事」，并标出来提醒你补。
"""
import io as _io
import json as _json
import os as _os

import paths as _paths

_HERE = _os.path.dirname(_os.path.abspath(__file__))
# 发行源：跟着代码 / 包走。★ 它进打包清单、也进公开库 —— 是发行内容，不是草稿。
SEED_PATH = _os.path.join(_paths.BASE_DIR, "data", "图鉴文案.json")
# ★★ APK 里的发行源必须用 ASCII 文件名：**aapt2 打不进非 ASCII 文件名**
#   （0.2.6 实测报 `图鉴文案.json: error: failed to open file.`）。
#   所以 zip / 公开库是 `data/图鉴文案.json`，只有安卓 assets 里那份由 build.sh
#   拷成 `data/codex_text.json`；名字只差一处，不再有别的叫法。
SEED_ALIAS = _os.path.join(_paths.BASE_DIR, "data", "codex_text.json")
# 玩家源：不在项目里，在数据目录的 .userdata（壳里就是「连接文件夹」那份）。
#   ★ 路径唯一定义在 paths.py，这里不硬写。
TEXT_PATH = _paths.CODEX_TEXT_FILE
FIELDS = ("flavor", "story")

# 【v0.83.10】风味的句数上限。只挡保存（人写的），读的时候不截断 ——
#   手改 json 写了 7 句就照显示 7 句，绝不静默吞掉人家的字。
FLAVOR_MAX = 5
FLAVOR_LINE_MAX = 60


def flavor_lines(v):
    """把存储里的风味值归一成【句子列表】。

    接受三种写法（都要兼容，因为文件是手改得动的）：
      "一句话"                 → ["一句话"]
      "第一句\\n第二句"        → ["第一句", "第二句"]（老作者可能就在一个字符串里换行）
      ["第一句", "第二句"]     → 同上
    去空白、丢空行；不是这几种形状 → []。
    """
    if isinstance(v, str):
        parts = v.split("\n")
    elif isinstance(v, (list, tuple)):
        parts = []
        for it in v:
            if isinstance(it, str):
                parts.extend(it.split("\n"))
    else:
        return []
    return [s.strip() for s in parts if s and s.strip()]


def pack_flavor(v):
    """写回存储时的形状：一句 = 字符串（老格式），多句 = 数组。"""
    lines = flavor_lines(v)
    if not lines:
        return ""
    return lines[0] if len(lines) == 1 else lines


def seed_file():
    """发行源实际在哪：发行包里是中文名，APK 的 assets 里是 ASCII 别名。"""
    return SEED_PATH if _os.path.isfile(SEED_PATH) else SEED_ALIAS


def _read(path):
    """读一个源。任何异常都当"没有"——绝不让一个坏文件把图鉴搞挂。"""
    try:
        with _io.open(path, "r", encoding="utf-8") as f:
            d = _json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        if not isinstance(v, dict):
            continue
        cur = {}
        # flavor：字符串 / 数组都归一成句子列表（v0.83.10）
        _fl = flavor_lines(v.get("flavor"))
        if _fl:
            cur["flavor"] = _fl
        if isinstance(v.get("story"), str) and v.get("story").strip():
            cur["story"] = v["story"]
        if cur:
            out[k] = cur
    return out


def origin():
    """发行源（作者定稿那份）。合并 diff 拿它当"旧值"，别拿 load()。"""
    return _read(seed_file())


def overlay():
    """玩家源（玩家 / 作者改的那份，可能不存在）。

    ★ 编辑器读它而不是读 load()：否则保存时会把发行源的字段一起抄进玩家源，
      发行版以后更新就再也透不进来了。
    """
    return _read(TEXT_PATH)


def load():
    """发行源打底，玩家源按字段盖上去。图鉴页面读的就是这份。"""
    out = origin()
    over = overlay()
    if not over:
        return out
    out = dict(out)
    for k, v in over.items():
        cur = dict(out.get(k) or {})
        cur.update(v)
        out[k] = cur
    return out


def merged():
    """【旧名字保留】codex_server / codex_edit 读的是它。

    v0.83 时它等于 load()（那时只有一个源）；现在也等于 load()
    —— 合并已经在 load() 里做完了，这里是同一个东西。
    """
    return load()


def changed_keys():
    """玩家改过、且与发行源**确实不同**的株 —— 前端列表给它们打小点。

    ★ 与发行源相同的不算「改过」：玩家把某句改回原样，不该还顶着个点。
    """
    base = origin()
    over = overlay()
    out = []
    for k, v in over.items():
        b = base.get(k) or {}
        if any(v.get(f) != b.get(f) for f in v):
            out.append(k)
    return out
