# -*- coding: utf-8 -*-
"""chunkdiff.py —— 内容定义分块索引（APK / 桌面壳 exe / 游戏包通用）

思路：每次发布只对目标文件生成一份 manifest（块哈希 → 分片位置）+ 若干分片附件。
客户端对自己的本地旧文件做同样分块，只下载包含缺失块的分片，再按顺序拼回
字节完全一致的新文件。没有任何「旧版→新版」两两补丁，发布成本是 O(文件大小)。

分块算法 gear-cdc-v1（Python / Java / Rust 必须逐位一致）：
    h = ((h << 1) + GEAR[b]) & 0xFFFFFFFF   （不随块边界清零，32 字节后自动脱敏）
    当前块长度 >= MIN 且 (h & MASK) == 0，或长度 >= MAX 时切块。

分片：默认把块按目标顺序依次放进分片；也可以传入逻辑分组 spans，把同一功能组的
块装进同一批分片（组内顺序不变，组间重排）。分片不要求是目标文件的连续区间，
manifest 里的 `chunks` 仍按目标顺序给出 (h, n, p, o)，客户端按 p/o 取块即可。

游戏文件树还可以按文件重置 CDC（`build_tree_manifest`）：块不再跨文件边界，
每个文件单独分块；客户端逐文件切块做哈希匹配，就能只下载真正变化的块。
"""
import hashlib
import json
import os
import re

SCHEMA = 1
ALGORITHM = "gear-cdc-v1"
MIN_CHUNK = 4096
MAX_CHUNK = 32768
AVG_MASK = 0x3FFF          # 16384 期望步长
PART_SIZE = 128 * 1024
MAX_PART_SIZE = 8 * 1024 * 1024
MAX_CHUNKS = 200000
MAX_PARTS = 4096
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")

GEAR = tuple((((i * 0x9E3779B1) ^ 0x85EBCA6B) & 0xFFFFFFFF) for i in range(256))


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def iter_chunks(data):
    """按 gear-cdc-v1 切块，yield (offset, length)。"""
    h = 0
    start = 0
    for i, b in enumerate(data):
        h = ((h << 1) + GEAR[b]) & 0xFFFFFFFF
        n = i - start + 1
        if n >= MAX_CHUNK or (n >= MIN_CHUNK and (h & AVG_MASK) == 0):
            yield start, n
            start = i + 1
    if start < len(data):
        yield start, len(data) - start


def iter_chunks_range(data, start, end):
    """在 [start, end) 子区间内重置状态做 gear-cdc-v1 切块，返回绝对偏移。"""
    if start < 0 or end < start or end > len(data):
        raise ValueError("分块区间不合法")
    h = 0
    cs = start
    for i in range(start, end):
        h = ((h << 1) + GEAR[data[i]]) & 0xFFFFFFFF
        n = i - cs + 1
        if n >= MAX_CHUNK or (n >= MIN_CHUNK and (h & AVG_MASK) == 0):
            yield cs, n
            cs = i + 1
    if cs < end:
        yield cs, end - cs


def tree_group(path):
    """游戏树分组：顶层目录一组；根目录文件各自单独一组（避免小文件被大分片连坐）。"""
    if "/" not in path:
        return "root:" + path
    return path.split("/", 1)[0]


def _normalize_spans(data_len, spans):
    out = []
    for i, sp in enumerate(spans or []):
        if not isinstance(sp, (tuple, list)) or len(sp) != 3:
            raise ValueError("spans[%d] 必须是 (start, end, group)" % i)
        st, en, g = sp
        if isinstance(st, bool) or isinstance(en, bool) or not isinstance(st, int) \
                or not isinstance(en, int) or st < 0 or en < st or en > data_len:
            raise ValueError("spans[%d] 起止范围不合法" % i)
        if not isinstance(g, str) or not g:
            raise ValueError("spans[%d] 分组名不能为空" % i)
        if en > st:
            out.append((st, en, g))
    out.sort(key=lambda x: (x[0], x[1]))
    prev_end = 0
    for st, en, _g in out:
        if st < prev_end:
            raise ValueError("spans 区间不能重叠")
        prev_end = en
    return out


def _classify_chunk(off, ln, spans):
    """把整个数据流里的块归到重叠字节最多的分组；并列时取靠前的分组。"""
    ce = off + ln
    overlaps = {}
    best_g = "other"
    best_ov = 0
    for st, en, g in spans:
        if en <= off:
            continue
        if st >= ce:
            break
        a = off if off > st else st
        b = ce if ce < en else en
        if b > a:
            ov = overlaps.get(g, 0) + (b - a)
            overlaps[g] = ov
            if ov > best_ov:
                best_ov = ov
                best_g = g
    return best_g


def local_chunk_map(data):
    """本地文件的块哈希 → (offset, length)；重复哈希保留首个即可。"""
    out = {}
    for off, ln in iter_chunks(data):
        h = sha256_hex(data[off:off + ln])
        if h not in out:
            out[h] = (off, ln)
    return out


