# -*- coding: utf-8 -*-
"""updater.py —— 检查更新 / 自动安装（Gitee / GitHub 公开发行版）

用法：
    python src/updater.py             检查 →（有新版就问一句）→ 下载 → 安装
    python src/updater.py --check     只检查：有新版的退出码 1，已最新 0
    python src/updater.py --yes       不询问，直接装（给脚本 / bat 用）
    python src/updater.py --dry-run   只下载 + 校验，绝不覆盖

它做什么：
    ① 按所选更新源（Gitee / GitHub，默认 Gitee，存 `.cache/update-source.txt`）
       要公开发行版列表，按更新通道选最高版本；通道默认跟随当前版本，
       也可在设置里手动指定 `stable` / `test`（存 `.cache/update-channel.txt`）：
       - 正式版默认只看正式版；测试版默认可看测试版，也能升到最终正式版；
       - 正式版主动切测试通道后可看测试版；切回稳定通道后不再收测试包；
    ② 匹配当前版本时优先下载增量补丁；补丁基线不符/校验失败就自动回退完整 zip；
    ③ **校验**：zip 里不许有绝对路径或 `..`；完整包顶层只能有一个 `plant-vs-plant-vX.Y/`；
       补丁按旧发行树逐文件 SHA-256 校验基线；解压到临时目录后还要做语法/关键文件自检；
    ④ 备份即将被覆盖的旧文件到 `.cache/_backup/v旧_时间戳/`；
    ⑤ 逐个文件二进制覆盖（bat 是 GBK+CRLF，绝不能重新编码），按描述/补丁清理旧文件；
    ⑥ 把所在文件夹名里的旧版本号换成新的（只改"本来就叫 ...-vX.Y"的，见五之二）；
    ⑦ 告诉你"重启才生效"。

★★ 三条铁律（照着写，别简化）：
  1. **只覆盖 .zip 里真实存在的文件**。绝不删任何东西 —— 你的 .userdata/names.json、
     dist/、.cache/ 都不在包里，也就不会被碰到。
  2. **先校验再动手**。下载到的可能是个坏包 / 半截文件 / 别人的包；
     校验不过就退出，一个字节都不写。
  3. **先备份再覆盖**。覆盖失败的窗口只有几十毫秒，但真出事时
     `.cache/_backup/v旧_xxx/` 就是唯一能救回来的东西。

★ 为什么是"覆盖文件"而不是"换目录"：这个项目是解压即用的绿色包，
  用户可能把它放在任何地方、可能自己改过 .userdata/names.json。原地覆盖是唯一
  不会把用户数据搞丢的方式。
"""

import concurrent.futures
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

try:
    import chunkdiff
except ImportError:
    if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import chunkdiff

_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
# 1.0 统一布局：updater.py 在 <项目根>/src/，项目根是上一级。
BASE_DIR = os.path.dirname(_CODE_DIR)

# 公开仓库（GitHub 与 Gitee 同名）；默认走 Gitee，设置里可切 GitHub。
GITEE_REPO = "Bioszzz/plants-vs-plants"
GITHUB_REPO = "Bioszzz/plants-vs-plants"
DEFAULT_SOURCE = "gitee"
SOURCES = {
    "gitee": {
        "releases": "https://gitee.com/api/v5/repos/%s/releases?per_page=100" % GITEE_REPO,
        "tag_prefix": "https://gitee.com/api/v5/repos/%s/releases/tags/" % GITEE_REPO,
        "page": "https://gitee.com/%s/releases" % GITEE_REPO,
    },
    "github": {
        "releases": "https://api.github.com/repos/%s/releases?per_page=100" % GITHUB_REPO,
        "tag_prefix": "https://api.github.com/repos/%s/releases/tags/" % GITHUB_REPO,
        "page": "https://github.com/%s/releases" % GITHUB_REPO,
    },
}
# 兼容引用旧常量的代码/测试；实际按所选出源取 SOURCES[source]。
API_RELEASES = SOURCES[DEFAULT_SOURCE]["releases"]
API_TAG_PREFIX = SOURCES[DEFAULT_SOURCE]["tag_prefix"]
RELEASES_PAGE = SOURCES[DEFAULT_SOURCE]["page"]

# 包里必须存在的文件 —— 少一个就说明这个 zip 不是本项目的可运行包。
# ★ updater.py 自己也在清单里：少了它，这个包一装上去，下次就没法自动更新了
#   （那种"更新一次就永远停在原地"的坑最难发现，所以在校验层就拦住）。
REQUIRED = ("engine.py", "plants_data.py", "main.py", "webui.py",
            "netclient.py", "netserver.py", "netproto.py", "bots.py",
            "console_ui.py", "playtest.py", "updater.py",
            "web/index.html", "web/app.js", "VERSION")

# 【v0.85.3】通用发布包描述文件（zip 顶层，跟 VERSION 同级）。
#   新包可以带一份 release.json，说明自己的目录布局、入口、必备文件和
#   升级后要从旧目录清理的残留文件；更新器按描述安装，不再写死“只有平铺布局”。
#   旧包没有这个文件时仍按上面的 REQUIRED 平铺规则兜底 —— 这就是不破坏旧版的兼容层。
#   ★ 描述文件来自下载包，只认白名单字段 + 安全相对路径，绝不执行里面的任何代码。
DESCRIPTOR_NAME = "release.json"
DESCRIPTOR_SCHEMA = 1

# 增量补丁包（.patch，内容仍是 zip）：只带改过/新增的文件 + 删除清单，
# 用于把已安装的旧版本原地升级到新版本。补丁只是一份“文件树差异”，
# 不是 git 仓库；基线用发行 zip 的实际字节 SHA-256 校验。
PATCH_META_NAME = "patch.json"
PATCH_SCHEMA = 1
PATCH_FILES_DIR = "files/"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VER_TAG_RE = re.compile(
    r"^v?\d+(?:\.\d+)*(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$", re.I)


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _safe_rel(value, what):
    """校验并规范化包内相对路径；拒绝绝对路径、盘符、.. 越界和空路径。"""
    if not isinstance(value, str):
        raise BadPackage("%s 必须是字符串" % what)
    p = value.strip().replace("\\", "/")
    if not p:
        raise BadPackage("%s 不能为空" % what)
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise BadPackage("%s 不能是绝对路径：%r" % (what, value))
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or any(x == ".." for x in parts):
        raise BadPackage("%s 含有越界路径：%r" % (what, value))
    return "/".join(parts)


def _norm_descriptor(raw):
    """校验 release.json 并返回规范化副本（只保留认识的安全字段）。"""
    if not isinstance(raw, dict):
        raise BadPackage("release.json 必须是 JSON 对象")
    schema = raw.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != DESCRIPTOR_SCHEMA:
        raise BadPackage("不支持的发布包格式 schema：%r（当前只认识 %d）"
                         % (schema, DESCRIPTOR_SCHEMA))
    layout = raw.get("layout")
    if not isinstance(layout, str) or not re.match(r"^[A-Za-z0-9_.-]{1,40}$", layout):
        raise BadPackage("release.json 的 layout 不合法：%r" % (layout,))
    entry = _safe_rel(raw.get("entry"), "entry")
    code_raw = raw.get("code_dir", "")
    code_dir = "" if code_raw in ("", None) else _safe_rel(code_raw, "code_dir")

    req_raw = raw.get("required")
    if not isinstance(req_raw, list) or not req_raw:
        raise BadPackage("release.json 缺少 required 列表")
    required = []
    for i, item in enumerate(req_raw):
        p = _safe_rel(item, "required[%d]" % i)
        if p in required:
            raise BadPackage("release.json 的 required 有重复项：%s" % p)
        required.append(p)
    if "VERSION" not in required:
        raise BadPackage("release.json 的 required 必须包含 VERSION")

    cleanup_raw = raw.get("cleanup", [])
    if cleanup_raw is None:
        cleanup_raw = []
    if not isinstance(cleanup_raw, list):
        raise BadPackage("release.json 的 cleanup 必须是列表")
    cleanup = []
    for i, item in enumerate(cleanup_raw):
        p = _safe_rel(item, "cleanup[%d]" % i)
        if p in cleanup:
            raise BadPackage("release.json 的 cleanup 有重复项：%s" % p)
        if p in required:
            raise BadPackage("cleanup 不能包含新包里的必备文件：%s" % p)
        if p == "VERSION" or p in (".userdata", ".cache", ".git") \
                or p.startswith((".userdata/", ".cache/", ".git/")):
            raise BadPackage("cleanup 不能碰用户/版本/内部目录：%s" % p)
        cleanup.append(p)
    return {"schema": schema, "layout": layout, "entry": entry,
            "code_dir": code_dir, "required": required, "cleanup": cleanup}


def _read_descriptor_from_zip(zf, rels):
    """读 zip 顶层的 release.json；没有返回 None（兼容旧包）。"""
    hit = [n for n, r in rels if r == DESCRIPTOR_NAME]
    if not hit:
        return None
    try:
        info = zf.getinfo(hit[0])
        if info.file_size > 64 * 1024:
            raise BadPackage("release.json 太大了（上限 64 KB）")
        with zf.open(info) as f:
            raw = f.read().decode("utf-8")
        data = json.loads(raw)
    except BadPackage:
        raise
    except Exception as exc:                       # noqa: BLE001
        raise BadPackage("release.json 读不出来：%s" % exc)
    return _norm_descriptor(data)

# 【2026-12-02】更新器的临时物进 .cache/。用相对 base 的写法，
# 因为 install() 的 base 在测试里会被换成临时目录（沙箱），不能写死 paths 的绝对路径。
BACKUP_DIR = os.path.join(".cache", "_backup")
UPDATE_TMP = os.path.join(".cache", "_update_tmp")
# 【v0.83.5】同一个进程里两个更新入口（网页 / 壳）串行化，见 install 的注释。
_INSTALL_LOCK = threading.RLock()
UA = "plant-vs-plant-updater"

