//! 桌面壳自动更新：检查所选更新源（Gitee / GitHub）Release 的 `desktop.json`
//! → 下载只含 exe 的壳包 → 校验 → 重启替换。
//!
//! 设计边界：
//!   · 只读取 Gitee / GitHub 的 HTTPS 地址；下载的壳包必须通过文件名、大小、SHA-256、
//!     单文件结构与 PE 头检查，避免把 HTML 错误页或结构不对的包当更新。
//!   · 更新源可在设置页切换（默认 Gitee，存 `.cache/update-source.txt`）；
//!     桌面壳和游戏本体更新共用这个选择。
//!   · 壳更新只替换 `pvp-desktop.exe`：当前源有壳索引且估算缺失分片小于完整壳 zip 时
//!     走内容索引，否则直接 1 次请求下载完整壳 zip（失败再回退）；游戏本体由
//!     「检查本体更新」走 `src/updater.py` 的树索引差分。
//!   · 安装前确认 exe 就在项目根目录（发行版布局），开发时从 `desktop/target/release`
//!     启动不会覆盖仓库目录。
//!   · 真正替换交给一个隐藏的 PowerShell 小脚本：它等旧进程退出后再覆盖文件并重启，
//!     不覆盖 `.userdata` / `.cache` / `.git` 等用户目录。
use serde_json::Value;
use std::cmp::Ordering;
use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

const GITEE_API_RELEASES: &str =
    "https://gitee.com/api/v5/repos/Bioszzz/plants-vs-plants/releases?per_page=100";
const GITEE_API_TAG_PREFIX: &str =
    "https://gitee.com/api/v5/repos/Bioszzz/plants-vs-plants/releases/tags/";
const GITHUB_API_RELEASES: &str =
    "https://api.github.com/repos/Bioszzz/plants-vs-plants/releases?per_page=100";
const GITHUB_API_TAG_PREFIX: &str =
    "https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/tags/";
const SOURCE_GITEE: &str = "gitee";
const SOURCE_GITHUB: &str = "github";
const META_NAME: &str = "desktop.json";
const SHELL_EXE_NAME: &str = "pvp-desktop.exe";
const MAX_META_BYTES: usize = 2 * 1024 * 1024;
const MAX_SHELL_ZIP_BYTES: u64 = 64 * 1024 * 1024;
const UA: &str = "pvp-desktop-updater";

#[derive(Clone, Debug, Default)]
pub struct DesktopUpdate {
    pub release_tag: String,
    pub shell_version: String,
    pub game_version: String,
    pub shell_zip_name: String,
    pub shell_zip_url: String,
    pub shell_zip_size: u64,
    pub shell_sha256: String,
    pub notes: String,
    pub commit: String,
    pub commit_subject: String,
    pub download_size: u64,
    pub available: bool,
    /// new_shell / body_only / latest / newer_local_shell / no_release / no_manifest
    pub reason: String,
    /// 新版 exe 内容索引（缺失、失败或估算比完整壳 zip 大时清空并回退完整包）
    pub shell_manifest: String,
    pub shell_exe_size: u64,
    pub shell_exe_sha256: String,
    pub asset_urls: HashMap<String, String>,
    /// check 阶段已下载并确认划算的壳索引 JSON，下载阶段复用，避免重复请求。
    shell_manifest_json: Option<Value>,
}

#[derive(Clone, Debug)]
pub struct DownloadedUpdate {
    /// 只含 `pvp-desktop.exe` 的暂存目录：`.cache/desktop-update/stage`
    pub stage_content: PathBuf,
}

#[derive(Clone, Debug, Default)]
pub struct BodyUpdateInfo {
    pub has_update: bool,
    pub version: String,
    pub latest: String,
    pub channel: String,
    pub notes: String,
    pub commit: String,
    pub commit_subject: String,
    pub can_update: bool,
    pub size: u64,
    pub download_size: u64,
}

#[derive(Clone, Debug, Default)]
pub struct BodyInstallResult {
    pub from: String,
    pub to: String,
    pub backup: String,
    pub files: u64,
    pub backup_files: u64,
    pub via: String,
    pub fallback: bool,
    pub patch_err: String,
}

/// 解析为 (数字核心, 预发布标记, 预发布段)。预发布（test/rc）小于同核心正式版。
/// 预发布段元素：(类型，数字，文本)：数字标识 < 字母标识；test < rc < 其它。
fn parse_version_key(v: &str) -> (Vec<u64>, u8, Vec<(u8, u64, String)>) {
    let s = v.trim().trim_start_matches(['v', 'V']).to_lowercase();
    let (core_s, pre_s) = match s.split_once('-') {
        Some((c, p)) => (c, Some(p)),
        None => (s.as_str(), None),
    };
    let mut core = Vec::new();
    let mut cur = String::new();
    for ch in core_s.chars() {
        if ch.is_ascii_digit() {
            cur.push(ch);
        } else if !cur.is_empty() {
            core.push(cur.parse::<u64>().unwrap_or(0));
            cur.clear();
        }
    }
    if !cur.is_empty() {
        core.push(cur.parse::<u64>().unwrap_or(0));
    }
    if core.is_empty() {
        core.push(0);
    }
    let Some(pre) = pre_s.map(str::trim).filter(|p| !p.is_empty()) else {
        return (core, 1, Vec::new());
    };
    let mut parts = Vec::new();
    for tok in pre.split(['.', '+']) {
        if tok.is_empty() {
            continue;
        }
        if tok.chars().all(|c| c.is_ascii_digit()) {
            parts.push((0, tok.parse::<u64>().unwrap_or(0), String::new()));
        } else {
            let rank = if tok == "test" {
                0
            } else if tok == "rc" {
                1
            } else {
                2
            };
            parts.push((1, rank, tok.to_string()));
        }
    }
    (core, 0, parts)
}

/// 版本号按数字段 + 预发布后缀比较：v0.9 < v0.19 < v1.0.0-test.1 < v1.0.0。
pub fn cmp_version(a: &str, b: &str) -> Ordering {
    let (ka, ra, pa) = parse_version_key(a);
    let (kb, rb, pb) = parse_version_key(b);
    let n = ka.len().max(kb.len());
    for i in 0..n {
        let x = ka.get(i).copied().unwrap_or(0);
        let y = kb.get(i).copied().unwrap_or(0);
        match x.cmp(&y) {
            Ordering::Equal => {}
            other => return other,
        }
    }
    match ra.cmp(&rb) {
        Ordering::Equal => {}
        other => return other,
    }
    pa.cmp(&pb)
}

fn is_https_host_url(url: &str, host: &str) -> bool {
    let prefix = format!("https://{}/", host);
    if !url.starts_with(&prefix) {
        return false;
    }
    let rest = &url[prefix.len()..];
    if rest.is_empty() {
        return false;
    }
    !url.chars().any(|c| c.is_whitespace() || c.is_control())
}

pub fn is_gitee_url(url: &str) -> bool {
    is_https_host_url(url, "gitee.com")
}

pub fn is_github_url(url: &str) -> bool {
    is_https_host_url(url, "github.com") || is_https_host_url(url, "api.github.com")
}

/// 更新元数据地址：Gitee 或 GitHub（含 api.github.com）。
pub fn is_update_url(url: &str) -> bool {
    is_gitee_url(url) || is_github_url(url)
}

/// 更新资产地址：gitee.com / github.com 下载地址，或 GitHub API 的附件入口
/// （`api.github.com/.../releases/assets/<id>`，需带 `Accept: application/octet-stream`）。
/// 普通 api 接口（如 releases 列表）仍不算资产地址。
pub fn is_asset_url(url: &str) -> bool {
    is_https_host_url(url, "gitee.com")
        || is_https_host_url(url, "github.com")
        || (is_https_host_url(url, "api.github.com")
            && url.contains("/releases/assets/")
            && !url.contains('?'))
}

/// 取资产的实际下载地址：GitHub 优先用 API 附件入口，避开可能被墙的 github.com。
fn asset_url(a: &Value) -> Option<String> {
    let raw = a
        .get("browser_download_url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if raw.is_empty() || raw.contains("/archive/") {
        return None;
    }
    if is_https_host_url(raw, "github.com") {
        if let Some(api) = a.get("url").and_then(|v| v.as_str()).map(str::trim) {
            if api.contains("/releases/assets/") && is_asset_url(api) {
                return Some(api.to_string());
            }
        }
    }
    if is_asset_url(raw) {
        Some(raw.to_string())
    } else {
        None
    }
}

fn is_release_tag(tag: &str) -> bool {
    let s = tag.trim();
    let core = s
        .strip_prefix('v')
        .or_else(|| s.strip_prefix('V'))
        .unwrap_or(s);
    !core.is_empty()
        && core.chars().any(|c| c.is_ascii_digit())
        && core
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '+'))
}

fn is_prerelease_version(v: &str) -> bool {
    v.trim().contains('-')
}

fn update_channel(game_ver: &str) -> Option<&'static str> {
    let s = game_ver.trim();
    if s.is_empty() || s == "?" || !is_release_tag(s) {
        return None;
    }
    Some(if is_prerelease_version(s) { "test" } else { "stable" })
}

/// 用户显式选择的通道；没选过或文件内容非法返回空串（跟随当前版本）。
pub fn read_channel_pref(root: &Path) -> String {
    let path = root.join(".cache").join("update-channel.txt");
    let Ok(s) = fs::read_to_string(path) else {
        return String::new();
    };
    let s = s.trim().to_lowercase();
    if s == "stable" || s == "test" {
        s
    } else {
        String::new()
    }
}

/// 保存显式通道偏好，供桌面壳和游戏本体更新器共用。
pub fn write_channel_pref(root: &Path, ch: &str) -> Result<(), String> {
    let ch = ch.trim().to_lowercase();
    if ch != "stable" && ch != "test" {
        return Err("更新通道只能是 stable 或 test".to_string());
    }
    let dir = root.join(".cache");
    fs::create_dir_all(&dir).map_err(|e| format!("创建更新缓存目录失败：{}", e))?;
    let path = dir.join("update-channel.txt");
    let tmp = dir.join("update-channel.txt.tmp");
    fs::write(&tmp, format!("{}\n", ch)).map_err(|e| format!("写入更新通道失败：{}", e))?;
    fs::rename(&tmp, &path).map_err(|e| format!("保存更新通道失败：{}", e))
}

/// 实际使用的通道：显式偏好优先，否则跟随版本号；版本无效返回 None。
pub fn effective_channel(game_ver: &str, pref: &str) -> Option<&'static str> {
    let natural = update_channel(game_ver)?;
    match pref.trim().to_lowercase().as_str() {
        "stable" => Some("stable"),
        "test" => Some("test"),
        _ => Some(natural),
    }
}

