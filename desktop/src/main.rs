//! 植物斗争 · Windows 桌面壳（tao 0.38 + wry 0.58 / WebView2）
//!
//! 形态：**一个无边框窗口 + 顶部标签栏**
//!   · 标签栏本身是一个 38px 高的 WebView（src/tabs.html + 注入脚本），最右端固定放「− □ ×」，
//!     所以不管切到哪个页面，这三个按钮永远在同一个位置。
//!   · 每个标签的内容是另一个 WebView（叠在标签栏下方），非活动的 set_visible(false)。
//!     标签切换只改可见性 —— 座位页的 SSE / 半局状态都留着，切回来还在。
//!   · 首页（四张入口卡片）是第一个标签「入口」，不可关闭。
//!
//! 干的事：点卡片 / 标签 → 后台（无控制台窗口）用 python 拉起对应脚本 → 读 `.cache/port-<key>.txt`
//! 拿真实端口 + 探活 → 新建标签导航过去。页面里点「退出」→ 服务进程退出 → 壳检测到 → 关掉那个标签。
//! 选「多开试玩台」时壳每 ~600ms 拉 `GET /api/lab/seats`，busy 从 false→true 那一刻给每个座位追加标签
//! （规则照安卓 POC 壳：用户手动关掉的座位标签这局不再弹回来，停局也不关）。
//!
//! 用法：pvp-desktop.exe [--root <项目根>] [--entry webui|host|lab|codex]
//! 环境变量：PVP_PYTHON 指定 python；PVP_ROOT 指定项目根。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::collections::HashMap;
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
    fn script_args(self) -> Vec<&'static str> {
        match self {
            Entry::Webui => vec!["--port", "8000", "--no-browser"],
            Entry::Host => vec![],
            Entry::Lab => vec!["--port", "8300", "--no-browser"],
            Entry::Codex => vec!["--port", "8400", "--no-browser"],
        }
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
    /// 座位标签属于哪个试玩台标签
    parent: Option<u32>,
    seat_idx: i32,
    /// 入口实例的序号（网页版 #2 的 2）；座位 / 首页为 0
    seq: u32,
    webview: WebView,
}

