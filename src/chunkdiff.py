# -*- coding: utf-8 -*-
"""chunkdiff.py —— 内容定义分块索引（APK / 桌面壳 exe / 游戏包通用）

思路：每次发布只对目标文件生成一份 manifest（块哈希 → 分片位置）+ 若干分片附件。
客户端对自己的本地旧文件做同样分块，只下载包含缺失块的分片，再按顺序拼回
字节完全一致的新文件。没有任何「旧版→新版」两两补丁，发布成本是 O(文件大小)。

分块算法 gear-cdc-v1（Python / Java / Rust 必须逐位一致）：
    h = ((h << 1) + GEAR[b]) & 0xFFFFFFFF   （不随块边界清零，32 字节后自动脱敏）
    当前块长度 >= MIN 且 (h & MASK) == 0，或长度 >= MAX 时切块。

分片：按目标顺序把块依次放进分片，每片尽量接近 PART_SIZE；同一分片是目标文件的
一段连续字节。manifest 里的 `chunks` 按目标顺序给出 (h, n, p, o)。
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
PART_SIZE = 512 * 1024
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


def local_chunk_map(data):
    """本地文件的块哈希 → (offset, length)；重复哈希保留首个即可。"""
    out = {}
    for off, ln in iter_chunks(data):
        h = sha256_hex(data[off:off + ln])
        if h not in out:
            out[h] = (off, ln)
    return out


def build_manifest(data, target_name, version="", part_size=PART_SIZE, extra=None):
    """生成 manifest dict 与分片字节列表 [(文件名, bytes)]。"""
    if not isinstance(target_name, str) or not target_name:
        raise ValueError("target_name 不能为空")
    if part_size <= 0 or part_size > MAX_PART_SIZE:
        raise ValueError("part_size 不合法")
    blocks = []
    for off, ln in iter_chunks(data):
        blocks.append((sha256_hex(data[off:off + ln]), ln, data[off:off + ln]))
    parts_bytes = []
    chunks = []
    cur = bytearray()
    part_idx = 0
    part_off = 0
    for h, ln, blob in blocks:
        if cur and len(cur) + ln > part_size:
            parts_bytes.append(bytes(cur))
            cur = bytearray()
            part_idx += 1
            part_off = 0
        chunks.append({"h": h, "n": ln, "p": part_idx, "o": part_off})
        cur += blob
        part_off += ln
    if cur:
        parts_bytes.append(bytes(cur))

    parts = []
    part_files = []
    for i, blob in enumerate(parts_bytes):
        name = "%s.part%03d.bin" % (target_name, i)
        parts.append({"name": name, "size": len(blob), "sha256": sha256_hex(blob)})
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
    if extra:
        for k, v in extra.items():
            if k not in manifest:
                manifest[k] = v
    return manifest, part_files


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
    "GEAR", "sha256_hex", "iter_chunks", "local_chunk_map", "build_manifest",
    "validate_manifest", "reconstruct_from_index", "manifest_bytes",
]