/// 用户显式选择的更新源；没选过或文件内容非法返回空串（按默认 Gitee）。
pub fn read_source_pref(root: &Path) -> String {
    let path = root.join(".cache").join("update-source.txt");
    let Ok(s) = fs::read_to_string(path) else {
        return String::new();
    };
    let s = s.trim().to_lowercase();
    if s == SOURCE_GITEE || s == SOURCE_GITHUB {
        s
    } else {
        String::new()
    }
}

/// 保存更新源偏好，供桌面壳和游戏本体更新器共用。
pub fn write_source_pref(root: &Path, src: &str) -> Result<(), String> {
    let src = src.trim().to_lowercase();
    if src != SOURCE_GITEE && src != SOURCE_GITHUB {
        return Err("更新源只能是 gitee 或 github".to_string());
    }
    let dir = root.join(".cache");
    fs::create_dir_all(&dir).map_err(|e| format!("创建更新缓存目录失败：{}", e))?;
    let path = dir.join("update-source.txt");
    let tmp = dir.join("update-source.txt.tmp");
    fs::write(&tmp, format!("{}\n", src)).map_err(|e| format!("写入更新源失败：{}", e))?;
    fs::rename(&tmp, &path).map_err(|e| format!("保存更新源失败：{}", e))
}

/// 实际使用的更新源：显式偏好优先，否则默认 Gitee。
pub fn effective_source(pref: &str) -> &'static str {
    if pref.trim().eq_ignore_ascii_case(SOURCE_GITHUB) {
        SOURCE_GITHUB
    } else {
        SOURCE_GITEE
    }
}

fn releases_url(source: &str) -> &'static str {
    if effective_source(source) == SOURCE_GITHUB {
        GITHUB_API_RELEASES
    } else {
        GITEE_API_RELEASES
    }
}

fn tag_url_prefix(source: &str) -> &'static str {
    if effective_source(source) == SOURCE_GITHUB {
        GITHUB_API_TAG_PREFIX
    } else {
        GITEE_API_TAG_PREFIX
    }
}

/// 按当前版本与显式偏好从发行版列表挑最高版本：正式版默认只挑正式版，
/// 测试版默认可挑预发布，也能升到最终正式版；草稿永远跳过。
fn select_release<'a>(
    releases: &'a [Value],
    game_ver: &str,
    pref: &str,
) -> Result<Option<&'a Value>, String> {
    let channel = effective_channel(game_ver, pref)
        .ok_or_else(|| "读不到有效的 VERSION，无法判断更新通道".to_string())?;
    let mut best: Option<&Value> = None;
    let mut best_tag = String::new();
    for rel in releases {
        if rel.get("draft").and_then(|v| v.as_bool()).unwrap_or(false) {
            continue;
        }
        let tag = rel
            .get("tag_name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        if !is_release_tag(tag) {
            continue;
        }
        let pre = is_prerelease_version(tag)
            || rel.get("prerelease").and_then(|v| v.as_bool()).unwrap_or(false);
        if channel == "stable" && pre {
            continue;
        }
        if best.is_none() || cmp_version(tag, &best_tag) == Ordering::Greater {
            best = Some(rel);
            best_tag = tag.to_string();
        }
    }
    Ok(best)
}

fn valid_shell_zip_name(name: &str) -> bool {
    name.starts_with("plant-vs-plant-shell-")
        && name.ends_with(".zip")
        && name.len() <= 160
        && !name.contains('/')
        && !name.contains('\\')
        && !name.contains("..")
        && !name.chars().any(|c| c.is_control())
}

fn asset_url_for(assets: &[Value], name: &str) -> Option<String> {
    for a in assets {
        if a.get("name").and_then(|v| v.as_str()) != Some(name) {
            continue;
        }
        let Some(url) = asset_url(a) else {
            continue;
        };
        return Some(url);
    }
    None
}