struct Run {
    child: Child,
    poll: Option<Arc<AtomicBool>>,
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
    Seats { tab: u32, busy: bool, seats: Vec<SeatInfo> },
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

fn settings_html(root: &Path, skin: &str) -> String {
    let ver = game_version(root);
    SETTINGS_HTML
        .replace("{{THEME_CSS}}", THEME_CSS)
        .replace("{{SKIN}}", skin)
        .replace("{{ROOT_PATH}}", &root.display().to_string())
        .replace("{{GAME_VER}}", &ver)
        .replace("{{SHELL_VER}}", SHELL_VERSION)
}

fn init_theme_js(skin: &str) -> String {
    format!(
        "try{{window.__PVP_SKIN__={};document.documentElement.setAttribute('data-theme',{});}}catch(e){{}}\n",
        json_string(skin),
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

fn spawn_entry_thread(req: u64, entry: Entry, seq: u32, root: PathBuf, proxy: EventLoopProxy<UserEvent>) {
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
            .args(entry.script_args())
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

fn spawn_lab_poller(tab: u32, port: u16, proxy: EventLoopProxy<UserEvent>) -> Arc<AtomicBool> {
    let stop = Arc::new(AtomicBool::new(false));
    let st = Arc::clone(&stop);
    std::thread::spawn(move || {
        while !st.load(Ordering::Relaxed) {
            let (busy, seats) = fetch_seats(port);
            if proxy.send_event(UserEvent::Seats { tab, busy, seats }).is_err() {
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
    tabs: Vec<Tab>,
    active: u32,
    next_tab: u32,
    next_req: u64,
    /// req → 正在启动的 (入口, 序号)。不拦重复点击：点一次入口 = 新开一个实例（同安卓 POC）
    pending: HashMap<u64, (Entry, u32)>,
    /// 标签 id → 它拉起的服务进程
    runs: HashMap<u32, Run>,
    /// 试玩台标签 id → 最近一次座位表
    lab_seats: HashMap<u32, Vec<SeatInfo>>,
    /// 试玩台标签 id → 上一轮是否处于「已开局」
    lab_busy: HashMap<u32, bool>,
    /// 最近一次算出来是合法的内容区尺寸（宽, 高）。
    /// ★ 窗口最小化时 inner_size 会被 Windows 报成几十像素，这时候新建的标签要用这个旧值，
    ///   否则新页面会是一个 144×2 的小方块（实测），还原窗口后虽然会自愈，但很丑。
    last_content_wh: (f64, f64),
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
        for t in &self.tabs {
            let _ = t.webview.set_bounds(b);
        }
        let _ = self.settings_wv.set_bounds(b);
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

    fn open_settings(&mut self) {
        if self.settings_open {
            return;
        }
        self.settings_open = true;
        for t in &self.tabs {
            let _ = t.webview.set_visible(false);
        }
        let _ = self.settings_wv.set_bounds(self.content_bounds());
        let _ = self.settings_wv.set_visible(true);
        let _ = self.settings_wv.focus();
        self.apply_skin_visible(&self.skin);
    }

    fn close_settings(&mut self) {
        if !self.settings_open {
            return;
        }
        self.settings_open = false;
        let _ = self.settings_wv.set_visible(false);
        if let Some(t) = self.tabs.iter().find(|t| t.id == self.active) {
            let _ = t.webview.set_visible(true);
            let _ = t.webview.focus();
            Self::apply_skin_to_webview(&t.webview, &self.skin);
        }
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

    fn activate(&mut self, id: u32) {
        let id = if id == 0 { HOME_TAB } else { id };
        if !self.tabs.iter().any(|t| t.id == id) {
            return;
        }
        if self.settings_open {
            self.settings_open = false;
            let _ = self.settings_wv.set_visible(false);
        }
        self.active = id;
        for t in &self.tabs {
            let _ = t.webview.set_visible(t.id == id);
        }
        if let Some(t) = self.tabs.iter().find(|t| t.id == id) {
            if t.kind == TabKind::Home {
                self.window.set_title("植物斗争");
            } else {
                self.window.set_title(&format!("植物斗争 · {}", t.title));
            }
            let _ = t.webview.focus();
            Self::apply_skin_to_webview(&t.webview, &self.skin);
        }
        self.render_tabs();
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
        Some(wv)
    }

    fn add_tab(&mut self, title: String, kind: TabKind, parent: Option<u32>, seat_idx: i32, seq: u32, port: u16) -> Option<u32> {
        let id = self.next_tab;
        let url = format!("http://127.0.0.1:{port}/");
        let wv = self.new_content_webview(id, url)?;
        self.next_tab += 1;
        let _ = wv.set_visible(false);
        let tab = Tab {
            id,
            title,
            kind,
            parent,
            seat_idx,
            seq,
            webview: wv,
        };
        // 座位标签插在它父标签后面；入口标签按「入口 → 序号」排（#2 不会排在 #3 后面）
        let pos = match parent {
            Some(p) => self
                .tabs
                .iter()
                .rposition(|t| t.parent == Some(p) || t.id == p)
                .map(|i| i + 1)
                .unwrap_or(self.tabs.len()),
            None => match kind {
                TabKind::Entry(e) => self
                    .tabs
                    .iter()
                    .position(|t| t.kind == TabKind::Entry(e) && t.seq > seq)
                    .unwrap_or(self.tabs.len()),
                _ => self.tabs.len(),
            },
        };
        self.tabs.insert(pos, tab);
        Some(id)
    }

    /// 点首页卡片：**每次点击都新开一个独立实例 + 新标签**（同安卓 POC：不复用旧的）。
    /// 序号取最小空闲：关掉 #1 再开还是 #1，不会永远往上飘。
    fn open_entry(&mut self, e: Entry) {
        let in_use = |seq: u32| {
            self.tabs
                .iter()
                .any(|t| t.kind == TabKind::Entry(e) && t.seq == seq)
                || self
                    .pending
                    .values()
                    .any(|(pe, ps)| *pe == e && *ps == seq)
        };
        let mut seq = 1u32;
        while in_use(seq) && seq < 99 {
            seq += 1;
        }
        self.next_req += 1;
        let req = self.next_req;
        self.pending.insert(req, (e, seq));
        spawn_entry_thread(req, e, seq, self.root.clone(), self.proxy.clone());
    }

    fn show_home_status(&self, text: &str, err: bool) {
        if let Some(t) = self.tabs.iter().find(|t| t.kind == TabKind::Home) {
            let js = format!(
                "window.__pvpStatus && window.__pvpStatus({}, {})",
                json_string(text),
                if err { "true" } else { "false" }
            );
            let _ = t.webview.evaluate_script(&js);
        }
    }

    fn drop_tab(&mut self, id: u32) {
        if id == HOME_TAB {
            return;
        }
        // 入口实例：顺手删掉它自己的端口文件（port-<key>-<seq>.txt）
        if let Some(t) = self.tabs.iter().find(|t| t.id == id) {
            if let TabKind::Entry(e) = t.kind {
                let _ = std::fs::remove_file(port_file_of(&self.root, e, t.seq));
            }
        }
        if let Some(mut run) = self.runs.remove(&id) {
            if let Some(stop) = run.poll.take() {
                stop.store(true, Ordering::Relaxed);
            }
            // 只 kill 自己拉起的子进程，不 wait（同步等会卡事件循环），更不能按映像名全杀
            let _ = run.child.kill();
        }
        self.lab_seats.remove(&id);
        self.lab_busy.remove(&id);
        self.tabs.retain(|t| t.id != id);
    }

    fn close_tab(&mut self, id: u32) {
        if id == HOME_TAB || !self.tabs.iter().any(|t| t.id == id) {
            return;
        }
        let was_active = self.active == id;
        // 关试玩台标签 → 它的座位标签一起收
        let children: Vec<u32> = self
            .tabs
            .iter()
            .filter(|t| t.parent == Some(id))
            .map(|t| t.id)
            .collect();
        for c in children {
            let is_active = self.active == c;
            self.drop_tab(c);
            if is_active {
                self.active = HOME_TAB;
            }
        }
        self.drop_tab(id);
        if was_active {
            self.active = HOME_TAB;
            self.activate(HOME_TAB);
        } else {
            self.render_tabs();
        }
    }

    /// 给试玩台补开缺的座位标签；返回新建的第一个标签 id（用于自动切过去）
    fn add_missing_seats(&mut self, lab_tab: u32, autoswitch: bool) -> Option<u32> {
        let list = self.lab_seats.get(&lab_tab).cloned().unwrap_or_default();
        let mut first: Option<u32> = None;
        for s in list {
            let exists = self
                .tabs
                .iter()
                .any(|t| t.parent == Some(lab_tab) && t.seat_idx == s.idx);
            if exists {
                continue;
            }
            let title = if s.name.is_empty() {
                format!("座位{}", s.idx)
            } else {
                format!("座位{} · {}", s.idx, s.name)
            };
            if let Some(id) = self.add_tab(title, TabKind::Seat, Some(lab_tab), s.idx, 0, s.port) {
                if first.is_none() {
                    first = Some(id);
                }
            }
        }
        if first.is_some() {
            self.render_tabs();
            if autoswitch && self.active == lab_tab {
                if let Some(id) = first {
                    self.activate(id);
                }
            }
        }
        first
    }

    fn shutdown(&mut self) {
        let ids: Vec<u32> = self.runs.keys().cloned().collect();
        for id in ids {
            self.drop_tab(id);
        }
        // 座位标签可能还在
        let seats: Vec<u32> = self
            .tabs
            .iter()
            .filter(|t| t.kind == TabKind::Seat)
            .map(|t| t.id)
            .collect();
        for id in seats {
            self.drop_tab(id);
        }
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
            .with_html(settings_html(&root, &skin))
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
        tabs: vec![Tab {
            id: HOME_TAB,
            title: "首页".to_string(),
            kind: TabKind::Home,
            parent: None,
            seat_idx: -1,
            seq: 0,
            webview: home_wv,
        }],
        active: HOME_TAB,
        next_tab: HOME_TAB + 1,
        next_req: 0,
        pending: HashMap::new(),
        runs: HashMap::new(),
        lab_seats: HashMap::new(),
        lab_busy: HashMap::new(),
        last_content_wh: (1280.0, 820.0 - TABBAR_H),
        proxy: proxy.clone(),
    };
    app.relayout();
    app.render_tabs();
    if let Some(e) = start_entry {
        app.open_entry(e);
    }

    event_loop.run(move |event, _, control_flow| {
        // 有服务在跑时才需要定时醒来（检查子进程有没有自己退出）
        *control_flow = if app.runs.is_empty() {
            ControlFlow::Wait
        } else {
            ControlFlow::WaitUntil(Instant::now() + Duration::from_millis(500))
        };

        match event {
            Event::NewEvents(StartCause::ResumeTimeReached { .. }) => {
                // 页面里点了「退出」→ 服务进程自己结束 → 关掉对应标签
                let dead: Vec<u32> = app
                    .runs
                    .iter_mut()
                    .filter_map(|(id, run)| match run.child.try_wait() {
                        Ok(Some(_)) => Some(*id),
                        _ => None,
                    })
                    .collect();
                for id in dead {
                    app.close_tab(id);
                }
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
                        if let Some(rest) = msg.strip_prefix("entry:") {
                            // 首页卡片
                            if tid == HOME_TAB {
                                if let Some(e) = Entry::from_id(rest) {
                                    app.open_entry(e);
                                }
                            }
                        } else if msg == "seats:reopen" {
                            // 试玩台页面的「重新打开座位页」
                            let is_lab = app
                                .tabs
                                .iter()
                                .any(|t| t.id == tid && t.kind == TabKind::Entry(Entry::Lab));
                            if is_lab {
                                app.add_missing_seats(tid, false);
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
                    if app.pending.remove(&req).is_none() {
                        // 已经不需要了（例如窗口要关了）
                        let mut c = child;
                        let _ = c.kill();
                    } else {
                        let title = format!("{} #{}", entry.label(), seq);
                        match app.add_tab(title, TabKind::Entry(entry), None, -1, seq, port) {
                            Some(id) => {
                                app.runs.insert(id, Run { child, poll: None });
                                if entry == Entry::Lab {
                                    app.lab_seats.insert(id, Vec::new());
                                    app.lab_busy.insert(id, false);
                                    let stop = spawn_lab_poller(id, port, app.proxy.clone());
                                    if let Some(run) = app.runs.get_mut(&id) {
                                        run.poll = Some(stop);
                                    }
                                }
                                app.show_home_status("", false);
                                app.activate(id);
                            }
                            None => {
                                let mut c = child;
                                let _ = c.kill();
                                app.activate(HOME_TAB);
                                app.show_home_status("建标签失败（WebView2 出错）", true);
                            }
                        }
                    }
                }

                UserEvent::EntryFailed {
                    req,
                    entry,
                    seq,
                    err,
                } => {
                    if app.pending.remove(&req).is_some() {
                        eprintln!("[pvp-desktop] {} #{} 启动失败：{}", entry.label(), seq, err);
                        app.activate(HOME_TAB);
                        app.show_home_status(&err, true);
                    }
                }

                UserEvent::Seats { tab, busy, seats } => {
                    let is_lab = app
                        .tabs
                        .iter()
                        .any(|t| t.id == tab && t.kind == TabKind::Entry(Entry::Lab));
                    if is_lab {
                        let was = *app.lab_busy.get(&tab).unwrap_or(&false);
                        app.lab_busy.insert(tab, busy);
                        app.lab_seats.insert(tab, seats);
                        // 只在 busy false→true 那一刻补座位标签：
                        // 用户手动关掉的不每 600ms 弹回来；停局也不关（照安卓 POC 壳）
                        if busy && !was {
                            app.add_missing_seats(tab, true);
                        }
                    }
                }
            },

            _ => {}
        }
    });
}