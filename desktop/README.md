# 植物斗争 · Windows 桌面版（桌面壳）

演示用：**一个无边框原生窗口 + 顶部标签栏**（tao + wry / WebView2）。
标签栏最右端固定放「− □ ×」——不管切到哪个页面，这三个按钮永远在同一位置（这是作者最在意的一条）。
每个标签的内容是一个独立 WebView，切换标签只改 `set_visible`，座位页的 SSE、半局状态都留着。

不用浏览器、没有地址栏。网页本体不改（`web/` 只有 `lab.js` 两处壳模式判断）。

## 构建 / 运行

- 构建：在 `desktop/` 下 `cargo build --release`，产物 `desktop\target\release\pvp-desktop.exe`
  （crate：tao 0.38 / wry 0.58 / serde_json / build 依赖 winres；本机 cargo 缓存里都有，可加 `CARGO_NET_OFFLINE=true`）
- 运行：双击 `desktop\桌面版.bat`，或直接跑 exe
  - `--entry webui|host|lab|codex` 启动后直接进某个入口
  - `--root <项目根>` 指定项目目录（默认从 exe 位置往上找到有 `webui.py` 的那层）
  - 环境变量：`PVP_PYTHON` 指定 python.exe；`PVP_ROOT` 同 `--root`
- 图标：`python desktop/make_icon.py` 重新生成 `icon.ico` 与 `src/icon_rgba.bin`（纯标准库）

## 结构

| 文件 | 作用 |
|---|---|
| `src/main.rs` | 全部壳逻辑：标签管理（建/切/关）/ 入口启动（后台线程等端口）/ 试玩台座位轮询 / 窗口 IPC / 清理与重排 |
| `src/tabs.html` | 顶部标签栏（38px）：`#tabs` 横向滚动、`#wbtns` 三个窗口按钮、空白处拖动/双击最大化；**无内联 script** |
| `src/home.html` | 首页（四张卡片、样式），「入口」标签的内容；**一段 `<script>` 都没有**，原因见下 |
| `src/shell.js` | `with_initialization_script` 注入脚本，三种角色：标签栏画标签 / 首页四张卡片 / 业务页只打 `__PVP_SHELL__` |
| `src/icon_rgba.bin`、`icon.ico` | 窗口/任务栏图标、exe 资源图标（`make_icon.py` 生成） |
| `build.rs` | 把 icon.ico 与产品名写进 exe 资源 |

## 标签怎么来（照安卓 POC 的模型）

- **首页不是标签**：标签栏最左是「＋ 首页」按钮（选中时高亮），它不占标签位、也关不掉；
  点它回到首页选入口。标签只代表服务实例（或试玩台的座位）。
- **点一次入口 = 新开一个独立实例 + 新标签**，不复用旧的（同安卓 POC 的架构铁律）。
  同一入口再点一次就是再开一个：标签名 `入口名 #序号`（`网页版 #1`、`网页版 #2`……），
  序号取最小空闲（关掉 #1 再开还是 #1）；不同入口可同时开、各跑各的 python 进程。
- 试玩台开局后，座位标签插在**对应试玩台标签后面**（`座位1 · 真人1`、`座位2 · 真人2`），
  从试玩台点开局会自动切到座位 1；多个试玩台实例各有各的一套座位。
- 关标签（×）= 停掉**这个实例**（只 `kill()` 自己拉起的那个 Child，并删掉它的端口文件）；
  关试玩台标签会连带收掉它的座位标签。页面里点「退出」→ 服务进程退 → 壳每 500ms 检查 → 自动收标签。
- 用户手动关掉的座位标签，这局不再弹回来（只有点「重新打开座位页」→ IPC `seats:reopen` 才补开）

## 怎么跟四个入口配合

- 启动参数：`webui.py --port 8000 --no-browser`、`netserver.py`（无参=控制台模式）、
  `playtest.py --port 8300 --no-browser`、`codex_server.py --port 8400 --no-browser`
  （端口被占各自 script 的 pick_port 会后移，所以多开不会撞）