/// 用发行版 JSON 与 `desktop.json` 的 JSON 算出更新结论。
/// 单独拆出来是为了能在单元测试里不联网校验。
pub fn parse_desktop_update(
    release: &Value,
    meta: &Value,
    shell_ver: &str,
    game_ver: &str,
) -> Result<DesktopUpdate, String> {
    let release_tag = release
        .get("tag_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if release_tag.is_empty() {
        return Err("发行版信息缺少 tag_name".to_string());
    }
    let assets = release
        .get("assets")
        .and_then(|v| v.as_array())
        .map(|v| v.as_slice())
        .unwrap_or(&[]);
    if !meta.is_object() {
        return Err("desktop.json 不是 JSON 对象".to_string());
    }
    let remote_shell = meta
        .get("shell_version")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if remote_shell.is_empty() {
        return Err("desktop.json 缺少 shell_version".to_string());
    }
    let game_raw = meta
        .get("game_version")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let remote_game = if game_raw.is_empty() {
        release_tag.clone()
    } else {
        game_raw
    };
    let notes: String = meta
        .get("notes")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .chars()
        .take(600)
        .collect();
    let commit = meta
        .get("commit")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .chars()
        .take(40)
        .collect::<String>();
    let commit_subject = meta
        .get("commit_subject")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .chars()
        .take(200)
        .collect::<String>();
    let shell_zip_name = meta
        .get("shell_zip")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let shell_sha256 = meta
        .get("shell_sha256")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_lowercase();
    // 兼容旧清单：没有独立壳包字段时只提示「当前发行版没有壳更新包」，不让整个检查报错。
    if shell_zip_name.is_empty() && shell_sha256.is_empty() {
        return Ok(DesktopUpdate {
            release_tag,
            shell_version: remote_shell,
            game_version: remote_game,
            shell_zip_name: String::new(),
            shell_zip_url: String::new(),
            shell_zip_size: 0,
            shell_sha256: String::new(),
            notes,
            available: false,
            reason: "no_manifest".to_string(),
            ..Default::default()
        });
    }
    if !valid_shell_zip_name(&shell_zip_name) {
        return Err("desktop.json 的 shell_zip 文件名不合法".to_string());
    }
    let shell_zip_url = asset_url_for(assets, &shell_zip_name)
        .ok_or_else(|| format!("发行版里找不到壳更新包 {}", shell_zip_name))?;
    if shell_sha256.len() != 64
        || !shell_sha256.chars().all(|c| c.is_ascii_hexdigit())
    {
        return Err("desktop.json 的 shell_sha256 不合法".to_string());
    }
    let meta_size = meta
        .get("shell_size")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let asset_size = assets
        .iter()
        .find(|a| a.get("name").and_then(|v| v.as_str()) == Some(shell_zip_name.as_str()))
        .and_then(|a| a.get("size"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let shell_zip_size = if asset_size > 0 { asset_size } else { meta_size };
    let mut asset_urls = HashMap::new();
    for a in assets {
        let Some(name) = a.get("name").and_then(|v| v.as_str()) else {
            continue;
        };
        let Some(u) = asset_url(a) else {
            continue;
        };
        asset_urls.insert(name.to_string(), u);
    }
    let mut shell_manifest = meta
        .get("shell_manifest")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let shell_exe_size = meta
        .get("shell_exe_size")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let shell_exe_sha256 = meta
        .get("shell_exe_sha256")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_lowercase();
    if shell_manifest.is_empty()
        || !shell_manifest.starts_with("plant-vs-plant-shell-")
        || !shell_manifest.ends_with(".manifest.json")
        || shell_exe_size == 0
        || shell_exe_size as usize > 64 * 1024 * 1024
        || shell_exe_sha256.len() != 64
        || !shell_exe_sha256.chars().all(|c| c.is_ascii_hexdigit())
        || !asset_urls.contains_key(&shell_manifest)
    {
        shell_manifest.clear();
    }

    let shell_cmp = cmp_version(&remote_shell, shell_ver);
    let game_cmp = cmp_version(&remote_game, game_ver);
    let (available, reason) = if shell_cmp == Ordering::Greater {
        (true, "new_shell".to_string())
    } else if shell_cmp == Ordering::Equal && game_cmp == Ordering::Greater {
        // 壳没变、只是游戏本体更新：不重复下载壳；交给「检查本体更新」走内容索引差分。
        (false, "body_only".to_string())
    } else if shell_cmp == Ordering::Less {
        (false, "newer_local_shell".to_string())
    } else {
        (false, "latest".to_string())
    };

    Ok(DesktopUpdate {
        release_tag,
        shell_version: remote_shell,
        game_version: remote_game,
        shell_zip_name,
        shell_zip_url,
        shell_zip_size,
        shell_sha256,
        notes,
        commit,
        commit_subject,
        download_size: shell_zip_size,
        available,
        reason,
        shell_manifest,
        shell_exe_size,
        shell_exe_sha256,
        asset_urls,
        shell_manifest_json: None,
    })
}

fn curl_output(args: &[&str]) -> Result<std::process::Output, String> {
    let mut cmd = Command::new("curl.exe");
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.output().map_err(|e| {
        format!(
            "无法运行 curl.exe（需要 Windows 10 1803 及以上）：{}",
            e
        )
    })
}

fn curl_stderr_tail(out: &std::process::Output) -> String {
    let s = String::from_utf8_lossy(&out.stderr);
    let s = s.trim().replace(['\r', '\n'], " ");
    s.chars().take(240).collect()
}

fn curl_json(url: &str) -> Result<Value, String> {
    if !is_update_url(url) {
        return Err("更新地址不安全（只允许 Gitee / GitHub HTTPS）".to_string());
    }
    let mut args: Vec<&str> = vec![
        "-fsSL",
        "--connect-timeout",
        "8",
        "--max-time",
        "20",
        "-A",
        UA,
        "-H",
    ];
    let accept = if is_https_host_url(url, "api.github.com") && url.contains("/releases/assets/") {
        "Accept: application/octet-stream"
    } else {
        "Accept: application/json"
    };
    args.push(accept);
    if is_github_url(url) {
        args.extend(["-H", "X-GitHub-Api-Version: 2022-11-28"]);
    }
    args.push(url);
    let out = curl_output(&args)?;
    if !out.status.success() {
        let tail = curl_stderr_tail(&out);
        return Err(if tail.is_empty() {
            format!("请求失败（curl 退出码 {:?}）", out.status.code())
        } else {
            format!("请求失败：{}", tail)
        });
    }
    if out.stdout.len() > MAX_META_BYTES {
        return Err("发行版信息过大".to_string());
    }
    serde_json::from_slice(&out.stdout).map_err(|e| format!("返回内容不是合法 JSON：{}", e))
}

/// 壳索引只在确实比完整壳 zip 小时才值得走分片下载。
fn should_use_shell_index(index_bytes: u64, zip_bytes: u64) -> bool {
    index_bytes > 0 && (zip_bytes == 0 || index_bytes < zip_bytes)
}

pub fn uses_shell_index(info: &DesktopUpdate) -> bool {
    !info.shell_manifest.is_empty()
        && should_use_shell_index(info.download_size, info.shell_zip_size)
}

/// 读取壳索引并扫描当前 exe，估算真正要下载的分片字节数（不参与安装）；
/// 返回估算大小与已下载的 manifest JSON，供后续下载阶段复用。
fn shell_index_download_size(info: &DesktopUpdate) -> Result<(u64, Value), String> {
    if info.shell_manifest.is_empty() {
        return Err("没有内容索引".to_string());
    }
    let murl = info
        .asset_urls
        .get(&info.shell_manifest)
        .ok_or_else(|| "发行版缺少壳索引".to_string())?;
    let mdata = curl_bytes(murl, 2 * 1024 * 1024)?;
    let raw: Value =
        serde_json::from_slice(&mdata).map_err(|e| format!("壳索引不是合法 JSON：{}", e))?;
    let m = parse_index_manifest(&raw)?;
    if m.size as u64 != info.shell_exe_size
        || (!info.shell_exe_sha256.is_empty() && m.sha256 != info.shell_exe_sha256)
    {
        return Err("壳索引与 desktop.json 的目标不一致".to_string());
    }
    let cur_exe = std::env::current_exe().unwrap_or_else(|_| {
        PathBuf::from(SHELL_EXE_NAME)
    });
    let old = fs::read(&cur_exe).map_err(|e| format!("读取当前 exe 失败：{}", e))?;
    let need = needed_parts(&m, &old);
    let bytes: u64 = need.into_iter().map(|pid| m.parts[pid].size as u64).sum();
    Ok((bytes, raw))
}

pub fn check(
    shell_ver: &str,
    game_ver: &str,
    pref: &str,
    source_pref: &str,
) -> Result<DesktopUpdate, String> {
    if effective_channel(game_ver, pref).is_none() {
        return Err("读不到有效的 VERSION，无法判断更新通道".to_string());
    }
    let source = effective_source(source_pref);
    let raw = curl_json(releases_url(source))?;
    let releases = raw
        .as_array()
        .ok_or_else(|| "发行版列表格式不对".to_string())?;
    let Some(selected) = select_release(releases, game_ver, pref)? else {
        return Ok(DesktopUpdate {
            release_tag: String::new(),
            shell_version: shell_ver.to_string(),
            game_version: game_ver.to_string(),
            shell_zip_name: String::new(),
            shell_zip_url: String::new(),
            shell_zip_size: 0,
            shell_sha256: String::new(),
            notes: String::new(),
            available: false,
            reason: "no_release".to_string(),
            ..Default::default()
        });
    };
    let mut release = selected.clone();
    if release
        .get("assets")
        .and_then(|v| v.as_array())
        .map(|a| a.is_empty())
        .unwrap_or(true)
    {
        let tag = release
            .get("tag_name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        if !tag.is_empty() {
            let detail_url = format!("{}{}", tag_url_prefix(source), tag);
            release = curl_json(&detail_url)?;
        }
    }
    let assets = release
        .get("assets")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "发行版信息缺少 assets".to_string())?;
    let Some(meta_url) = asset_url_for(assets, META_NAME) else {
        // 只发了游戏本体、没打桌面包的版本：不是错误，保持当前桌面壳即可。
        let release_tag = release
            .get("tag_name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        if release_tag.is_empty() {
            return Err("发行版信息缺少 tag_name".to_string());
        }
        return Ok(DesktopUpdate {
            release_tag,
            shell_version: shell_ver.to_string(),
            game_version: game_ver.to_string(),
            shell_zip_name: String::new(),
            shell_zip_url: String::new(),
            shell_zip_size: 0,
            shell_sha256: String::new(),
            notes: String::new(),
            available: false,
            reason: "no_manifest".to_string(),
            ..Default::default()
        });
    };
    let meta = curl_json(&meta_url)?;
    let mut info = parse_desktop_update(&release, &meta, shell_ver, game_ver)?;
    if info.available && !info.shell_manifest.is_empty() {
        match shell_index_download_size(&info) {
            Ok((n, raw)) if should_use_shell_index(n, info.shell_zip_size) => {
                info.download_size = n;
                info.shell_manifest_json = Some(raw);
            }
            _ => {
                // 当前源没提供壳索引、索引失效，或索引比完整壳 zip 还大：直接走 zip。
                info.shell_manifest.clear();
                info.shell_manifest_json = None;
                info.download_size = info.shell_zip_size;
            }
        }
    }
    Ok(info)
}

pub type ProgressSink<'a> = &'a (dyn Fn(Option<u32>, &str) + Send + Sync + 'a);

fn emit_progress(progress: Option<ProgressSink<'_>>, percent: Option<u32>, label: &str) {
    if let Some(cb) = progress {
        cb(percent, label);
    }
}

fn kb_ceil(n: u64) -> u64 {
    (n + 1023) / 1024
}

fn download_and_stage_impl(
    root: &Path,
    info: &DesktopUpdate,
    progress: Option<ProgressSink<'_>>,
) -> Result<DownloadedUpdate, String> {
    if !is_asset_url(&info.shell_zip_url) {
        return Err("更新包地址不安全（只允许 Gitee / GitHub HTTPS）".to_string());
    }
    if !valid_shell_zip_name(&info.shell_zip_name) {
        return Err("桌面壳更新包文件名不合法".to_string());
    }
    let dir = root.join(".cache").join("desktop-update");
    fs::create_dir_all(&dir).map_err(|e| format!("创建更新缓存目录失败：{}", e))?;
    let zip_path = dir.join("download-shell.zip");
    let part_path = dir.join("download-shell.zip.part");
    let stage_root = dir.join("stage");
    let _ = fs::remove_file(&part_path);
    if stage_root.exists() {
        fs::remove_dir_all(&stage_root).map_err(|e| format!("清理旧更新缓存失败：{}", e))?;
    }
    // 只有壳索引确实比完整壳 zip 小时才走差分；否则 1 次请求下载完整壳 zip。
    if uses_shell_index(info) {
        if let Ok(stage) = try_shell_by_index(root, info, &stage_root, progress) {
            return Ok(DownloadedUpdate {
                stage_content: stage,
            });
        }
        emit_progress(progress, None, "分片更新失败，改为下载完整包…");
        if stage_root.exists() {
            let _ = fs::remove_dir_all(&stage_root);
        }
    }

    let mut cmd = Command::new("curl.exe");
    cmd.args([
        "-fsSL",
        "--connect-timeout",
        "10",
        "--max-time",
        "180",
        "-A",
        UA,
    ]);
    if is_https_host_url(&info.shell_zip_url, "api.github.com") {
        cmd.args(["-H", "Accept: application/octet-stream"]);
    }
    cmd.arg(&info.shell_zip_url)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    emit_progress(progress, Some(0), "准备下载壳更新包…");
    let mut child = cmd.spawn().map_err(|e| {
        format!(
            "无法运行 curl.exe（需要 Windows 10 1803 及以上）：{}",
            e
        )
    })?;
    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| "无法读取下载数据流".to_string())?;
    let mut part = fs::File::create(&part_path).map_err(|e| format!("创建下载临时文件失败：{}", e))?;
    let mut got_bytes = 0u64;
    let mut buf = [0u8; 65536];
    loop {
        let n = stdout
            .read(&mut buf)
            .map_err(|e| format!("读取下载数据失败：{}", e))?;
        if n == 0 {
            break;
        }
        part.write_all(&buf[..n])
            .map_err(|e| format!("写入下载临时文件失败：{}", e))?;
        got_bytes += n as u64;
        let (pct, label) = if info.shell_zip_size > 0 {
            let pct = ((got_bytes.min(info.shell_zip_size) * 100) / info.shell_zip_size) as u32;
            (
                Some(pct.min(100)),
                format!(
                    "下载壳更新包 {}%（{} / {} KB）",
                    pct.min(100),
                    kb_ceil(got_bytes),
                    kb_ceil(info.shell_zip_size)
                ),
            )
        } else {
            (None, format!("下载壳更新包 {} KB", kb_ceil(got_bytes)))
        };
        emit_progress(progress, pct, &label);
    }
    drop(stdout);
    drop(part);
    let out = child.wait_with_output().map_err(|e| format!("等待下载结束失败：{}", e))?;
    if !out.status.success() {
        let _ = fs::remove_file(&part_path);
        let tail = curl_stderr_tail(&out);
        return Err(if tail.is_empty() {
            format!("下载失败（curl 退出码 {:?}）", out.status.code())
        } else {
            format!("下载失败：{}", tail)
        });
    }
    emit_progress(progress, None, "正在校验并解压更新包…");
    let meta = fs::metadata(&part_path).map_err(|e| format!("读不到下载的更新包：{}", e))?;
    if meta.len() == 0 {
        let _ = fs::remove_file(&part_path);
        return Err("下载到的更新包是空的".to_string());
    }
    if meta.len() > MAX_SHELL_ZIP_BYTES {
        let _ = fs::remove_file(&part_path);
        return Err(format!("壳更新包过大（{} 字节）", meta.len()));
    }
    if info.shell_zip_size > 0 && meta.len() != info.shell_zip_size {
        let _ = fs::remove_file(&part_path);
        return Err(format!(
            "壳更新包大小不符：期望 {} 字节，实际 {} 字节",
            info.shell_zip_size,
            meta.len()
        ));
    }
    let got = sha256_hex_file(&part_path)?;
    if !got.eq_ignore_ascii_case(&info.shell_sha256) {
        let _ = fs::remove_file(&part_path);
        return Err("壳更新包校验失败（SHA-256 不一致）".to_string());
    }
    let stage_content = extract_shell_zip(&part_path, &stage_root)?;
    let _ = fs::remove_file(&zip_path);
    fs::rename(&part_path, &zip_path).map_err(|e| format!("保存更新包失败：{}", e))?;
    Ok(DownloadedUpdate { stage_content })
}

/// 下载桌面壳更新包并暂存；progress 回调传 None 表示不确定进度，Some(0..100) 为百分比。
pub fn download_and_stage_with_progress(
    root: &Path,
    info: &DesktopUpdate,
    progress: Option<ProgressSink<'_>>,
) -> Result<DownloadedUpdate, String> {
    download_and_stage_impl(root, info, progress)
}

fn validate_shell_zip_entries(listing: &str) -> Result<(), String> {
    let mut files = 0usize;
    for raw in listing.lines() {
        let line = raw.trim().trim_end_matches('\r');
        if line.is_empty() {
            continue;
        }
        let norm = line.replace('\\', "/");
        let norm = norm.trim_end_matches('/');
        if norm.is_empty() {
            continue;
        }
        if norm.starts_with('/') || norm.contains(':') {
            return Err(format!("壳更新包里有绝对路径：{}", line));
        }
        if norm.split('/').any(|p| p.is_empty() || p == "." || p == "..") {
            return Err(format!("壳更新包里有越界路径：{}", line));
        }
        if norm != SHELL_EXE_NAME {
            return Err(format!("壳更新包只能包含 {}：{}", SHELL_EXE_NAME, line));
        }
        files += 1;
        if files > 1 {
            return Err("壳更新包文件数量异常".to_string());
        }
    }
    if files != 1 {
        return Err(format!("壳更新包缺少 {}", SHELL_EXE_NAME));
    }
    Ok(())
}

fn extract_shell_zip(zip: &Path, stage_root: &Path) -> Result<PathBuf, String> {
    let mut list_cmd = Command::new("tar.exe");
    list_cmd
        .arg("-tf")
        .arg(zip)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    list_cmd.creation_flags(CREATE_NO_WINDOW);
    let out = list_cmd.output().map_err(|e| {
        format!(
            "无法运行 tar.exe（需要 Windows 10 1803 及以上）：{}",
            e
        )
    })?;
    if !out.status.success() {
        let tail = curl_stderr_tail(&out);
        return Err(format!("壳更新包不是有效的 zip：{}", tail));
    }
    let listing = String::from_utf8_lossy(&out.stdout);
    validate_shell_zip_entries(&listing)?;

    fs::create_dir_all(stage_root).map_err(|e| format!("创建解压目录失败：{}", e))?;
    let mut x_cmd = Command::new("tar.exe");
    x_cmd
        .arg("-xf")
        .arg(zip)
        .arg("-C")
        .arg(stage_root)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    x_cmd.creation_flags(CREATE_NO_WINDOW);
    let out = x_cmd.output().map_err(|e| format!("解压壳更新包失败：{}", e))?;
    if !out.status.success() {
        let tail = curl_stderr_tail(&out);
        return Err(format!("解压壳更新包失败：{}", tail));
    }
    let exe_path = stage_root.join(SHELL_EXE_NAME);
    if !exe_path.is_file() {
        return Err(format!("壳更新包缺少 {}", SHELL_EXE_NAME));
    }
    let mut f = fs::File::open(&exe_path)
        .map_err(|e| format!("打不开更新包里的 {}：{}", SHELL_EXE_NAME, e))?;
    let mut hdr = [0u8; 2];
    f.read_exact(&mut hdr)
        .map_err(|_| format!("更新包里的 {} 不完整", SHELL_EXE_NAME))?;
    if &hdr != b"MZ" {
        return Err(format!("更新包里的 {} 不是有效的 Windows 程序", SHELL_EXE_NAME));
    }
    Ok(stage_root.to_path_buf())
}

// ------------------------------------------------------------------ SHA-256

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
    0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
    0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
    0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
    0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
    0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
    0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
    0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
    0xc67178f2,
];

