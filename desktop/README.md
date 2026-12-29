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
  - `--root <项目根>` 指定项目目录（默认从 exe 位置往上找到有 `src/webui.py` 的那层）
  - 环境变量：`PVP_PYTHON` 指定 python.exe；`PVP_ROOT` 同 `--root`
- 图标：`python desktop/make_icon.py` 重新生成 `icon.ico` 与 `src/icon_rgba.bin`（纯标准库）

## 结构

| 文件 | 作用 |
|---|---|
| `src/main.rs` | 全部壳逻辑：实例与标签分离管理 / 入口启动与停止、重开、移除 / 试玩台座位轮询 / 首页状态推送 / 窗口 IPC / 清理与重排 / 设置页「关于与更新」 |
| `src/update.rs` | 桌面壳自动更新：按所选更新源（Gitee / GitHub）查 Release 的 `desktop.json`、下载/校验只含 exe 的壳更新包（SHA-256 + 单文件结构）、重启时由隐藏 PowerShell 脚本覆盖并重启；以及调用 Python 更新器完成游戏本体检查/更新 |
| `src/tabs.html` | 顶部标签栏（38px）：`#tabs` 横向滚动、`#wbtns` 三个窗口按钮（图标同 git-graph-writer，最大化后切「还原」双框）、空白处拖动/双击最大化；**无内联 script** |
| `src/home.html` | 首页（四张入口卡片 + 每张卡下的实例列表/状态/管理按钮），**一段 `<script>` 都没有**，原因见下 |
| `src/doc.html` | 站内文档页（无内联脚本）：顶部文档标签 + Markdown 阅读区；内容由 Rust 现读本地 `docs/*.md` 注入，指南配图转 data URI，离线可看 |
| `src/shell.js` | `with_initialization_script` 注入脚本：标签栏画标签 / 首页按状态渲染实例列表并派发按钮命令 / 文档页接 NativeBridge / 业务页只打 `__PVP_SHELL__` |
| `src/icon_rgba.bin`、`icon.ico` | 窗口/任务栏图标、exe 资源图标（`make_icon.py` 生成） |
| `build.rs` | 把 icon.ico 与产品名写进 exe 资源 |

## 标签怎么来（照安卓 POC 的模型）

- **首页不是标签**：标签栏最左是「＋ 首页」按钮（选中时高亮），它不占标签位、也关不掉；
  点它回到首页选入口。**标签只是视图，实例才是服务**：每个实例独立于它的标签存在。
- **点「新开」= 新建一个独立实例 + 打开标签**，不复用旧的（同安卓 POC 的架构铁律）。
  同一入口再点一次就是再开一个：实例序号取最小空闲（移除 #1 再开还是 #1），
  标题形如 `客户端 #1`、`客户端 #2`……；不同入口可同时开、各跑各的 python 进程。
- **首页实例列表**（对齐安卓 POC）：每张入口卡下面列出该入口全部实例：运行中显示端口 +「切过去」「停止」；
  启动中显示「启动中…」「停止」；已停止显示「重开」「移除」；启动失败显示错误 +「重试」「移除」。
  「停止」「移除」沿用安卓 POC 的 `danger` 红色样式，「重开」「重试」「切过去」保持普通按钮。
- 试玩台开局后，座位标签插在**对应试玩台实例的标签后面**（`座位1 · 真人1`、`座位2 · 真人2`），
  从试玩台点开局会把座位标签补齐；多个试玩台实例各有各的一套座位（按 `owner_key` 归属）。
- **关标签（×）= 只关视图，不杀服务**（同安卓 POC）：首页仍显示实例「运行中」，可再点「切过去」重建标签。
  页面里点「退出」/ 进程崩溃 → 壳检测到进程退出 → 状态变「已停止」、清理该实例标签、必要时回首页。
- **停止**按钮才会结束实例进程并删端口文件；停止后保留记录，可「重开」（复用同序号与同端口）或「移除」。

## 怎么跟五个入口配合