def build_manifest(data, target_name, version="", part_size=PART_SIZE, extra=None,
                   spans=None, reset_groups=False):
    """生成 manifest dict 与分片字节列表 [(文件名, bytes)]。

    spans: [(start, end, group)]，必须按目标字节范围不重叠；
      - reset_groups=False：对整份数据做 CDC，再按重叠字节数把块归到分组；
      - reset_groups=True：对每个 span 重置 CDC 切块，块不会跨 span 边界。
    分组后 part 只在组内装块，组间不会混装；manifest.chunks 仍按目标顺序排列。
    """
    if not isinstance(target_name, str) or not target_name:
        raise ValueError("target_name 不能为空")
    if part_size <= 0 or part_size > MAX_PART_SIZE:
        raise ValueError("part_size 不合法")
    norm_spans = _normalize_spans(len(data), spans) if spans else []

    raw_entries = []  # (off, len, group)
    if not norm_spans:
        for off, ln in iter_chunks(data):
            raw_entries.append((off, ln, "all"))
    elif reset_groups:
        cursor = 0
        for st, en, g in norm_spans:
            if st > cursor:
                for off, ln in iter_chunks_range(data, cursor, st):
                    raw_entries.append((off, ln, "other"))
            for off, ln in iter_chunks_range(data, st, en):
                raw_entries.append((off, ln, g))
            cursor = en
        if cursor < len(data):
            for off, ln in iter_chunks_range(data, cursor, len(data)):
                raw_entries.append((off, ln, "other"))
    else:
        for off, ln in iter_chunks(data):
            raw_entries.append((off, ln, _classify_chunk(off, ln, norm_spans)))

    blocks = []
    for off, ln, g in raw_entries:
        blob = data[off:off + ln]
        blocks.append((sha256_hex(blob), ln, blob, g))

    # 按分组首次出现顺序装 part；同一组内保持目标顺序。
    group_indices = {}
    group_order = []
    for i, (_h, _ln, _blob, g) in enumerate(blocks):
        if g not in group_indices:
            group_indices[g] = []
            group_order.append(g)
        group_indices[g].append(i)

    placements = [None] * len(blocks)
    parts_bytes = []
    part_groups = []
    for g in group_order:
        cur = bytearray()
        cur_off = 0
        cur_pid = None
        for i in group_indices[g]:
            _h, ln, blob, _g = blocks[i]
            if cur and len(cur) + ln > part_size:
                parts_bytes.append(bytes(cur))
                part_groups.append(g)
                cur = bytearray()
                cur_off = 0
                cur_pid = None
            if cur_pid is None:
                cur_pid = len(parts_bytes)
                cur_off = 0
            placements[i] = (cur_pid, cur_off)
            cur += blob
            cur_off += ln
        if cur:
            parts_bytes.append(bytes(cur))
            part_groups.append(g)

    chunks = []
    for i, (h, ln, _blob, _g) in enumerate(blocks):
        pid, off = placements[i]
        chunks.append({"h": h, "n": ln, "p": pid, "o": off})

    parts = []
    part_files = []
    for i, blob in enumerate(parts_bytes):
        name = "%s.part%03d.bin" % (target_name, i)
        pmeta = {"name": name, "size": len(blob), "sha256": sha256_hex(blob)}
        if norm_spans:
            pmeta["group"] = part_groups[i]
        parts.append(pmeta)
        part_files.append((name, blob))

    manifest = {
        "schema": SCHEMA,
        "algorithm": ALGORITHM,
        "min": MIN_CHUNK,
        "avg_mask": AVG_MASK,
        "max": MAX_CHUNK,
        "target": target_name,
        "version": version or "",
        "size": len(data),
        "sha256": sha256_hex(data),
        "parts": parts,
        "chunks": chunks,
    }
    if norm_spans:
        manifest["grouped"] = True
        if reset_groups:
            manifest["file_chunking"] = "per-file-v1"
    if extra:
        for k, v in extra.items():
            if k not in manifest:
                manifest[k] = v
    return manifest, part_files


def build_tree_manifest(tree, target_name, version="", top="", part_size=PART_SIZE,
                        extra=None):
    """对 {相对路径: bytes} 的游戏文件树生成按文件重置 CDC、按路径分组的 manifest。"""
    stream = bytearray()
    files = []
    spans = []
    for rel in sorted(tree):
        blob = tree[rel]
        if not isinstance(blob, (bytes, bytearray)):
            raise ValueError("文件内容不是 bytes：%s" % rel)
        st = len(stream)
        stream += blob
        en = len(stream)
        files.append({
            "path": rel, "size": len(blob), "sha256": sha256_hex(blob),
            "start": st, "end": en,
        })
        if en > st:
            spans.append((st, en, tree_group(rel)))
    ext = dict(extra or {})
    ext.update({
        "kind": "tree-index-v1", "top": top, "files": files,
        "file_chunking": "per-file-v1",
    })
    return build_manifest(bytes(stream), target_name, version=version,
                          part_size=part_size, extra=ext, spans=spans,
                          reset_groups=True)