struct Sha256 {
    state: [u32; 8],
    buf: [u8; 64],
    buf_len: usize,
    total: u64,
}

impl Sha256 {
    fn new() -> Self {
        Self {
            state: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c,
                0x1f83d9ab, 0x5be0cd19,
            ],
            buf: [0u8; 64],
            buf_len: 0,
            total: 0,
        }
    }

    fn compress(state: &mut [u32; 8], block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let mut a = state[0];
        let mut b = state[1];
        let mut c = state[2];
        let mut d = state[3];
        let mut e = state[4];
        let mut f = state[5];
        let mut g = state[6];
        let mut h = state[7];
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    fn update(&mut self, mut data: &[u8]) {
        self.total = self.total.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let block = self.buf;
                Self::compress(&mut self.state, &block);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut block = [0u8; 64];
            block.copy_from_slice(&data[..64]);
            Self::compress(&mut self.state, &block);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn finalize(mut self) -> [u8; 32] {
        let bit_len = self.total.wrapping_mul(8);
        let mut pad = [0u8; 128];
        pad[..self.buf_len].copy_from_slice(&self.buf[..self.buf_len]);
        pad[self.buf_len] = 0x80;
        let total = if self.buf_len < 56 { 64 } else { 128 };
        pad[total - 8..total].copy_from_slice(&bit_len.to_be_bytes());
        for chunk in pad[..total].chunks_exact(64) {
            let mut block = [0u8; 64];
            block.copy_from_slice(chunk);
            Self::compress(&mut self.state, &block);
        }
        let mut out = [0u8; 32];
        for (i, word) in self.state.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }
}

pub fn sha256_hex_bytes(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    h.finalize().iter().map(|b| format!("{:02x}", b)).collect()
}

// ------------------------------------------------------------------ 内容索引（exe 分块差分）

const IDX_MIN_CHUNK: usize = 4096;
const IDX_MAX_CHUNK: usize = 32768;
const IDX_AVG_MASK: u32 = 0x3FFF;
const IDX_MAX_PART_SIZE: usize = 8 * 1024 * 1024;
const IDX_DOWNLOAD_WORKERS: usize = 8;

fn idx_gear(b: u8) -> u32 {
    (b as u32).wrapping_mul(0x9E37_79B1) ^ 0x85EB_CA6B
}

fn cdc_chunks(data: &[u8]) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut h: u32 = 0;
    let mut start = 0usize;
    for (i, &b) in data.iter().enumerate() {
        h = h.wrapping_shl(1).wrapping_add(idx_gear(b));
        let n = i - start + 1;
        if n >= IDX_MAX_CHUNK || (n >= IDX_MIN_CHUNK && (h & IDX_AVG_MASK) == 0) {
            out.push((start, n));
            start = i + 1;
        }
    }
    if start < data.len() {
        out.push((start, data.len() - start));
    }
    out
}

fn local_chunk_map(data: &[u8]) -> HashMap<String, (usize, usize)> {
    let mut out = HashMap::new();
    for (off, len) in cdc_chunks(data) {
        let hash = sha256_hex_bytes(&data[off..off + len]);
        out.entry(hash).or_insert((off, len));
    }
    out
}

#[derive(Clone)]
struct IdxPart {
    name: String,
    size: usize,
    sha256: String,
}

#[derive(Clone)]
struct IdxChunk {
    hash: String,
    len: usize,
    part: usize,
    off: usize,
}

struct IdxManifest {
    size: usize,
    sha256: String,
    parts: Vec<IdxPart>,
    chunks: Vec<IdxChunk>,
}

fn valid_sha(s: &str) -> bool {
    s.len() == 64 && s.chars().all(|c| c.is_ascii_hexdigit())
}

fn parse_index_manifest(v: &Value) -> Result<IdxManifest, String> {
    let obj = v.as_object().ok_or_else(|| "manifest 不是对象".to_string())?;
    if obj.get("schema").and_then(|x| x.as_u64()) != Some(1) {
        return Err("manifest schema 不支持".to_string());
    }
    if obj.get("algorithm").and_then(|x| x.as_str()) != Some("gear-cdc-v1") {
        return Err("manifest 算法不支持".to_string());
    }
    if obj.get("min").and_then(|x| x.as_u64()) != Some(IDX_MIN_CHUNK as u64)
        || obj.get("avg_mask").and_then(|x| x.as_u64()) != Some(IDX_AVG_MASK as u64)
        || obj.get("max").and_then(|x| x.as_u64()) != Some(IDX_MAX_CHUNK as u64)
    {
        return Err("manifest 分块参数不匹配".to_string());
    }
    let size = obj
        .get("size")
        .and_then(|x| x.as_u64())
        .ok_or_else(|| "manifest size 不合法".to_string())? as usize;
    if size == 0 || size > 64 * 1024 * 1024 {
        return Err("manifest 目标大小不合法".to_string());
    }
    let sha256 = obj
        .get("sha256")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_lowercase();
    if !valid_sha(&sha256) {
        return Err("manifest sha256 不合法".to_string());
    }
    let parts_v = obj
        .get("parts")
        .and_then(|x| x.as_array())
        .ok_or_else(|| "manifest parts 缺失".to_string())?;
    if parts_v.is_empty() || parts_v.len() > 4096 {
        return Err("manifest parts 数量不合法".to_string());
    }
    let mut parts = Vec::with_capacity(parts_v.len());
    for p in parts_v {
        let name = p
            .get("name")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty()
            || name.len() > 120
            || name.contains('/')
            || name.contains('\\')
            || name.contains("..")
        {
            return Err("manifest 分片名不合法".to_string());
        }
        let ps = p
            .get("size")
            .and_then(|x| x.as_u64())
            .ok_or_else(|| "manifest 分片大小不合法".to_string())? as usize;
        if ps == 0 || ps > IDX_MAX_PART_SIZE {
            return Err("manifest 分片大小不合法".to_string());
        }
        let psha = p
            .get("sha256")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_lowercase();
        if !valid_sha(&psha) {
            return Err("manifest 分片哈希不合法".to_string());
        }
        parts.push(IdxPart {
            name,
            size: ps,
            sha256: psha,
        });
    }
    let chunks_v = obj
        .get("chunks")
        .and_then(|x| x.as_array())
        .ok_or_else(|| "manifest chunks 缺失".to_string())?;
    if chunks_v.is_empty() || chunks_v.len() > 200000 {
        return Err("manifest chunks 数量不合法".to_string());
    }
    let mut chunks = Vec::with_capacity(chunks_v.len());
    let mut total = 0usize;
    for c in chunks_v {
        let hash = c
            .get("h")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_lowercase();
        if !valid_sha(&hash) {
            return Err("manifest 块哈希不合法".to_string());
        }
        let len = c
            .get("n")
            .and_then(|x| x.as_u64())
            .ok_or_else(|| "manifest 块长度不合法".to_string())? as usize;
        if len == 0 || len > IDX_MAX_CHUNK {
            return Err("manifest 块长度不合法".to_string());
        }
        let pid = c
            .get("p")
            .and_then(|x| x.as_u64())
            .ok_or_else(|| "manifest 块分片号不合法".to_string())? as usize;
        if pid >= parts.len() {
            return Err("manifest 块分片号越界".to_string());
        }
        let off = c
            .get("o")
            .and_then(|x| x.as_u64())
            .ok_or_else(|| "manifest 块偏移不合法".to_string())? as usize;
        if off + len > parts[pid].size {
            return Err("manifest 块偏移越界".to_string());
        }
        total = total
            .checked_add(len)
            .ok_or_else(|| "manifest 总大小溢出".to_string())?;
        chunks.push(IdxChunk {
            hash,
            len,
            part: pid,
            off,
        });
    }
    if total != size {
        return Err("manifest 块总大小不一致".to_string());
    }
    Ok(IdxManifest {
        size,
        sha256,
        parts,
        chunks,
    })
}