- 启动参数：`src/webui.py --port 8000 --no-browser`、`src/netserver.py`（无参=控制台模式）、
  `playtest.py --port 8300 --no-browser`、`codex_server.py --port 8400 --no-browser`、
  `新手教程/start_demo.py --port 8820 --no-browser`（电系道馆 / 新手教程 Demo）
  - 新手教程的 `start_demo.py` 不会写端口文件：壳自己 `bind(127.0.0.1:0)` 挑一个空闲端口用 `--port` 传给它，
    再靠 `GET /api/ping` 确认就绪（重开沿用上次端口）；页面里找馆主开打时它自己再起 `netserver` + `webui`
    两个子进程，离开道馆时自己回收。
  - 停止/退出时对新手教程实例用 `taskkill /PID <pid> /T /F` 按壳拉起的那个 PID 杀整棵进程树，
    避免只杀 `start_demo.py` 留下 `netserver` / `webui` 孤儿（仍不按映像名扫）。
  （端口被占各自 script 的 pick_port 会后移，所以多开不会撞）
- **实例级端口文件**：壳给每个子进程设环境变量 `PVP_PORT_TAG=<入口>-<壳PID>-<序号>`（如 `webui-12345-2`），
  `paths.write_port` 看到它就写 `.cache/port-<tag>.txt`（`port-webui-12345-2.txt`），壳读的也是这份。
  ★ 一个入口一份 `port-webui.txt` 会被后起的实例覆盖 → 必须先起的端口号被改掉（多开必踩）。
  ★★ 标签里带壳进程 PID：桌面壳本身可以同时开多个实例且可能共用同一个 `.cache/`，只带 `<入口>-<序号>`
  会让两个壳的 #1 互相覆盖 / 删除对方的端口文件（试玩台串台，座位看起来没连上）。
  不设这个变量时（安卓壳、命令行、测试）文件名与以前一字不变。
- 试玩台：壳额外每 ~600ms 拉 `GET /api/lab/seats`；`busy` 从 false→true 那一刻给缺的座位补标签
- 壳模式下 `shell.js` 会设 `window.__PVP_SHELL__ = true`；`web/lab.js` 据此给 `/api/lab/start` 传 `open_tabs:false`
  （别弹系统浏览器标签），浏览器/安卓里这个标记不存在，行为不变

## 踩过的坑（改之前先看）

1. **WebView2 的 `NavigateToString`（wry `with_html`）不执行内联 `<script>`**：
   首页脚本若写在 home.html 的 `<script>` 里会「节点在、不跑」（`window.__pvpHome` 是 undefined），点按钮毫无反应。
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
8. **别对隐藏的 WebView2 调 `evaluate_script`**：实测对隐藏 WebView2 调脚本有概率让壳卡死（换皮肤、首页状态推送都会踩）。
   - 皮肤：只更新标签栏 + 当前可见内容页，隐藏标签等 `activate` / `close_settings` 重新显示时再同步。
   - 首页状态：`render_home_if_visible()` 只在 `!settings_open && active == HOME_TAB` 时推；首页隐藏期间只更新内存状态，
     切回首页由 `activate()` 一次性推全量状态。`relayout()` 也只对可见 WebView 设 bounds。
9. **实例生命周期不要绑死在标签上**：旧版 `close_tab` 直接 kill 子进程，首页也没法显示/管理运行中的实例。
   现在 `instances: Vec<Instance>` 独立于 `Tab`，标签通过 `owner_key` 指向实例；关闭标签只删视图，停止/退出才结束实例。
10. **别跑旧 exe**：改了 `desktop/src` 必须 `cargo build --release`。`桌面版.bat` 现在会先比较 exe 与源码时间戳，
    源码较新就先增量构建（没装 cargo 则退回现有 exe）。旧 exe 曾出现过「设置页打开后上一个业务 WebView
    没隐藏、叠在上面吃掉点击」的现象；重建后同一操作正常（打开设置时只应剩 设置 + tabs 两个 WebView 可见）。
11. **WebView 的显示/隐藏统一走 `App::sync_visibility()`**，不要在 `activate` / 设置开关里各自写一遍；
    删除标签（`remove_tab_views_of` / `close_tab`）时先 `set_visible(false)` 再 `retain` 丢弃，否则
    「多开试玩台 → 退出 → 回首页」后旧业务 WebView2 原生子窗口可能留在最上层拦截点击。
    排查先看 `.cache/desktop.log`（activate / 进程退出 / 移除标签 / 开关设置均有记录），用 CDP + Win32
    枚举可见子窗口/真实点击验证，不必靠截图。
12. **皮肤别只信初始化脚本里的静态值**：`with_initialization_script` 是建窗时写死的；初始化脚本运行时
    `document.documentElement` 可能还是 null。业务页现在同步读本机服务 `GET /api/skin`（读
    `.cache/desktop-skin.txt`）并在 DOM 就绪后补写 `data-theme`，换肤后刷新/跳转不会再回默认绿。
    新加本机 HTTP 服务时记得也挂上 `/api/skin`（见 paths.desktop_skin()）。
