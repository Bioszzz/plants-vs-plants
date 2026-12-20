//! 植物斗争 · Windows 桌面壳（tao 0.38 + wry 0.58 / WebView2）
//!
//! 形态：**一个无边框窗口 + 顶部标签栏**
//!   · 标签栏本身是一个 38px 高的 WebView（src/tabs.html + 注入脚本），最右端固定放「− □ ×」，
//!     所以不管切到哪个页面，这三个按钮永远在同一个位置。
//!   · 每个标签的内容是另一个 WebView（叠在标签栏下方），非活动的 set_visible(false)。
//!     标签切换只改可见性 —— 座位页的 SSE / 半局状态都留着，切回来还在。
//!   · 首页（四张入口卡片 + 各入口的实例列表）是固定入口页，不可关闭；首页按实例显示端口、
//!     运行中 / 启动中 / 已停止 / 失败，以及切过去 / 停止 / 重开 / 移除按钮（对齐安卓 POC）。
//!
//! 干的事：点「新开」→ 后台（无控制台窗口）用 python 拉起对应脚本 → 读 `.cache/port-<tag>.txt`
//! 拿真实端口 + 探活 → 新建标签导航过去。**实例生命周期独立于标签**：关闭标签只移除视图，服务继续跑；
//! 停止 / 页面里点「退出」/ 进程崩溃才结束服务并更新首页状态。停止后可重开（同序号同端口）或移除。
//! 选「多开试玩台」时壳每 ~600ms 拉 `GET /api/lab/seats`，busy 从 false→true 那一刻给每个座位追加标签
//! （规则照安卓 POC 壳：用户手动关掉的座位标签这局不再弹回来，停局也不关）。
//!
//! 用法：pvp-desktop.exe [--root <项目根>] [--entry webui|host|lab|codex]
//! 环境变量：PVP_PYTHON 指定 python；PVP_ROOT 指定项目根。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use tao::{
    event::{Event, StartCause, WindowEvent},
    event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy},
    window::{Icon, Theme, Window, WindowBuilder},
};
use wry::{
    dpi::{LogicalPosition, LogicalSize},
    Rect, WebView, WebViewBuilder,
};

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
const SHELL_JS: &str = include_str!("shell.js");
const THEME_CSS: &str = include_str!("../../shell-ui/theme.css");

const BG_COLOR: (u8, u8, u8, u8) = (18, 24, 21, 255);
const TABBAR_H: f64 = 38.0;
const HOME_TAB: u32 = 1;
/// 首页默认内容缩放（与 16b0eb4 那版「好看的默认比例」一致）。
/// 只作用于首页；业务页、标签栏、设置页保持 100%。设置页可调并落盘，改坏能恢复默认。
const DEFAULT_ZOOM_PCT: u32 = 150;
const ZOOM_MIN_PCT: u32 = 50;
const ZOOM_MAX_PCT: u32 = 200;

// ------------------------------------------------------------------ 入口

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Entry {
    Webui,
    Host,
    Lab,
    Codex,
}

impl Entry {
    fn from_id(s: &str) -> Option<Entry> {
        match s {
            "webui" => Some(Entry::Webui),
            "host" => Some(Entry::Host),
            "lab" => Some(Entry::Lab),
            "codex" => Some(Entry::Codex),
            _ => None,
        }
    }