fn needed_parts(m: &IdxManifest, old: &[u8]) -> BTreeSet<usize> {
    let local = local_chunk_map(old);
    let mut need = BTreeSet::new();
    for c in &m.chunks {
        match local.get(&c.hash) {
            Some((_, ln)) if *ln == c.len => {}
            _ => {
                need.insert(c.part);
            }
        }
    }
    need
}

fn rebuild_from_index(
    old: &[u8],
    m: &IdxManifest,
    part_data: &HashMap<usize, Vec<u8>>,
) -> Result<Vec<u8>, String> {
    let local = local_chunk_map(old);
    let mut out = Vec::with_capacity(m.size);
    for c in &m.chunks {
        if let Some((off, ln)) = local.get(&c.hash) {
            if *ln == c.len {
                out.extend_from_slice(&old[*off..*off + *ln]);
                continue;
            }
        }
        let part = part_data
            .get(&c.part)
            .ok_or_else(|| format!("缺少分片 {}", c.part))?;
        if c.off + c.len > part.len() {
            return Err("分片内容被截断".to_string());
        }
        out.extend_from_slice(&part[c.off..c.off + c.len]);
    }
    if out.len() != m.size || !sha256_hex_bytes(&out).eq_ignore_ascii_case(&m.sha256) {
        return Err("按索引合成的 exe 校验失败".to_string());
    }
    Ok(out)
}

fn curl_bytes(url: &str, max_bytes: usize) -> Result<Vec<u8>, String> {
    if !is_update_url(url) {
        return Err("更新地址不安全（只允许 Gitee / GitHub HTTPS）".to_string());
    }
    let mut args: Vec<&str> = vec![
        "-fsSL",
        "--connect-timeout",
        "10",
        "--max-time",
        "120",
        "-A",
        UA,
    ];
    if is_https_host_url(url, "api.github.com") {
        args.extend(["-H", "Accept: application/octet-stream"]);
    }
    args.push(url);
    let out = curl_output(&args)?;
    if !out.status.success() {
        let tail = curl_stderr_tail(&out);
        return Err(if tail.is_empty() {
            format!("请求失败（curl 退出码 {:?}）", out.status.code())
        } else {
            format!("请求失败：{}", tail)
        });
    }
    if out.stdout.len() > max_bytes {
        return Err("下载内容过大".to_string());
    }
    Ok(out.stdout)
}

fn try_shell_by_index(
    root: &Path,
    info: &DesktopUpdate,
    stage_root: &Path,
    progress: Option<ProgressSink<'_>>,
) -> Result<PathBuf, String> {
    if info.shell_manifest.is_empty() {
        return Err("没有内容索引".to_string());
    }
    emit_progress(progress, None, "读取壳索引…");
    let raw = if let Some(cached) = info.shell_manifest_json.clone() {
        cached
    } else {
        let murl = info
            .asset_urls
            .get(&info.shell_manifest)
            .ok_or_else(|| "发行版缺少壳索引".to_string())?;
        let mdata = curl_bytes(murl, 2 * 1024 * 1024)?;
        serde_json::from_slice(&mdata).map_err(|e| format!("壳索引不是合法 JSON：{}", e))?
    };
    let m = parse_index_manifest(&raw)?;
    if m.size as u64 != info.shell_exe_size
        || (!info.shell_exe_sha256.is_empty() && m.sha256 != info.shell_exe_sha256)
    {
        return Err("壳索引与 desktop.json 的目标不一致".to_string());
    }
    let cur_exe = std::env::current_exe().unwrap_or_else(|_| root.join(SHELL_EXE_NAME));
    let old = fs::read(&cur_exe).map_err(|e| format!("读取当前 exe 失败：{}", e))?;
    let need = needed_parts(&m, &old);
    let pids: Vec<usize> = need.into_iter().collect();
    let total_bytes: u64 = pids.iter().map(|pid| m.parts[*pid].size as u64).sum();
    let mut done_bytes = 0u64;
    if total_bytes == 0 {
        emit_progress(progress, None, "正在校验并合成新壳…");
    } else {
        emit_progress(
            progress,
            Some(0),
            &format!("下载壳分片 0%（0 / {} KB）", kb_ceil(total_bytes)),
        );
    }
    let mut part_data = HashMap::new();
    // 分片之间互相独立：固定 8 路并发，把 Gitee 单请求约 2 秒的等待藏起来。
    for wave in pids.chunks(IDX_DOWNLOAD_WORKERS) {
        let mut jobs: Vec<(usize, &IdxPart, &str)> = Vec::with_capacity(wave.len());
        for &pid in wave {
            let p = &m.parts[pid];
            let url = info
                .asset_urls
                .get(&p.name)
                .ok_or_else(|| format!("发行版缺少分片 {}", p.name))?
                .as_str();
            jobs.push((pid, p, url));
        }
        let results: Vec<Result<(usize, Vec<u8>), String>> = std::thread::scope(|scope| {
            let handles: Vec<_> = jobs
                .iter()
                .map(|&(pid, p, url)| {
                    scope.spawn(move || -> Result<(usize, Vec<u8>), String> {
                        let data = curl_bytes(url, IDX_MAX_PART_SIZE + 1024 * 1024)?;
                        if data.len() != p.size || sha256_hex_bytes(&data) != p.sha256 {
                            return Err(format!("分片校验失败：{}", p.name));
                        }
                        Ok((pid, data))
                    })
                })
                .collect();
            handles
                .into_iter()
                .map(|h| h.join().unwrap_or_else(|_| Err("分片下载线程异常".to_string())))
                .collect()
        });
        for r in results {
            let (pid, data) = r?;
            done_bytes += data.len() as u64;
            part_data.insert(pid, data);
            if total_bytes > 0 {
                let pct = ((done_bytes.min(total_bytes) * 100) / total_bytes) as u32;
                emit_progress(
                    progress,
                    Some(pct.min(100)),
                    &format!(
                        "下载壳分片 {}%（{} / {} KB）",
                        pct.min(100),
                        kb_ceil(done_bytes),
                        kb_ceil(total_bytes)
                    ),
                );
            }
        }
    }
    emit_progress(progress, None, "正在校验并合成新壳…");
    let exe = rebuild_from_index(&old, &m, &part_data)?;
    if exe.len() < 2 || &exe[..2] != b"MZ" {
        return Err("按索引合成的新 exe 不是有效 Windows 程序".to_string());
    }
    fs::create_dir_all(stage_root).map_err(|e| format!("创建暂存目录失败：{}", e))?;
    fs::write(stage_root.join(SHELL_EXE_NAME), &exe)
        .map_err(|e| format!("写入新壳 exe 失败：{}", e))?;
    Ok(stage_root.to_path_buf())
}

fn sha256_hex_file(path: &Path) -> Result<String, String> {
    let mut f = fs::File::open(path).map_err(|e| format!("读取更新包失败：{}", e))?;
    let mut h = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f
            .read(&mut buf)
            .map_err(|e| format!("读取更新包失败：{}", e))?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(h.finalize().iter().map(|b| format!("{:02x}", b)).collect())
}

// ------------------------------------------------------------------ 重启替换

fn same_dir(a: &Path, b: &Path) -> bool {
    let norm = |p: &Path| {
        p.to_string_lossy()
            .replace('/', "\\")
            .trim_end_matches('\\')
            .to_lowercase()
    };
    norm(a) == norm(b)
}

/// 只有 exe 直接放在项目根目录（发行版布局）时才允许自动替换。
/// 开发时 exe 在 `desktop/target/release/`，不执行覆盖。
pub fn can_self_update(root: &Path) -> bool {
    let Ok(exe) = std::env::current_exe() else {
        return false;
    };
    let Some(parent) = exe.parent() else {
        return false;
    };
    let (Ok(parent), Ok(root)) = (fs::canonicalize(parent), fs::canonicalize(root)) else {
        return false;
    };
    same_dir(&parent, &root)
}

