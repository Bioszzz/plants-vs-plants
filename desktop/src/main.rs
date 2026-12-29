//! 植物斗争 · Windows 桌面壳（tao 0.38 + wry 0.58 / WebView2）
//!
//! 形态：**一个无边框窗口 + 顶部标签栏**
//!   · 标签栏本身是一个 38px 高的 WebView（src/tabs.html + 注入脚本），最右端固定放「− □ ×」，
//!     所以不管切到哪个页面，这三个按钮永远在同一个位置。
//!   · 每个标签的内容是另一个 WebView（叠在标签栏下方），非活动的 set_visible(false)。
//!     标签切换只改可见性 —— 座位页的 SSE / 半局状态都留着，切回来还在。
//!   · 首页（五张入口卡片 + 各入口的实例列表）是固定入口页，不可关闭；首页按实例显示端口、
//!     运行中 / 启动中 / 已停止 / 失败，以及切过去 / 停止 / 重开 / 移除按钮（对齐安卓 POC）。
//!
//! 干的事：点「新开」→ 后台（无控制台窗口）用 python 拉起对应脚本 → 读 `.cache/port-<tag>.txt`
//! 拿真实端口 + 探活 → 新建标签导航过去。**实例生命周期独立于标签**：关闭标签只移除视图，服务继续跑；
//! 停止 / 页面里点「退出」/ 进程崩溃才结束服务并更新首页状态。停止后可重开（同序号同端口）或移除。
//! 选「多开试玩台」时壳每 ~600ms 拉 `GET /api/lab/seats`，busy 从 false→true 那一刻给每个座位追加标签
//! （规则照安卓 POC 壳：用户手动关掉的座位标签这局不再弹回来，停局也不关）。
//!
//! 用法：pvp-desktop.exe [--root <项目根>] [--entry webui|host|lab|codex|tutorial]
//! 环境变量：PVP_PYTHON 指定 python；PVP_ROOT 指定项目根。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};

use tao::{
    event::{Event, StartCause, WindowEvent},
    event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy},
    window::{Icon, Theme, Window, WindowBuilder},
};
use wry::{
    dpi::{LogicalPosition, LogicalSize},
    Rect, WebView, WebViewBuilder,
};

mod update;

#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

/// 窗口/任务栏图标：128×128 RGBA 原始像素（desktop/make_icon.py 生成）
const ICON_W: u32 = 128;
const ICON_H: u32 = 128;
const ICON_RGBA: &[u8] = include_bytes!("icon_rgba.bin");
const SHELL_VERSION: &str = env!("CARGO_PKG_VERSION");
const HOME_HTML: &str = include_str!("home.html");
const TABS_HTML: &str = include_str!("tabs.html");
const SETTINGS_HTML: &str = include_str!("settings.html");
const DOC_HTML: &str = include_str!("doc.html");
const SHELL_JS: &str = include_str!("shell.js");
const THEME_CSS: &str = include_str!("../../shell-ui/theme.css");
const DOCS_JS: &str = include_str!("../../shell-ui/docs.js");

/// 站内文档页可切的文档（与安卓 POC 保持一致；顺序即顶部标签顺序）
const DOC_META: &[(&str, &str, &str)] = &[
    ("guide", "使用说明", "docs/使用说明.md"),
    ("declare", "声明顺序（现有）", "docs/声明顺序（现有）.md"),
    ("settle", "结算顺序（现有）", "docs/结算顺序（现有）.md"),
    ("rules", "规则（现有）", "docs/规则（现有）.md"),
    ("glossary", "名词表", "docs/名词表.md"),
    ("optional", "可选规则集", "docs/可选规则集.md"),
    ("codex", "植物图鉴（现有）", "docs/植物图鉴（现有）.md"),
    ("transcript", "AI转写全文", "docs/AI转写全文.md"),
];

fn doc_title_by_id(id: &str) -> Option<&'static str> {
    DOC_META
        .iter()
        .find(|(did, _, _)| *did == id)
        .map(|(_, title, _)| *title)
}

const BG_COLOR: (u8, u8, u8, u8) = (18, 24, 21, 255);
const TABBAR_H: f64 = 38.0;
const HOME_TAB: u32 = 1;
/// 首页默认内容缩放（与 16b0eb4 那版「好看的默认比例」一致）。
/// 只作用于首页；业务页、标签栏、设置页保持 100%。设置页可调并落盘，改坏能恢复默认。
/// 滑杆量程可在 [25, 400] 内自定义，默认 [50, 200]，步进 5%。
const DEFAULT_ZOOM_PCT: u32 = 150;
const ZOOM_DEFAULT_MIN_PCT: u32 = 50;
const ZOOM_DEFAULT_MAX_PCT: u32 = 200;
const ZOOM_BOUND_MIN_PCT: u32 = 25;
const ZOOM_BOUND_MAX_PCT: u32 = 400;
const ZOOM_STEP_PCT: u32 = 5;

// ------------------------------------------------------------------ 入口

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Entry {
    Webui,
    Host,
    Lab,
    Codex,
    Tutorial,
}

impl Entry {
    fn from_id(s: &str) -> Option<Entry> {
        match s {
            "webui" => Some(Entry::Webui),
            "host" => Some(Entry::Host),
            "lab" => Some(Entry::Lab),
            "codex" => Some(Entry::Codex),
            "tutorial" => Some(Entry::Tutorial),
            _ => None,
        }
    }

    fn label(self) -> &'static str {
        match self {
            Entry::Webui => "客户端",
            Entry::Host => "房主控制台",
            Entry::Lab => "多开试玩台",
            Entry::Codex => "植物图鉴",
            Entry::Tutorial => "新手教程",
        }
    }

    /// 与 paths.PORT_FILES 的键一致（服务端把真实端口写到 .cache/port-<key>.txt）
    fn port_key(self) -> &'static str {
        match self {
            Entry::Webui => "webui",
            Entry::Host => "host",
            Entry::Lab => "lab",
            Entry::Codex => "codex",
            Entry::Tutorial => "tutorial",
        }
    }

    fn script_path(self) -> &'static str {
        match self {
            Entry::Webui => "src/webui.py",
            Entry::Host => "src/netserver.py",
            Entry::Lab => "src/playtest.py",
            Entry::Codex => "src/codex_server.py",
            Entry::Tutorial => "新手教程/start_demo.py",
        }
    }

    /// 全部带 --no-browser：浏览器由壳自己的 WebView2 顶替。
    /// 房主控制台（netserver.py 无位置参数 = 控制台模式）本来就不自动开浏览器。
    /// 带 port 时显式复用端口（首页「重开」同一实例）；不带时走各脚本默认端口 + 自动后移。
    fn script_args(self, port: Option<u16>) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        match self {
            Entry::Webui | Entry::Lab | Entry::Codex | Entry::Tutorial => {
                let def = match self {
                    Entry::Webui => "8000",
                    Entry::Lab => "8300",
                    Entry::Tutorial => "8820",
                    _ => "8400",
                };
                out.push("--port".to_string());
                out.push(port.map(|p| p.to_string()).unwrap_or_else(|| def.to_string()));
                out.push("--no-browser".to_string());
            }
            Entry::Host => {
                if let Some(p) = port {
                    out.push("--console-port".to_string());
                    out.push(p.to_string());
                }
            }
        }
        out
    }
}

// ------------------------------------------------------------------ 标签 / 事件

#[derive(Clone, Copy, PartialEq, Eq)]
enum TabKind {
    Home,
    Entry(Entry),
    Seat,
    Doc,
}

struct Tab {
    id: u32,
    title: String,
    kind: TabKind,
    /// 这个标签页属于哪个实例（入口实例 key，或试玩台实例 key）：
    /// 标签只是「视图」——关掉标签不杀服务；首页实例列表才是服务生命周期的真源。
    owner_key: String,
    seat_idx: i32,
    /// 入口实例的序号（客户端 #2 的 2）；座位 / 首页为 0
    seq: u32,
    webview: WebView,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum InstState {
    Starting,
    Running,
    Stopped,
    Error,
}

impl InstState {
    fn as_str(self) -> &'static str {
        match self {
            InstState::Starting => "starting",
            InstState::Running => "running",
            InstState::Stopped => "stopped",
            InstState::Error => "error",
        }
    }
}

/// 一个服务实例（独立的 python 进程），生命周期独立于标签页。
/// 对齐安卓 POC：首页每张入口卡下面列出其实例（运行中→切过去/停止；已停→重开/移除）。
struct Instance {
    key: String,
    entry: Entry,
    seq: u32,
    port: u16,
    state: InstState,
    err: String,
    /// 启动中的请求号（EntryReady/EntryFailed 回来时按它认领）
    req: Option<u64>,
    child: Option<Child>,
    poll: Option<Arc<AtomicBool>>,
    seats: Vec<SeatInfo>,
    busy: bool,
}

#[derive(Clone)]
struct SeatInfo {
    idx: i32,
    name: String,
    port: u16,
}

enum UserEvent {
    /// tab = None 表示消息来自标签栏
    Ipc { tab: Option<u32>, msg: String },
    EntryReady { req: u64, entry: Entry, seq: u32, port: u16, child: Child },
    EntryFailed { req: u64, entry: Entry, seq: u32, err: String },
    Seats { key: String, busy: bool, seats: Vec<SeatInfo> },
    UpdateChecked(Result<update::DesktopUpdate, String>),
    UpdateDownloaded(Result<update::DownloadedUpdate, String>),
    BodyChecked(Result<update::BodyUpdateInfo, String>),
    BodyInstalled(Result<update::BodyInstallResult, String>),
    Progress(Option<u32>, String),
}

