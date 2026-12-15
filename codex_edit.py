# -*- coding: utf-8 -*-
"""codex_edit.py —— 图鉴文案的编辑后端（v0.83.1：只写玩家源）

★ 这个文件进打包清单了（v0.83.1 起）—— 玩家也能在图鉴页改文案，
  改的是**玩家源**（`<数据目录>/.userdata/图鉴文案.json`），不是发行源。
  发行源（项目根那份）只有「合并」这一个动作会碰。
★ 没有这个文件的包（老的公开库快照）里，codex_server 的 import 会失败并安静跳过，
  图鉴就只是个只读页面，一行都不用改。

三个操作：
  save(key, flavor, story) —— 写入/更新一条**到玩家源**（空串 = 撤掉该字段的覆盖）
  reset(key)               —— 把这一株的覆盖整条撤掉（回到发行版文案）
  merge()                  —— 把玩家源并进发行源（由作者在电脑上点，先看 diff）

★ 为什么 save 要"与发行源相同就删掉覆盖"：玩家源存的是**差异**。
  存全量会让发行版的后续修改永远透不过来（v0.83 那版的病）。
"""

import io
import json
import os
import tempfile

import codex_text
import paths
from plants_data import PLAYABLE

LOCK_FIELDS = codex_text.FIELDS          # ("flavor", "story")


class EditError(Exception):
    pass


