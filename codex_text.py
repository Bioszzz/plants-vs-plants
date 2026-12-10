# -*- coding: utf-8 -*-
"""codex_text.py —— 图鉴的「说法」

== 这个文件是什么 ==
图鉴（web/codex.html）里每株植物的两段文本：
    flavor —— 一句冷吐槽（≤ 30 字）
    story  —— 背景 / 彩蛋 / 牢骚（50~90 字）

★ 【这次起】文案本体**不在这个文件里了**，在旁边的 `图鉴文案.json`（全量、唯一真源）。
  本文件只剩"怎么读它"：

      load()         读全量（坏文件 → 空表，图鉴照样能开）
      merged()       旧名字保留（codex_server 读它），这次起 = load()
      changed_keys() 旧接口保留，恒返回空表（"改动"这个概念已经不存在）

== 为什么要搬（v0.76 → 这次 的账）==
v0.76 是两层：默认值写在 CODEX_TEXT（.py 里），作者的改动写在 `图鉴文案.json`（只存改过的字段）。
两层的问题是**没人负责合**：那个 json 不进包、不进公开库，作者在图鉴页改的文案
玩家永远看不到 —— 攒了 4 条（火苗花 / 火西瓜 / 白菜 / 草莓）一直没发出去。
用户 2026-12-10 定："覆盖层应该定期 merge 到代码里变成默认" → 选了更彻底的那条：
**json 直接当唯一真源**，从此没有"定稿"这个动作。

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
  2. 在 `图鉴文案.json` 里补一条（键 = 内部键，和 PLANTS 的键一致），
     或者开图鉴页右上角的「编辑」直接写（它写的就是这份 json）；
  3. 漏了不会崩 —— 页面显示「这株还没写故事」，并标出来提醒你补。
"""
import io as _io
import json as _json
import os as _os

_HERE = _os.path.dirname(_os.path.abspath(__file__))
# 全量文案。★ 它进打包清单、也进公开库（这次起）—— 它是发行内容，不是编辑器草稿。
TEXT_PATH = _os.path.join(_HERE, "图鉴文案.json")
FIELDS = ("flavor", "story")


def load():
    """读全量文案。任何异常都当"没有文案"——绝不让一个坏文件把图鉴搞挂。"""
    try:
        with _io.open(TEXT_PATH, "r", encoding="utf-8") as f:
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
        for f in FIELDS:
            if isinstance(v.get(f), str) and v.get(f).strip():
                cur[f] = v[f]
        if cur:
            out[k] = cur
    return out


def merged():
    """【旧名字保留】codex_server / codex_edit 读的是它。

    这次起没有"默认 + 覆盖"两层了 —— 它就是全量。
    改名字会让 codex_server 与前端全部跟着改，收益为零，所以名字留着。
    """
    return load()


def changed_keys():
    """【旧接口保留】这次起没有"改动"这个概念，恒返回空表。

    ★ 前端（web/codex.js）拿它给列表打"改过"的小点。恒定空 = 不打点，
      这是对的：全量真源下每一株都是"正本"，没有哪一株是"改过的"。
    """
    return []