13. **新手教程入口的子进程与端口**：`start_demo.py` 开打后会再拉起 `netserver` / `webui`，直接 `child.kill()` 只死父进程，两个子进程会留在后台占端口；停止和退出统一走 `kill_entry_child`（Windows 上对新手教程用 `taskkill /T`）。另外它默认端口 8820 被占会自己后移、也不写端口文件，所以壳自己挑空闲端口用 `--port` 传进去，再用 `GET /api/ping` 等就绪，不能写死 8820 或等端口文件。
14. **首页默认缩放与窗口图标状态**：默认 150%（`.cache/desktop-zoom.txt`；量程存 `.cache/desktop-zoom-range.txt`，默认 50%–200%、可在 25%–400% 内自定义，步进 5%），
    入口在设置页「高级设置 → 首页显示」，卡片里带实时缩放预览、滑杆/数字输入和量程按钮（点量程可改最小/最大与恢复默认量程）。
    **只缩放首页**；业务页、标签栏与设置页保持 100%。只对当前可见的首页 WebView 调 `zoom()`，切回首页时由
    `sync_visibility()` 补设。最大化图标不能只靠点击翻转：`App::sync_max_button()` 在 Resized 时用
    `window.is_maximized()` 回写标签栏图标（双击标题栏 / Win+↑ 等系统操作也会同步）。

## 桌面壳 / 游戏本体更新

- 设置页「关于与更新」拆成两个独立入口：**「检查桌面壳更新」**与**「检查本体更新」**；两者共用上方「更新源」和「更新通道」，
  任一更新进行中会互相禁用。取消启动时自动检查；点按钮后打开统一更新浮窗，状态行、版本行、更新说明都在浮窗里。
  浮窗状态：检查中灰字、已最新绿字、有更新主色、下载/安装中灰字、成功绿字、失败红字；下载/安装中禁止关闭。
  壳更新重启成功后通过 `.cache/desktop-update-pending.txt` 标记，下次启动时自动打开设置并补弹绿字成功提示；
  从旧版 0.1.5-test.1 升级时无此标记，则回退检查 5 分钟内、比当前 exe 新的 `.cache/desktop-update.log`。
- 桌面壳更新只下载并替换 `pvp-desktop.exe`（桌面 UI 的 `settings.html` / `home.html` / `shell.js` / `theme.css`
  都已 `include_str!` 编进 exe），不会再重复下载游戏本体。
- 桌面壳更新：当前源提供 `shell_manifest` 壳索引且估算缺失分片小于完整壳 zip 时，走内容索引差分；否则直接下载完整壳 zip（Gitee 不再上传壳索引，客户端发现缺壳索引会自动回退整包）。
  检查阶段若读取壳索引，会把 manifest 缓存给下载阶段复用，不再重复请求。
- 游戏本体更新复用 `src/updater.py`：优先下载本版 `tree-index-v1` 内容索引，只取缺失分片并重建新版文件，
  索引/校验失败才回退完整 zip；安装后需重启正在运行的服务 / 刷新页面生效。
  壳内嵌 Python 引导脚本动态加载本地 `src/updater.py`：新版走 payload 函数，旧版发行包（如 v1.0.0-test.1）
  没有 `--json-*` 入口时回退 `plan()` / `fetch_latest()+install_update()`，避免进入交互模式退出 3。
- 更新源二选一：Gitee（默认）或 GitHub，仓库是 `Bioszzz/plants-vs-plants` 的 Release 列表（和游戏本体更新同一个仓库）。
  选择写到 `.cache/update-source.txt`（`gitee` / `github`）；切换只保存偏好并清掉旧状态，不自动检查/下载/弹窗，下次检查生效。
  GitHub 的发行版接口走 `api.github.com`，附件优先走 `api.github.com/.../releases/assets/<id>`（带 `Accept: application/octet-stream`），
  避开在部分校园网会超时的 `github.com` Release 下载域。Gitee 仍用 `browser_download_url`。
  更新通道默认跟随当前游戏版本：版本号带 `-test`（或其它 `-` 后缀）时走测试通道，可以收到更高的测试版，也可以升到最终正式版；
  正式版默认只收正式版，不会自动升到测试版。设置页「更新通道」可以手动切「稳定版 / 测试版」，
  偏好写到 `.cache/update-channel.txt`（优先于版本号）：正式版可主动切测试版，测试版也可切回稳定版；
  切回稳定版后不再收测试包，当前版本高于稳定版发行版时也不会自动降级。切换只保存偏好并清掉旧状态，不自动检查/下载/弹窗；
  提示「下次检查生效」。
  没有可用发行版时显示「当前更新通道还没有可用发行版」，不报错也不改动文件。