/// 设置页「关于与更新」里的桌面壳状态机。
#[derive(Clone, Copy, PartialEq, Eq)]
enum UpdateUiState {
    Idle,
    Checking,
    UpToDate,
    Available,
    Downloading,
    Ready,
    JustUpdated,
    Error,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum UpdateModalMode {
    Shell,
    Body,
}

/// 设置页「关于与更新」里的游戏本体状态机。
#[derive(Clone, Copy, PartialEq, Eq)]
enum BodyUiState {
    Idle,
    Checking,
    UpToDate,
    Available,
    Updating,
    Done,
    Error,
}

// ------------------------------------------------------------------ 小工具

fn port_open(port: u16) -> bool {
    let addr = format!("127.0.0.1:{port}");
    match addr.parse() {
        Ok(sock) => TcpStream::connect_timeout(&sock, Duration::from_millis(180)).is_ok(),
        Err(_) => false,
    }
}

fn json_string(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn window_icon() -> Option<Icon> {
    Icon::from_rgba(ICON_RGBA.to_vec(), ICON_W, ICON_H).ok()
}

fn norm_skin(s: &str) -> String {
    match s.trim() {
        "slate" => "slate".to_string(),
        "obsidian" => "obsidian".to_string(),
        // 0.2.13 旧 skin="blue" 与未知值统一回落默认植物绿
        _ => "green".to_string(),
    }
}

fn load_skin(root: &Path) -> String {
    std::fs::read_to_string(root.join(".cache").join("desktop-skin.txt"))
        .map(|s| norm_skin(&s))
        .unwrap_or_else(|_| "green".to_string())
}

fn save_skin(root: &Path, skin: &str) {
    let dir = root.join(".cache");
    let _ = std::fs::create_dir_all(&dir);
    let _ = std::fs::write(dir.join("desktop-skin.txt"), skin);
}

fn round_zoom_pct(raw: i64) -> i64 {
    let step = ZOOM_STEP_PCT as i64;
    ((raw + step / 2) / step) * step
}

fn norm_zoom_pct(raw: i64, min: u32, max: u32) -> u32 {
    round_zoom_pct(raw).clamp(min as i64, max as i64) as u32
}

fn valid_zoom_range(min_raw: i64, max_raw: i64) -> Option<(u32, u32)> {
    let min = round_zoom_pct(min_raw);
    let max = round_zoom_pct(max_raw);
    if min < ZOOM_BOUND_MIN_PCT as i64
        || max > ZOOM_BOUND_MAX_PCT as i64
        || min >= max
    {
        return None;
    }
    Some((min as u32, max as u32))
}

fn load_zoom_range(root: &Path) -> (u32, u32) {
    std::fs::read_to_string(root.join(".cache").join("desktop-zoom-range.txt"))
        .ok()
        .and_then(|s| {
            let mut it = s.split_whitespace();
            let a = it.next()?.parse::<i64>().ok()?;
            let b = it.next()?.parse::<i64>().ok()?;
            valid_zoom_range(a, b)
        })
        .unwrap_or((ZOOM_DEFAULT_MIN_PCT, ZOOM_DEFAULT_MAX_PCT))
}

fn save_zoom_range(root: &Path, min: u32, max: u32) {
    let dir = root.join(".cache");
    let _ = std::fs::create_dir_all(&dir);
    let _ = std::fs::write(
        dir.join("desktop-zoom-range.txt"),
        format!("{} {}", min, max),
    );
}

fn load_zoom(root: &Path, min: u32, max: u32) -> u32 {
    std::fs::read_to_string(root.join(".cache").join("desktop-zoom.txt"))
        .ok()
        .and_then(|s| s.trim().parse::<i64>().ok())
        .map(|v| norm_zoom_pct(v, min, max))
        .unwrap_or(DEFAULT_ZOOM_PCT.clamp(min, max))
}

fn save_zoom(root: &Path, pct: u32) {
    let dir = root.join(".cache");
    let _ = std::fs::create_dir_all(&dir);
    let _ = std::fs::write(dir.join("desktop-zoom.txt"), pct.to_string());
}

fn game_version(root: &Path) -> String {
    std::fs::read_to_string(root.join("VERSION"))
        .map(|s| s.trim().to_string())
        .unwrap_or_else(|_| "?".to_string())
}

fn home_html(root: &Path, skin: &str) -> String {
    let ver = game_version(root);
    HOME_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
        .replace("{{GAME_VER}}", &ver)
        .replace("{{SHELL_VER}}", SHELL_VERSION)
}

fn tabs_html(skin: &str) -> String {
    TABS_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
}

fn settings_html(root: &Path, skin: &str, zoom_pct: u32, zoom_min: u32, zoom_max: u32) -> String {
    let ver = game_version(root);
    SETTINGS_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
        .replace("{{ZOOM}}", &zoom_pct.to_string())
        .replace("{{ZOOM_DEFAULT}}", &DEFAULT_ZOOM_PCT.to_string())
        .replace("{{ZOOM_MIN}}", &zoom_min.to_string())
        .replace("{{ZOOM_MAX}}", &zoom_max.to_string())
        .replace("{{ZOOM_DEFAULT_MIN}}", &ZOOM_DEFAULT_MIN_PCT.to_string())
        .replace("{{ZOOM_DEFAULT_MAX}}", &ZOOM_DEFAULT_MAX_PCT.to_string())
        .replace("{{ZOOM_BOUND_MIN}}", &ZOOM_BOUND_MIN_PCT.to_string())
        .replace("{{ZOOM_BOUND_MAX}}", &ZOOM_BOUND_MAX_PCT.to_string())
        .replace("{{ROOT_PATH}}", &root.display().to_string())
        .replace("{{GAME_VER}}", &ver)
        .replace("{{SHELL_VER}}", SHELL_VERSION)
}

fn doc_page_html(skin: &str) -> String {
    DOC_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
}

fn base64_encode(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] =
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity((bytes.len() + 2) / 3 * 4);
    for chunk in bytes.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = *chunk.get(1).unwrap_or(&0) as u32;
        let b2 = *chunk.get(2).unwrap_or(&0) as u32;
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(if chunk.len() > 1 {
            TABLE[((n >> 6) & 63) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            TABLE[(n & 63) as usize] as char
        } else {
            '='
        });
    }
    out
}

/// 文档里的指南配图本来用浏览器相对路径（../web/guide/*.webp）；内置页是字符串页面，
/// 没有相对目录可读，所以打开文档页时把图读成 data URI，离线也能显示。
fn embed_doc_images(root: &Path, raw: &str) -> String {
    let mut out = raw.to_string();
    for name in ["home", "client", "host", "lab", "codex"] {
        let rel = format!("../web/guide/{}.webp", name);
        if !out.contains(&rel) {
            continue;
        }
        let p = root.join("web").join("guide").join(format!("{}.webp", name));
        if let Ok(bytes) = std::fs::read(&p) {
            let uri = format!("data:image/webp;base64,{}", base64_encode(&bytes));
            out = out.replace(&rel, &uri);
        }
    }
    out
}

/// 每次打开文档页时从本地 docs/ 现读，不编进 exe：游戏本体更新文档后不用重编壳。
fn docs_json(root: &Path) -> String {
    let mut docs: Vec<serde_json::Value> = Vec::new();
    for (id, title, rel) in DOC_META {
        let Ok(raw) = std::fs::read_to_string(root.join(rel)) else {
            continue;
        };
        let content = embed_doc_images(root, &raw);
        docs.push(serde_json::json!({
            "id": id,
            "title": title,
            "content": content,
        }));
    }
    if docs.is_empty() {
        docs.push(serde_json::json!({
            "id": "guide",
            "title": "使用说明",
            "content": "# 使用说明\n\n没有找到 `docs/` 下的文档，请确认游戏目录完整。",
        }));
    }
    serde_json::Value::Array(docs).to_string()
}

fn doc_init_script(root: &Path, skin: &str, active_id: &str) -> String {
    format!(
        "window.__PVP_DOC__ = true;\n{}{}\nvar DOCS = {};\nvar activeId = {};\n{}",
        init_theme_js(skin),
        SHELL_JS,
        docs_json(root),
        json_string(active_id),
        DOCS_JS
    )
}

fn init_theme_js(skin: &str) -> String {
    // 业务页（http）在建窗后仍会刷新/跳转；with_initialization_script 是建窗时写死的，
    // 若只用静态 skin，换肤后刷新会恢复成建窗时的旧皮肤（偶现「恢复默认色」）。
    // 因此 http 页面同步问本机服务 /api/skin（读 .cache/desktop-skin.txt 当前值），
    // 失败再退回建窗时的 skin。
    format!(
        "try{{var s={};try{{if(location.protocol==='http:'||location.protocol==='https:'){{var x=new XMLHttpRequest();x.open('GET','/api/skin',false);x.send();if(x.status===200){{var j=JSON.parse(x.responseText);if(j&&j.skin)s=j.skin;}}}}}}catch(e){{}}window.__PVP_SKIN__=s;var ap=function(){{try{{if(document.documentElement)document.documentElement.setAttribute('data-theme',s);}}catch(e){{}}}};ap();if(!document.documentElement){{document.addEventListener('readystatechange',ap);document.addEventListener('DOMContentLoaded',ap);}}}}catch(e){{}}\n",
        json_string(skin)
    )
}

fn find_root(cli: Option<PathBuf>) -> PathBuf {
    if let Some(p) = cli {
        return p;
    }
    if let Ok(p) = std::env::var("PVP_ROOT") {
        let p = p.trim();
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    // exe 位于 <root>\desktop\target\release\pvp-desktop.exe 或发行包根目录：
    // 往上找到 src/webui.py 所在目录（1.0 统一布局，不再认平铺根目录）
    if let Ok(exe) = std::env::current_exe() {
        let mut p = exe
            .parent()
            .map(|x| x.to_path_buf())
            .unwrap_or_else(|| PathBuf::from("."));
        for _ in 0..5 {
            if p.join("src").join("webui.py").is_file() {
                return p;
            }
            if !p.pop() {
                break;
            }
        }
    }
    PathBuf::from(".")
}

/// 找 Python：与 网页版.bat 的 PROBE 同一顺序（%LOCALAPPDATA%\Programs\Python\Python* → 盘根 Python* → PATH → py）。
/// ★ 本机 PATH 里可能排着别的 python（例如别的软件的运行时），所以先扫安装目录，并支持 PVP_PYTHON 覆盖。
fn find_python() -> String {
    if let Ok(p) = std::env::var("PVP_PYTHON") {
        let p = p.trim();
        if !p.is_empty() {
            return p.to_string();
        }
    }
    let mut best: Option<(u32, PathBuf)> = None;
    {
        let mut scan = |base: PathBuf| {
            let Ok(rd) = std::fs::read_dir(&base) else { return };
            for e in rd.flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if !name.starts_with("Python") {
                    continue;
                }
                let exe = e.path().join("python.exe");
                if !exe.is_file() {
                    continue;
                }
                let ver: u32 = name
                    .chars()
                    .filter(|c| c.is_ascii_digit())
                    .collect::<String>()
                    .parse()
                    .unwrap_or(0);
                if best.as_ref().map_or(true, |(v, _)| ver > *v) {
                    best = Some((ver, exe));
                }
            }
        };
        if let Ok(local) = std::env::var("LOCALAPPDATA") {
            scan(PathBuf::from(local).join("Programs").join("Python"));
        }
        if let Ok(sd) = std::env::var("SystemDrive") {
            scan(PathBuf::from(format!("{sd}\\")));
        }
    }
    if let Some((_, p)) = best {
        return p.to_string_lossy().to_string();
    }
    if let Ok(path) = std::env::var("PATH") {
        for dir in std::env::split_paths(&path) {
            let exe = dir.join("python.exe");
            if exe.is_file() {
                return exe.to_string_lossy().to_string();
            }
        }
    }
    if Path::new(r"C:\Windows\py.exe").is_file() {
        return r"C:\Windows\py.exe".to_string();
    }
    "python".to_string()
}

// ------------------------------------------------------------------ 启动入口（后台线程）

/// 入口实例的端口文件标签，如 `webui-<pid>-2`。
/// ★ 安卓 POC 一个入口可以多开（点一次入口 = 新开一个独立实例），桌面壳照抄：
///   同一入口的 #1 / #2 各自跑一个 python 进程，端口文件必须分开，否则后起的会把先起的端口号覆盖掉。
/// ★★ 桌面壳本身也可以同时开多个实例，而且多个实例可能共用同一个项目根（同一份 `.cache/`）：
///   只带 `<入口>-<序号>` 的话，两个壳的 #1 会读写同一份 `port-lab-1.txt`，后开的壳会把先开的
///   端口号覆盖掉 / 启动前还会把先开的端口文件删掉 → 两个壳互相串台（试玩台会连到另一边的
///   座位，看起来就是座位/电脑没连上）。所以标签里加上壳进程 PID，每个壳一份命名空间。
///   `paths.write_port` 看到环境变量 PVP_PORT_TAG 就把端口写到 `.cache/port-<tag>.txt`。
fn port_tag(entry: Entry, seq: u32) -> String {
    format!("{}-{}-{}", entry.port_key(), std::process::id(), seq)
}

/// 单实例入口：同一时间只保留一个后台（植物图鉴只有一份数据、一个端口）。
fn is_single_instance(entry: Entry) -> bool {
    matches!(entry, Entry::Codex)
}

fn port_file_of(root: &Path, entry: Entry, seq: u32) -> PathBuf {
    root.join(".cache").join(format!("port-{}.txt", port_tag(entry, seq)))
}

/// 结束实例进程。新手教程的 start_demo.py 开打时会再拉起 netserver / webui 两个子进程，
/// 只 kill 父进程会留下孤儿；Windows 上用 taskkill /T 按 PID 杀整棵进程树（仍只针对壳自己
/// 拉起的那个 PID，不按映像名扫）。其它入口照旧直接 kill。
fn kill_entry_child(entry: Entry, child: &mut Child) {
    #[cfg(windows)]
    if entry == Entry::Tutorial {
        let pid = child.id().to_string();
        let tk = if Path::new(r"C:\Windows\System32\taskkill.exe").is_file() {
            r"C:\Windows\System32\taskkill.exe"
        } else {
            "taskkill"
        };
        let _ = Command::new(tk)
            .args(["/PID", &pid, "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .status();
        let _ = child.kill();
        return;
    }
    #[cfg(not(windows))]
    let _ = entry;
    let _ = child.kill();
}

/// 给新手教程挑一个本机空闲端口（start_demo.py 本身不写端口文件，壳只能自己定并传 --port）。
fn pick_free_port() -> Option<u16> {
    let l = std::net::TcpListener::bind("127.0.0.1:0").ok()?;
    l.local_addr().ok().map(|a| a.port())
}

/// 确认这个端口上的确是新版/旧版 start_demo.py 的 HTTP 服务（GET /api/ping）。
fn tutorial_ping(port: u16) -> bool {
    let addr = format!("127.0.0.1:{port}");
    let Ok(sock) = addr.parse() else {
        return false;
    };
    let Ok(mut s) = TcpStream::connect_timeout(&sock, Duration::from_millis(250)) else {
        return false;
    };
    let _ = s.set_read_timeout(Some(Duration::from_millis(600)));
    let _ = s.set_write_timeout(Some(Duration::from_millis(400)));
    let req = format!(
        "GET /api/ping HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    if s.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = String::new();
    let _ = s.read_to_string(&mut buf);
    let Some((head, body)) = buf.split_once("\r\n\r\n") else {
        return false;
    };
    if !(head.starts_with("HTTP/1.0 200") || head.starts_with("HTTP/1.1 200")) {
        return false;
    }
    body.contains("\"ok\": true") || body.contains("\"ok\":true")
}

fn spawn_entry_thread(
    req: u64,
    entry: Entry,
    seq: u32,
    reuse_port: Option<u16>,
    root: PathBuf,
    proxy: EventLoopProxy<UserEvent>,
) {
    std::thread::spawn(move || {
        let py = find_python();
        let tag = port_tag(entry, seq);
        let port_file = port_file_of(&root, entry, seq);
        // 清掉上一次留下的端口文件，否则会把旧端口误当成这次的真实端口
        let _ = std::fs::remove_file(&port_file);

        // 新手教程：start_demo.py 不写端口文件，壳自己挑一个空闲端口用 --port 传给它；
        // 重开时沿用上次的端口。其它入口照旧靠脚本写 .cache/port-<tag>.txt。
        let tutorial_port = if entry == Entry::Tutorial {
            Some(reuse_port.unwrap_or_else(|| pick_free_port().unwrap_or(8820)))
        } else {
            None
        };
        let args_port = reuse_port.or(tutorial_port);

        let mut cmd = Command::new(&py);
        let script_arg = entry.script_path();
        cmd.current_dir(&root)
            .arg(&script_arg)
            .args(entry.script_args(args_port))
            .env("PVP_PORT_TAG", &tag)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);

        let mut child = match cmd.spawn() {
            Ok(c) => c,
            Err(e) => {
                let err = format!(
                    "启动 Python 失败（{}）：{} —— 可在环境变量 PVP_PYTHON 里指定 python.exe 路径",
                    py, e
                );
                let _ = proxy.send_event(UserEvent::EntryFailed { req, entry, seq, err });
                return;
            }
        };

        let started = Instant::now();
        let mut got_port: Option<u16> = None;
        while started.elapsed() < Duration::from_secs(20) {
            if let Ok(Some(st)) = child.try_wait() {
                let why = match st.code() {
                    Some(c) => format!("退出码 {c}"),
                    None => "被结束".to_string(),
                };
                let err = format!(
                    "{} 启动失败：进程提前退出（{}）。可在项目根目录手动运行 `python {}` 看报错",
                    entry.label(),
                    why,
                    entry.script_path()
                );
                let _ = proxy.send_event(UserEvent::EntryFailed { req, entry, seq, err });
                return;
            }
            if let Ok(s) = std::fs::read_to_string(&port_file) {
                if let Ok(port) = s.trim().parse::<u16>() {
                    if port != 0 && port_open(port) {
                        got_port = Some(port);
                        break;
                    }
                }
            }
            if let Some(port) = tutorial_port {
                if port_open(port) && tutorial_ping(port) {
                    got_port = Some(port);
                    break;
                }
            }
            std::thread::sleep(Duration::from_millis(150));
        }

        match got_port {
            Some(port) => {
                let _ = proxy.send_event(UserEvent::EntryReady {
                    req,
                    entry,
                    seq,
                    port,
                    child,
                });
            }
            None => {
                kill_entry_child(entry, &mut child);
                let err = format!("{} #{} 启动超时（20 秒内没等到端口）", entry.label(), seq);
                let _ = proxy.send_event(UserEvent::EntryFailed { req, entry, seq, err });
            }
        }
    });
}

// ------------------------------------------------------------------ 试玩台座位轮询

fn fetch_seats(port: u16) -> (bool, Vec<SeatInfo>) {
    let addr = format!("127.0.0.1:{port}");
    let Ok(sock) = addr.parse() else {
        return (false, Vec::new());
    };
    let Ok(mut s) = TcpStream::connect_timeout(&sock, Duration::from_millis(250)) else {
        return (false, Vec::new());
    };
    let _ = s.set_read_timeout(Some(Duration::from_millis(800)));
    let _ = s.set_write_timeout(Some(Duration::from_millis(500)));
    let req = format!(
        "GET /api/lab/seats HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    if s.write_all(req.as_bytes()).is_err() {
        return (false, Vec::new());
    }
    let mut buf = String::new();
    let _ = s.read_to_string(&mut buf);
    let Some((head, body)) = buf.split_once("\r\n\r\n") else {
        return (false, Vec::new());
    };
    if !(head.starts_with("HTTP/1.0 200") || head.starts_with("HTTP/1.1 200")) {
        return (false, Vec::new());
    }
    let Ok(v) = serde_json::from_str::<serde_json::Value>(body) else {
        return (false, Vec::new());
    };
    let busy = v.get("busy").and_then(|b| b.as_bool()).unwrap_or(false);
    let mut out = Vec::new();
    if let Some(arr) = v.get("seats").and_then(|a| a.as_array()) {
        for it in arr {
            let idx = it.get("idx").and_then(|x| x.as_i64()).unwrap_or(-1) as i32;
            let port = it.get("port").and_then(|x| x.as_u64()).unwrap_or(0) as u16;
            let name = it
                .get("name")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string();
            if idx < 0 || port == 0 {
                continue;
            }
            out.push(SeatInfo { idx, name, port });
        }
    }
    (busy, out)
}

fn spawn_lab_poller(key: String, port: u16, proxy: EventLoopProxy<UserEvent>) -> Arc<AtomicBool> {
    let stop = Arc::new(AtomicBool::new(false));
    let st = Arc::clone(&stop);
    std::thread::spawn(move || {
        while !st.load(Ordering::Relaxed) {
            let (busy, seats) = fetch_seats(port);
            if proxy.send_event(UserEvent::Seats { key: key.clone(), busy, seats }).is_err() {
                break;
            }
            // 约 600ms 一次；每 50ms 看一眼 stop，退出时不用干等
            for _ in 0..12 {
                if st.load(Ordering::Relaxed) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        }
    });
    stop
}

// ------------------------------------------------------------------ 应用状态

struct App {
    root: PathBuf,
    window: Rc<Window>,
    tabs_wv: WebView,
    settings_wv: WebView,
    settings_open: bool,
    skin: String,
    zoom_pct: u32,
    zoom_min: u32,
    zoom_max: u32,
    tabs: Vec<Tab>,
    active: u32,
    next_tab: u32,
    next_req: u64,
    /// 所有服务实例（含已停止的）——首页实例列表的真源，标签关闭不影响它
    instances: Vec<Instance>,
    /// 最近一次算出来是合法的内容区尺寸（宽, 高）。
    /// ★ 窗口最小化时 inner_size 会被 Windows 报成几十像素，这时候新建的标签要用这个旧值，
    ///   否则新页面会是一个 144×2 的小方块（实测），还原窗口后虽然会自愈，但很丑。
    last_content_wh: (f64, f64),
    last_maximized: bool,
    proxy: EventLoopProxy<UserEvent>,
    /// 桌面壳自动更新
    update_state: UpdateUiState,
    update_err: String,
    update_info: Option<update::DesktopUpdate>,
    update_downloaded: Option<update::DownloadedUpdate>,
    /// 游戏本体更新（复用 Python 更新器：内容索引差分优先）
    body_state: BodyUiState,
    body_err: String,
    body_info: Option<update::BodyUpdateInfo>,
    body_done: Option<update::BodyInstallResult>,
    update_modal: Option<UpdateModalMode>,
    /// 当前浮动更新框的下载进度：(None = 不确定进度，Some(0..100) = 百分比), 标签文字
    progress: Option<(Option<u32>, String)>,
    channel_switched: bool,
    source_switched: bool,
    shell_success: Option<(String, String)>,
}

/// 标签栏占窗口顶部 38 逻辑像素
fn tabbar_bounds(win: &Window) -> Rect {
    let size = win.inner_size();
    let scale = win.scale_factor();
    Rect {
        position: LogicalPosition::new(0.0, 0.0).into(),
        size: LogicalSize::new(size.width as f64 / scale, TABBAR_H).into(),
    }
}

/// 内容区 = 窗口去掉顶部标签栏。
/// ★ 物理像素要除以 scale_factor 才是逻辑像素，否则高分屏下标签栏会算成一半高。
fn content_bounds(win: &Window) -> Rect {
    let size = win.inner_size();
    let scale = win.scale_factor();
    let w = size.width as f64 / scale;
    let h = size.height as f64 / scale;
    Rect {
        position: LogicalPosition::new(0.0, TABBAR_H).into(),
        size: LogicalSize::new(w, (h - TABBAR_H).max(1.0)).into(),
    }
}

impl App {
    fn tabbar_bounds(&self) -> Rect {
        let (w, _) = self.content_wh();
        Rect {
            position: LogicalPosition::new(0.0, 0.0).into(),
            size: LogicalSize::new(w, TABBAR_H).into(),
        }
    }

    fn content_bounds(&self) -> Rect {
        let (w, h) = self.content_wh();
        Rect {
            position: LogicalPosition::new(0.0, TABBAR_H).into(),
            size: LogicalSize::new(w, h).into(),
        }
    }

    /// 内容区逻辑尺寸；窗口尺寸不合法（最小化/刚创建）时退回上一次的有效值
    fn content_wh(&self) -> (f64, f64) {
        let size = self.window.inner_size();
        let scale = self.window.scale_factor();
        let w = size.width as f64 / scale;
        let h = size.height as f64 / scale - TABBAR_H;
        if w < 200.0 || h < 100.0 {
            self.last_content_wh
        } else {
            (w, h)
        }
    }

    fn relayout(&mut self) {
        // 窗口最小化时 Windows 报的尺寸只有几十像素，这时候不重排（还原时会再来一次 Resized）
        let size = self.window.inner_size();
        let scale = self.window.scale_factor();
        let (w, h) = (
            size.width as f64 / scale,
            size.height as f64 / scale - TABBAR_H,
        );
        if w < 200.0 || h < 100.0 {
            return;
        }
        self.last_content_wh = (w, h);
        let _ = self.tabs_wv.set_bounds(self.tabbar_bounds());
        let b = self.content_bounds();
        // 只改可见 WebView 的 bounds；隐藏标签等 activate 时再设，减少没必要的跨线程调用
        if self.settings_open {
            let _ = self.settings_wv.set_bounds(b);
        } else if let Some(t) = self.tabs.iter().find(|t| t.id == self.active) {
            let _ = t.webview.set_bounds(b);
        }
    }

    fn apply_skin_to_webview(webview: &WebView, skin: &str) {
        let js = format!(
            "try{{document.documentElement.setAttribute('data-theme',{});}}catch(e){{}}",
            json_string(skin)
        );
        let _ = webview.evaluate_script(&js);
    }

    /// 只推给当前可见的 WebView；隐藏标签等重新显示时再同步。
    /// ★ 实测对隐藏的 WebView2 调 evaluate_script 有概率把壳卡死（改皮肤时点一下就无响应），
    ///   所以每次只更新标签栏 + 当前可见内容页；设置页点击时自己先改了 DOM，也不用回写。
    fn apply_skin_visible(&self, skin: &str) {
        Self::apply_skin_to_webview(&self.tabs_wv, skin);
        if self.settings_open {
            return;
        }
        if let Some(t) = self.tabs.iter().find(|t| t.id == self.active) {
            Self::apply_skin_to_webview(&t.webview, skin);
        }
    }

    fn set_skin(&mut self, raw: &str) {
        let skin = norm_skin(raw);
        self.skin = skin.clone();
        save_skin(&self.root, &skin);
        self.apply_skin_visible(&skin);
    }

    fn zoom_factor(&self) -> f64 {
        self.zoom_pct as f64 / 100.0
    }

    fn apply_home_zoom(&self) {
        // 默认缩放只作用于首页：业务页原本比例就好看，不能连带改它们。
        // 只对当前可见的首页设缩放；切回首页时 sync_visibility 会按当前值再设一次。
        if self.settings_open || self.active != HOME_TAB {
            return;
        }
        let f = self.zoom_factor();
        if let Some(t) = self.tabs.iter().find(|t| t.id == HOME_TAB) {
            let _ = t.webview.zoom(f);
        }
    }

    fn set_zoom_pct(&mut self, raw: i64) {
        let pct = norm_zoom_pct(raw, self.zoom_min, self.zoom_max);
        self.zoom_pct = pct;
        save_zoom(&self.root, pct);
        self.log(&format!("set_zoom pct={}", pct));
        self.apply_home_zoom();
    }

    fn set_zoom_range(&mut self, min_raw: i64, max_raw: i64) {
        let Some((min, max)) = valid_zoom_range(min_raw, max_raw) else {
            self.log(&format!(
                "set_zoom_range_reject min={} max={}",
                min_raw, max_raw
            ));
            return;
        };
        self.zoom_min = min;
        self.zoom_max = max;
        save_zoom_range(&self.root, min, max);
        self.log(&format!("set_zoom_range min={} max={}", min, max));
        let pct = norm_zoom_pct(self.zoom_pct as i64, min, max);
        if pct != self.zoom_pct {
            self.zoom_pct = pct;
            save_zoom(&self.root, pct);
            self.log(&format!("set_zoom pct={}", pct));
        }
        self.apply_home_zoom();
    }

    fn log(&self, msg: &str) {
        let dir = self.root.join(".cache");
        let _ = std::fs::create_dir_all(&dir);
        if let Ok(mut f) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(dir.join("desktop.log"))
        {
            let ts = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_millis())
                .unwrap_or(0);
            let _ = writeln!(f, "[{}] {}", ts, msg);
        }
    }

    /// 唯一的 WebView 显示/隐藏入口：保证任意时刻只有「设置页」或「当前活动标签」可见。
    /// 隐藏在前、显示在后，避免旧业务页的 WebView2 原生窗口留在上层吃掉点击。
    fn sync_visibility(&self) {
        if self.settings_open {
            for t in &self.tabs {
                let _ = t.webview.set_visible(false);
            }
            let _ = self.settings_wv.set_bounds(self.content_bounds());
            let _ = self.settings_wv.set_visible(true);
            let _ = self.settings_wv.focus();
            return;
        }
        let _ = self.settings_wv.set_visible(false);
        for t in &self.tabs {
            if t.id != self.active {
                let _ = t.webview.set_visible(false);
            }
        }
        if let Some(t) = self.tabs.iter().find(|t| t.id == self.active) {
            let _ = t.webview.set_bounds(self.content_bounds());
            let _ = t.webview.set_visible(true);
            if t.id == HOME_TAB {
                let _ = t.webview.zoom(self.zoom_factor());
            }
            let _ = t.webview.focus();
        }
    }

    /// 把窗口真实的「最大化 / 还原」状态同步给标签栏的窗口按钮（图标多态）。
    /// 除了点按钮，双击标题栏、Win+↑、拖到屏幕顶等系统操作也会触发 Resized，这里统一兜底。
    fn sync_max_button(&mut self) {
        let maxed = self.window.is_maximized();
        if maxed != self.last_maximized {
            self.last_maximized = maxed;
            self.log(&format!("window_maximized={}", maxed));
            let js = format!("window.__pvpSetMax && window.__pvpSetMax({})", maxed);
            let _ = self.tabs_wv.evaluate_script(&js);
        }
    }

// ------------------------------------------------ 桌面壳 / 游戏本体更新（统一浮窗）
    fn body_active(&self) -> bool {
        matches!(self.body_state, BodyUiState::Checking | BodyUiState::Updating)
    }

    fn update_modal_json(&self, game: &str) -> serde_json::Value {
        let Some(mode) = self.update_modal else {
            return serde_json::json!({"open": false});
        };
        let shell = SHELL_VERSION;
        let mut title = "";
        let mut status = "";
        let mut kind = "info";
        let mut version_text = String::new();
        let mut detail = String::new();
        let mut notes = String::new();
        let mut primary: Option<(&str, &str)> = None;
        let mut secondary: Option<(&str, &str)> = None;
        let mut closable = true;
        let mut progress: Option<serde_json::Value> = None;
        let progress_obj = |percent: Option<u32>, label: &str| -> serde_json::Value {
            serde_json::json!({
                "show": true,
                "indeterminate": percent.is_none(),
                "percent": percent.unwrap_or(0).min(100),
                "label": label,
            })
        };
        let commit_line = |commit: &str, subject: &str| -> String {
            let c = commit.trim();
            if c.is_empty() {
                return String::new();
            }
            let s = subject.trim();
            if s.is_empty() {
                format!("commit {}", c)
            } else {
                format!("commit {} · {}", c, s)
            }
        };
        let kb = |n: u64| -> u64 { (n + 1023) / 1024 };

        match mode {
            UpdateModalMode::Shell => {
                title = "检查桌面壳更新";
                version_text = format!("桌面壳 {}", shell);
                match self.update_state {
                    UpdateUiState::Idle => {
                        status = "准备检查…";
                        kind = "loading";
                        primary = Some(("cancel", "取消"));
                    }
                    UpdateUiState::Checking => {
                        status = "正在检查更新…";
                        kind = "loading";
                        progress = Some(progress_obj(None, "正在检查更新…"));
                        primary = Some(("cancel", "取消"));
                    }
                    UpdateUiState::UpToDate => {
                        status = "已是最新版本";
                        kind = "ok";
                        if let Some(i) = self.update_info.as_ref() {
                            match i.reason.as_str() {
                                "newer_local_shell" => {
                                    detail = format!(
                                        "当前桌面壳 {} 比发行版页的 {} 新，保持现状。",
                                        shell, i.shell_version
                                    );
                                }
                                "no_release" => {
                                    status = "当前通道没有可用发行版";
                                    kind = "info";
                                }
                                "no_manifest" => {
                                    status = "没有可用的桌面壳更新包";
                                    kind = "info";
                                    detail = "当前发行版没有独立的桌面壳更新包，保持当前桌面壳；游戏本体可用「检查游戏本体更新」。".to_string();
                                }
                                "body_only" => {
                                    detail = format!(
                                        "游戏本体有新版（{} → {}），请用「检查游戏本体更新」。",
                                        game, i.game_version
                                    );
                                }
                                _ => {}
                            }
                        }
                        primary = Some(("close", "关闭"));
                    }
                    UpdateUiState::Available => {
                        status = "发现新版本";
                        kind = "info";
                        if let Some(i) = self.update_info.as_ref() {
                            version_text = format!("桌面壳 {} → {}", shell, i.shell_version);
                            notes = i.notes.clone();
                            let mut lines = Vec::new();
                            let cl = commit_line(&i.commit, &i.commit_subject);
                            if !cl.is_empty() {
                                lines.push(cl);
                            }
                            if update::uses_shell_index(i) {
                                lines.push(format!(
                                    "预计下载约 {} KB（内容索引差分，失败才回退完整包）。",
                                    kb(i.download_size)
                                ));
                            } else if i.shell_zip_size > 0 {
                                lines.push(format!(
                                    "完整壳更新包约 {} KB（单次下载）。",
                                    kb(i.shell_zip_size)
                                ));
                            } else {
                                lines.push("将下载完整壳更新包。".to_string());
                            }
                            detail = lines.join("\n");
                        }
                        primary = Some(("update", "确认更新"));
                        secondary = Some(("later", "取消"));
                    }
                    UpdateUiState::Downloading => {
                        status = "正在下载并校验…";
                        kind = "loading";
                        let (pct, label) = self
                            .progress
                            .clone()
                            .unwrap_or((None, "正在准备下载…".to_string()));
                        progress = Some(progress_obj(pct, &label));
                        if let Some(i) = self.update_info.as_ref() {
                            version_text = format!("桌面壳 {} → {}", shell, i.shell_version);
                            notes = i.notes.clone();
                        }
                        closable = false;
                    }
                    UpdateUiState::Ready => {
                        status = "更新包已就绪";
                        kind = "ok";
                        if let Some(i) = self.update_info.as_ref() {
                            version_text = format!("桌面壳 {} → {}", shell, i.shell_version);
                            notes = i.notes.clone();
                        }
                        detail = "只替换 pvp-desktop.exe，重启桌面壳后生效。".to_string();
                        primary = Some(("apply", "重启并更新"));
                        secondary = Some(("later", "稍后"));
                    }
                    UpdateUiState::JustUpdated => {
                        status = "桌面壳已更新成功";
                        kind = "ok";
                        if let Some((from, to)) = self.shell_success.as_ref() {
                            if from.is_empty() {
                                version_text = format!("桌面壳 {}", to);
                            } else {
                                version_text = format!("桌面壳 {} → {}", from, to);
                            }
                        }
                        primary = Some(("close", "知道了"));
                    }
                    UpdateUiState::Error => {
                        status = "更新失败";
                        kind = "err";
                        detail = self.update_err.clone();
                        primary = Some(("retry", "重试"));
                        secondary = Some(("close", "关闭"));
                    }
                }
            }
            UpdateModalMode::Body => {
                title = "检查游戏本体更新";
                version_text = format!("游戏 {}", game);
                match self.body_state {
                    BodyUiState::Idle => {
                        status = "准备检查…";
                        kind = "loading";
                        primary = Some(("cancel", "取消"));
                    }
                    BodyUiState::Checking => {
                        status = "正在检查更新…";
                        kind = "loading";
                        progress = Some(progress_obj(None, "正在检查更新…"));
                        primary = Some(("cancel", "取消"));
                    }
                    BodyUiState::UpToDate => {
                        status = "已是最新版本";
                        kind = "ok";
                        primary = Some(("close", "关闭"));
                    }
                    BodyUiState::Available => {
                        status = "发现新版本";
                        kind = "info";
                        if let Some(i) = self.body_info.as_ref() {
                            version_text = format!("游戏 {} → {}", game, i.latest);
                            notes = i.notes.clone();
                            if i.can_update {
                                let mut lines = Vec::new();
                                let cl = commit_line(&i.commit, &i.commit_subject);
                                if !cl.is_empty() {
                                    lines.push(cl);
                                }
                                let dl = if i.download_size > 0 {
                                    i.download_size
                                } else {
                                    i.size
                                };
                                if dl > 0 {
                                    lines.push(format!(
                                        "预计下载约 {} KB（优先使用内容索引差分，失败才回退完整包）。",
                                        kb(dl)
                                    ));
                                } else {
                                    lines.push("优先使用内容索引差分，失败才回退完整包。".to_string());
                                }
                                detail = lines.join("\n");
                                primary = Some(("update", "确认更新"));
                                secondary = Some(("later", "取消"));
                            } else {
                                detail = "当前发行版没有可下载的更新包。".to_string();
                                primary = Some(("close", "关闭"));
                            }
                        } else {
                            primary = Some(("close", "关闭"));
                        }
                    }
                    BodyUiState::Updating => {
                        status = "正在更新游戏本体…";
                        kind = "loading";
                        let (pct, label) = self
                            .progress
                            .clone()
                            .unwrap_or((None, "正在准备更新…".to_string()));
                        progress = Some(progress_obj(pct, &label));
                        if let Some(i) = self.body_info.as_ref() {
                            version_text = format!("游戏 {} → {}", game, i.latest);
                            notes = i.notes.clone();
                        }
                        closable = false;
                    }
                    BodyUiState::Done => {
                        status = "更新成功";
                        kind = "ok";
                        if let Some(r) = self.body_done.as_ref() {
                            version_text = format!("游戏 {} → {}", r.from, r.to);
                            let via = match r.via.as_str() {
                                "index" => "内容索引",
                                "patch" => "增量补丁",
                                _ => "完整包",
                            };
                            let fb = if r.fallback {
                                if r.patch_err.is_empty() {
                                    "（内容索引/补丁不可用，已回退完整包）".to_string()
                                } else {
                                    let pe: String = r.patch_err.chars().take(90).collect();
                                    format!("（内容索引/补丁不可用，已回退完整包：{}）", pe)
                                }
                            } else {
                                String::new()
                            };
                            detail = format!(
                                "方式：{}{}；覆盖 {} 个文件。请重启正在运行的服务 / 刷新页面后生效。",
                                via, fb, r.files
                            );
                        }
                        primary = Some(("close", "知道了"));
                    }
                    BodyUiState::Error => {
                        status = "更新失败";
                        kind = "err";
                        if let Some(i) = self.body_info.as_ref() {
                            version_text = format!("游戏 {} → {}", game, i.latest);
                        }
                        detail = self.body_err.clone();
                        primary = Some(("retry", "重试"));
                        secondary = Some(("close", "关闭"));
                    }
                }
            }
        }

        let action_json = |a: Option<(&str, &str)>| match a {
            Some((action, label)) => serde_json::json!({"action": action, "label": label}),
            None => serde_json::Value::Null,
        };
        serde_json::json!({
            "open": true,
            "title": title,
            "status_text": status,
            "status_kind": kind,
            "version_text": version_text,
            "detail": detail,
            "notes": notes,
            "primary": action_json(primary),
            "secondary": action_json(secondary),
            "closable": closable,
            "progress": progress,
        })
    }

    fn update_view_json(&self) -> serde_json::Value {
        let game = game_version(&self.root);
        let pref = update::read_channel_pref(&self.root);
        let channel = update::effective_channel(&game, &pref).unwrap_or("");
        let source_pref = update::read_source_pref(&self.root);
        let source = update::effective_source(&source_pref);
        let locked = self.update_modal.is_some()
            || matches!(self.update_state, UpdateUiState::Checking | UpdateUiState::Downloading)
            || matches!(self.body_state, BodyUiState::Checking | BodyUiState::Updating);
        serde_json::json!({
            "shell_version": SHELL_VERSION,
            "game_version": game,
            "channel": channel,
            "channel_pref": pref,
            "channel_switched": self.channel_switched,
            "channel_locked": locked,
            "source": source,
            "source_pref": source_pref,
            "source_switched": self.source_switched,
            "source_locked": locked,
            "modal": self.update_modal_json(&game),
        })
    }

    fn push_update_state(&self) {
        if !self.settings_open {
            return;
        }
        let v = self.update_view_json();
        let js = format!(
            "try{{window.__pvpUpdate&&window.__pvpUpdate({});}}catch(e){{}}",
            v
        );
        let _ = self.settings_wv.evaluate_script(&js);
    }

    fn open_shell_update(&mut self) {
        if self.update_modal.is_some() || self.body_active() {
            return;
        }
        self.update_modal = Some(UpdateModalMode::Shell);
        if matches!(
            self.update_state,
            UpdateUiState::Ready | UpdateUiState::JustUpdated
        ) {
            self.push_update_state();
        } else {
            self.start_update_check(false);
        }
    }

    fn open_body_update(&mut self) {
        if self.update_modal.is_some()
            || matches!(
                self.update_state,
                UpdateUiState::Checking | UpdateUiState::Downloading
            )
        {
            return;
        }
        self.update_modal = Some(UpdateModalMode::Body);
        self.start_body_check(false);
    }

    fn close_update_modal(&mut self) {
        let Some(mode) = self.update_modal else {
            return;
        };
        match mode {
            UpdateModalMode::Shell => {
                if matches!(
                    self.update_state,
                    UpdateUiState::Downloading
                ) {
                    return;
                }
                if self.update_state != UpdateUiState::Ready {
                    self.update_state = UpdateUiState::Idle;
                    self.update_err.clear();
                    self.update_info = None;
                    self.update_downloaded = None;
                    self.shell_success = None;
                }
            }
            UpdateModalMode::Body => {
                if self.body_state == BodyUiState::Updating {
                    return;
                }
                self.body_state = BodyUiState::Idle;
                self.body_err.clear();
                self.body_info = None;
                self.body_done = None;
            }
        }
        self.update_modal = None;
        self.progress = None;
        self.push_update_state();
    }

    fn start_update_check(&mut self, _auto: bool) {
        if self.update_modal != Some(UpdateModalMode::Shell) {
            return;
        }
        if self.update_state == UpdateUiState::Checking
            || matches!(
                self.update_state,
                UpdateUiState::Downloading | UpdateUiState::Ready
            )
        {
            return;
        }
        self.channel_switched = false;
        self.source_switched = false;
        self.update_state = UpdateUiState::Checking;
        self.update_err.clear();
        self.update_info = None;
        self.update_downloaded = None;
        self.progress = None;
        self.log("update_check");
        self.push_update_state();
        let proxy = self.proxy.clone();
        let shell = SHELL_VERSION.to_string();
        let game = game_version(&self.root);
        let pref = update::read_channel_pref(&self.root);
        let source = update::read_source_pref(&self.root);
        std::thread::spawn(move || {
            let res = update::check(&shell, &game, &pref, &source);
            let _ = proxy.send_event(UserEvent::UpdateChecked(res));
        });
    }

    fn start_body_check(&mut self, _auto: bool) {
        if self.update_modal != Some(UpdateModalMode::Body) {
            return;
        }
        if self.body_state == BodyUiState::Checking
            || self.body_state == BodyUiState::Updating
        {
            return;
        }
        self.channel_switched = false;
        self.source_switched = false;
        self.body_state = BodyUiState::Checking;
        self.body_err.clear();
        self.body_info = None;
        self.body_done = None;
        self.progress = None;
        self.log("body_update_check");
        self.push_update_state();
        let proxy = self.proxy.clone();
        let root = self.root.clone();
        let python = find_python();
        std::thread::spawn(move || {
            let res = update::body_check(&root, &python);
            let _ = proxy.send_event(UserEvent::BodyChecked(res));
        });
    }

    fn set_update_channel(&mut self, ch: &str) {
        if self.update_modal.is_some()
            || matches!(
                self.update_state,
                UpdateUiState::Checking | UpdateUiState::Downloading
            )
            || matches!(self.body_state, BodyUiState::Checking | BodyUiState::Updating)
        {
            return;
        }
        let ch = ch.trim().to_lowercase();
        if ch != "stable" && ch != "test" {
            return;
        }
        if let Err(e) = update::write_channel_pref(&self.root, &ch) {
            self.log(&format!(
                "update_channel_write_failed {}",
                e.replace(['\r', '\n'], " ")
            ));
            return;
        }
        self.log(&format!("update_channel_set {}", ch));
        // 只保存偏好并清掉旧结果/旧下载包，绝不自动检查、下载或弹窗。
        self.update_state = UpdateUiState::Idle;
        self.update_err.clear();
        self.update_info = None;
        self.update_downloaded = None;
        self.body_state = BodyUiState::Idle;
        self.body_err.clear();
        self.body_info = None;
        self.body_done = None;
        self.shell_success = None;
        self.update_modal = None;
        self.channel_switched = true;
        self.source_switched = false;
        self.push_update_state();
    }

    fn set_update_source(&mut self, src: &str) {
        if self.update_modal.is_some()
            || matches!(
                self.update_state,
                UpdateUiState::Checking | UpdateUiState::Downloading
            )
            || matches!(self.body_state, BodyUiState::Checking | BodyUiState::Updating)
        {
            return;
        }
        let src = src.trim().to_lowercase();
        if src != "gitee" && src != "github" {
            return;
        }
        if let Err(e) = update::write_source_pref(&self.root, &src) {
            self.log(&format!(
                "update_source_write_failed {}",
                e.replace(['\r', '\n'], " ")
            ));
            return;
        }
        self.log(&format!("update_source_set {}", src));
        // 与切通道一样：只保存偏好并清掉旧结果/旧下载包，不自动检查或弹窗。
        self.update_state = UpdateUiState::Idle;
        self.update_err.clear();
        self.update_info = None;
        self.update_downloaded = None;
        self.body_state = BodyUiState::Idle;
        self.body_err.clear();
        self.body_info = None;
        self.body_done = None;
        self.shell_success = None;
        self.update_modal = None;
        self.channel_switched = false;
        self.source_switched = true;
        self.push_update_state();
    }

    fn on_update_checked(&mut self, res: Result<update::DesktopUpdate, String>) {
        if self.update_state != UpdateUiState::Checking
            || self.update_modal != Some(UpdateModalMode::Shell)
        {
            return;
        }
        match res {
            Ok(info) => {
                self.log(&format!(
                    "update_checked tag={} remote_shell={} remote_game={} available={} reason={}",
                    info.release_tag, info.shell_version, info.game_version, info.available, info.reason
                ));
                self.update_state = if info.available {
                    UpdateUiState::Available
                } else {
                    UpdateUiState::UpToDate
                };
                self.update_info = Some(info);
                self.update_downloaded = None;
                self.update_err.clear();
            }
            Err(e) => {
                self.log(&format!(
                    "update_check_failed {}",
                    e.replace(['\r', '\n'], " ")
                ));
                self.update_state = UpdateUiState::Error;
                self.update_err = e;
            }
        }
        self.push_update_state();
    }

    fn start_update_download(&mut self) {
        if self.update_modal != Some(UpdateModalMode::Shell)
            || !matches!(
                self.update_state,
                UpdateUiState::Available | UpdateUiState::Error
            )
        {
            return;
        }
        let Some(info) = self.update_info.clone() else {
            self.start_update_check(false);
            return;
        };
        self.update_state = UpdateUiState::Downloading;
        self.update_err.clear();
        self.update_downloaded = None;
        self.progress = Some((None, "正在准备下载…".to_string()));
        self.log(&format!(
            "update_download_start shell_zip={}",
            info.shell_zip_name
        ));
        self.push_update_state();
        let proxy = self.proxy.clone();
        let progress_proxy = Arc::new(Mutex::new(self.proxy.clone()));
        let root = self.root.clone();
        std::thread::spawn(move || {
            let cb = move |percent: Option<u32>, label: &str| {
                if let Ok(g) = progress_proxy.lock() {
                    let _ = g.send_event(UserEvent::Progress(percent, label.to_string()));
                }
            };
            let res = update::download_and_stage_with_progress(&root, &info, Some(&cb));
            let _ = proxy.send_event(UserEvent::UpdateDownloaded(res));
        });
    }

    fn on_progress(&mut self, percent: Option<u32>, label: String) {
        let active = (self.update_modal == Some(UpdateModalMode::Shell)
            && self.update_state == UpdateUiState::Downloading)
            || (self.update_modal == Some(UpdateModalMode::Body)
                && self.body_state == BodyUiState::Updating);
        if !active {
            return;
        }
        self.progress = Some((percent.map(|p| p.min(100)), label));
        self.push_update_state();
    }

    fn on_update_downloaded(&mut self, res: Result<update::DownloadedUpdate, String>) {
        if self.update_state != UpdateUiState::Downloading
            || self.update_modal != Some(UpdateModalMode::Shell)
        {
            return;
        }
        match res {
            Ok(d) => {
                self.log("update_downloaded_ok");
                self.update_state = UpdateUiState::Ready;
                self.update_downloaded = Some(d);
                self.update_err.clear();
            }
            Err(e) => {
                self.log(&format!(
                    "update_download_failed {}",
                    e.replace(['\r', '\n'], " ")
                ));
                self.update_state = UpdateUiState::Error;
                self.update_err = e;
            }
        }
        self.push_update_state();
    }

    fn start_body_update(&mut self) {
        if self.update_modal != Some(UpdateModalMode::Body)
            || !matches!(
                self.body_state,
                BodyUiState::Available | BodyUiState::Error
            )
        {
            return;
        }
        let Some(info) = self.body_info.clone() else {
            self.start_body_check(false);
            return;
        };
        if !info.can_update {
            return;
        }
        self.body_state = BodyUiState::Updating;
        self.body_err.clear();
        self.body_done = None;
        self.progress = Some((None, "正在准备更新…".to_string()));
        self.log(&format!(
            "body_update_start {}->{}",
            info.version, info.latest
        ));
        self.push_update_state();
        let proxy = self.proxy.clone();
        let progress_proxy = Arc::new(Mutex::new(self.proxy.clone()));
        let root = self.root.clone();
        let python = find_python();
        std::thread::spawn(move || {
            let cb = move |percent: Option<u32>, label: &str| {
                if let Ok(g) = progress_proxy.lock() {
                    let _ = g.send_event(UserEvent::Progress(percent, label.to_string()));
                }
            };
            let res = update::body_install_with_progress(&root, &python, Some(&cb));
            let _ = proxy.send_event(UserEvent::BodyInstalled(res));
        });
    }

    fn on_body_checked(&mut self, res: Result<update::BodyUpdateInfo, String>) {
        if self.body_state != BodyUiState::Checking
            || self.update_modal != Some(UpdateModalMode::Body)
        {
            return;
        }
        match res {
            Ok(info) => {
                self.log(&format!(
                    "body_update_checked version={} latest={} has_update={} can_update={} channel={}",
                    info.version, info.latest, info.has_update, info.can_update, info.channel
                ));
                self.body_state = if info.has_update {
                    BodyUiState::Available
                } else {
                    BodyUiState::UpToDate
                };
                self.body_info = Some(info);
                self.body_done = None;
                self.body_err.clear();
            }
            Err(e) => {
                self.log(&format!(
                    "body_update_check_failed {}",
                    e.replace(['\r', '\n'], " ")
                ));
                self.body_state = BodyUiState::Error;
                self.body_err = e;
            }
        }
        self.push_update_state();
    }

    fn on_body_installed(&mut self, res: Result<update::BodyInstallResult, String>) {
        if self.body_state != BodyUiState::Updating
            || self.update_modal != Some(UpdateModalMode::Body)
        {
            return;
        }
        match res {
            Ok(r) => {
                self.log(&format!(
                    "body_update_done {}->{} via={} fallback={} files={} backup_files={} backup={}",
                    r.from, r.to, r.via, r.fallback, r.files, r.backup_files, r.backup
                ));
                self.body_state = BodyUiState::Done;
                self.body_done = Some(r);
                self.body_info = None;
                self.body_err.clear();
            }
            Err(e) => {
                self.log(&format!(
                    "body_update_failed {}",
                    e.replace(['\r', '\n'], " ")
                ));
                self.body_state = BodyUiState::Error;
                self.body_err = e;
            }
        }
        self.push_update_state();
    }

    fn apply_update(&mut self) -> bool {
        let Some(d) = self.update_downloaded.clone() else {
            self.start_update_check(false);
            return false;
        };
        let target = self
            .update_info
            .as_ref()
            .map(|i| i.shell_version.clone())
            .unwrap_or_else(|| SHELL_VERSION.to_string());
        let marker = self
            .root
            .join(".cache")
            .join("desktop-update-pending.txt");
        let _ = std::fs::create_dir_all(self.root.join(".cache"));
        let _ = std::fs::write(&marker, format!("{}\n{}\n", SHELL_VERSION, target));
        match update::spawn_apply(&self.root, &d) {
            Ok(()) => {
                self.log("update_apply_scheduled");
                self.shutdown();
                true
            }
            Err(e) => {
                let _ = std::fs::remove_file(&marker);
                self.log(&format!(
                    "update_apply_failed {}",
                    e.replace(['\r', '\n'], " ")
                ));
                self.update_state = UpdateUiState::Error;
                self.update_err = e;
                self.push_update_state();
                false
            }
        }
    }

    /// 浮窗按钮统一入口；返回 true 表示需要退出主进程交给替换脚本。
    fn on_modal_action(&mut self, action: &str) -> bool {
        let Some(mode) = self.update_modal else {
            return false;
        };
        match action {
            "cancel" => {
                self.close_update_modal();
                false
            }
            "close" => {
                self.close_update_modal();
                false
            }
            "later" => {
                self.close_update_modal();
                false
            }
            "update" => {
                match mode {
                    UpdateModalMode::Shell => self.start_update_download(),
                    UpdateModalMode::Body => self.start_body_update(),
                }
                false
            }
            "apply" => {
                if mode == UpdateModalMode::Shell && self.update_state == UpdateUiState::Ready {
                    self.apply_update()
                } else {
                    false
                }
            }
            "retry" => {
                match mode {
                    UpdateModalMode::Shell => {
                        if self.update_state == UpdateUiState::Error {
                            if self.update_downloaded.is_some() {
                                return self.apply_update();
                            } else if self.update_info.is_some() {
                                self.start_update_download();
                            } else {
                                self.start_update_check(false);
                            }
                        }
                    }
                    UpdateModalMode::Body => {
                        if self.body_state == BodyUiState::Error {
                            let can = self
                                .body_info
                                .as_ref()
                                .map(|i| i.can_update)
                                .unwrap_or(false);
                            if can {
                                self.start_body_update();
                            } else {
                                self.start_body_check(false);
                            }
                        }
                    }
                }
                false
            }
            _ => false,
        }
    }
    fn open_settings(&mut self) {
        if self.settings_open {
            return;
        }
        self.settings_open = true;
        self.log("open_settings");
        self.sync_visibility();
        self.apply_skin_visible(&self.skin);
        self.push_update_state();
    }

    fn close_settings(&mut self) {
        if !self.settings_open {
            return;
        }
        self.settings_open = false;
        self.log("close_settings");
        self.sync_visibility();
        if let Some(t) = self.tabs.iter().find(|t| t.id == self.active) {
            Self::apply_skin_to_webview(&t.webview, &self.skin);
        }
        self.render_home_if_visible();
    }

    fn render_tabs(&self) {
        // 首页不是标签（同安卓 POC）：标签栏最左是「＋ 首页」按钮，activeId=0 表示停在首页
        let mut items = String::from("[");
        let mut first = true;
        for t in self.tabs.iter() {
            if t.kind == TabKind::Home {
                continue;
            }
            if !first {
                items.push(',');
            }
            first = false;
            items.push_str(&format!(
                "[{},{},true]",
                t.id,
                json_string(&t.title)
            ));
        }
        items.push(']');
        let active_out = if self.active == HOME_TAB { 0 } else { self.active };
        let js = format!(
            "window.__pvpTabs && window.__pvpTabs.render({}, {})",
            items, active_out
        );
        let _ = self.tabs_wv.evaluate_script(&js);
    }

    fn home_state_json(&self) -> String {
        let mut out = String::from("{\"instances\":[");
        for (i, inst) in self.instances.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str(&format!(
                "{{\"key\":{},\"entry\":{},\"seq\":{},\"port\":{},\"state\":{},\"err\":{},\"seats\":[",
                json_string(&inst.key),
                json_string(inst.entry.port_key()),
                inst.seq,
                inst.port,
                json_string(inst.state.as_str()),
                json_string(&inst.err),
            ));
            for (j, s) in inst.seats.iter().enumerate() {
                if j > 0 {
                    out.push(',');
                }
                out.push_str(&format!(
                    "{{\"idx\":{},\"name\":{},\"port\":{}}}",
                    s.idx,
                    json_string(&s.name),
                    s.port
                ));
            }
            out.push_str("]}");
        }
        out.push_str("]}");
        out
    }

    /// 只在首页真正可见时把实例状态推给首页 WebView。
    /// ★ 对隐藏的 WebView2 调 evaluate_script 会卡死壳（改皮肤/多实例同时启动都踩过），
    ///   所以首页隐藏期间不推；切回首页时 activate() 一次性补发最新全量状态。
    fn render_home_if_visible(&self) {
        if self.settings_open || self.active != HOME_TAB {
            return;
        }
        if let Some(t) = self.tabs.iter().find(|t| t.kind == TabKind::Home) {
            let js = format!(
                "window.__pvpHome && window.__pvpHome.render({})",
                self.home_state_json()
            );
            let _ = t.webview.evaluate_script(&js);
        }
    }

    fn activate(&mut self, id: u32) {
        let id = if id == 0 { HOME_TAB } else { id };
        if !self.tabs.iter().any(|t| t.id == id) {
            return;
        }
        if self.settings_open {
            self.settings_open = false;
        }
        self.active = id;
        self.log(&format!("activate id={} tabs={}", id, self.tabs.len()));
        self.sync_visibility();
        if let Some(t) = self.tabs.iter().find(|t| t.id == id) {
            if t.kind == TabKind::Home {
                self.window.set_title("植物斗争");
            } else {
                self.window.set_title(&format!("植物斗争 · {}", t.title));
            }
            Self::apply_skin_to_webview(&t.webview, &self.skin);
        }
        self.render_tabs();
        self.render_home_if_visible();
    }

    fn new_content_webview(&self, tab: u32, url: String) -> Option<WebView> {
        let proxy = self.proxy.clone();
        let init = format!(
            "window.__PVP_SHELL__ = true;\n{}{}",
            init_theme_js(&self.skin),
            SHELL_JS
        );
        let wv = WebViewBuilder::new()
            .with_url(url)
            .with_bounds(self.content_bounds())
            .with_background_color(BG_COLOR)
            .with_hotkeys_zoom(true)
            .with_devtools(cfg!(debug_assertions))
            .with_initialization_script(init)
            .with_ipc_handler(move |req: wry::http::Request<String>| {
                let msg = req.body().trim().to_string();
                let _ = proxy.send_event(UserEvent::Ipc {
                    tab: Some(tab),
                    msg,
                });
            })
            .build(self.window.as_ref())
            .ok()?;
        // ★ Windows 上 build 时的 with_bounds 不一定被采用（实测会撑满整个窗口、把标签栏盖住），
        //   建完必须再 set_bounds 一次，走的才是 SetBounds。
        let _ = wv.set_bounds(self.content_bounds());
        // 业务页保持默认 100% 缩放（首页缩放只作用于 home_wv）。
        Some(wv)
    }

    fn new_doc_webview(&self, tab: u32, active_id: &str) -> Option<WebView> {
        let proxy = self.proxy.clone();
        let wv = WebViewBuilder::new()
            .with_html(doc_page_html(&self.skin))
            .with_bounds(self.content_bounds())
            .with_background_color(BG_COLOR)
            .with_hotkeys_zoom(true)
            .with_devtools(cfg!(debug_assertions))
            .with_initialization_script(doc_init_script(&self.root, &self.skin, active_id))
            .with_ipc_handler(move |req: wry::http::Request<String>| {
                let msg = req.body().trim().to_string();
                let _ = proxy.send_event(UserEvent::Ipc {
                    tab: Some(tab),
                    msg,
                });
            })
            .build(self.window.as_ref())
            .ok()?;
        let _ = wv.set_bounds(self.content_bounds());
        Some(wv)
    }

    fn add_tab(&mut self, title: String, kind: TabKind, owner_key: String, seat_idx: i32, seq: u32, port: u16) -> Option<u32> {
        let id = self.next_tab;
        let url = format!("http://127.0.0.1:{port}/");
        let wv = self.new_content_webview(id, url)?;
        self.next_tab += 1;
        let _ = wv.set_visible(false);
        let tab = Tab {
            id,
            title,
            kind,
            owner_key: owner_key.clone(),
            seat_idx,
            seq,
            webview: wv,
        };
        // 座位标签插在它所属实例已有标签（入口页 + 已有座位）之后；入口标签按「入口 → 序号」排
        let pos = match kind {
            TabKind::Seat => self
                .tabs
                .iter()
                .rposition(|t| t.owner_key == owner_key)
                .map(|i| i + 1)
                .unwrap_or(self.tabs.len()),
            TabKind::Entry(e) => self
                .tabs
                .iter()
                .position(|t| t.kind == TabKind::Entry(e) && t.seq > seq)
                .unwrap_or(self.tabs.len()),
            TabKind::Home => self.tabs.len(),
            TabKind::Doc => self.tabs.len(),
        };
        self.tabs.insert(pos, tab);
        Some(id)
    }

    /// 点首页卡片：**每次点击都新开一个独立实例 + 新标签**（同安卓 POC：不复用旧的）。
    /// 序号取最小空闲：关掉 #1 再开还是 #1，不会永远往上飘。
    fn inst_index(&self, key: &str) -> Option<usize> {
        self.instances.iter().position(|i| i.key == key)
    }

    fn inst_by_req(&self, req: u64) -> Option<usize> {
        self.instances.iter().position(|i| i.req == Some(req))
    }

    fn has_live_instance(&self) -> bool {
        self.instances.iter().any(|i| {
            matches!(i.state, InstState::Starting | InstState::Running)
        })
    }

    /// 站内文档页（单例标签）：读本地 docs/ 渲染，不跳系统浏览器，离线可看。
    /// 已打开时复用现有标签，并切回「使用说明」。
    fn open_guide(&mut self) {
        if let Some(id) = self.tabs.iter().find(|t| t.kind == TabKind::Doc).map(|t| t.id) {
            self.activate(id);
            if let Some(t) = self.tabs.iter().find(|t| t.id == id) {
                let _ = t.webview.evaluate_script(
                    "try{window.__showDoc&&window.__showDoc('guide')}catch(e){}",
                );
            }
            return;
        }
        let id = self.next_tab;
        let Some(wv) = self.new_doc_webview(id, "guide") else {
            self.log("open_doc_failed");
            return;
        };
        self.next_tab += 1;
        let _ = wv.set_visible(false);
        self.tabs.push(Tab {
            id,
            title: "使用说明".to_string(),
            kind: TabKind::Doc,
            owner_key: String::new(),
            seat_idx: -1,
            seq: 0,
            webview: wv,
        });
        self.log("open_doc guide");
        self.activate(id);
    }

    /// 点首页入口：客户端 / 控制台 / 试玩台每次新开独立实例；植物图鉴是单实例入口。
    fn open_entry(&mut self, e: Entry) {
        if is_single_instance(e) {
            if let Some(idx) = self.instances.iter().position(|i| i.entry == Entry::Codex) {
                let state = self.instances[idx].state;
                let key = self.instances[idx].key.clone();
                match state {
                    InstState::Running => {
                        self.open_instance_tab(&key);
                        return;
                    }
                    InstState::Starting => {
                        if let Some(t) = self
                            .tabs
                            .iter()
                            .find(|t| t.owner_key == key && t.kind == TabKind::Entry(Entry::Codex))
                        {
                            let id = t.id;
                            self.activate(id);
                        }
                        return;
                    }
                    InstState::Stopped | InstState::Error => {
                        self.restart_instance(&key);
                        return;
                    }
                }
            }
        }
        let mut seq = 1u32;
        while self.instances.iter().any(|i| i.entry == e && i.seq == seq) && seq < 99 {
            seq += 1;
        }
        let key = port_tag(e, seq);
        self.next_req += 1;
        let req = self.next_req;
        self.instances.push(Instance {
            key,
            entry: e,
            seq,
            port: 0,
            state: InstState::Starting,
            err: String::new(),
            req: Some(req),
            child: None,
            poll: None,
            seats: Vec::new(),
            busy: false,
        });
        spawn_entry_thread(req, e, seq, None, self.root.clone(), self.proxy.clone());
        self.render_home_if_visible();
    }

    /// 重开已停止 / 启动失败的实例：复用同一个序号与端口（如果之前拿到过端口）
    fn restart_instance(&mut self, key: &str) {
        let Some(idx) = self.inst_index(key) else { return };
        if !matches!(self.instances[idx].state, InstState::Stopped | InstState::Error) {
            return;
        }
        let entry = self.instances[idx].entry;
        let seq = self.instances[idx].seq;
        let reuse = if self.instances[idx].port > 0 {
            Some(self.instances[idx].port)
        } else {
            None
        };
        self.next_req += 1;
        let req = self.next_req;
        {
            let inst = &mut self.instances[idx];
            inst.state = InstState::Starting;
            inst.err.clear();
            inst.req = Some(req);
            inst.child = None;
            inst.poll = None;
            inst.seats.clear();
            inst.busy = false;
        }
        spawn_entry_thread(req, entry, seq, reuse, self.root.clone(), self.proxy.clone());
        self.render_home_if_visible();
    }

    fn stop_instance(&mut self, key: &str) {
        let Some(idx) = self.inst_index(key) else { return };
        if matches!(self.instances[idx].state, InstState::Stopped) {
            return;
        }
        {
            let inst = &mut self.instances[idx];
            inst.req = None;
            if let Some(mut c) = inst.child.take() {
                // 只结束自己拉起的子进程（新手教程按 PID 杀进程树），不 wait（同步等会卡事件循环），更不能按映像名全杀
                kill_entry_child(inst.entry, &mut c);
            }
            if let Some(stop) = inst.poll.take() {
                stop.store(true, Ordering::Relaxed);
            }
            let _ = std::fs::remove_file(port_file_of(&self.root, inst.entry, inst.seq));
            inst.state = InstState::Stopped;
            inst.err.clear();
            inst.seats.clear();
            inst.busy = false;
        }
        let was_active = self.remove_tab_views_of(key);
        if was_active {
            self.activate(HOME_TAB);
        } else {
            self.render_tabs();
            self.render_home_if_visible();
        }
    }

    fn forget_instance(&mut self, key: &str) {
        let Some(idx) = self.inst_index(key) else { return };
        if !matches!(self.instances[idx].state, InstState::Stopped | InstState::Error) {
            return;
        }
        self.instances.remove(idx);
        self.render_home_if_visible();
    }

    /// 删除某实例的所有标签页「视图」（入口页 + 座位页），不碰服务进程；
    /// 返回这些视图里是否包含当前激活标签。
    fn remove_tab_views_of(&mut self, key: &str) -> bool {
        let was_active = self
            .tabs
            .iter()
            .any(|t| t.owner_key == key && t.id == self.active);
        // 丢弃 WebView 前先显式隐藏，防止原生窗口在 Drop 后仍留在最上层挡点击
        for t in &self.tabs {
            if t.kind != TabKind::Home && t.owner_key == key {
                let _ = t.webview.set_visible(false);
            }
        }
        let before = self.tabs.len();
        self.tabs.retain(|t| t.kind == TabKind::Home || t.owner_key != key);
        self.log(&format!(
            "remove_tab_views key={} removed={} was_active={} active={}",
            key,
            before - self.tabs.len(),
            was_active,
            self.active
        ));
        was_active
    }

    fn open_instance_tab(&mut self, key: &str) {
        let Some(idx) = self.inst_index(key) else { return };
        let inst = &self.instances[idx];
        if inst.state != InstState::Running || inst.port == 0 {
            return;
        }
        let (entry, seq, port) = (inst.entry, inst.seq, inst.port);
        if let Some(t) = self
            .tabs
            .iter()
            .find(|t| t.owner_key == key && t.kind == TabKind::Entry(entry))
        {
            let id = t.id;
            self.activate(id);
            return;
        }
        let title = format!("{} #{}", entry.label(), seq);
        if let Some(id) = self.add_tab(title, TabKind::Entry(entry), key.to_string(), -1, seq, port) {
            self.activate(id);
        }
    }

    fn open_seat_tab(&mut self, key: &str, seat_idx: i32) {
        let Some(idx) = self.inst_index(key) else { return };
        let inst = &self.instances[idx];
        if inst.state != InstState::Running {
            return;
        }
        let Some(seat) = inst.seats.iter().find(|s| s.idx == seat_idx).cloned() else {
            return;
        };
        if let Some(t) = self
            .tabs
            .iter()
            .find(|t| t.kind == TabKind::Seat && t.owner_key == key && t.seat_idx == seat_idx)
        {
            let id = t.id;
            self.activate(id);
            return;
        }
        let title = if seat.name.is_empty() {
            format!("座位{}", seat.idx)
        } else {
            format!("座位{} · {}", seat.idx, seat.name)
        };
        if let Some(id) = self.add_tab(title, TabKind::Seat, key.to_string(), seat.idx, 0, seat.port) {
            self.activate(id);
        }
    }

    /// 标签栏 ×：只关掉这个标签页「视图」，服务继续在后台运行（同安卓 POC）。
    /// 要停服务用首页该实例下面的「停止」。
    fn close_tab(&mut self, id: u32) {
        if id == HOME_TAB || id == 0 || !self.tabs.iter().any(|t| t.id == id) {
            return;
        }
        let was_active = self.active == id;
        if let Some(t) = self.tabs.iter().find(|t| t.id == id) {
            let _ = t.webview.set_visible(false);
            self.log(&format!("close_tab id={} title={}", id, t.title));
        }
        self.tabs.retain(|t| t.id != id);
        if was_active {
            self.activate(HOME_TAB);
        } else {
            self.render_tabs();
            self.render_home_if_visible();
        }
    }

    /// 给试玩台补开缺的座位标签；返回新建的第一个标签 id（用于自动切过去）。
    /// 注意按实例 key 关连，不再按父标签 id（标签可关掉重开，实例一直在）。
    fn add_missing_seats(&mut self, key: &str, autoswitch: bool) -> Option<u32> {
        let list = self
            .inst_index(key)
            .map(|i| self.instances[i].seats.clone())
            .unwrap_or_default();
        let lab_tab_id = self
            .tabs
            .iter()
            .find(|t| t.kind == TabKind::Entry(Entry::Lab) && t.owner_key == key)
            .map(|t| t.id);
        let mut first: Option<u32> = None;
        for s in list {
            let exists = self
                .tabs
                .iter()
                .any(|t| t.kind == TabKind::Seat && t.owner_key == key && t.seat_idx == s.idx);
            if exists {
                continue;
            }
            let title = if s.name.is_empty() {
                format!("座位{}", s.idx)
            } else {
                format!("座位{} · {}", s.idx, s.name)
            };
            if let Some(id) = self.add_tab(title, TabKind::Seat, key.to_string(), s.idx, 0, s.port) {
                if first.is_none() {
                    first = Some(id);
                }
            }
        }
        if first.is_some() {
            self.render_tabs();
            if autoswitch {
                if let (Some(pid), Some(id)) = (lab_tab_id, first) {
                    if self.active == pid {
                        self.activate(id);
                    }
                }
            }
        }
        first
    }

    /// 定时看看哪些子进程自己退出了（网页里点「退出」/ 崩溃）。
    /// 服务结束 → 实例标为已停止、清掉它的标签视图；首页列表里还留着，可「重开 / 移除」。
    fn tick_processes(&mut self) {
        let mut dead: Vec<String> = Vec::new();
        for inst in &mut self.instances {
            if let Some(child) = inst.child.as_mut() {
                if let Ok(Some(_)) = child.try_wait() {
                    inst.child = None;
                    if let Some(stop) = inst.poll.take() {
                        stop.store(true, Ordering::Relaxed);
                    }
                    inst.state = InstState::Stopped;
                    inst.err.clear();
                    inst.seats.clear();
                    inst.busy = false;
                    dead.push(inst.key.clone());
                }
            }
        }
        for key in dead {
            if let Some(idx) = self.inst_index(&key) {
                let entry = self.instances[idx].entry;
                let seq = self.instances[idx].seq;
                let _ = std::fs::remove_file(port_file_of(&self.root, entry, seq));
                self.log(&format!(
                    "process exited key={} entry={} seq={} active={}",
                    key,
                    entry.port_key(),
                    seq,
                    self.active
                ));
            }
            let was_active = self.remove_tab_views_of(&key);
            if was_active {
                self.activate(HOME_TAB);
            } else {
                self.render_tabs();
                self.render_home_if_visible();
            }
        }
    }

    fn on_entry_ready(&mut self, req: u64, entry: Entry, seq: u32, port: u16, child: Child) {
        let Some(idx) = self.inst_by_req(req) else {
            // 已经不需要了（例如启动途中用户点了停止 / 要关了）
            let mut c = child;
            kill_entry_child(entry, &mut c);
            return;
        };
        if self.instances[idx].state != InstState::Starting {
            let mut c = child;
            kill_entry_child(entry, &mut c);
            return;
        }
        let key = self.instances[idx].key.clone();
        {
            let inst = &mut self.instances[idx];
            inst.port = port;
            inst.state = InstState::Running;
            inst.req = None;
            inst.child = Some(child);
            inst.err.clear();
        }
        if entry == Entry::Lab {
            let stop = spawn_lab_poller(key.clone(), port, self.proxy.clone());
            if let Some(i) = self.inst_index(&key) {
                self.instances[i].poll = Some(stop);
            }
        }
        let title = format!("{} #{}", entry.label(), seq);
        if let Some(id) = self.add_tab(title, TabKind::Entry(entry), key.clone(), -1, seq, port) {
            self.activate(id);
        } else {
            if let Some(i) = self.inst_index(&key) {
                if let Some(mut c) = self.instances[i].child.take() {
                    kill_entry_child(entry, &mut c);
                }
                if let Some(stop) = self.instances[i].poll.take() {
                    stop.store(true, Ordering::Relaxed);
                }
                self.instances[i].state = InstState::Error;
                self.instances[i].err = "建标签失败（WebView2 出错）".to_string();
            }
            self.activate(HOME_TAB);
        }
    }

    fn on_entry_failed(&mut self, req: u64, entry: Entry, seq: u32, err: String) {
        let Some(idx) = self.inst_by_req(req) else { return };
        if self.instances[idx].state != InstState::Starting {
            return;
        }
        eprintln!("[pvp-desktop] {} #{} 启动失败：{}", entry.label(), seq, err);
        self.instances[idx].state = InstState::Error;
        self.instances[idx].err = err;
        self.instances[idx].req = None;
        self.activate(HOME_TAB);
    }

    fn on_seats(&mut self, key: String, busy: bool, seats: Vec<SeatInfo>) {
        let Some(idx) = self.inst_index(&key) else { return };
        if self.instances[idx].state != InstState::Running {
            return;
        }
        let was = self.instances[idx].busy;
        self.instances[idx].busy = busy;
        self.instances[idx].seats = seats;
        if busy && !was {
            self.add_missing_seats(&key, true);
        }
        self.render_home_if_visible();
    }

    fn shutdown(&mut self) {
        for inst in &mut self.instances {
            if let Some(mut c) = inst.child.take() {
                kill_entry_child(inst.entry, &mut c);
            }
            if let Some(stop) = inst.poll.take() {
                stop.store(true, Ordering::Relaxed);
            }
            let _ = std::fs::remove_file(port_file_of(&self.root, inst.entry, inst.seq));
        }
        self.tabs.retain(|t| t.kind == TabKind::Home);
    }
}

// ------------------------------------------------------------------ main

fn take_shell_success_marker(root: &Path) -> Option<(String, String)> {
    let cache = root.join(".cache");
    let pending = cache.join("desktop-update-pending.txt");
    if let Ok(s) = std::fs::read_to_string(&pending) {
        let _ = std::fs::remove_file(&pending);
        let mut lines = s.lines().map(str::trim);
        let from = lines.next().unwrap_or("").to_string();
        let to = lines.next().unwrap_or("").to_string();
        if !from.is_empty() && to == SHELL_VERSION {
            return Some((from, to));
        }
    }
    // 兼容从旧版壳（0.1.5-test.1）升上来：旧版替换脚本只写 desktop-update.log，不写 pending 标记。
    let log = cache.join("desktop-update.log");
    let mtime = std::fs::metadata(&log).and_then(|m| m.modified()).ok()?;
    let elapsed = SystemTime::now().duration_since(mtime).ok()?;
    if elapsed <= Duration::from_secs(300) {
        if let Ok(exe) = std::env::current_exe() {
            if let Ok(em) = std::fs::metadata(exe).and_then(|m| m.modified()) {
                if mtime >= em {
                    return Some((String::new(), SHELL_VERSION.to_string()));
                }
            }
        }
    }
    None
}

fn main() -> wry::Result<()> {
    let mut root_arg: Option<PathBuf> = None;
    let mut start_entry: Option<Entry> = None;
    let mut it = std::env::args().skip(1);
    while let Some(a) = it.next() {
        match a.as_str() {
            "--root" => root_arg = it.next().map(PathBuf::from),
            "--entry" => start_entry = it.next().and_then(|s| Entry::from_id(&s)),
            _ => {}
        }
    }
    let root = find_root(root_arg);

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    let window = Rc::new(
        WindowBuilder::new()
            .with_title("植物斗争")
            .with_window_icon(window_icon())
            .with_inner_size(LogicalSize::new(1280.0, 820.0))
            .with_min_inner_size(LogicalSize::new(900.0, 600.0))
            .with_theme(Some(Theme::Dark))
            .with_decorations(false)
            .build(&event_loop)
            .expect("create window"),
    );
    let win_id = window.id();
    let skin = load_skin(&root);
    let (zoom_min, zoom_max) = load_zoom_range(&root);
    let zoom_pct = load_zoom(&root, zoom_min, zoom_max);

    // ---- 首页（入口标签的内容）
    let home_wv = {
        let p = proxy.clone();
        WebViewBuilder::new()
            .with_html(home_html(&root, &skin))
            .with_bounds(content_bounds(window.as_ref()))
            .with_background_color(BG_COLOR)
            .with_hotkeys_zoom(true)
            .with_devtools(cfg!(debug_assertions))
            .with_initialization_script(format!(
                "window.__PVP_HOME__ = true;\n{}{}",
                init_theme_js(&skin),
                SHELL_JS
            ))
            .with_ipc_handler(move |req: wry::http::Request<String>| {
                let msg = req.body().trim().to_string();
                let _ = p.send_event(UserEvent::Ipc {
                    tab: Some(HOME_TAB),
                    msg,
                });
            })
            .build(window.as_ref())?
    };
    let _ = home_wv.zoom(zoom_pct as f64 / 100.0);

    // ---- 顶部标签栏
    let tabs_wv = {
        let p = proxy.clone();
        WebViewBuilder::new()
            .with_html(tabs_html(&skin))
            .with_bounds(tabbar_bounds(window.as_ref()))
            .with_background_color(BG_COLOR)
            .with_devtools(cfg!(debug_assertions))
            .with_initialization_script(format!(
                "window.__PVP_TABS__ = true;\n{}{}",
                init_theme_js(&skin),
                SHELL_JS
            ))
            .with_ipc_handler(move |req: wry::http::Request<String>| {
                let msg = req.body().trim().to_string();
                let _ = p.send_event(UserEvent::Ipc { tab: None, msg });
            })
            .build(window.as_ref())?
    };

    // ---- 设置弹层（覆盖内容区，不切走当前标签）
    let settings_wv = {
        let p = proxy.clone();
        let wv = WebViewBuilder::new()
            .with_html(settings_html(&root, &skin, zoom_pct, zoom_min, zoom_max))
            .with_bounds(content_bounds(window.as_ref()))
            .with_background_color(BG_COLOR)
            .with_devtools(cfg!(debug_assertions))
            .with_initialization_script(format!(
                "window.__PVP_SETTINGS__ = true;\n{}{}",
                init_theme_js(&skin),
                SHELL_JS
            ))
            .with_ipc_handler(move |req: wry::http::Request<String>| {
                let msg = req.body().trim().to_string();
                let _ = p.send_event(UserEvent::Ipc {
                    tab: Some(0),
                    msg,
                });
            })
            .build(window.as_ref())?;
        let _ = wv.set_bounds(content_bounds(window.as_ref()));
        let _ = wv.set_visible(false);
        wv
    };

    let mut app = App {
        root,
        window,
        tabs_wv,
        settings_wv,
        settings_open: false,
        skin,
        zoom_pct,
        zoom_min,
        zoom_max,
        tabs: vec![Tab {
            id: HOME_TAB,
            title: "首页".to_string(),
            kind: TabKind::Home,
            owner_key: String::new(),
            seat_idx: -1,
            seq: 0,
            webview: home_wv,
        }],
        active: HOME_TAB,
        next_tab: HOME_TAB + 1,
        next_req: 0,
        instances: Vec::new(),
        last_content_wh: (1280.0, 820.0 - TABBAR_H),
        last_maximized: false,
        proxy: proxy.clone(),
        update_state: UpdateUiState::Idle,
        update_err: String::new(),
        update_info: None,
        update_downloaded: None,
        body_state: BodyUiState::Idle,
        body_err: String::new(),
        body_info: None,
        body_done: None,
        update_modal: None,
        progress: None,
        channel_switched: false,
        source_switched: false,
        shell_success: None,
    };
    app.relayout();
    app.render_tabs();
    app.render_home_if_visible();
    if let Some(e) = start_entry {
        app.open_entry(e);
    }
    if let Some((from, to)) = take_shell_success_marker(&app.root) {
        app.log(&format!("shell_update_success {}->{}", from, to));
        app.update_state = UpdateUiState::JustUpdated;
        app.shell_success = Some((from, to));
        app.update_modal = Some(UpdateModalMode::Shell);
        app.open_settings();
    }

    event_loop.run(move |event, _, control_flow| {
        // 有启动中/运行中的实例才需要定时醒来（检查子进程有没有自己退出）
        *control_flow = if app.has_live_instance() {
            ControlFlow::WaitUntil(Instant::now() + Duration::from_millis(300))
        } else {
            ControlFlow::Wait
        };

        match event {
            Event::NewEvents(StartCause::ResumeTimeReached { .. }) => {
                app.tick_processes();
            }

            Event::WindowEvent {
                window_id,
                event: WindowEvent::Resized(_),
                ..
            } if window_id == win_id => {
                // ★ 最小化时 Windows 会报一个很小的尺寸（实测客户区 144×6），
                //   照着 relayout 会把标签栏和页面都挤成一条：最小化就跳过，还原时还会再来一次 Resized。
                if !app.window.is_minimized() {
                    app.relayout();
                    app.sync_max_button();
                }
            }

            Event::WindowEvent {
                window_id,
                event: WindowEvent::CloseRequested,
                ..
            } if window_id == win_id => {
                app.shutdown();
                *control_flow = ControlFlow::Exit;
            }

            Event::UserEvent(ev) => match ev {
                UserEvent::Ipc { tab, msg } => {
                    if tab == Some(0) {
                        // 设置弹层
                        if msg == "settings:close" {
                            app.close_settings();
                        } else if let Some(t) = msg.strip_prefix("settings:theme:") {
                            app.set_skin(t);
                        } else if let Some(t) = msg.strip_prefix("settings:zoom-range:") {
                            let mut it = t.split(':');
                            if let (Some(a), Some(b)) = (it.next(), it.next()) {
                                if let (Ok(lo), Ok(hi)) = (a.parse::<i64>(), b.parse::<i64>()) {
                                    app.set_zoom_range(lo, hi);
                                }
                            }
                        } else if let Some(t) = msg.strip_prefix("settings:zoom:") {
                            if let Ok(v) = t.parse::<i64>() {
                                app.set_zoom_pct(v);
                            }
                        } else if msg == "settings:openroot" {
                            #[cfg(windows)]
                            {
                                let _ = Command::new("explorer").arg(&app.root).spawn();
                            }
                        } else if msg == "settings:opendoc" {
                            app.open_guide();
                        } else if let Some(t) = msg.strip_prefix("settings:channel:") {
                            app.set_update_channel(t);
                        } else if let Some(t) = msg.strip_prefix("settings:source:") {
                            app.set_update_source(t);
                        } else if msg == "settings:state" {
                            app.push_update_state();
                        } else if msg == "settings:open-shell-update" {
                            app.open_shell_update();
                        } else if msg == "settings:open-body-update" {
                            app.open_body_update();
                        } else if let Some(t) = msg.strip_prefix("settings:modal:") {
                            if app.on_modal_action(t) {
                                *control_flow = ControlFlow::Exit;
                            }
                        } else if msg == "settings:exit" {
                            app.shutdown();
                            *control_flow = ControlFlow::Exit;
                        }
                    } else if let Some(tid) = tab {
                        if tid == HOME_TAB {
                            if let Some(rest) = msg.strip_prefix("entry:") {
                                if let Some(e) = Entry::from_id(rest) {
                                    app.open_entry(e);
                                }
                            } else if let Some(key) = msg.strip_prefix("svc:open:") {
                                app.open_instance_tab(key);
                            } else if let Some(key) = msg.strip_prefix("svc:stop:") {
                                app.stop_instance(key);
                            } else if let Some(key) = msg.strip_prefix("svc:start:") {
                                app.restart_instance(key);
                            } else if let Some(key) = msg.strip_prefix("svc:forget:") {
                                app.forget_instance(key);
                            } else if let Some(rest) = msg.strip_prefix("seat:open:") {
                                if let Some((key, idx_s)) = rest.rsplit_once(':') {
                                    if let Ok(seat_idx) = idx_s.parse::<i32>() {
                                        app.open_seat_tab(key, seat_idx);
                                    }
                                }
                            }
                        } else if msg == "doc:guide" {
                            // 业务页顶栏的「使用说明」
                            app.open_guide();
                        } else if let Some(did) = msg.strip_prefix("doc:select:") {
                            // 文档页顶部切文档：标签标题 / 窗口标题跟着当前文档走
                            if let Some(title) = doc_title_by_id(did).map(str::to_string) {
                                let mut changed = false;
                                if let Some(t) = app
                                    .tabs
                                    .iter_mut()
                                    .find(|t| t.id == tid && t.kind == TabKind::Doc)
                                {
                                    t.title = title.clone();
                                    changed = true;
                                }
                                if changed {
                                    if app.active == tid {
                                        app.window.set_title(&format!("植物斗争 · {}", title));
                                    }
                                    app.log(&format!("doc_select {}", did));
                                    app.render_tabs();
                                }
                            }
                        } else if msg == "seats:reopen" {
                            // 试玩台页面的「重新打开座位页」
                            let key = app
                                .tabs
                                .iter()
                                .find(|t| t.id == tid && t.kind == TabKind::Entry(Entry::Lab))
                                .map(|t| t.owner_key.clone());
                            if let Some(key) = key {
                                app.add_missing_seats(&key, false);
                            }
                        }
                    } else {
                        // 标签栏
                        if let Some(rest) = msg.strip_prefix("tab:select:") {
                            if let Ok(id) = rest.parse::<u32>() {
                                app.activate(id);
                            }
                        } else if let Some(rest) = msg.strip_prefix("tab:close:") {
                            if let Ok(id) = rest.parse::<u32>() {
                                app.close_tab(id);
                            }
                        } else if msg == "settings:open" {
                            app.open_settings();
                        } else {
                            match msg.as_str() {
                                "win:min" => app.window.set_minimized(true),
                                "win:max" => {
                                    let next = !app.window.is_maximized();
                                    app.window.set_maximized(next);
                                    app.sync_max_button();
                                }
                                "win:drag" => {
                                    let _ = app.window.drag_window();
                                }
                                "win:close" => {
                                    app.shutdown();
                                    *control_flow = ControlFlow::Exit;
                                }
                                _ => {}
                            }
                        }
                    }
                }

                UserEvent::EntryReady {
                    req,
                    entry,
                    seq,
                    port,
                    child,
                } => {
                    app.on_entry_ready(req, entry, seq, port, child);
                }

                UserEvent::EntryFailed {
                    req,
                    entry,
                    seq,
                    err,
                } => {
                    app.on_entry_failed(req, entry, seq, err);
                }

                UserEvent::Seats { key, busy, seats } => {
                    app.on_seats(key, busy, seats);
                }

                UserEvent::UpdateChecked(res) => {
                    app.on_update_checked(res);
                }

                UserEvent::UpdateDownloaded(res) => {
                    app.on_update_downloaded(res);
                }

                UserEvent::BodyChecked(res) => {
                    app.on_body_checked(res);
                }

                UserEvent::BodyInstalled(res) => {
                    app.on_body_installed(res);
                }

                UserEvent::Progress(percent, label) => {
                    app.on_progress(percent, label);
                }
            },

            _ => {}
        }
    });
}

#[cfg(test)]
mod zoom_tests {
    use super::*;

    #[test]
    fn zoom_range_validation_and_clamp() {
        assert_eq!(valid_zoom_range(50, 200), Some((50, 200)));
        assert_eq!(valid_zoom_range(30, 180), Some((30, 180)));
        assert_eq!(valid_zoom_range(20, 200), None);
        assert_eq!(valid_zoom_range(50, 410), None);
        assert_eq!(valid_zoom_range(200, 200), None);
        assert_eq!(norm_zoom_pct(148, 80, 180), 150);
        assert_eq!(norm_zoom_pct(200, 80, 180), 180);
        assert_eq!(norm_zoom_pct(10, 80, 180), 80);
    }

    #[test]
    fn zoom_range_file_roundtrip_and_template() {
        let dir = std::env::temp_dir().join(format!("pvp_zoom_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(load_zoom_range(&dir), (50, 200));
        save_zoom_range(&dir, 80, 180);
        assert_eq!(load_zoom_range(&dir), (80, 180));
        assert_eq!(load_zoom(&dir, 80, 180), 150);
        save_zoom(&dir, 999);
        assert_eq!(load_zoom(&dir, 80, 180), 180);
        let html = settings_html(&dir, "green", 150, 80, 180);
        assert!(!html.contains("{{"));
        assert!(html.contains("data-zoom-min=\"80\""));
        assert!(html.contains("data-zoom-max=\"180\""));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn home_action_buttons_align_mobile_danger_style() {
        assert!(HOME_HTML.contains(".inst-actions button.danger"));
        assert!(HOME_HTML.contains("var(--danger-bg)"));
        assert!(SHELL_JS.contains("mkBtn('停止', 'svc:stop:' + it.key, 'danger')"));
        assert!(SHELL_JS.contains("mkBtn('移除', 'svc:forget:' + it.key, 'danger')"));
        assert!(!SHELL_JS.contains("'svc:stop:' + it.key, 'stop'"));
        assert!(!HOME_HTML.contains(".inst-actions button.stop:hover"));
    }

    #[test]
    fn update_modal_has_progress_bar() {
        assert!(SETTINGS_HTML.contains("id=\"upd-modal-prog\""));
        assert!(SETTINGS_HTML.contains("id=\"upd-modal-prog-bar\""));
        assert!(SHELL_JS.contains("m.progress"));
        assert!(SHELL_JS.contains("pr.indeterminate"));
        assert!(SHELL_JS.contains("upd-modal-prog-bar"));
    }

    #[test]
    fn guide_entry_and_single_codex_instance() {
        assert!(SETTINGS_HTML.contains("data-action=\"opendoc\""));
        assert!(SHELL_JS.contains("ipc('doc:guide')"));
        assert!(HOME_HTML.contains("data-cmd=\"entry:codex\">打开</button>"));
        assert!(is_single_instance(Entry::Codex));
        assert!(!is_single_instance(Entry::Webui));
        assert!(!is_single_instance(Entry::Host));
        assert!(!is_single_instance(Entry::Lab));
        assert!(!is_single_instance(Entry::Tutorial));
    }

    #[test]
    fn tutorial_entry_wiring() {
        assert_eq!(Entry::from_id("tutorial"), Some(Entry::Tutorial));
        assert_eq!(Entry::Tutorial.script_path(), "新手教程/start_demo.py");
        assert_eq!(Entry::Tutorial.port_key(), "tutorial");
        assert!(HOME_HTML.contains("data-cmd=\"entry:tutorial\""));
        assert!(SHELL_JS.contains("tutorial: '新手教程'"));
        assert_eq!(Entry::Tutorial.script_args(None), vec!["--port", "8820", "--no-browser"]);
        assert!(pick_free_port().map(|p| p > 0).unwrap_or(false));
    }

    #[test]
    fn port_tag_namespaces_desktop_processes() {
        let a = port_tag(Entry::Lab, 1);
        let b = port_tag(Entry::Lab, 2);
        assert!(a.contains(&format!("-{}-", std::process::id())));
        assert_ne!(a, b);
        assert_ne!(port_tag(Entry::Lab, 1), port_tag(Entry::Webui, 1));
    }
}