const APPLY_PS1: &str = r#"param(
  [Parameter(Mandatory=$true)][int]$OldPid,
  [Parameter(Mandatory=$true)][string]$StageDir,
  [Parameter(Mandatory=$true)][string]$RootDir,
  [Parameter(Mandatory=$true)][string]$ExeName,
  [Parameter(Mandatory=$true)][string]$StageRoot
)
$ErrorActionPreference = 'Stop'
function Copy-Tree([string]$src, [string]$dst) {
  if (Test-Path -LiteralPath $src -PathType Container) {
    if (-not (Test-Path -LiteralPath $dst -PathType Container)) {
      New-Item -ItemType Directory -Path $dst -Force | Out-Null
    }
    Get-ChildItem -LiteralPath $src -Force | ForEach-Object {
      if ($_.Name -eq '.userdata' -or $_.Name -eq '.cache' -or $_.Name -eq '.git') { return }
      Copy-Tree $_.FullName (Join-Path $dst $_.Name)
    }
  } else {
    $parent = Split-Path -Parent $dst
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
      New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    Copy-Item -LiteralPath $src -Destination $dst -Force
  }
}
function Safe-CleanupRel([string]$rel) {
  if (-not $rel) { return $false }
  $r = $rel.Replace('\', '/')
  if ($r.StartsWith('/') -or ($r -match '^[A-Za-z]:') -or $r.Contains('..')) { return $false }
  $parts = $r.Split('/')
  if ($parts.Length -eq 0) { return $false }
  $top = $parts[0]
  if ($top -eq '.userdata' -or $top -eq '.cache' -or $top -eq '.git' -or $top -eq 'VERSION') { return $false }
  return $true
}
function Clear-ProgramTree([string]$root) {
  Get-ChildItem -LiteralPath $root -Force | ForEach-Object {
    if ($_.Name -eq '.userdata' -or $_.Name -eq '.cache' -or $_.Name -eq '.git') { return }
    Remove-Item -LiteralPath $_.FullName -Recurse -Force
  }
}
function Write-UpdateLog([string]$name, [string]$text) {
  try {
    if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
      New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    ("[desktop apply] " + (Get-Date -Format o) + "`n" + $text) |
      Add-Content -LiteralPath (Join-Path $logDir $name) -Encoding UTF8
  } catch {}
}
$logDir = Join-Path $RootDir '.cache'
$backupDir = ''
$copyStarted = $false
try {
  $deadline = (Get-Date).AddSeconds(20)
  while ((Get-Process -Id $OldPid -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {
    Start-Sleep -Milliseconds 200
  }
  if (Get-Process -Id $OldPid -ErrorAction SilentlyContinue) {
    throw '旧进程 20 秒内未退出，已取消更新；没有改动任何程序文件。'
  }
  Start-Sleep -Milliseconds 400
  $backupDir = Join-Path $logDir ('desktop-update-backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
  if (Test-Path -LiteralPath $backupDir) {
    $backupDir = Join-Path $logDir ('desktop-update-backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
  }
  New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
  Copy-Tree $RootDir $backupDir
  $copyStarted = $true
  Copy-Tree $StageDir $RootDir
  # 1.0 布局迁移：按 release.json 的 cleanup 清理旧平铺根目录残留（只删普通文件）
  $descPath = Join-Path $StageDir 'release.json'
  if (Test-Path -LiteralPath $descPath -PathType Leaf) {
    try {
      $desc = Get-Content -LiteralPath $descPath -Raw -Encoding UTF8 | ConvertFrom-Json
      foreach ($rel in @($desc.cleanup)) {
        if (-not (Safe-CleanupRel ([string]$rel))) { continue }
        $old = Join-Path $RootDir ([string]$rel)
        if (Test-Path -LiteralPath $old -PathType Leaf) {
          Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
        }
      }
    } catch {}
  }
  try { Remove-Item -LiteralPath $StageRoot -Recurse -Force -ErrorAction SilentlyContinue } catch {}
  try {
    Get-ChildItem -LiteralPath $logDir -Directory -Filter 'desktop-update-backup-*' |
      Sort-Object LastWriteTime -Descending |
      Select-Object -Skip 2 |
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
  } catch {}
  Write-UpdateLog 'desktop-update.log' ('更新成功；备份保留在 ' + $backupDir)
  Start-Process -FilePath (Join-Path $RootDir $ExeName) -WorkingDirectory $RootDir
} catch {
  $errText = ($_ | Out-String)
  Write-UpdateLog 'desktop-update-error.log' ("更新失败：" + $errText + "`n备份目录：" + $backupDir)
  try { Remove-Item -LiteralPath (Join-Path $logDir 'desktop-update-pending.txt') -Force -ErrorAction SilentlyContinue } catch {}
  if ($copyStarted -and $backupDir -and (Test-Path -LiteralPath $backupDir -PathType Container)) {
    try {
      Clear-ProgramTree $RootDir
      Copy-Tree $backupDir $RootDir
      Write-UpdateLog 'desktop-update-error.log' ('已回滚旧版本：' + $backupDir)
    } catch {
      Write-UpdateLog 'desktop-update-error.log' ("回滚也失败：" + ($_ | Out-String))
    }
  }
  if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) {
    try { Start-Process -FilePath (Join-Path $RootDir $ExeName) -WorkingDirectory $RootDir } catch {}
  }
}
"#;

fn spawn_powershell(script: &Path, args: &[String]) -> Result<(), String> {
    for exe in ["powershell.exe", "pwsh.exe"] {
        let mut cmd = Command::new(exe);
        cmd.args([
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
        ])
        .arg(script)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);
        if cmd.spawn().is_ok() {
            return Ok(());
        }
    }
    Err("无法启动 PowerShell（需要 Windows PowerShell 5.1 或 PowerShell 7）".to_string())
}

/// 写入隐藏的替换脚本并启动它；调用方随后必须 shutdown 并退出当前进程。
pub fn spawn_apply(root: &Path, downloaded: &DownloadedUpdate) -> Result<(), String> {
    if !can_self_update(root) {
        return Err(
            "当前不是发行版运行目录（开发环境），不执行自动替换；请在解压后的 pvp-desktop.exe 目录运行"
                .to_string(),
        );
    }
    let stage_content = &downloaded.stage_content;
    if !stage_content.join(SHELL_EXE_NAME).is_file() {
        return Err("更新暂存目录不完整，请重新下载".to_string());
    }
    let stage_root = stage_content;
    let dir = root.join(".cache").join("desktop-update");
    fs::create_dir_all(&dir).map_err(|e| format!("创建更新目录失败：{}", e))?;
    let script = dir.join("apply.ps1");
    let mut f = fs::File::create(&script).map_err(|e| format!("写入更新脚本失败：{}", e))?;
    // Windows PowerShell 5.1 读无 BOM 的脚本会按系统 ANSI 解码，中文会让脚本解析失败。
    f.write_all(&[0xEF, 0xBB, 0xBF])
        .and_then(|_| f.write_all(APPLY_PS1.as_bytes()))
        .map_err(|e| format!("写入更新脚本失败：{}", e))?;
    drop(f);
    let exe = std::env::current_exe().map_err(|e| format!("取不到当前 exe 路径：{}", e))?;
    let exe_name = exe
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or_else(|| "当前 exe 文件名异常".to_string())?
        .to_string();
    let args = vec![
        "-OldPid".to_string(),
        std::process::id().to_string(),
        "-StageDir".to_string(),
        stage_content.to_string_lossy().to_string(),
        "-RootDir".to_string(),
        root.to_string_lossy().to_string(),
        "-ExeName".to_string(),
        exe_name,
        "-StageRoot".to_string(),
        stage_root.to_string_lossy().to_string(),
    ];
    spawn_powershell(&script, &args)
}

// ------------------------------------------------------------------ 游戏本体更新（Python 更新器）

/// 桌面壳调用本地 Python 更新器的兼容引导脚本。
/// 新版 updater.py 有 check_info_payload/install_latest_payload；旧发行包（如 v1.0.0-test.1）
/// 里的 updater.py 还没有这两个函数和 --json-* 参数，直接传参会进入交互模式并退出 3。
/// 这里动态加载本地 src/updater.py：有 JSON 入口就用，没有就用旧版 plan()/fetch_latest()+install_update() 拼同样的 JSON。
const BODY_PY: &str = r#"
import importlib.util, json, os, sys
flag = sys.argv[1] if len(sys.argv) > 1 else ''
root = os.getcwd()

def emit(payload):
    print(json.dumps(payload, ensure_ascii=False))

def emit_progress(done, total):
    try:
        d = int(done or 0)
        t = int(total or 0)
    except Exception:
        d, t = 0, 0
    sys.stdout.write('@@PROGRESS@@' + json.dumps({'done': d, 'total': t}) + '\n')
    sys.stdout.flush()

def legacy_check(u, root):
    cur = u.read_version(root)
    pref = u.read_channel_pref(root)
    ch = u.effective_channel(cur, pref)
    p = {'ok': False, 'has_update': False, 'version': cur, 'latest': '',
         'channel': ch, 'channel_pref': pref, 'notes': '',
         'can_update': False, 'size': 0, 'err': ''}
    if not ch:
        p['err'] = '当前版本号读不出来，无法判断更新通道'
        return p
    cur2, info, has = u.plan(base=root)
    if info.get('err'):
        p['err'] = info['err']
        return p
    latest = info.get('tag') or ''
    p.update({
        'ok': True,
        'has_update': bool(has),
        'latest': latest,
        'channel': info.get('channel') or ch,
        'notes': info.get('notes') or '',
        'can_update': bool(has and info.get('asset_url')),
        'size': info.get('asset_size') or 0,
    })
    return p

def legacy_install(u, root, progress=None):
    cur = u.read_version(root)
    pref = u.read_channel_pref(root)
    ch = u.effective_channel(cur, pref)
    p = {'ok': False, 'from': cur, 'to': '', 'backup': '',
         'files': 0, 'backup_files': 0, 'via': '', 'fallback': False,
         'patch_err': '', 'channel': ch, 'need_restart': True, 'err': ''}
    if not ch:
        p['err'] = '当前版本号读不出来，无法判断更新通道'
        return p
    info = u.fetch_latest(current=cur, pref=pref, base=root)
    if info.get('err'):
        p['err'] = info['err']
        return p
    if not info.get('tag') or u.ver_key(info['tag']) <= u.ver_key(cur):
        p['err'] = '已是最新（%s）' % (cur or '未知版本')
        return p
    has_patch = False
    if hasattr(u, 'patch_for'):
        try:
            has_patch = bool(u.patch_for(info, cur))
        except Exception:
            has_patch = False
    if not info.get('asset_url') and not has_patch:
        p['err'] = '这个发行版没有可用的更新包'
        return p
    try:
        try:
            res = u.install_update(info, base=root, cur=cur, progress=progress)
        except TypeError:
            res = u.install_update(info, base=root, cur=cur)
    except Exception as exc:
        p['err'] = '%s: %s' % (type(exc).__name__, exc)
        return p
    p.update({
        'ok': True,
        'from': cur,
        'to': info['tag'],
        'backup': res.get('backup') or '',
        'files': int(res.get('files') or 0),
        'backup_files': int(res.get('backup_files') or 0),
        'via': res.get('via') or 'full',
        'fallback': bool(res.get('fallback')),
        'patch_err': res.get('patch_err') or '',
        'channel': info.get('channel') or ch,
    })
    return p

try:
    path = os.path.join(root, 'src', 'updater.py')
    spec = importlib.util.spec_from_file_location('pvp_updater_local', path)
    u = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(u)
    if flag == '--json-check':
        if hasattr(u, 'check_info_payload'):
            p = u.check_info_payload(base=root)
        else:
            p = legacy_check(u, root)
    else:
        if hasattr(u, 'install_latest_payload'):
            try:
                p = u.install_latest_payload(base=root, progress=emit_progress)
            except TypeError:
                p = u.install_latest_payload(base=root)
        else:
            p = legacy_install(u, root, emit_progress)
    emit(p)
except Exception as exc:
    emit({'ok': False, 'err': '%s: %s' % (type(exc).__name__, exc)})
"#;

fn python_update_json_progress(
    root: &Path,
    python: &str,
    flag: &str,
    progress: Option<ProgressSink<'_>>,
) -> Result<Value, String> {
    let mut cmd = Command::new(python);
    cmd.current_dir(root)
        .arg("-c")
        .arg(BODY_PY)
        .arg(flag)
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONUTF8", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("无法启动 Python 更新器（{}）：{}", python, e))?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "无法读取 Python 更新器输出".to_string())?;
    let mut reader = BufReader::new(stdout);
    let mut line = String::new();
    let mut result_line = String::new();
    loop {
        line.clear();
        let n = reader
            .read_line(&mut line)
            .map_err(|e| format!("读取 Python 更新器输出失败：{}", e))?;
        if n == 0 {
            break;
        }
        let t = line.trim();
        if let Some(rest) = t.strip_prefix("@@PROGRESS@@") {
            if let Ok(v) = serde_json::from_str::<Value>(rest.trim()) {
                let done = v.get("done").and_then(|x| x.as_u64()).unwrap_or(0);
                let total = v.get("total").and_then(|x| x.as_u64()).unwrap_or(0);
                let (pct, label) = if total > 0 {
                    let pct = ((done.min(total) * 100) / total) as u32;
                    (
                        Some(pct.min(100)),
                        format!(
                            "下载游戏本体 {}%（{} / {} KB）",
                            pct.min(100),
                            kb_ceil(done),
                            kb_ceil(total)
                        ),
                    )
                } else {
                    (None, format!("下载游戏本体 {} KB", kb_ceil(done)))
                };
                emit_progress(progress, pct, &label);
            }
        } else if t.starts_with('{') {
            result_line = t.to_string();
        }
    }
    let out = child
        .wait_with_output()
        .map_err(|e| format!("等待 Python 更新器结束失败：{}", e))?;
    if result_line.is_empty() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        let tail: String = stderr.trim().replace(['\r', '\n'], " ").chars().take(220).collect();
        return Err(if tail.is_empty() {
            format!("Python 更新器没有返回结果（退出码 {:?}）", out.status.code())
        } else {
            format!("Python 更新器没有返回结果：{}", tail)
        });
    }
    serde_json::from_str::<Value>(&result_line).map_err(|e| {
        format!(
            "Python 更新器返回的内容无法解析：{}",
            e
        )
    })
}

fn python_update_json(root: &Path, python: &str, flag: &str) -> Result<Value, String> {
    python_update_json_progress(root, python, flag, None)
}

fn payload_err(v: &Value) -> String {
    let s = v
        .get("err")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .trim();
    if s.is_empty() {
        "更新器返回失败但没有说明原因".to_string()
    } else {
        s.chars().take(300).collect()
    }
}

pub fn body_check(root: &Path, python: &str) -> Result<BodyUpdateInfo, String> {
    let v = python_update_json(root, python, "--json-check")?;
    if !v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false) {
        return Err(payload_err(&v));
    }
    Ok(BodyUpdateInfo {
        has_update: v.get("has_update").and_then(|x| x.as_bool()).unwrap_or(false),
        version: v.get("version").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        latest: v.get("latest").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        channel: v.get("channel").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        notes: v.get("notes").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        commit: v.get("commit").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        commit_subject: v.get("commit_subject").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        can_update: v.get("can_update").and_then(|x| x.as_bool()).unwrap_or(false),
        size: v.get("size").and_then(|x| x.as_u64()).unwrap_or(0),
        download_size: v.get("download_size").and_then(|x| x.as_u64()).unwrap_or(0),
    })
}

pub fn body_install_with_progress(
    root: &Path,
    python: &str,
    progress: Option<ProgressSink<'_>>,
) -> Result<BodyInstallResult, String> {
    let v = python_update_json_progress(root, python, "--json-install", progress)?;
    if !v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false) {
        return Err(payload_err(&v));
    }
    Ok(BodyInstallResult {
        from: v.get("from").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        to: v.get("to").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        backup: v.get("backup").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        files: v.get("files").and_then(|x| x.as_u64()).unwrap_or(0),
        backup_files: v.get("backup_files").and_then(|x| x.as_u64()).unwrap_or(0),
        via: v.get("via").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        fallback: v.get("fallback").and_then(|x| x.as_bool()).unwrap_or(false),
        patch_err: v.get("patch_err").and_then(|x| x.as_str()).unwrap_or("").to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::Mutex;

    #[test]
    fn version_compare() {
        assert_eq!(cmp_version("0.1.1", "0.1.0"), Ordering::Greater);
        assert_eq!(cmp_version("0.1.0", "0.1.0"), Ordering::Equal);
        assert_eq!(cmp_version("v0.86", "v0.9"), Ordering::Greater);
        assert_eq!(cmp_version("v0.19", "v0.9"), Ordering::Greater);
        assert_eq!(cmp_version("0.1.0", "0.1"), Ordering::Equal);
        assert_eq!(cmp_version("v0.86", "v0.87"), Ordering::Less);
        assert_eq!(cmp_version("v1.0.0-test.1", "v1.0.0"), Ordering::Less);
        assert_eq!(cmp_version("v1.0.0-test.1", "v1.0.0-test.2"), Ordering::Less);
        assert_eq!(cmp_version("v1.0.0-test.2", "v1.0.0-rc.1"), Ordering::Less);
        assert_eq!(cmp_version("v1.0.0-rc.1", "v1.0.0"), Ordering::Less);
        assert_eq!(cmp_version("v1.0.0", "v1.0.0-test.9"), Ordering::Greater);
    }

    #[test]
    fn release_selection_follows_channel() {
        let releases = vec![
            json!({"tag_name": "v0.86", "prerelease": false, "assets": []}),
            json!({"tag_name": "v1.0.0-test.1", "prerelease": true, "assets": []}),
            json!({"tag_name": "v1.0.0-test.2", "prerelease": true, "assets": []}),
            json!({"tag_name": "v1.0.0", "prerelease": false, "assets": []}),
            json!({"tag_name": "v1.0.1-test.1", "prerelease": true, "assets": []}),
            json!({"tag_name": "v2.0.0", "prerelease": false, "draft": true, "assets": []}),
        ];
        assert_eq!(update_channel("v0.86"), Some("stable"));
        assert_eq!(update_channel("v1.0.0-test.1"), Some("test"));
        assert_eq!(update_channel("?"), None);
        let stable = select_release(&releases, "v0.86", "").unwrap().unwrap();
        assert_eq!(stable["tag_name"], "v1.0.0");
        let test = select_release(&releases, "v1.0.0-test.1", "").unwrap().unwrap();
        assert_eq!(test["tag_name"], "v1.0.1-test.1");
        let final_rels: Vec<Value> = releases
            .iter()
            .filter(|r| r["tag_name"] != "v1.0.1-test.1")
            .cloned()
            .collect();
        let final_stable = select_release(&final_rels, "v1.0.0-test.2", "").unwrap().unwrap();
        assert_eq!(final_stable["tag_name"], "v1.0.0");
        // 显式切换：正式版可主动看测试版；测试版可切回只看稳定版
        let stable_to_test = select_release(&releases, "v0.86", "test").unwrap().unwrap();
        assert_eq!(stable_to_test["tag_name"], "v1.0.1-test.1");
        let test_to_stable = select_release(&releases, "v1.0.0-test.1", "stable")
            .unwrap()
            .unwrap();
        assert_eq!(test_to_stable["tag_name"], "v1.0.0");
        assert_eq!(effective_channel("v0.86", "test"), Some("test"));
        assert_eq!(effective_channel("v0.86", ""), Some("stable"));
        assert_eq!(effective_channel("v1.0.0-test.1", "stable"), Some("stable"));
        assert_eq!(effective_channel("?", "test"), None);
        assert!(select_release(&releases, "?", "").is_err());
        let pref_dir = std::env::temp_dir().join(format!(
            "pvp-channel-test-{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&pref_dir).unwrap();
        assert_eq!(read_channel_pref(&pref_dir), "");
        assert!(write_channel_pref(&pref_dir, "test").is_ok());
        assert_eq!(read_channel_pref(&pref_dir), "test");
        assert!(write_channel_pref(&pref_dir, "stable").is_ok());
        assert_eq!(read_channel_pref(&pref_dir), "stable");
        assert!(write_channel_pref(&pref_dir, "auto").is_err());
        assert_eq!(read_channel_pref(&pref_dir), "stable");
        assert_eq!(read_source_pref(&pref_dir), "");
        assert_eq!(effective_source(""), "gitee");
        assert_eq!(effective_source("github"), "github");
        assert!(write_source_pref(&pref_dir, "github").is_ok());
        assert_eq!(read_source_pref(&pref_dir), "github");
        assert!(write_source_pref(&pref_dir, "gitee").is_ok());
        assert_eq!(read_source_pref(&pref_dir), "gitee");
        assert!(write_source_pref(&pref_dir, "ftp").is_err());
        assert_eq!(read_source_pref(&pref_dir), "gitee");
        let _ = std::fs::remove_dir_all(&pref_dir);
        assert!(APPLY_PS1.contains("desktop-update-backup-"));
        assert!(APPLY_PS1.contains("已回滚旧版本"));
        assert!(APPLY_PS1.contains("Safe-CleanupRel"));
    }

    #[test]
    fn gitee_url_check() {
        assert!(is_gitee_url("https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v0.86/x.zip"));
        assert!(!is_gitee_url("http://gitee.com/x"));
        assert!(!is_gitee_url("https://evil.example/x.zip"));
        assert!(!is_gitee_url("https://gitee.com.evil.example/x.zip"));
        assert!(!is_gitee_url("https://gitee.com/"));
        assert!(!is_gitee_url("https://gitee.com/a b.zip"));
        assert!(is_github_url("https://api.github.com/repos/Bioszzz/plants-vs-plants/releases?per_page=100"));
        assert!(is_github_url("https://github.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0/x.zip"));
        assert!(is_update_url("https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/tags/v1.0.0"));
        assert!(is_asset_url("https://github.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0/desktop.json"));
        assert!(is_asset_url("https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/assets/123"));
        assert!(!is_asset_url("https://api.github.com/repos/Bioszzz/plants-vs-plants/releases"));
        assert!(!is_github_url("http://github.com/x"));
        assert!(!is_github_url("https://github.com.evil.example/x.zip"));
        assert!(!is_github_url("https://evil.example/github.com/x.zip"));
        assert!(!is_github_url("https://api.github.com/"));
    }

    #[test]
    fn sha256_vectors() {
        assert_eq!(
            sha256_hex_bytes(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex_bytes(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn shell_zip_entries_validation() {
        assert!(validate_shell_zip_entries("pvp-desktop.exe\n").is_ok());
        assert!(validate_shell_zip_entries("pvp-desktop.exe\nextra.txt\n").is_err());
        assert!(validate_shell_zip_entries("VERSION\n").is_err());
        assert!(validate_shell_zip_entries("../pvp-desktop.exe\n").is_err());
        assert!(validate_shell_zip_entries("/abs/pvp-desktop.exe\n").is_err());
    }

    #[test]
    fn parse_update_available_and_latest() {
        let release = json!({
            "tag_name": "v0.86",
            "assets": [
                {"name": "desktop.json", "browser_download_url": "https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v0.86/desktop.json"},
                {"name": "plant-vs-plant-shell-0.1.1.zip", "browser_download_url": "https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v0.86/plant-vs-plant-shell-0.1.1.zip", "size": 12345}
            ]
        });
        let meta = json!({
            "shell_version": "0.1.1",
            "game_version": "v0.86",
            "shell_zip": "plant-vs-plant-shell-0.1.1.zip",
            "shell_size": 12345,
            "shell_sha256": "a".repeat(64),
            "notes": "test"
        });
        let u = parse_desktop_update(&release, &meta, "0.1.0", "v0.86").unwrap();
        assert!(u.available);
        assert_eq!(u.reason, "new_shell");
        assert_eq!(u.shell_zip_size, 12345);
        assert_eq!(u.shell_zip_url, "https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v0.86/plant-vs-plant-shell-0.1.1.zip");

        let same = parse_desktop_update(&release, &meta, "0.1.1", "v0.86").unwrap();
        assert!(!same.available);
        assert_eq!(same.reason, "latest");

        let newer_local = parse_desktop_update(&release, &meta, "0.2.0", "v0.85").unwrap();
        assert!(!newer_local.available);
        assert_eq!(newer_local.reason, "newer_local_shell");

        // 壳没变但游戏版本更高：壳更新不再提示整包，交给本体更新走内容索引差分
        let mut meta_game = meta.clone();
        meta_game["game_version"] = json!("v0.87");
        let g = parse_desktop_update(&release, &meta_game, "0.1.1", "v0.86").unwrap();
        assert!(!g.available);
        assert_eq!(g.reason, "body_only");

        // 旧清单没有 shell_zip 字段：只标记 no_manifest，不报错
        let old_meta = json!({"shell_version": "0.1.1", "game_version": "v0.86", "zip": "plant-vs-plant-desktop-v0.86.zip"});
        let old = parse_desktop_update(&release, &old_meta, "0.1.0", "v0.86").unwrap();
        assert!(!old.available);
        assert_eq!(old.reason, "no_manifest");
    }

    #[test]
    fn shell_index_only_when_smaller_and_missing_falls_back_to_zip() {
        assert!(!should_use_shell_index(1695744, 628427));
        assert!(should_use_shell_index(148828, 628427));
        assert!(!should_use_shell_index(0, 628427));

        let mut u = DesktopUpdate {
            shell_manifest: "plant-vs-plant-shell-0.1.5-test.6.manifest.json".to_string(),
            shell_zip_size: 628427,
            download_size: 1695744,
            ..Default::default()
        };
        assert!(!uses_shell_index(&u), "索引比壳 zip 大时不应走索引");
        u.download_size = 148828;
        assert!(uses_shell_index(&u));
        u.shell_manifest.clear();
        assert!(!uses_shell_index(&u), "没有壳索引时应走完整 zip");

        // Gitee 不再上传壳索引附件：desktop.json 仍可引用它，但解析时发现资产缺失
        // 必须自动清空 shell_manifest 并回退完整壳 zip。
        let release = json!({
            "tag_name": "v1.0.0-test.6",
            "assets": [
                {"name": "desktop.json", "browser_download_url": "https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0-test.6/desktop.json"},
                {"name": "plant-vs-plant-shell-0.1.5-test.6.zip", "browser_download_url": "https://gitee.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0-test.6/plant-vs-plant-shell-0.1.5-test.6.zip", "size": 628427}
            ]
        });
        let meta = json!({
            "shell_version": "0.1.5-test.6",
            "game_version": "v1.0.0-test.6",
            "shell_zip": "plant-vs-plant-shell-0.1.5-test.6.zip",
            "shell_size": 628427,
            "shell_sha256": "a".repeat(64),
            "shell_manifest": "plant-vs-plant-shell-0.1.5-test.6.manifest.json",
            "shell_exe_size": 1695744,
            "shell_exe_sha256": "b".repeat(64)
        });
        let u = parse_desktop_update(&release, &meta, "0.1.5-test.5", "v1.0.0-test.5").unwrap();
        assert!(u.available);
        assert!(u.shell_manifest.is_empty());
        assert_eq!(u.download_size, u.shell_zip_size);

        // GitHub 仍有壳索引：解析时保留，交给后续估算是否划算。
        let gh_release = json!({
            "tag_name": "v1.0.0-test.6",
            "assets": [
                {"name": "desktop.json", "browser_download_url": "https://github.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0-test.6/desktop.json", "url": "https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/assets/927732178"},
                {"name": "plant-vs-plant-shell-0.1.5-test.6.zip", "browser_download_url": "https://github.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0-test.6/plant-vs-plant-shell-0.1.5-test.6.zip", "url": "https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/assets/927732179", "size": 628427},
                {"name": "plant-vs-plant-shell-0.1.5-test.6.manifest.json", "browser_download_url": "https://github.com/Bioszzz/plants-vs-plants/releases/download/v1.0.0-test.6/plant-vs-plant-shell-0.1.5-test.6.manifest.json", "url": "https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/assets/927732180", "size": 1000}
            ]
        });
        let gu = parse_desktop_update(&gh_release, &meta, "0.1.5-test.5", "v1.0.0-test.5").unwrap();
        assert!(gu.available);
        assert_eq!(gu.shell_manifest, "plant-vs-plant-shell-0.1.5-test.6.manifest.json");
        assert!(gu.shell_zip_url.starts_with("https://api.github.com/repos/Bioszzz/plants-vs-plants/releases/assets/"));
        assert!(gu.asset_urls.values().all(|u| is_asset_url(u)));
        assert!(gu.asset_urls.values().all(|u| u.starts_with("https://api.github.com/")));
    }

    #[test]
    fn parse_rejects_bad_meta() {
        let release = json!({
            "tag_name": "v0.86",
            "assets": [
                {"name": "plant-vs-plant-shell-0.1.1.zip", "browser_download_url": "https://evil.example/x.zip"}
            ]
        });
        let meta = json!({
            "shell_version": "0.1.1",
            "shell_zip": "plant-vs-plant-shell-0.1.1.zip",
            "shell_sha256": "a".repeat(64)
        });
        assert!(parse_desktop_update(&release, &meta, "0.1.0", "v0.86").is_err());
        let bad_zip = json!({"shell_version": "0.1.1", "shell_zip": "../evil.zip", "shell_sha256": "a".repeat(64)});
        assert!(parse_desktop_update(&release, &bad_zip, "0.1.0", "v0.86").is_err());
        let bad_sha = json!({"shell_version": "0.1.1", "shell_zip": "plant-vs-plant-shell-0.1.1.zip", "shell_sha256": "zz"});
        assert!(parse_desktop_update(&release, &bad_sha, "0.1.0", "v0.86").is_err());
    }

    #[test]
    fn cdc_matches_python_vector() {
        let data: Vec<u8> = (0..100000).map(|i| ((i * 37 + 11) % 256) as u8).collect();
        let got = cdc_chunks(&data);
        assert_eq!(
            got,
            vec![(0, 32768), (32768, 32768), (65536, 32768), (98304, 1696)]
        );
    }

    #[test]
    fn index_rebuild_reuses_local_and_fetches_missing_part() {
        let old: Vec<u8> = (0..100000).map(|i| ((i * 13 + 7) % 256) as u8).collect();
        let mut new = old.clone();
        for b in &mut new[100..200] {
            *b ^= 0x5A;
        }
        let parts_blob = new.clone();
        let mut parts = Vec::new();
        parts.push(IdxPart {
            name: "p.part000.bin".to_string(),
            size: parts_blob.len(),
            sha256: sha256_hex_bytes(&parts_blob),
        });
        let mut chunks = Vec::new();
        for (off, len) in cdc_chunks(&new) {
            chunks.push(IdxChunk {
                hash: sha256_hex_bytes(&new[off..off + len]),
                len,
                part: 0,
                off,
            });
        }
        let m = IdxManifest {
            size: new.len(),
            sha256: sha256_hex_bytes(&new),
            parts,
            chunks,
        };
        let need = needed_parts(&m, &old);
        assert!(need.contains(&0));
        let mut pdata = HashMap::new();
        pdata.insert(0usize, parts_blob);
        let rebuilt = rebuild_from_index(&old, &m, &pdata).unwrap();
        assert_eq!(rebuilt, new);

        // 旧文件已含全部新块时不需要任何分片
        let same_need = needed_parts(&m, &new);
        assert!(same_need.is_empty());
    }

    #[test]
    fn python_install_progress_streams_percent() {
        let dir = std::env::temp_dir().join(format!("pvp_prog_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("src")).unwrap();
        fs::write(
            dir.join("src").join("updater.py"),
            r#"
def install_latest_payload(base=None, pref=None, progress=None):
    if progress:
        progress(50, 100)
        progress(100, 100)
    return {'ok': True, 'from': 'v1', 'to': 'v2', 'backup': '', 'files': 1,
            'backup_files': 0, 'via': 'full', 'fallback': False,
            'patch_err': '', 'channel': 'test'}
"#,
        )
        .unwrap();
        let seen = Mutex::new(Vec::<(Option<u32>, String)>::new());
        let cb = |pct: Option<u32>, label: &str| {
            seen.lock().unwrap().push((pct, label.to_string()));
        };
        let r = body_install_with_progress(&dir, "python", Some(&cb)).unwrap();
        assert_eq!(r.to, "v2");
        let events = seen.lock().unwrap().clone();
        assert_eq!(events.len(), 2, "events={:?}", events);
        assert_eq!(events[0].0, Some(50));
        assert!(events[0].1.contains("50%"), "label={}", events[0].1);
        assert_eq!(events[1].0, Some(100));
        let _ = fs::remove_dir_all(&dir);
    }

    /// 手动联网验收入口：`cargo test --release live_check_and_stage -- --ignored --nocapture`
    /// 需要 Gitee 最新发行版已带 desktop.json 与桌面包；默认不跑，不拖慢日常测试。
    #[test]
    #[ignore]
    fn live_check_and_stage() {
        let source = std::env::var("PVP_UPDATE_SOURCE").unwrap_or_default();
        let game = std::env::var("PVP_UPDATE_GAME").unwrap_or_else(|_| "v1.0.0-test.5".to_string());
        let pref = std::env::var("PVP_UPDATE_CHANNEL").unwrap_or_else(|_| "test".to_string());
        let info = check("0.1.5-test.5", &game, &pref, &source)
            .expect("live check should succeed");
        assert!(info.available, "unexpected latest: {:?}", info);
        let tmp = std::env::temp_dir().join(format!("pvp-update-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let seen = Mutex::new(Vec::new());
        let cb = |pct: Option<u32>, label: &str| {
            println!("progress {:?} {}", pct, label);
            seen.lock().unwrap().push((pct, label.to_string()));
        };
        let d = download_and_stage_with_progress(&tmp, &info, Some(&cb))
            .expect("download and stage should succeed");
        assert!(d.stage_content.join(SHELL_EXE_NAME).is_file());
        assert_eq!(
            fs::read_dir(&d.stage_content).unwrap().count(),
            1,
            "壳更新包解压后只能有 exe"
        );
        assert!(!seen.lock().unwrap().is_empty(), "should report progress");
        let _ = fs::remove_dir_all(&tmp);
    }
}