- Release 里额外挂一个 `desktop.json`（由 `tools/make_release.py --desktop` 在打桌面包时一起生成并上传）：
  `schema`、`release_tag`、`shell_version`（读 `desktop/Cargo.toml`）、`game_version`、
  `zip` / `zip_size` / `sha256`（完整桌面版 zip，供手动下载或旧版壳使用）、
  `shell_zip` / `shell_size` / `shell_sha256`（完整壳 zip，兜底用）、
  `shell_exe_size` / `shell_exe_sha256` / `shell_manifest`（exe 内容索引清单与分片，优先走差分）、`notes`。
  新桌面壳优先按 `shell_manifest` 扫描本机 exe，只下载缺失分片重建 `pvp-desktop.exe`，失败再回退完整壳包；
  仅当壳版本更高时提示壳更新，壳相同而游戏版本更高时不重复下壳，
  而是提示用「检查本体更新」走内容索引差分。旧清单没有 `shell_*` 字段时返回 `reason=no_manifest`，不报错。
- 下载用 Windows 自带的 `curl.exe`，解压/列目录用 Windows 自带的 `tar.exe`（都需要 Windows 10 1803+）；
  下载后校验大小、SHA-256、zip 只能含一个 `pvp-desktop.exe` 与它的 PE 头（MZ），再暂存到 `.cache/desktop-update/stage/`。
- 点「重启并更新」会先停掉当前实例，再由隐藏的 PowerShell 脚本等旧进程退出；旧进程 20 秒内没退出就中止，不改任何程序文件。
  确认退出后先把当前程序文件备份到 `.cache/desktop-update-backup-时间戳/`，再覆盖暂存目录并启动新的 `pvp-desktop.exe`。
  复制时跳过 `.userdata` / `.cache` / `.git`；`release.json` 的旧文件清理只删普通文件，且拒绝绝对路径、盘符、`..` 以及
  `.userdata` / `.cache` / `.git` / `VERSION`。
- 覆盖或启动失败时，会用刚才的备份把程序文件恢复成旧版本再尝试启动旧 exe；错误、失败原因和备份路径写到
  `.cache/desktop-update-error.log`，成功写 `.cache/desktop-update.log`。备份只保留最近两份，其它数据目录不动。
- 开发环境（exe 在 `desktop/target/release/`，不在项目根目录）只允许检查，不执行自动替换，避免覆盖仓库。
  手动联网验收：`cargo test --release live_check_and_stage -- --ignored --nocapture`。

## 边界

- 不进游戏本体发行 zip / 内容索引附件（留在公开仓库的 `desktop/` 与主库 dev，玩家自动更新只更新游戏本体）
- 桌面版单独打一个 zip 挂 Release 附件：`游戏本体发行包全部内容 + 根目录 pvp-desktop.exe`，不带 `.bat`；
  另打一个只含 `pvp-desktop.exe` 的壳更新包 `plant-vs-plant-shell-<桌面壳版本>.zip`；
  打包/补传命令：`python tools/make_release.py --desktop-only`（加 `--publish --gitee` 上传到已有同版本 Release，
  同时上传 `desktop.json` 更新清单、完整桌面版 zip、壳更新包；壳 exe 内容索引/分片只上传 GitHub，不上传 Gitee）
- 2026-12-19 对齐安卓壳：顶部固定「首页」标签 + 右上角 ⚙（窗口按钮仍固定最右）；设置弹层覆盖内容区不切标签；三套皮肤复用主库 `shell-ui/theme.css`（默认植物绿 / 蓝灰 / Obsidian 紫灰，保存到 `.cache/desktop-skin.txt`）；首页改为与安卓同结构的四张服务卡。
- 壳前端共用资源：主库 `shell-ui/`（`theme.css` 和 `docs.js` 两端共用；桌面文档页已接入，读本地 `docs/`，不再跳系统浏览器）。
- 验收方式：可设 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9333`，用 CDP 直接点页面/截图
  （注意现在会有多个 page target：`tabs`、首页、各业务页，按 `title` / `url` 区分）