def _dump(path, data):
    """原子写：先写临时文件再 os.replace，中途崩了也不会留下半个 json。

    ★ 格式固定 `indent=1, sort_keys=True`：发行源是要入 git 的，
      格式一变 diff 就是整文件翻掉，看不出改了什么。
    """
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".codex_", suffix=".json", dir=d)
    try:
        with io.open(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _write_overlay(data):
    """写玩家源。空了就把文件删掉 ——「没有改动」比「一个空对象」干净。"""
    if data:
        _dump(codex_text.TEXT_PATH, data)
        return
    try:
        os.remove(codex_text.TEXT_PATH)
    except OSError:
        pass


def mergeable():
    """能不能把玩家源并进发行源 —— 只有"发行源是你能带走的那份"时才可以。

    ★ 判据：发行源所在的代码目录是不是 App 私有目录。
      安卓壳里代码解压在 `/data/data/<包名>/files/python/`，那里的发行源
      下次装 APK 就被覆盖，合并进去等于白点；电脑上项目根那份才是真发行源。
    ★ 别用「DATA_SOURCE == private」判：POC 用私有数据目录时它也是 private。
    """
    b = paths.BASE_DIR.replace("\\", "/")
    return not ("/data/data/" in b or "/data/user/" in b)


def save(key, flavor=None, story=None):
    """写入一条到玩家源。返回 (ok, err)。

    ★ 传空串 = 撤掉这个字段的覆盖（显示回发行版那句）；
      两个字段都撤 = 整株从玩家源删掉。
    ★ 与发行源一模一样的不写：存差异，不是存全量。
    """
    key = (key or "").strip()
    if not key:
        return False, "没说要改哪一株"
    if key not in PLAYABLE:
        return False, "图鉴里没有这一株：%s" % key

    data = codex_text.overlay()
    base = (codex_text.origin().get(key) or {})
    cur = dict(data.get(key) or {})

    # ---- flavor：1~5 句（v0.83.10）。传字符串 / 数组都收，内部按"句子列表"比 ----
    if flavor is not None:
        lines = codex_text.flavor_lines(flavor)
        if len(lines) > codex_text.FLAVOR_MAX:
            return False, ("风味最多 %d 句（现在 %d 句）"
                           % (codex_text.FLAVOR_MAX, len(lines)))
        for _i, _ln in enumerate(lines, 1):
            if len(_ln) > codex_text.FLAVOR_LINE_MAX:
                return False, ("风味第 %d 句太长（%d 字，上限 %d 字）"
                               % (_i, len(_ln), codex_text.FLAVOR_LINE_MAX))
        if not lines or lines == (base.get("flavor") or []):
            cur.pop("flavor", None)     # 空 = 撤掉覆盖；改回发行版那句 = 不算改动
        else:
            cur["flavor"] = codex_text.pack_flavor(lines)

    # ---- story：一段（保持原样：\r\n 归一、首尾去白）----
    if story is not None:
        v = str(story).replace("\r\n", "\n").strip()
        if not v or v == base.get("story"):
            cur.pop("story", None)
        else:
            cur["story"] = v
    if cur:
        data[key] = cur
    else:
        data.pop(key, None)

    try:
        _write_overlay(data)
    except Exception as e:           # noqa: BLE001
        return False, "写文件失败：%s" % e
    return True, None


def reset(key):
    """撤掉这一株的全部覆盖 —— 回到发行版文案（不是"删掉这株的文案"）。

    ★ v0.83 时它的语义是"从唯一真源里删掉这条"，那会让图鉴显示「还没写故事」。
      两个源之后，「撤销」应该回到发行版，删文案才需要真的把字段写成空 ——
      但空字段本来就不写进 json，所以"删文案"这条路现在走 save(flavor='', story='')。
    """
    key = (key or "").strip()
    data = codex_text.overlay()
    if key not in data:
        return True, None            # 本来就没改过
    data.pop(key, None)
    try:
        _write_overlay(data)
    except Exception as e:           # noqa: BLE001
        return False, "写文件失败：%s" % e
    return True, None


def diff():
    """玩家源相对发行源改了什么。返回 [{key, field, old, new}]，按株名排序。

    ★ 这是「合并」面板的内容：old 红、new 绿。
    ★ 与发行源相同的字段不出现 —— 玩家源本来就是差异，重复判一次是防御。
    ★ flavor 的 old / new 都是**句子列表**（v0.83.10），前端自己 join 成一行显示。
    """
    base = codex_text.origin()
    over = codex_text.overlay()
    out = []
    for k in sorted(over):
        b = base.get(k) or {}
        for f in LOCK_FIELDS:
            if f not in over[k]:
                continue
            old, new = b.get(f, ""), over[k][f]
            if old == new:
                continue
            out.append({"key": k, "field": f, "old": old, "new": new,
                        "kind": "mod" if old else "add"})
    return out


def merge():
    """把玩家源并进发行源，然后清空玩家源。返回 (ok, err, info)。

    ★ 只在电脑上做（mergeable()）—— 写的是项目根那份，要跟着 git 走。
    ★ 返回的 info 带 diff，前端可以拿它显示"这次并了几条"。
    """
    if not mergeable():
        return False, "这里不是发行源（安卓包里那份会被 APK 覆盖），别合并", None
    items = diff()
    if not items:
        return True, None, {"files": 0, "skipped": [], "diff": []}

    seed = codex_text.origin()
    skipped = []
    touched = set()
    for it in items:
        if it["key"] not in PLAYABLE:
            skipped.append(it["key"])
            continue
        cur = dict(seed.get(it["key"]) or {})
        val = it["new"]
        # 风味在内存里是句子列表，写盘时一句存字符串、多句存数组
        if it["field"] == "flavor":
            val = codex_text.pack_flavor(val)
        cur[it["field"]] = val
        seed[it["key"]] = cur
        touched.add(it["key"])

    try:
        _dump(codex_text.seed_file(), seed)
    except Exception as e:           # noqa: BLE001
        return False, "写发行源失败：%s" % e, None

    # 只清掉真正并进去的那些株；被跳过（不在 PLAYABLE）的留着，别悄悄吞掉
    over = codex_text.overlay()
    left = {k: v for k, v in over.items() if k not in touched}
    try:
        _write_overlay(left)
    except Exception as e:           # noqa: BLE001
        return False, "并入成功但玩家源没清干净：%s" % e, None
    return True, None, {"files": len(touched), "skipped": skipped, "diff": items}


def state():
    """给前端：能不能编辑、能不能合并、改过哪些、文件在哪。"""
    return {
        "editable": True,
        "mergeable": mergeable(),
        "changed": codex_text.changed_keys(),
        "file": ".userdata/图鉴文案.json",
        "fields": list(LOCK_FIELDS),
        "flavor_max": codex_text.FLAVOR_MAX,      # 前端拿它写"最多 N 句"
        "count": len(codex_text.load()),
    }