    fn label(self) -> &'static str {
        match self {
            Entry::Webui => "客户端",
            Entry::Host => "房主控制台",
            Entry::Lab => "多开试玩台",
            Entry::Codex => "植物图鉴",
        }
    }

    /// 与 paths.PORT_FILES 的键一致（服务端把真实端口写到 .cache/port-<key>.txt）
    fn port_key(self) -> &'static str {
        match self {
            Entry::Webui => "webui",
            Entry::Host => "host",
            Entry::Lab => "lab",
            Entry::Codex => "codex",
        }
    }

    fn script(self) -> &'static str {
        match self {
            Entry::Webui => "webui.py",
            Entry::Host => "netserver.py",
            Entry::Lab => "playtest.py",
            Entry::Codex => "codex_server.py",
        }
    }

    /// 全部带 --no-browser：浏览器由壳自己的 WebView2 顶替。
    /// 房主控制台（netserver.py 无位置参数 = 控制台模式）本来就不自动开浏览器。
    /// 带 port 时显式复用端口（首页「重开」同一实例）；不带时走各脚本默认端口 + 自动后移。
    fn script_args(self, port: Option<u16>) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        match self {
            Entry::Webui | Entry::Lab | Entry::Codex => {
                let def = match self {
                    Entry::Webui => "8000",
                    Entry::Lab => "8300",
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

fn norm_zoom_pct(raw: i64) -> u32 {
    let rounded = ((raw + 2) / 5) * 5;
    rounded.clamp(ZOOM_MIN_PCT as i64, ZOOM_MAX_PCT as i64) as u32
}

fn load_zoom(root: &Path) -> u32 {
    std::fs::read_to_string(root.join(".cache").join("desktop-zoom.txt"))
        .ok()
        .and_then(|s| s.trim().parse::<i64>().ok())
        .map(norm_zoom_pct)
        .unwrap_or(DEFAULT_ZOOM_PCT)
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

fn settings_html(root: &Path, skin: &str, zoom_pct: u32) -> String {
    let ver = game_version(root);
    SETTINGS_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
        .replace("{{ZOOM}}", &zoom_pct.to_string())
        .replace("{{ZOOM_DEFAULT}}", &DEFAULT_ZOOM_PCT.to_string())
        .replace("{{ROOT_PATH}}", &root.display().to_string())
        .replace("{{GAME_VER}}", &ver)
        .replace("{{SHELL_VER}}", SHELL_VERSION)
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
    // exe 位于 <root>\desktop\target\release\pvp-desktop.exe：往上找到 webui.py 所在目录
    if let Ok(exe) = std::env::current_exe() {
        let mut p = exe
            .parent()
            .map(|x| x.to_path_buf())
            .unwrap_or_else(|| PathBuf::from("."));
        for _ in 0..5 {
            if p.join("webui.py").is_file() || p.join("src").join("webui.py").is_file() {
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

/// 入口实例的端口文件标签，如 `webui-2`。
/// ★ 安卓 POC 一个入口可以多开（点一次入口 = 新开一个独立实例），桌面壳照抄：
///   同一入口的 #1 / #2 各自跑一个 python 进程，端口文件必须分开，否则后起的会把先起的端口号覆盖掉。
///   `paths.write_port` 看到环境变量 PVP_PORT_TAG 就把端口写到 `.cache/port-<tag>.txt`。
fn port_tag(entry: Entry, seq: u32) -> String {
    format!("{}-{}", entry.port_key(), seq)
}

fn port_file_of(root: &Path, entry: Entry, seq: u32) -> PathBuf {
    root.join(".cache").join(format!("port-{}.txt", port_tag(entry, seq)))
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

        let mut cmd = Command::new(&py);
        let src_script = root.join("src").join(entry.script());
        let script_arg = if src_script.is_file() {
            format!("src/{}", entry.script())
        } else {
            entry.script().to_string()
        };
        cmd.current_dir(&root)
            .arg(&script_arg)
            .args(entry.script_args(reuse_port))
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
                    entry.script()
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
                let _ = child.kill();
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
        let pct = norm_zoom_pct(raw);
        self.zoom_pct = pct;
        save_zoom(&self.root, pct);
        self.log(&format!("set_zoom pct={}", pct));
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

    fn open_settings(&mut self) {
        if self.settings_open {
            return;
        }
        self.settings_open = true;
        self.log("open_settings");
        self.sync_visibility();
        self.apply_skin_visible(&self.skin);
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

    /// 点首页「新开」：每次新开一个独立实例，序号取最小空闲（被已停但没移除的实例占着也不复用，
    /// 等用户点「移除」才释放序号，和安卓 POC 的实例列表一致）。
    fn open_entry(&mut self, e: Entry) {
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
                // 只 kill 自己拉起的子进程，不 wait（同步等会卡事件循环），更不能按映像名全杀
                let _ = c.kill();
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
            let _ = c.kill();
            return;
        };
        if self.instances[idx].state != InstState::Starting {
            let mut c = child;
            let _ = c.kill();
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
                    let _ = c.kill();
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
                let _ = c.kill();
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
    let zoom_pct = load_zoom(&root);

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
            .with_html(settings_html(&root, &skin, zoom_pct))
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
    };
    app.relayout();
    app.render_tabs();
    app.render_home_if_visible();
    if let Some(e) = start_entry {
        app.open_entry(e);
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
                        } else if let Some(t) = msg.strip_prefix("settings:zoom:") {
                            if let Ok(v) = t.parse::<i64>() {
                                app.set_zoom_pct(v);
                            }
                        } else if msg == "settings:openroot" {
                            #[cfg(windows)]
                            {
                                let _ = Command::new("explorer").arg(&app.root).spawn();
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
            },

            _ => {}
        }
    });
}