# 下载来源限制：只允许 Gitee / GitHub 的 HTTPS 地址（含附件 CDN 子域）；
# 单包上限 20 MB —— 正式包约 300 KB，留足余量。
ALLOWED_HOSTS = ("gitee.com", "github.com", "githubusercontent.com")
MAX_DOWNLOAD = 20 * 1024 * 1024


def _url_ok(url):
    """只允许 https + 白名单域名（含子域）、默认 443 端口、不带用户名密码。"""
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username is not None or u.password is not None:
        return False
    host = (u.hostname or "").lower()
    if not host:
        return False
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        return False
    return port in (None, 443)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """重定向也必须落在白名单内，不能 302 到别的主机。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _url_ok(newurl):
            raise urllib.error.HTTPError(newurl, code, "重定向到不允许的地址", headers, fp)
        return urllib.request.HTTPRedirectHandler.redirect_request(
            self, req, fp, code, msg, headers, newurl)


def _open_url(req, timeout):
    opener = urllib.request.build_opener(_SafeRedirect())
    return opener.open(req, timeout=timeout)


# ======================================================================
# 一、版本号
# ======================================================================
def read_version(base=None):
    """读本地 VERSION。读不到返回空串（调用方自己决定怎么提示）。"""
    try:
        with io.open(os.path.join(base or BASE_DIR, "VERSION"),
                     encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def ver_key(v):
    """版本号按语义化版本比较：v0.9 < v0.19 < v1.0.0-test.1 < v1.0.0。

    ★ 字符串比较会把 v0.9 判成大于 v0.19；
    ★ 只抽数字会把 v1.0.0-test.1 判成大于 v1.0.0，导致预发布版永远等不到正式版。
    """
    s = (v or "").strip().lower()
    if s.startswith("v"):
        s = s[1:]
    core, sep, pre = s.partition("-")
    nums = tuple(int(x) for x in re.findall(r"\d+", core)) or (0,)
    if not sep or not pre.strip():
        return (nums, 1, ())
    parts = []
    for tok in re.split(r"[.+]", pre):
        if not tok:
            continue
        if tok.isdigit():
            parts.append((0, int(tok), ""))
        else:
            parts.append((1, {"test": 0, "rc": 1}.get(tok, 2), tok))
    return (nums, 0, tuple(parts))


def is_prerelease_version(v):
    """版本号里带 `-` 后缀就是预发布（如 v1.0.0-test.1 / v1.0.0-rc.1）。"""
    return "-" in (v or "").strip()


def release_channel(v):
    """当前版本号自带的通道：有效正式版返回 stable，有效预发布返回 test，否则空串。"""
    s = (v or "").strip()
    if not s or s == "?" or not _VER_TAG_RE.match(s):
        return ""
    return "test" if is_prerelease_version(s) else "stable"


def channel_file(base=None):
    """更新通道偏好文件：`<数据根>/.cache/update-channel.txt`。"""
    return os.path.join(base or BASE_DIR, ".cache", "update-channel.txt")


def read_channel_pref(base=None):
    """读用户显式选择的更新通道；没选过/文件坏了返回空串（跟随当前版本）。"""
    try:
        with io.open(channel_file(base), "r", encoding="utf-8") as f:
            s = f.read().strip().lower()
    except OSError:
        return ""
    return s if s in ("stable", "test") else ""


def write_channel_pref(channel, base=None):
    """保存用户显式选择的更新通道；只接受 stable / test。"""
    ch = (channel or "").strip().lower()
    if ch not in ("stable", "test"):
        return False
    path = channel_file(base)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii", newline="\n") as f:
            f.write(ch + "\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def source_file(base=None):
    """更新源偏好文件：`<数据根>/.cache/update-source.txt`（gitee / github）。"""
    return os.path.join(base or BASE_DIR, ".cache", "update-source.txt")


def read_source_pref(base=None):
    """读用户显式选择的更新源；没选过/文件坏了返回空串（按默认 Gitee 处理）。"""
    try:
        with io.open(source_file(base), "r", encoding="utf-8") as f:
            s = f.read().strip().lower()
    except OSError:
        return ""
    return s if s in SOURCES else ""


def write_source_pref(source, base=None):
    """保存更新源偏好；只接受 gitee / github。"""
    src = (source or "").strip().lower()
    if src not in SOURCES:
        return False
    path = source_file(base)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii", newline="\n") as f:
            f.write(src + "\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def effective_source(pref=""):
    """实际使用的更新源：显式偏好优先，否则默认 Gitee。"""
    p = (pref or "").strip().lower()
    return p if p in SOURCES else DEFAULT_SOURCE


def source_api(source, key):
    return SOURCES[effective_source(source)][key]


def effective_channel(current, pref=""):
    """当前实际使用的更新通道：显式偏好优先，否则跟随版本号；版本无效返回空串。"""
    natural = release_channel(current)
    if not natural:
        return ""
    p = (pref or "").strip().lower()
    return p if p in ("stable", "test") else natural


def pick_release(releases, current, pref=""):
    """从 Gitee 发行版列表里选当前通道可用的最高版本。

    正式版通道只挑非预发布；测试版通道测试版和正式版都可选（正式版比
    同号预发布高，所以 test 用户最终能收到 1.0.0）。`pref` 是用户在设置里
    显式选的通道，非空时覆盖版本号自带通道。返回原 dict 或 None。
    """
    ch = effective_channel(current, pref)
    if not ch or not isinstance(releases, list):
        return None
    best = None
    best_tag = ""
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not _VER_TAG_RE.match(tag):
            continue
        pre = is_prerelease_version(tag) or bool(rel.get("prerelease"))
        if ch == "stable" and pre:
            continue
        if best is None or ver_key(tag) > ver_key(best_tag):
            best, best_tag = rel, tag
    return best


# ======================================================================
# 二、问发行版接口
# ======================================================================
def _asset_url(a):
    """资产下载地址：GitHub 用 API 附件入口，避开可能被墙的 github.com 下载域。

    GitHub 发行版 JSON 同时给 browser_download_url（github.com/.../releases/download/...）
    和 url（api.github.com/.../releases/assets/ID）。api.github.com 在部分校园网能通，
    而 github.com 会超时；带 Accept: application/octet-stream 请求 API 入口即可拿到附件。
    Gitee / 其它来源仍用 browser_download_url。
    """
    url = (a.get("browser_download_url") or "").strip()
    if not url or "/archive/" in url or not _url_ok(url):
        return ""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    if host == "github.com":
        api_url = (a.get("url") or "").strip()
        if api_url and "/releases/assets/" in api_url and _url_ok(api_url):
            return api_url
    return url


def _download_headers(url):
    hdr = {"User-Agent": UA}
    try:
        if (urllib.parse.urlsplit(url).hostname or "").lower() == "api.github.com":
            hdr["Accept"] = "application/octet-stream"
    except ValueError:
        pass
    return hdr


def _pick_asset(assets, tag):
    """从 Gitee 的 assets 里挑出【我们上传的那个 zip】。挑不到返回 None。

    ★★★ 这里有个坑（实测踩到）：Gitee 会在 assets 里**额外塞两条平台自动生成的
      源码归档**，它们长得和真 asset 一模一样：
          {name: "plant-vs-plant-v0.68.zip", url: ".../releases/download/v0.68/..."}  ← 真的
          {name: "v0.68.zip",                url: ".../archive/refs/tags/v0.68.zip"}   ← 归档
          {name: "v0.68.tar.gz",             url: ".../archive/refs/tags/v0.68.tar.gz"} ← 归档
      归档的名字里【也含 tag】，所以按"名字里有 tag 就打高分"来挑，会挑中归档 ——
      第一版就是这么写的，结果下载下来的是源码归档（顶层目录名都不一样）。
      判据必须是**排除 `/archive/` 路径**，而不是看名字像不像。
    """
    best, best_score = None, -1
    for a in (assets or []):
        if not isinstance(a, dict):
            continue
        url = _asset_url(a)
        name = (a.get("name") or "").strip()
        if not url:
            continue
        low = name.lower()
        if not (low.endswith(".zip") or url.lower().endswith(".zip")):
            continue
        score = 0
        if name.startswith("plant-vs-plant"):   # 我们打包时的命名规则
            score += 2
        if tag and tag in name:
            score += 1
        if score > best_score:
            best, best_score = a, score
    return best


def _pick_patches(assets, tag):
    """挑出这个发行版里的增量补丁 asset。

    命名固定为 `plant-vs-plant-v<to>-from-v<from>.patch`（不是 .zip，
    所以不会被 `_pick_asset` 当成完整包挑走）。返回列表，元素：
    {from, to, url, size, name}；坏 URL / 非本版本一律跳过。
    """
    out = []
    _VER_PAT = r"v?\d+(?:\.\d+)*(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?"
    pat = re.compile(r"^plant-vs-plant-(%s)-from-(%s)\.patch$"
                     % (_VER_PAT, _VER_PAT), re.I)
    for a in (assets or []):
        if not isinstance(a, dict):
            continue
        url = _asset_url(a)
        name = (a.get("name") or "").strip()
        if not url or not name:
            continue
        m = pat.match(name.lower())
        if not m:
            continue
        to_v, from_v = m.group(1), m.group(2)
        if tag and ver_key(to_v) != ver_key(tag):
            continue
        try:
            size = int(a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({"from": from_v, "to": to_v, "url": url,
                    "size": size, "name": name})
    return out


def _pick_index(assets, tag):
    """挑出这个发行版的内容索引 manifest（新版方案）。

    命名 `plant-vs-plant-<tag>.manifest.json`；兼容 tag 带不带 v。
    """
    if not tag:
        return None
    want = "plant-vs-plant-%s.manifest.json" % tag
    want2 = want.replace("-v", "-", 1) if tag.startswith("v") else "plant-vs-plant-v%s.manifest.json" % tag
    for a in (assets or []):
        if not isinstance(a, dict):
            continue
        name = (a.get("name") or "").strip()
        url = _asset_url(a)
        if name.lower() not in (want.lower(), want2.lower()):
            continue
        if not url:
            continue
        return {"name": name, "url": url}
    return None


def _pick_asset_urls(assets):
    out = {}
    for a in (assets or []):
        if not isinstance(a, dict):
            continue
        name = (a.get("name") or "").strip()
        url = _asset_url(a)
        if name and url:
            out[name] = url
    return out


def fetch_latest(timeout=15, current=None, pref=None, base=None, source=None):
    """按所选更新源、当前版本与更新通道，返回可用的最高发行版信息。

    返回 dict(tag, notes, asset_url, asset_size, patches, channel, source, err)。
    更新源默认读 `.cache/update-source.txt`（gitee / github），缺省 gitee；
    通道规则：设置里显式选了 stable / test 就优先用；否则跟随版本号
    （`-test` 等预发布版本看测试通道，可升到最终正式版；正式版只看正式版，
    永远不会被测试包推着走）。读不到合法 VERSION 时直接报错。

    ★ 失败一律变成 err 字段，绝不抛异常 —— 调用它的可能是网页请求线程。
    ★ Gitee 的坑一：查不到也常返回 200（contents 给 []、releases 给 null），
      所以判据必须是"解析出来有没有可用的发行版"。
    ★ Gitee 的坑二：assets 里混着源码归档，见 _pick_asset 的注释。
    ★ Gitee 的坑三：asset 只给 name 和 url，**没有 size 字段** ——
      所以 asset_size 恒为 0，下载时的大小校验只能跳过；
      真正兜底的是"PK 头 + zip 结构 + import 试跑"这三道。
    ★ 列表接口可能不带 assets（或为空）时，再按 tag 取一次详情。
    """
    cur = read_version(base) if current is None else current
    if pref is None:
        pref = read_channel_pref(base)
    if source is None:
        source = read_source_pref(base)
    src = effective_source(source)
    ch = effective_channel(cur, pref)
    if src == DEFAULT_SOURCE:
        api_releases, api_tag_prefix, page = API_RELEASES, API_TAG_PREFIX, RELEASES_PAGE
    else:
        api_releases = SOURCES[src]["releases"]
        api_tag_prefix = SOURCES[src]["tag_prefix"]
        page = SOURCES[src]["page"]
    out = {"tag": "", "notes": "", "asset_url": "", "asset_size": 0,
           "patches": [], "index": None, "asset_urls": {}, "channel": ch,
           "source": src, "page": page, "err": "",
           "commit": "", "commit_subject": "", "index_manifest": None}
    if not ch:
        out["err"] = "读不到有效的 VERSION，无法判断更新通道"
        return out
    hdr = {"User-Agent": "%s/%s" % (UA, cur or "?")}
    if src == "github":
        hdr["Accept"] = "application/vnd.github+json"
        hdr["X-GitHub-Api-Version"] = "2022-11-28"
    req = urllib.request.Request(api_releases, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        out["err"] = ("发布页上还没有发行版" if exc.code == 404
                      else "HTTP %s" % exc.code)
        return out
    except Exception as exc:
        out["err"] = "%s: %s" % (type(exc).__name__, exc)
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        out["err"] = "发行版列表不是合法 JSON"
        return out
    if data is None or data == []:
        out["err"] = "发布页上还没有发行版"
        return out
    if not isinstance(data, list):
        out["err"] = "发行版列表格式不对"
        return out
    chosen = pick_release(data, cur, pref)
    if chosen is None:
        label = "测试" if ch == "test" else "稳定"
        out["err"] = "发布页上还没有适合当前%s通道的发行版" % label
        return out
    tag = str(chosen.get("tag_name") or "").strip()
    if not isinstance(chosen.get("assets"), list) or not chosen.get("assets"):
        try:
            url = api_tag_prefix + urllib.parse.quote(tag, safe="")
            req2 = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req2, timeout=timeout) as resp:
                detail = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(detail, dict) and str(detail.get("tag_name") or "").strip() == tag:
                chosen = detail
        except Exception:
            pass
    out["tag"] = tag
    out["notes"] = (chosen.get("body") or "").strip()
    best = _pick_asset(chosen.get("assets"), tag)
    if best is None:
        out["err"] = "这个发行版没有附带 zip（只有说明？）"
        return out
    out["asset_url"] = _asset_url(best)
    try:
        out["asset_size"] = int(best.get("size") or 0)
    except (TypeError, ValueError):
        out["asset_size"] = 0
    out["patches"] = _pick_patches(chosen.get("assets"), tag)
    out["index"] = _pick_index(chosen.get("assets"), tag)
    out["asset_urls"] = _pick_asset_urls(chosen.get("assets"))
    # 检查阶段只多拉这一份很小的索引元数据：取出 commit / 提交说明，
    # 也留给调用方估算缺失分片大小；失败不影响发版信息本身。
    if out["index"]:
        try:
            raw_index = download_raw(out["index"]["url"], timeout=timeout,
                                     max_bytes=4 * 1024 * 1024)
            man = json.loads(raw_index.decode("utf-8"))
            chunkdiff.validate_manifest(man)
            out["index_manifest"] = man
            out["commit"] = str(man.get("commit") or "").strip()[:40]
            out["commit_subject"] = str(man.get("commit_subject") or "").strip()[:200]
        except Exception:
            pass
    return out


def patch_for(info, cur):
    """从 fetch_latest() 的结果里挑出与当前版本匹配的增量补丁（没有返回 None）。"""
    if not cur:
        return None
    ck = ver_key(cur)
    for p in (info.get("patches") or []):
        if ver_key(p.get("from") or "") == ck:
            return p
    return None


# ======================================================================
# 三、下载
# ======================================================================
def download(url, timeout=60, progress=None, expect_size=0):
    """把 url 下到内存里返回 bytes。270 KB 的东西，不必落盘再读。

    ★ 大小对不上就当失败：Gitee 偶尔会返回一个 HTML 错误页（200 + 网页），
      不校验的话下一步解压会报"不是 zip"，看不出真正原因。
    """
    if not _url_ok(url):
        raise ValueError("更新包地址不安全（只允许 Gitee / GitHub HTTPS）")
    req = urllib.request.Request(url, headers=_download_headers(url))
    buf = io.BytesIO()
    with _open_url(req, timeout) as resp:
        total = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > MAX_DOWNLOAD:
            raise ValueError("更新包太大（%d 字节，上限 %d）" % (total, MAX_DOWNLOAD))
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.write(chunk)
            if buf.tell() > MAX_DOWNLOAD:
                raise ValueError("更新包太大（超过 %d 字节）" % MAX_DOWNLOAD)
            if progress:
                progress(buf.tell(), total)
    data = buf.getvalue()
    if not data:
        raise ValueError("下载到的内容是空的")
    if expect_size and len(data) != expect_size:
        raise ValueError("大小不符：期望 %d 字节，实际 %d 字节"
                         % (expect_size, len(data)))
    if not data.lstrip()[:2] == b"PK":
        raise ValueError("下载到的不是 zip（可能是错误页）")
    return data


def download_raw(url, timeout=60, progress=None, max_bytes=MAX_DOWNLOAD):
    """下载任意 Gitee / GitHub 附件（索引/分片），不做 zip 头检查。"""
    if not _url_ok(url):
        raise ValueError("更新包地址不安全（只允许 Gitee / GitHub HTTPS）")
    req = urllib.request.Request(url, headers=_download_headers(url))
    buf = io.BytesIO()
    with _open_url(req, timeout) as resp:
        total = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > max_bytes:
            raise ValueError("下载内容太大（%d 字节，上限 %d）" % (total, max_bytes))
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.write(chunk)
            if buf.tell() > max_bytes:
                raise ValueError("下载内容太大（超过 %d 字节）" % max_bytes)
            if progress:
                progress(buf.tell(), total)
    data = buf.getvalue()
    if not data:
        raise ValueError("下载到的内容是空的")
    return data


def _parse_tree_index(raw_manifest):
    """校验 tree-index-v1 并返回 (manifest, top, files)。"""
    try:
        manifest = chunkdiff.validate_manifest(raw_manifest)
    except ValueError as exc:
        raise BadPackage("内容索引不合法：%s" % exc)
    if manifest.get("kind") != "tree-index-v1":
        raise BadPackage("内容索引 kind 不支持：%r" % (manifest.get("kind"),))
    top = manifest.get("top")
    if not isinstance(top, str) or not re.match(r"^[A-Za-z0-9_.-]{1,80}$", top) \
            or top in (".", ".."):
        raise BadPackage("内容索引 top 不合法：%r" % (top,))
    files_raw = manifest.get("files")
    if not isinstance(files_raw, list) or not files_raw:
        raise BadPackage("内容索引缺少 files")
    files = []
    seen = set()
    cursor = 0
    for i, f in enumerate(files_raw):
        if not isinstance(f, dict):
            raise BadPackage("内容索引 files[%d] 不是对象" % i)
        path = _safe_rel(f.get("path"), "files[%d].path" % i)
        if path in seen:
            raise BadPackage("内容索引 files 有重复路径：%s" % path)
        seen.add(path)
        fs = f.get("size")
        fh = f.get("sha256")
        st, en = f.get("start"), f.get("end")
        if isinstance(fs, bool) or not isinstance(fs, int) or fs < 0:
            raise BadPackage("内容索引文件大小不合法：%s" % path)
        if not isinstance(fh, str) or not _SHA256_RE.match(fh.lower()):
            raise BadPackage("内容索引文件哈希不合法：%s" % path)
        if isinstance(st, bool) or isinstance(en, bool) \
                or not isinstance(st, int) or not isinstance(en, int):
            raise BadPackage("内容索引文件范围不合法：%s" % path)
        if st != cursor or en - st != fs:
            raise BadPackage("内容索引文件范围不连续：%s" % path)
        cursor = en
        files.append({"path": path, "size": fs, "sha256": fh.lower(),
                      "start": st, "end": en})
    if cursor != manifest["size"]:
        raise BadPackage("内容索引文件总大小与流大小不一致")
    return manifest, top, files


def _local_changed_files(files, base):
    """返回本地与索引不一致的文件列表（只读扫描，不下载任何东西）。"""
    changed = []
    for f in files:
        p = os.path.join(base, *f["path"].split("/"))
        data = None
        try:
            with open(p, "rb") as fh:
                data = fh.read()
        except OSError:
            data = None
        if data is None or len(data) != f["size"] \
                or _sha256_bytes(data) != f["sha256"]:
            changed.append(f)
    return changed


def _read_local_tree_file(base, rel):
    p = os.path.join(base, *rel.split("/"))
    try:
        with open(p, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _tree_local_chunk_map(files, base):
    """读取本地文件并按文件重置 CDC 建块哈希表：{(sha, len): bytes}。"""
    chunks = {}
    files_data = {}
    for f in files:
        data = _read_local_tree_file(base, f["path"])
        if data is None:
            continue
        files_data[f["path"]] = data
        for off, ln in chunkdiff.iter_chunks(data):
            blob = data[off:off + ln]
            key = (_sha256_bytes(blob), ln)
            if key not in chunks:
                chunks[key] = blob
    return files_data, chunks


def _tree_chunked_needed_parts(manifest, files, base):
    _files_data, local_chunks = _tree_local_chunk_map(files, base)
    needed = set()
    for c in manifest["chunks"]:
        if (c["h"], c["n"]) not in local_chunks:
            needed.add(c["p"])
    return needed


def _download_parts(manifest, needed_parts, asset_urls, progress=None):
    """并发下载缺失分片（固定 8 线程上限），逐个校验大小与 SHA-256。"""
    pids = sorted(needed_parts)
    if not pids:
        return {}
    jobs = []
    for pid in pids:
        pmeta = manifest["parts"][pid]
        url = (asset_urls or {}).get(pmeta["name"], "")
        if not url:
            raise BadPackage("发行版里缺少分片 %s" % pmeta["name"])
        jobs.append((pid, pmeta, url))
    total_expected = sum(pmeta["size"] for _pid, pmeta, _url in jobs)
    lock = threading.Lock()
    progress_bytes = {pid: 0 for pid, _pmeta, _url in jobs}

    def report(pid, n):
        with lock:
            progress_bytes[pid] = n
            cur = sum(progress_bytes.values())
            if progress:
                progress(cur, total_expected)

    def fetch(pid, pmeta, url):
        data = download_raw(
            url, progress=lambda n, _t: report(pid, n),
            max_bytes=min(MAX_DOWNLOAD, pmeta["size"] + 1024 * 1024))
        if len(data) != pmeta["size"] or _sha256_bytes(data) != pmeta["sha256"]:
            raise BadPackage("分片校验失败：%s" % pmeta["name"])
        return pid, data

    results = {}
    workers = min(8, len(jobs))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futures = [executor.submit(fetch, pid, pmeta, url) for pid, pmeta, url in jobs]
    try:
        for fut in concurrent.futures.as_completed(futures):
            pid, data = fut.result()
            results[pid] = data
    except Exception:
        for fut in futures:
            fut.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown(wait=True)
    return results


def _tree_chunks_by_file(manifest, files):
    """per-file-v1 的块不跨文件边界；把 chunks 切成每文件对应的块列表。"""
    chunks = manifest["chunks"]
    out = []
    idx = 0
    pos = 0
    for f in files:
        arr = []
        while pos < f["end"]:
            if idx >= len(chunks):
                raise BadPackage("内容索引块数量不足：%s" % f["path"])
            c = chunks[idx]
            if pos + c["n"] > f["end"]:
                raise BadPackage("内容索引块跨文件边界：%s" % f["path"])
            arr.append(c)
            pos += c["n"]
            idx += 1
        if pos != f["end"]:
            raise BadPackage("内容索引文件范围不连续：%s" % f["path"])
        out.append(arr)
    if idx != len(chunks):
        raise BadPackage("内容索引块多出文件范围")
    return out


def _zip_tree_bytes(top, files, local):
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in files:
            data = local.get(f["path"])
            if data is None:
                raise BadPackage("缺少文件：%s" % f["path"])
            zf.writestr(top + "/" + f["path"], data)
    return bio.getvalue()


def estimate_tree_index_download(raw_manifest, base):
    """只读扫描本地文件，算出走内容索引时需要下载多少字节的分片。"""
    manifest, _top, files = _parse_tree_index(raw_manifest)
    if manifest.get("file_chunking") == "per-file-v1":
        needed_parts = _tree_chunked_needed_parts(manifest, files, base)
    else:
        # 旧版索引块可能跨文件边界，只能按整文件 SHA 判定再取相交块。
        changed = _local_changed_files(files, base)
        changed_ranges = [(f["start"], f["end"]) for f in changed]
        needed_parts = set()
        pos = 0
        for c in manifest["chunks"]:
            cs, ce = pos, pos + c["n"]
            pos = ce
            if any(cs < b and ce > a for a, b in changed_ranges):
                needed_parts.add(c["p"])
    return sum(manifest["parts"][i]["size"] for i in needed_parts)


def _build_zip_from_chunked_tree(manifest, top, files, base, asset_urls, progress):
    _files_data, local_chunks = _tree_local_chunk_map(files, base)
    needed_parts = set()
    for c in manifest["chunks"]:
        if (c["h"], c["n"]) not in local_chunks:
            needed_parts.add(c["p"])
    part_bytes = _download_parts(manifest, needed_parts, asset_urls, progress=progress)
    chunks_by_file = _tree_chunks_by_file(manifest, files)
    local = {}
    for f, arr in zip(files, chunks_by_file):
        out = bytearray()
        for c in arr:
            blob = local_chunks.get((c["h"], c["n"]))
            if blob is None:
                part = part_bytes.get(c["p"])
                if part is None:
                    raise BadPackage("缺少分片 %d" % c["p"])
                off = c["o"]
                if off + c["n"] > len(part):
                    raise BadPackage("分片内容被截断：%s"
                                     % manifest["parts"][c["p"]]["name"])
                blob = part[off:off + c["n"]]
            out += blob
        data = bytes(out)
        if len(data) != f["size"] or _sha256_bytes(data) != f["sha256"]:
            raise BadPackage("按索引拼出的文件校验失败：%s" % f["path"])
        local[f["path"]] = data
    return _zip_tree_bytes(top, files, local)


def _build_zip_from_legacy_tree(manifest, top, files, base, asset_urls, progress):
    local = {}
    changed = []
    for f in files:
        data = _read_local_tree_file(base, f["path"])
        if data is not None and len(data) == f["size"] \
                and _sha256_bytes(data) == f["sha256"]:
            local[f["path"]] = data
        else:
            changed.append(f)

    changed_ranges = [(f["start"], f["end"]) for f in changed]
    chunk_meta = []
    pos = 0
    needed_parts = set()
    for c in manifest["chunks"]:
        cs, ce = pos, pos + c["n"]
        pos = ce
        hit = any(cs < b and ce > a for a, b in changed_ranges)
        chunk_meta.append((cs, ce, c, hit))
        if hit:
            needed_parts.add(c["p"])

    part_bytes = _download_parts(manifest, needed_parts, asset_urls, progress=progress)

    for f in changed:
        out = bytearray()
        for cs, ce, c, hit in chunk_meta:
            if not hit:
                continue
            if ce <= f["start"] or cs >= f["end"]:
                continue
            lo = max(cs, f["start"])
            hi = min(ce, f["end"])
            part = part_bytes.get(c["p"])
            if part is None:
                raise BadPackage("缺少分片 %d" % c["p"])
            off = c["o"] + (lo - cs)
            out += part[off:off + (hi - lo)]
        data = bytes(out)
        if len(data) != f["size"] or _sha256_bytes(data) != f["sha256"]:
            raise BadPackage("按索引拼出的文件校验失败：%s" % f["path"])
        local[f["path"]] = data
    return _zip_tree_bytes(top, files, local)


def build_zip_from_index(raw_manifest, base, asset_urls, progress=None):
    """按新版文件索引，用本地未变文件 + 缺失分片拼出一个完整目标 zip 字节。"""
    manifest, top, files = _parse_tree_index(raw_manifest)
    if manifest.get("file_chunking") == "per-file-v1":
        return _build_zip_from_chunked_tree(
            manifest, top, files, base, asset_urls, progress)
    return _build_zip_from_legacy_tree(
        manifest, top, files, base, asset_urls, progress)


# ======================================================================
# 四、校验 + 解压
# ======================================================================
class BadPackage(Exception):
    """zip 不合法 —— 里面不是本项目的可运行包。"""


def inspect_package(zip_path, expect_ver=""):
    """通用版校验：返回 (顶层目录名, [(zip 内路径, 相对路径), ...], 描述或 None)。

    有 release.json 就按描述里的 required / entry 校验；没有则按旧 REQUIRED 平铺兜底。
    ★ 这一层就是防"zip slip"（`../../windows/system32/x`）和"下错包"。
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise BadPackage("不是有效的 zip 文件")

    with zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise BadPackage("zip 里一个文件都没有")

        tops = set()
        for n in names:
            norm = n.replace("\\", "/")
            if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
                raise BadPackage("zip 里有绝对路径：%r" % n)
            parts = norm.split("/")
            if any(p == ".." for p in parts):
                raise BadPackage("zip 里有跳出目录的路径：%r" % n)
            if not parts[0]:
                raise BadPackage("zip 里有奇怪的路径：%r" % n)
            tops.add(parts[0])
        if len(tops) != 1:
            raise BadPackage("zip 顶层应该是唯一一个目录，实际有 %d 个：%s"
                             % (len(tops), "、".join(sorted(tops))))
        top = tops.pop()

        rels = []
        for n in names:
            norm = n.replace("\\", "/")
            rel = norm[len(top) + 1:] if norm.startswith(top + "/") else ""
            if rel:
                rels.append((n, rel))

        have = {r for _, r in rels}
        desc = _read_descriptor_from_zip(zf, rels)
        if desc is None:
            missing = [f for f in REQUIRED if f not in have]
        else:
            missing = [f for f in desc["required"] if f not in have]
            if not missing and desc["entry"] not in have:
                missing = ["release.json 指定的入口 %s" % desc["entry"]]
        if missing:
            raise BadPackage("包里缺这些关键文件：%s" % "、".join(missing))

        if expect_ver:
            try:
                with zf.open([n for n, r in rels if r == "VERSION"][0]) as f:
                    got = f.read().decode("utf-8", "replace").strip()
            except (KeyError, IndexError, OSError):
                got = ""
            if got and ver_key(got) != ver_key(expect_ver):
                raise BadPackage("包里的 VERSION 是 %r，和发行版 %r 对不上"
                                 % (got, expect_ver))
    return top, rels, desc