- **实例级端口文件**：壳给每个子进程设环境变量 `PVP_PORT_TAG=<入口>-<序号>`（如 `webui-2`），
  `paths.write_port` 看到它就写 `.cache/port-<tag>.txt`（`port-webui-2.txt`），壳读的也是这份。
  ★ 一个入口一份 `port-webui.txt` 会被后起的实例覆盖 → 必须先起的端口号被改掉（多开必踩）。
  不设这个变量时（安卓壳、命令行、测试）文件名与以前一字不变。
- 试玩台：壳额外每 ~600ms 拉 `GET /api/lab/seats`；`busy` 从 false→true 那一刻给缺的座位补标签
- 壳模式下 `shell.js` 会设 `window.__PVP_SHELL__ = true`；`web/lab.js` 据此给 `/api/lab/start` 传 `open_tabs:false`
  （别弹系统浏览器标签），浏览器/安卓里这个标记不存在，行为不变

## 踩过的坑（改之前先看）

1. **WebView2 的 `NavigateToString`（wry `with_html`）不执行内联 `<script>`**：
   首页脚本若写在 home.html 的 `<script>` 里会「节点在、不跑」（`window.__pvpStatus` 是 undefined），点卡片毫无反应。
   → 逻辑一律写进 `src/shell.js`，靠初始化脚本注入执行。
2. **初始化脚本是在「文档创建时」跑的，那一刻 DOM 还没解析**：`getElementById('tabs')` 返回 null，
   第一版标签栏因此 `__pvpTabs` 根本没挂上、点标签毫无反应。→ 依赖 DOM 的绑定必须等 `DOMContentLoaded`，
   `render()` 先存队列、DOM 好了再补画。
3. **Windows 上 `WebViewBuilder::with_bounds` 不一定被采用**（实测新 WebView 撑满整个窗口、把标签栏盖住）：
   建完必须再 `set_bounds()` 一次（走的是 `SetBounds`）。
4. **窗口最小化时 Windows 报的客户区只有 144×6**：照它 relayout 会把标签栏和页面挤成一条；
   最小化期间新建的标签更惨（144×2 的小方块）。→ 最小化时跳过 relayout，并用 `last_content_wh` 记住上一次有效尺寸兜底。
5. 壳不按映像名杀进程，只 `kill()` 自己拉起的那个子进程；退出时也**不 `wait()`**（同步等会卡事件循环）。
6. 窗口/任务栏图标只用 `Icon::from_rgba` 的 128×128 RGBA；ico 是另写的多尺寸 BMP 格式（`make_icon.py`）。
7. **`home.html` 的 `.card.busy` 原来带 `pointer-events:none`** → 启动期间整组卡片点不动；
   多开要的就是「再点一次再开一个」，所以只保留压暗，不挡点击。
8. **换皮肤时别对所有 WebView 一起 `evaluate_script`**：实测对隐藏的 WebView2 调脚本有概率让壳卡死。
   现在只更新标签栏 + 当前可见内容页；隐藏标签等 `activate` / `close_settings` 重新显示时再同步；
   设置页点击皮肤时 JS 已经先改了自身 DOM，Rust 不再回写设置页。

## 边界

- 不进游戏发布 zip（留在公开仓库的 `desktop/` 与主库 dev，玩家更新包只放游戏本体）
- 2026-12-19 对齐安卓壳：顶部固定「首页」标签 + 右上角 ⚙（窗口按钮仍固定最右）；设置弹层覆盖内容区不切标签；三套皮肤复用主库 `shell-ui/theme.css`（默认植物绿 / 蓝灰 / Obsidian 紫灰，保存到 `.cache/desktop-skin.txt`）；首页改为与安卓同结构的四张服务卡。
- 壳前端共用资源：主库 `shell-ui/`（`theme.css` 已被两端引用；`docs.js` 已用于安卓站内文档，桌面文档面板待接入）。
- 验收方式：可设 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9333`，用 CDP 直接点页面/截图
  （注意现在会有多个 page target：`tabs`、首页、各业务页，按 `title` / `url` 区分）