def validate_manifest(raw, expect_size=0, expect_sha=""):
    """校验 manifest 并返回它；不合法抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("manifest 必须是 JSON 对象")
    if raw.get("schema") != SCHEMA:
        raise ValueError("不支持的 manifest schema：%r" % (raw.get("schema"),))
    if raw.get("algorithm") != ALGORITHM:
        raise ValueError("不支持的 manifest 算法：%r" % (raw.get("algorithm"),))
    if raw.get("min") != MIN_CHUNK or raw.get("avg_mask") != AVG_MASK \
            or raw.get("max") != MAX_CHUNK:
        raise ValueError("manifest 分块参数不匹配")
    size = raw.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ValueError("manifest size 不合法")
    sha = raw.get("sha256")
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise ValueError("manifest sha256 不合法")
    if expect_size and size != expect_size:
        raise ValueError("manifest 大小不符：%d != %d" % (size, expect_size))
    if expect_sha and sha.lower() != expect_sha.lower():
        raise ValueError("manifest 目标 SHA-256 不符")
    parts = raw.get("parts")
    chunks = raw.get("chunks")
    if not isinstance(parts, list) or not parts or len(parts) > MAX_PARTS:
        raise ValueError("manifest parts 不合法")
    part_sizes = []
    names = set()
    for i, p in enumerate(parts):
        if not isinstance(p, dict):
            raise ValueError("parts[%d] 不是对象" % i)
        nm = p.get("name")
        if not isinstance(nm, str) or not _NAME_RE.match(nm) or nm in names:
            raise ValueError("parts[%d].name 不合法" % i)
        names.add(nm)
        ps = p.get("size")
        if isinstance(ps, bool) or not isinstance(ps, int) or ps <= 0 or ps > MAX_PART_SIZE:
            raise ValueError("parts[%d].size 不合法" % i)
        psha = p.get("sha256")
        if not isinstance(psha, str) or not _SHA_RE.match(psha):
            raise ValueError("parts[%d].sha256 不合法" % i)
        part_sizes.append(ps)
    if not isinstance(chunks, list) or not chunks or len(chunks) > MAX_CHUNKS:
        raise ValueError("manifest chunks 不合法")
    total = 0
    for i, c in enumerate(chunks):
        if not isinstance(c, dict):
            raise ValueError("chunks[%d] 不是对象" % i)
        h = c.get("h")
        n = c.get("n")
        pid = c.get("p")
        off = c.get("o")
        if not isinstance(h, str) or not _SHA_RE.match(h):
            raise ValueError("chunks[%d].h 不合法" % i)
        if isinstance(n, bool) or not isinstance(n, int) or n <= 0 or n > MAX_CHUNK:
            raise ValueError("chunks[%d].n 不合法" % i)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 0 or pid >= len(parts):
            raise ValueError("chunks[%d].p 越界" % i)
        if isinstance(off, bool) or not isinstance(off, int) or off < 0 \
                or off + n > part_sizes[pid]:
            raise ValueError("chunks[%d].o 越界" % i)
        total += n
    if total != size:
        raise ValueError("manifest 块总大小不符：%d != %d" % (total, size))
    return raw


def reconstruct_from_index(manifest, local_data, fetch_part):
    """按 manifest 用本地旧文件 + 缺失分片重建新文件字节。

    fetch_part(part_index) -> bytes，必须是 manifest.parts[p] 对应的分片内容。
    返回新文件 bytes；调用方仍需校验 sha256。
    """
    local = local_chunk_map(local_data) if local_data else {}
    needed = set()
    for c in manifest["chunks"]:
        if c["h"] in local and local[c["h"]][1] == c["n"]:
            continue
        needed.add(c["p"])
    cache = {}
    for pid in sorted(needed):
        cache[pid] = fetch_part(pid)
    out = bytearray()
    for c in manifest["chunks"]:
        hit = local.get(c["h"])
        if hit is not None and hit[1] == c["n"]:
            off, ln = hit
            out += local_data[off:off + ln]
        else:
            part = cache.get(c["p"])
            if part is None:
                raise ValueError("缺少分片 %d" % c["p"])
            out += part[c["o"]:c["o"] + c["n"]]
    return bytes(out)


def manifest_bytes(manifest):
    return (json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
            + "\n").encode("utf-8")


__all__ = [
    "SCHEMA", "ALGORITHM", "MIN_CHUNK", "MAX_CHUNK", "AVG_MASK", "PART_SIZE",
    "GEAR", "sha256_hex", "iter_chunks", "iter_chunks_range", "tree_group",
    "local_chunk_map", "build_manifest", "build_tree_manifest",
    "validate_manifest", "reconstruct_from_index", "manifest_bytes",
]