def inspect_zip(zip_path, expect_ver=""):
    """兼容旧调用：返回 (顶层目录名, [(zip 内路径, 相对路径), ...])。"""
    top, rels, _desc = inspect_package(zip_path, expect_ver)
    return top, rels


def extract_to(zip_path, dest_dir):
    """解压到指定目录（结构原样保留）。返回顶层目录名。"""
    top, _rels = inspect_zip(zip_path)
    os.makedirs(dest_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.filename.endswith("/"):
                continue
            norm = info.filename.replace("\\", "/")
            target = os.path.join(dest_dir, *norm.split("/"))
            # 再挡一次：拼出来的绝对路径必须落在 dest_dir 里面
            if not os.path.abspath(target).startswith(os.path.abspath(dest_dir) + os.sep):
                raise BadPackage("解压路径越界：%r" % info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    return top


def _zip_is_patch(zip_path):
    """补丁 zip 顶层带 patch.json；完整包没有。"""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for n in zf.namelist():
                norm = n.replace("\\", "/")
                if norm.endswith("/"):
                    continue
                parts = norm.split("/")
                if len(parts) == 2 and parts[1] == PATCH_META_NAME:
                    return True
    except (OSError, zipfile.BadZipFile):
        return False
    return False


def inspect_patch(zip_path, expect_ver="", expect_from="", base_dir=None):
    """校验增量补丁 zip，返回 patch 元数据；不合法抛 BadPackage。

    结构（顶层唯一目录）：
        patch.json
        files/<相对路径>   # 只包含 files 清单里声明的改动/新增文件
    patch.json: schema=1, from, to, files{rel: 旧文件 sha256 或 null},
                remove{rel: 旧文件 sha256}
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise BadPackage("不是有效的补丁 zip 文件")

    with zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise BadPackage("补丁 zip 里一个文件都没有")
        tops = set()
        for n in names:
            norm = n.replace("\\", "/")
            if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
                raise BadPackage("补丁里有绝对路径：%r" % n)
            parts = norm.split("/")
            if any(p == ".." for p in parts):
                raise BadPackage("补丁里有跳出目录的路径：%r" % n)
            if not parts[0]:
                raise BadPackage("补丁里有奇怪的路径：%r" % n)
            tops.add(parts[0])
        if len(tops) != 1:
            raise BadPackage("补丁 zip 顶层应该唯一一个目录，实际有 %d 个"
                             % len(tops))
        top = tops.pop()

        rels = {}
        for n in names:
            norm = n.replace("\\", "/")
            rel = norm[len(top) + 1:] if norm.startswith(top + "/") else ""
            if not rel:
                continue
            if rel in rels:
                raise BadPackage("补丁 zip 里有重复文件：%r" % rel)
            rels[rel] = n
        if PATCH_META_NAME not in rels:
            raise BadPackage("不是补丁包：缺 %s" % PATCH_META_NAME)

        info = zf.getinfo(rels[PATCH_META_NAME])
        if info.file_size > 64 * 1024:
            raise BadPackage("patch.json 太大了（上限 64 KB）")
        try:
            with zf.open(info) as f:
                raw = json.loads(f.read().decode("utf-8"))
        except Exception as exc:                       # noqa: BLE001
            raise BadPackage("patch.json 读不出来：%s" % exc)
        if not isinstance(raw, dict):
            raise BadPackage("patch.json 必须是 JSON 对象")
        if raw.get("schema") != PATCH_SCHEMA:
            raise BadPackage("不支持的补丁格式 schema：%r（当前只认识 %d）"
                             % (raw.get("schema"), PATCH_SCHEMA))
        from_v, to_v = raw.get("from"), raw.get("to")
        if not isinstance(from_v, str) or not from_v.strip() \
                or not isinstance(to_v, str) or not to_v.strip():
            raise BadPackage("patch.json 缺少 from / to 版本")
        from_v, to_v = from_v.strip(), to_v.strip()
        if expect_ver and ver_key(to_v) != ver_key(expect_ver):
            raise BadPackage("补丁目标版本是 %r，和发行版 %r 对不上"
                             % (to_v, expect_ver))
        if expect_from and ver_key(from_v) != ver_key(expect_from):
            raise BadPackage("补丁起始版本是 %r，和当前安装 %r 对不上"
                             % (from_v, expect_from))

        files_raw = raw.get("files")
        remove_raw = raw.get("remove", {})
        base_raw = raw.get("base", {})
        if not isinstance(files_raw, dict) or not files_raw:
            raise BadPackage("patch.json 缺少 files")
        if not isinstance(remove_raw, dict):
            raise BadPackage("patch.json 的 remove 必须是对象")
        if not isinstance(base_raw, dict):
            raise BadPackage("patch.json 的 base 必须是对象")

        def _check_rel(key, what):
            if not isinstance(key, str):
                raise BadPackage("%s 的路径必须是字符串" % what)
            rel = _safe_rel(key, what)
            if rel != key.replace("\\", "/"):
                raise BadPackage("%s 的路径未规范化：%r" % (what, key))
            first = rel.split("/")[0]
            if first in (".userdata", ".cache", ".git"):
                raise BadPackage("%s 不能碰用户/缓存目录：%s" % (what, rel))
            return rel

        files = {}
        for k, v in files_raw.items():
            rel = _check_rel(k, "patch.json files")
            if v is not None and not (isinstance(v, str) and _SHA256_RE.match(v)):
                raise BadPackage("patch.json 的旧文件哈希不合法：%s" % rel)
            if rel in files:
                raise BadPackage("patch.json 的 files 有重复路径：%s" % rel)
            files[rel] = v
        remove = {}
        for k, v in remove_raw.items():
            rel = _check_rel(k, "patch.json remove")
            if not (isinstance(v, str) and _SHA256_RE.match(v)):
                raise BadPackage("patch.json 的删除项哈希不合法：%s" % rel)
            if rel in files:
                raise BadPackage("patch.json 里同一路径又改又删：%s" % rel)
            remove[rel] = v
        base = {}
        for k, v in base_raw.items():
            rel = _check_rel(k, "patch.json base")
            if not (isinstance(v, str) and _SHA256_RE.match(v)):
                raise BadPackage("patch.json 的基线哈希不合法：%s" % rel)
            base[rel] = v
        for rel, old_hash in files.items():
            if old_hash is not None and base.get(rel) != old_hash:
                raise BadPackage("patch.json 的 files / base 基线不一致：%s" % rel)
        for rel, old_hash in remove.items():
            if base.get(rel) != old_hash:
                raise BadPackage("patch.json 的 remove / base 基线不一致：%s" % rel)
        if "VERSION" not in files:
            raise BadPackage("补丁必须包含 VERSION 的更新")

        payload = {}
        for rel, zname in rels.items():
            if rel == PATCH_META_NAME:
                continue
            if not rel.startswith(PATCH_FILES_DIR):
                raise BadPackage("补丁里有未声明文件：%r" % rel)
            prel = rel[len(PATCH_FILES_DIR):]
            prel = _safe_rel(prel, "补丁 payload 路径")
            if prel not in files:
                raise BadPackage("补丁 payload 多出未声明文件：%r" % prel)
            if prel in payload:
                raise BadPackage("补丁 payload 有重复路径：%s" % prel)
            payload[prel] = zname
        missing = sorted(set(files) - set(payload))
        if missing:
            raise BadPackage("补丁 payload 缺这些文件：%s" % "、".join(missing))

        if DESCRIPTOR_NAME in files:
            try:
                desc_raw = zf.read(payload[DESCRIPTOR_NAME]).decode("utf-8")
                desc = _norm_descriptor(json.loads(desc_raw))
            except BadPackage:
                raise
            except Exception as exc:                   # noqa: BLE001
                raise BadPackage("补丁里的 release.json 读不出来：%s" % exc)
        else:
            # 这一版和新版的布局描述完全一样：不用把 release.json 再塞进补丁，
            # 但必须能从当前安装目录读到旧描述并用同一套白名单校验。
            desc = None
            dp = os.path.join(base_dir or "", DESCRIPTOR_NAME)
            if base_dir and os.path.isfile(dp):
                try:
                    with open(dp, "rb") as fp:
                        desc = _norm_descriptor(json.loads(fp.read().decode("utf-8")))
                except BadPackage:
                    raise
                except Exception as exc:               # noqa: BLE001
                    raise BadPackage("当前目录的 release.json 读不出来：%s" % exc)
            if desc is None:
                raise BadPackage("补丁没有 release.json，当前目录也没有可用的旧描述")
        try:
            got_ver = zf.read(payload["VERSION"]).decode("utf-8", "replace").strip()
        except Exception as exc:                       # noqa: BLE001
            raise BadPackage("补丁里的 VERSION 读不出来：%s" % exc)
        if ver_key(got_ver) != ver_key(to_v):
            raise BadPackage("补丁里的 VERSION 是 %r，和 to=%r 对不上"
                             % (got_ver, to_v))

    return {"top": top, "from": from_v, "to": to_v, "files": files,
            "remove": remove, "base": base, "desc": desc, "entries": payload}


def _patch_check_base(base, meta):
    """校验当前安装目录确实是补丁的起点版本，且旧发行树逐文件字节一致。"""
    cur = read_version(base)
    if not cur or ver_key(cur) != ver_key(meta["from"]):
        raise BadPackage("补丁起始版本是 %s，当前安装是 %s"
                         % (meta["from"], cur or "（读不到 VERSION）"))
    for rel, old_hash in meta["base"].items():
        path = os.path.join(base, *rel.split("/"))
        if not os.path.isfile(path):
            raise BadPackage("补丁基线不符：当前缺少旧文件 %s" % rel)
        if _sha256_file(path) != old_hash:
            raise BadPackage("补丁基线不符：%s 已被改动，不能用增量补丁" % rel)
    for rel, old_hash in meta["files"].items():
        if old_hash is not None:
            continue
        path = os.path.join(base, *rel.split("/"))
        if os.path.exists(path):
            raise BadPackage("补丁基线不符：%s 原本不存在，但当前目录已有" % rel)


def _extract_patch_payload(zip_path, meta, stage):
    """只解压补丁声明过的 payload 文件到 stage/<相对路径>。"""
    with zipfile.ZipFile(zip_path) as zf:
        for rel, zname in meta["entries"].items():
            target = os.path.join(stage, *rel.split("/"))
            if not os.path.abspath(target).startswith(os.path.abspath(stage) + os.sep):
                raise BadPackage("补丁解压路径越界：%r" % rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(zname) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def _check_patch_stage(stage, base, meta):
    """不碰正式目录，检查补丁应用后的关键文件与改动 .py 的语法。"""
    desc = meta["desc"]

    def _present(rel):
        if rel in meta["remove"]:
            return False
        if rel in meta["files"]:
            return os.path.isfile(os.path.join(stage, *rel.split("/")))
        return os.path.isfile(os.path.join(base, *rel.split("/")))

    missing = []
    for rel in list(desc["required"]) + [desc["entry"]]:
        if rel not in missing and not _present(rel):
            missing.append(rel)
    if missing:
        raise BadPackage("补丁应用后缺关键文件：%s" % "、".join(missing))

    bad = []
    n = 0
    for rel in meta["files"]:
        if not rel.endswith(".py"):
            continue
        path = os.path.join(stage, *rel.split("/"))
        n += 1
        try:
            with open(path, "rb") as fp:
                compile(fp.read(), path, "exec")
        except SyntaxError as exc:
            bad.append("%s: %s" % (rel, exc))
    if bad:
        raise BadPackage("补丁里的代码有语法错：\n%s" % "\n".join(bad[:5]))
    return n


def _smoke_compile(dir_path, desc=None):
    """没有第二个解释器时的替补：逐文件 compile + 关键文件齐全。

    ★ 为什么不能"同进程 import 一遍"：那会把新模块塞进 sys.modules，正在跑的
      服务还持有旧模块对象，而模块级代码会二次初始化全局状态（RNG、注册表）；
      事后把 sys.modules 还原也救不回已经发生的副作用。compile() 只到字节码，
      不执行一行模块级代码，零污染。
    ★ 强度确实比真 import 弱（挡不住"缺依赖"），但 POC 里依赖只有标准库，
      而且 inspect_zip 已经查过 REQUIRED 清单 —— 缺文件在这里再查一次。
    """
    if desc is None:
        dp = os.path.join(dir_path, DESCRIPTOR_NAME)
        if os.path.isfile(dp):
            try:
                with open(dp, "rb") as fp:
                    desc = _norm_descriptor(json.loads(fp.read().decode("utf-8")))
            except BadPackage:
                raise
            except Exception as exc:               # noqa: BLE001
                raise BadPackage("release.json 读不出来：%s" % exc)
    required = desc["required"] if desc else REQUIRED
    missing = []
    for n in required:
        if not os.path.isfile(os.path.join(dir_path, *n.split("/"))):
            missing.append(n)
    if missing:
        raise BadPackage("解压后缺关键文件：%s" % ", ".join(missing))
    bad = []
    n = 0
    for root, _dirs, files in os.walk(dir_path):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            n += 1
            try:
                with open(path, "rb") as fp:
                    compile(fp.read(), path, "exec")
            except SyntaxError as exc:
                bad.append("%s: %s" % (os.path.relpath(path, dir_path), exc))
    if bad:
        raise BadPackage("解压出来的代码有语法错：\n%s" % "\n".join(bad[:5]))
    return n


def _real_interpreter():
    """sys.executable 是不是一个**真能起进程**的 Python。不是就返回空串。

    ★★【0.2.5】0.2.3 这里只判了 `os.path.isfile(exe)` —— 安卓 POC 上
      sys.executable 指向 `<home>/lib/python3.13/poc_bridge.py`（PyConfig 只设了
      program_name），**那个文件是存在的**，判据轻松通过，于是真去
      `subprocess.run([poc_bridge.py, ...])`，`.py` 没有执行位 → execve 返回 EACCES：
        PermissionError: [Errno 13] Permission denied: '.../poc_bridge.py'
      这正是 0.2.4 真机「下载成功、覆盖报错」的真因。**跟文件权限无关** ——
      那个文件 Java 侧刚写过，好得很，别去 chmod 它。
    ★ 三条一起判：是文件、不以 .py 结尾、有执行位。
      PC 上 python.exe 三条全过，行为一点不变；安卓 POC 第一条过、后两条不过。
    """
    exe = sys.executable or ""
    if not exe or not os.path.isfile(exe):
        return ""
    if exe.lower().endswith((".py", ".pyw")):
        return ""
    if not os.access(exe, os.X_OK):
        return ""
    return exe


def smoke_import(dir_path, timeout=90, desc=None):
    """把"包坏了"挡在覆盖之前：逐文件 compile，不执行下载包里的代码。

    ★ 更新包 authenticity 靠 HTTPS + 来源白名单，不能靠"先跑一下试试"。
      旧实现会起子进程 import 整包 —— 等于在覆盖前就执行了下载到的代码；
      现在只 compile 到字节码，语法错 / 缺关键文件照样拦下。
    ★ timeout 保留在签名里兼容旧调用；函数不再起子进程。
    """
    _smoke_compile(dir_path, desc=desc)


# ======================================================================
# 五、安装（备份 + 覆盖）
# ======================================================================
def backup_files(base, rels, old_ver):
    """把即将被覆盖的旧文件复制到 .cache/_backup/v旧_时间戳/ 下，返回备份目录。

    ★ 只备份**存在且会被覆盖**的文件 —— 备份目录的大小≈变化量，
      不会每升一版就多 270 KB 的死重量。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = "%s_%s" % (old_ver or "unknown", stamp)
    dest = os.path.join(base, BACKUP_DIR, name)
    n = 0
    for rel in rels:
        src = os.path.join(base, *rel.split("/"))
        if not os.path.isfile(src):
            continue
        dst = os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # ★ 0.2.5：copy2 会把源文件的权限位一起带走 —— 目标若是只读，
        #   备份也跟着只读，将来回滚反倒写不回去。备份只要内容。
        shutil.copyfile(src, dst)
        n += 1
    return dest, n


def _perm(path):
    """看权限用：出错时把 0644/0444 这种信息带进异常，别再只给一句 Errno 13。"""
    try:
        return oct(stat.S_IMODE(os.stat(path).st_mode))
    except OSError:
        return "?"


def _put(tmp, dst):
    """把已经写好的 tmp 原子替换成 dst。

    ★★【0.2.5】为什么不用 shutil.copyfile(src, dst) 直接覆盖（真机踩的）：
      copyfile 是「打开目标 → 截断 → 重写」，**目标文件只要不可写就 EACCES**，
      连"能不能改"都没机会争辩。而 rename 只需要**目录**可写 ——
      目标只读照样换得掉，而且是原子的（截断重写写到一半崩溃 = 半个文件）。
    ★ 三层退路：rename → 解锁后 rename → 整份拷贝。最后失败才抛，
      并且把两个原因和目标/目录权限一起写进消息，省得下次又靠猜。
    """
    try:
        os.replace(tmp, dst)
        return
    except OSError:
        pass
    d = os.path.dirname(dst) or "."
    for p in (d, dst):
        try:
            os.chmod(p, 0o755 if os.path.isdir(p) else 0o644)
        except OSError:
            pass
    try:
        os.replace(tmp, dst)
        return
    except OSError as exc:
        last = exc
    try:
        with open(tmp, "rb") as fsrc, open(dst, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
    except OSError:
        raise OSError(
            "%s 落不了盘（rename 与拷贝都失败：%s；目标 %s，目录 %s）"
            % (dst, last, _perm(dst), _perm(d)),
            getattr(last, "errno", None) or errno.EACCES)


def install(binary, base=None, expect_ver="", old_ver=""):
    """把 zip 的**字节**装到 base 目录。返回 dict(backup, files, top)。

    顺序（每一步都可以失败退出，且退出时磁盘仍是"全部旧"或"全部新"）：
        ① inspect_zip 校验结构 → ② 解压到临时目录 + import 试跑
        → ③ 备份将被覆盖的旧文件 → ④ 先全部写到 <目标>.pvpnew
        → ⑤ 统一 rename 替换（失败则按备份回滚已替换的那几个）
    ★ 第 ④/⑤ 步分开，是 0.2.5 改的：合在一起（写完一个立刻覆盖）
      一旦第 N 个文件失败，磁盘就是「前 N-1 个新、后面全旧」——
      既不是"全旧"也不是"全新"，正是这轮真机 PermissionError 暴露的。
      tmp 名上什么都没有，写它不碰目标文件的权限位（目标只读也写得进去）。
    ★★【v0.83.5】0.2.5 只保证了"失败时删掉还没换的 .pvpnew"，**已经换上去的
      前 N 个不回滚** —— 第 36 个失败时 VERSION 已变新、代码还是旧的。
      现在按 ③ 的备份把已替换的逐个改回去，原本不存在的文件删掉。
    ★★【v0.83.5】tmp 目录不再固定：每次 install 一个独立目录（`mkstemp` 的家），
      并加进程内互斥锁。网页"检查更新"与壳的"更新游戏内容"同时点的时候，
      以前共用 `_update_tmp`、互相 rmtree → 一个必然 PermissionError/装半包。
    """
    with _INSTALL_LOCK:
        return _install_locked(binary, base, expect_ver, old_ver)


def _apply_plan(base, old_ver, payload, cleanup, desc, top, via):
    """把一组“目标相对路径 → 暂存源文件”原子地装到 base；失败整体回滚。

    ★ 完整包和增量补丁共用这一层：先写 .pvpnew，再统一替换，最后清理旧文件。
      任何一步失败都会按备份把已替换的和已删除的都还原。
    """
    rel_list = [rel for rel, _src in payload]
    cleanup = [r for r in cleanup if r not in set(rel_list)]
    backup_rels = list(rel_list)
    for rel in cleanup:
        if rel not in backup_rels:
            backup_rels.append(rel)
    backup, n_backup = backup_files(base, backup_rels, old_ver)

    staged = []
    touched = []
    removed = []
    try:
        # ④ 先全部落到 <目标>.pvpnew —— 正式目录此刻一个字节都没动
        for rel, src in payload:
            dst = os.path.join(base, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".pvpnew"
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)       # 上次失败留下的
                except OSError:
                    pass
            # ★ 二进制复制：bat 是 GBK+CRLF，任何"按文本读写"都会把它弄坏
            shutil.copyfile(src, tmp)
            staged.append((tmp, dst))
        # ⑤ 统一替换
        for tmp, dst in staged:
            _put(tmp, dst)
            touched.append(dst)
        # ⑥ 按包描述/补丁删除清单清理旧文件（已先备份；失败不影响新版本可用）
        for rel in cleanup:
            dst = os.path.join(base, *rel.split("/"))
            if not os.path.isfile(dst):
                continue
            try:
                os.remove(dst)
                removed.append(rel)
                touched.append(dst)
            except OSError:
                pass
    except BaseException:
        for tmp, _dst in staged:
            try:
                os.remove(tmp)
            except OSError:
                pass
        _rollback(base, backup, touched)
        raise
    return {"backup": backup, "backup_files": n_backup,
            "files": len(staged), "top": top, "via": via,
            "layout": desc["layout"] if desc else "flat",
            "entry": desc["entry"] if desc else "webui.py",
            "removed": removed}


def _install_locked(binary, base, expect_ver, old_ver):
    base = base or BASE_DIR
    tmp_parent = os.path.join(base, UPDATE_TMP)
    os.makedirs(tmp_parent, exist_ok=True)
    tmp_root = tempfile.mkdtemp(prefix="run-", dir=tmp_parent)

    zip_path = os.path.join(tmp_root, "download.zip")
    with open(zip_path, "wb") as f:
        f.write(binary)

    try:
        if _zip_is_patch(zip_path):
            cur_now = old_ver or read_version(base)
            meta = inspect_patch(zip_path, expect_ver=expect_ver,
                                 expect_from=cur_now, base_dir=base)
            _patch_check_base(base, meta)
            stage = os.path.join(tmp_root, "stage")
            _extract_patch_payload(zip_path, meta, stage)
            _check_patch_stage(stage, base, meta)
            payload = [(rel, os.path.join(stage, *rel.split("/")))
                       for rel in sorted(meta["files"])]
            res = _apply_plan(base, cur_now, payload, sorted(meta["remove"]),
                              meta["desc"], meta["top"], "patch")
            res["from"] = meta["from"]
            res["to"] = meta["to"]
            return res

        top, rels, desc = inspect_package(zip_path, expect_ver)
        stage = os.path.join(tmp_root, "stage")
        extract_to(zip_path, stage)
        smoke_import(os.path.join(stage, top), desc=desc)

        cleanup = list(desc["cleanup"]) if desc else []
        payload = [(rel, os.path.join(stage, top, *rel.split("/")))
                   for _, rel in rels]
        return _apply_plan(base, old_ver, payload, cleanup, desc, top, "full")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
        # 父目录空了就收掉（留着也不影响，但"更新完什么都不剩"更好排查）
        try:
            os.rmdir(tmp_parent)
        except OSError:
            pass


def _rollback(base, backup, replaced):
    """把已经换上去的文件按备份改回去；备份里没有的（原本不存在）删掉。

    ★ 只回滚 `replaced` 里记录成功的那些 —— 第 N 个 rename 失败时，
      第 N 个目标本身没被动过（rename 是原子的），不用管它。
    ★ 回滚自己也可能失败（目录权限），失败就保持原样 —— 此时磁盘确实可能是
      "半新半旧"，但至少不假装干净：调用方拿到的是原始异常。
    """
    for dst in reversed(replaced):
        rel = os.path.relpath(dst, base).replace("\\", "/")
        src = os.path.join(backup, *rel.split("/"))
        try:
            if os.path.isfile(src):
                tmp = dst + ".pvpold"
                shutil.copyfile(src, tmp)
                _put(tmp, dst)
            else:
                os.remove(dst)
        except OSError:
            pass


# ======================================================================
# 五之二、更新后把所在文件夹改名成新版本号
# ======================================================================
def rename_plan(base=None, new_ver=""):
    """算出"文件夹名里那个版本号该换成什么"。返回 (旧路径, 新路径) 或 None。

    只处理【名字里本来就带 vX.Y】的文件夹（如 `plant-vs-plant-v0.72`）——
    那是"解压出来的包"的命名，更新完让它跟上版本号，免得看着还以为没升。
    用户自己起的名字（"植物斗争""我的游戏"）**一律不动**，那是他的东西。
    """
    base = os.path.abspath(base or BASE_DIR)
    name = os.path.basename(base.rstrip("\\/"))
    m = re.search(r"v\d+(?:\.\d+)+", name)
    if not m or not new_ver:
        return None
    new_name = name[:m.start()] + new_ver + name[m.end():]
    if new_name == name:
        return None
    new_path = os.path.join(os.path.dirname(base), new_name)
    if os.path.exists(new_path):
        return None                      # 同名目录已存在，别去覆盖别人的
    return base, new_path


# 助手脚本：隔 0.5 秒试一次，直到那个窗口关掉（最多等 5 分钟）。
# 写成独立进程而不是线程 —— 要等的是"本进程退出"，同一进程里等不到。
_RENAME_HELPER = r'''
import os, sys, time
old, new = sys.argv[1], sys.argv[2]
deadline = time.time() + 300
while time.time() < deadline:
    if not os.path.exists(old):
        break
    try:
        os.rename(old, new)
        break
    except OSError:
        time.sleep(0.5)
'''


def schedule_rename(base=None, new_ver="", quiet=False):
    """把"改名"这件事交给一个脱离出去的助手进程去等。

    ★★ 为什么不能就地改：Windows 下，一个目录只要还是某个进程的**当前工作目录**
       就改不了名（cmd.exe 和 python 都算）。而更新完的那一刻，用户面前那个窗口
       的 CWD 正是它 —— 直接 os.rename 必然 PermissionError。
       所以：助手进程的 cwd 放在**父目录**，它不锁目标，等那个窗口关掉/程序重启
       之后（锁一松）立刻改掉。
    ★ 失败绝不影响任何东西：最坏结果只是名字没改上，游戏照常跑。
    """
    pair = rename_plan(base, new_ver)
    if not pair:
        return None
    old, new = pair
    flags = 0
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：不跟着本进程一起死，
        # 也不抢控制台（否则关窗口时会被一起带走）
        flags = 0x00000008 | 0x00000200
    try:
        subprocess.Popen(
            [sys.executable, "-c", _RENAME_HELPER, old, new],
            cwd=os.path.dirname(old) or None,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    except Exception as exc:                       # noqa: BLE001
        if not quiet:
            print("  （文件夹改名没排上：%s —— 手动改成 %s 也行）"
                  % (exc, os.path.basename(new)))
        return None
    return old, new


# ======================================================================
# 六、命令行
# ======================================================================
def _progress(done, total):
    if total:
        sys.stdout.write("\r  下载中 %d%%（%d/%d 字节）"
                         % (done * 100 // total, done, total))
    else:
        sys.stdout.write("\r  下载中 %d 字节" % done)
    sys.stdout.flush()


def plan(base=None, pref=None):
    """检查（不安装）。返回 (cur, info, has_update)。"""
    base = base or BASE_DIR
    cur = read_version(base)
    if pref is None:
        pref = read_channel_pref(base)
    info = fetch_latest(current=cur, pref=pref, base=base)
    has = bool(info["tag"]) and ver_key(info["tag"]) > ver_key(cur)
    return cur, info, has


USAGE = """updater.py —— 检查更新 / 自动安装（Gitee / GitHub 公开发行版）

用法：
    python src/updater.py              检查 →（有新版就问一句）→ 下载 → 安装
    python src/updater.py --check      只检查：有新版的退出码 1，已最新 0
    python src/updater.py --yes  /  -y 不询问，直接装（给脚本 / bat 用）
    python src/updater.py --dry-run    只下载 + 校验，绝不覆盖
    python src/updater.py --json-check / --json-install
                                      给桌面壳调用：结果输出一行 JSON，不交互
    python src/updater.py -h / --help  看这段说明

它只覆盖 zip / 补丁里真实存在的那些文件：.userdata/、dist/、.cache/ 一律不碰。
更新通道默认跟随当前版本：正式版只收正式版；带 `-test` 的版本可收测试版和最终正式版。
可在设置页手动切换稳定/测试通道（保存在 .cache/update-channel.txt，优先于版本号）。
更新源默认 Gitee，可切 GitHub（保存在 .cache/update-source.txt）。
完整包装完必须关掉程序重新打开（或壳里停全部服务）—— 现在跑的仍然是旧代码。
"""


def check_info_payload(base=None, pref=None):
    """桌面壳「检查本体更新」用：返回可 JSON 序列化的检查结果。"""
    base = base or BASE_DIR
    cur = read_version(base)
    if pref is None:
        pref = read_channel_pref(base)
    ch = effective_channel(cur, pref)
    payload = {"ok": False, "has_update": False, "version": cur,
               "latest": "", "channel": ch, "channel_pref": pref,
               "source": effective_source(read_source_pref(base)),
               "notes": "", "can_update": False, "size": 0, "err": "",
               "commit": "", "commit_subject": "", "download_size": 0}
    if not ch:
        payload["err"] = "当前版本号读不出来，无法判断更新通道"
        return payload
    info = fetch_latest(current=cur, pref=pref, base=base)
    if info["err"]:
        payload["err"] = info["err"]
        return payload
    latest = info["tag"]
    has = bool(latest) and ver_key(latest) > ver_key(cur)
    download_size = 0
    if has and info.get("index_manifest"):
        try:
            download_size = estimate_tree_index_download(info["index_manifest"], base)
        except Exception:
            download_size = 0
    if not download_size:
        download_size = info.get("asset_size") or 0
    payload.update({
        "ok": True,
        "has_update": has,
        "latest": latest,
        "channel": info.get("channel") or ch,
        "source": info.get("source") or payload["source"],
        "notes": info["notes"],
        "can_update": bool(has and info["asset_url"]),
        "size": info["asset_size"] or 0,
        "commit": info.get("commit") or "",
        "commit_subject": info.get("commit_subject") or "",
        "download_size": download_size,
    })
    return payload


def install_latest_payload(base=None, pref=None, progress=None):
    """桌面壳/安卓桥接「更新本体」用：检查并安装，优先增量补丁，失败回退完整包。

    progress(done, total) 可选：下载阶段逐块回调，桌面壳浮窗用它画进度条。
    """
    base = base or BASE_DIR
    cur = read_version(base)
    if pref is None:
        pref = read_channel_pref(base)
    ch = effective_channel(cur, pref)
    payload = {"ok": False, "from": cur, "to": "", "backup": "",
               "files": 0, "backup_files": 0, "via": "", "fallback": False,
               "patch_err": "", "channel": ch, "need_restart": True, "err": ""}
    if not ch:
        payload["err"] = "当前版本号读不出来，无法判断更新通道"
        return payload
    info = fetch_latest(current=cur, pref=pref, base=base)
    if info["err"]:
        payload["err"] = info["err"]
        return payload
    if not info["tag"] or ver_key(info["tag"]) <= ver_key(cur):
        payload["err"] = "已是最新（%s）" % (cur or "未知版本")
        return payload
    if not info["asset_url"] and not patch_for(info, cur):
        payload["err"] = "这个发行版没有可用的更新包"
        return payload
    try:
        res = install_update(info, base=base, cur=cur, progress=progress)
    except Exception as exc:                           # noqa: BLE001
        payload["err"] = "%s: %s" % (type(exc).__name__, exc)
        return payload
    payload.update({
        "ok": True,
        "from": cur,
        "to": info["tag"],
        "backup": res.get("backup") or "",
        "files": int(res.get("files") or 0),
        "backup_files": int(res.get("backup_files") or 0),
        "via": res.get("via") or "full",
        "fallback": bool(res.get("fallback")),
        "patch_err": res.get("patch_err") or "",
        "channel": info.get("channel") or ch,
    })
    return payload


def dry_run(binary, tag, base=None):
    """只下载 + 校验，不覆盖；临时目录每次独立，失败也只清自己。

    【2026-12-14】以前固定用 `.cache/_update_tmp`，finally 里整目录 rmtree；
    和另一个进程的 install()（它用 `run-xxxx/` 子目录）并发时，会把对方正在
    使用的暂存目录一起删掉 → PermissionError / 装半包。现在和 install() 一样：
    每次 `mkdtemp(prefix="dry-", dir=tmp_parent)`，只删自己这个子目录。
    ★ 支持完整包与增量补丁：补丁需要按当前 base 的 VERSION/旧文件哈希校验基线，
      仍然一个字节都不写正式目录。
    """
    base = base or BASE_DIR
    tmp_parent = os.path.join(base, UPDATE_TMP)
    os.makedirs(tmp_parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="dry-", dir=tmp_parent)
    try:
        p = os.path.join(tmp, "dry.zip")
        with open(p, "wb") as f:
            f.write(binary)
        if _zip_is_patch(p):
            cur_now = read_version(base)
            meta = inspect_patch(p, expect_ver=tag, expect_from=cur_now, base_dir=base)
            _patch_check_base(base, meta)
            stage = os.path.join(tmp, "stage")
            _extract_patch_payload(p, meta, stage)
            _check_patch_stage(stage, base, meta)
            return "patch"
        top, rels, desc = inspect_package(p, tag)
        stage = os.path.join(tmp, "stage")
        extract_to(p, stage)
        smoke_import(os.path.join(stage, top), desc=desc)
        return "full"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def install_update(info, base=None, cur="", progress=None, dry=False):
    """按 fetch_latest() 结果安装：优先内容索引，失败回退完整包（兼容旧发行版补丁）。

    返回 install() 的结果（附 via / fallback / patch_err）；dry=True 时只校验，
    返回 dict(dry=True, via, fallback, patch_err, bytes)。
    """
    base = base or BASE_DIR
    cur = cur or read_version(base)
    tag = (info.get("tag") or "").strip()
    index_err = ""
    idx = info.get("index")
    if idx:
        try:
            raw = json.loads(download_raw(idx["url"]).decode("utf-8"))
            binary = build_zip_from_index(raw, base, info.get("asset_urls") or {},
                                          progress=progress)
            if dry:
                dry_run(binary, tag, base=base)
                return {"dry": True, "via": "index", "fallback": False,
                        "patch_err": "", "bytes": len(binary)}
            res = install(binary, base=base, expect_ver=tag, old_ver=cur)
            res["via"] = "index"
            res["fallback"] = False
            res["patch_err"] = ""
            return res
        except Exception as exc:                       # noqa: BLE001
            index_err = "%s: %s" % (type(exc).__name__, exc)

    patch = patch_for(info, cur)
    patch_err = index_err
    if patch:
        try:
            binary = download(patch["url"], progress=progress,
                              expect_size=patch.get("size") or 0)
            if dry:
                dry_run(binary, tag, base=base)
                return {"dry": True, "via": "patch", "fallback": False,
                        "patch_err": "", "bytes": len(binary)}
            res = install(binary, base=base, expect_ver=tag, old_ver=cur)
            res["via"] = "patch"
            res["fallback"] = False
            res["patch_err"] = ""
            return res
        except Exception as exc:                       # noqa: BLE001
            patch_err = "%s: %s" % (type(exc).__name__, exc)

    if not info.get("asset_url"):
        raise BadPackage("这个发行版没有附带完整 zip，且没有可用内容索引")
    binary = download(info["asset_url"], progress=progress,
                      expect_size=info.get("asset_size") or 0)
    if dry:
        dry_run(binary, tag, base=base)
        return {"dry": True, "via": "full", "fallback": bool(patch_err),
                "patch_err": patch_err, "bytes": len(binary)}
    res = install(binary, base=base, expect_ver=tag, old_ver=cur)
    res["via"] = "full"
    res["fallback"] = bool(patch_err)
    res["patch_err"] = patch_err
    return res


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    if "--json-check" in argv or "--json-install" in argv:
        if "--json-install" in argv:
            payload = install_latest_payload()
        else:
            payload = check_info_payload()
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if payload.get("ok") else 1
    only_check = "--check" in argv
    assume_yes = "--yes" in argv or "-y" in argv
    dry = "--dry-run" in argv

    print("植物斗争 —— 检查更新")
    print("-" * 46)
    cur, info, has = plan()
    print("  当前版本：%s" % (cur or "（读不到 VERSION）"))
    if info["err"]:
        print("  查不到更新信息：%s" % info["err"])
        print("  发布页：%s" % (info.get("page") or RELEASES_PAGE))
        return 2
    print("  最新版本：%s" % info["tag"])
    if not has:
        print("\n已是最新，不用更新。")
        return 0
    if only_check:
        print("\n有新版本 %s（当前 %s）。" % (info["tag"], cur))
        if info["notes"]:
            print("-" * 46)
            print(info["notes"][:1500])
        return 1

    if info["notes"]:
        print("-" * 46)
        print(info["notes"][:1500])
    print("-" * 46)

    if not assume_yes:
        try:
            ans = input("要更新到 %s 吗？[Y/n] " % info["tag"]).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return 3
        if ans and ans not in ("y", "yes", "是", "1"):
            print("已取消。")
            return 3

    try:
        src = None
        if info.get("index"):
            src = {"url": info["index"]["url"], "label": "内容索引"}
        else:
            p = patch_for(info, cur)
            if p:
                src = {"url": p["url"], "label": "增量补丁"}
        print("\n下载 %s（%s）…" % (
            src["url"] if src else info["asset_url"],
            src["label"] if src else "完整包"))
        r = install_update(info, cur=cur, progress=_progress, dry=dry)
        print("\n  下载/校验/安装完成")
        if dry:
            # 只校验，不覆盖；临时目录独立，别碰并发 install 的暂存目录
            if r.get("fallback"):
                print("  （内容索引/增量补丁不可用，已改用完整包：%s）" % r["patch_err"])
            print("校验通过（%s；--dry-run：没有覆盖任何文件）。"
                  % {"index": "内容索引", "patch": "增量补丁"}.get(r.get("via"), "完整包"))
            return 0

        if r.get("fallback"):
            print("  （内容索引/增量补丁不可用，已回退完整包：%s）" % r["patch_err"])
        print("  本次方式：%s"
              % {"index": "内容索引", "patch": "增量补丁"}.get(r.get("via"), "完整包"))
        print("  覆盖 %d 个文件（备份 %d 个 → %s）"
              % (r["files"], r["backup_files"], r["backup"]))
        print("\n已更新到 %s。" % info["tag"])
        rp = schedule_rename(new_ver=info["tag"])
        if rp:
            print("  这个文件夹会在窗口关掉后自动改名：%s → %s"
                  % (os.path.basename(rp[0]), os.path.basename(rp[1])))
        print("★ 请【关掉程序重新打开】才生效 —— 现在跑的仍然是旧代码。")
        return 0
    except BadPackage as exc:
        print("\n[失败] 这个包不能用：%s" % exc)
        print("没有改动任何文件。")
        return 4
    except Exception as exc:
        print("\n[失败] %s: %s" % (type(exc).__name__, exc))
        print("如果已经覆盖了一部分，旧文件在 .cache/_backup/ 下。")
        return 5


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
