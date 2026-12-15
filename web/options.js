/* 植物斗争 —— 选项缓存（2026-12-02）
 *
 * 以前四个页面各存一份 localStorage（pvp.prefs.v1 / pvp.rules.v1 /
 * pvp.cloud.server.v1 / pvp.lab.v1）。问题：WebView 里那是 App 私有数据，
 * SSH 读不到、换机不跟着仓库走；PC 和手机上是两份。
 *
 * 现在统一走服务端落盘 <项目>/.cache/options.json，按 ns 分段：
 *   prefs / rules / cloud / lab
 *
 * ★ 只有一处真相：这里不再写 localStorage（不做双写兼容）。
 * ★ 启动时一次性【同步】拉整份到内存 OPT：各页面的表单回填都是同步的
 *   （loadCache() 在页面末尾就调），改异步会把默认值回填进去、把房主勾的冲掉。
 *   服务就是提供这个页面的那个进程，此刻必然就绪，同步 GET 不会卡住。
 */
'use strict';

var OPT = (function () {
  var data = {};
  try {
    var x = new XMLHttpRequest();
    x.open('GET', '/api/options', false);   // 同步，仅此一次
    x.send(null);
    if (x.status === 200) {
      var d = JSON.parse(x.responseText);
      if (d && d.data && typeof d.data === 'object') data = d.data;
    }
  } catch (e) { /* 拿不到就用空配置，不阻塞页面 */ }
  return data;
})();

/** 读一个 ns 的对象副本。没写过返回 {}。 */
function optGet(ns) {
  var v = OPT[ns];
  if (!v || typeof v !== 'object') return {};
  var out = {};
  for (var k in v) if (Object.prototype.hasOwnProperty.call(v, k)) out[k] = v[k];
  return out;
}

/** 两个值算不算"一样"：原始值直接比，对象/数组按 JSON 比内容。
 *  只用来判断"这一项有没有被改过"，不追求通用深比较。 */
function optSame(a, b) {
  if (a === b) return true;
  if (a && b && typeof a === 'object' && typeof b === 'object') {
    try { return JSON.stringify(a) === JSON.stringify(b); } catch (e) { return false; }
  }
  return false;
}

/** 合并 patch 进 ns，并异步 POST 落盘。调用方不用等回执。
 *
 * ★★【v0.83.9】只发【真的改了】的那些键 —— 修的是"整段覆盖"：
 *   旧写法把合并后的整段 `cur` 当 data 发出去，而 `cur` 是【页面加载那一刻】
 *   的快照。于是两个页面（或两台机器）同时开着时，A 改了规则 X、B 随后保存
 *   规则 Y，B 那份 POST 里带着 X 的旧值，服务端 `cur.update(patch)` 一 merge
 *   就把 A 的改动冲回去了（B3）。
 *   现在：patch 里与本地快照相同的键一律不发；服务端本来就只 merge 收到的键
 *   （paths.save_options），所以"没发"= "没有碰"。
 *   ★ 并发写同一个键仍是"后写的赢"——那是真冲突，不做仲裁（要做得上 revision）。
 */
function optSet(ns, patch) {
  var cur = OPT[ns];
  if (!cur || typeof cur !== 'object') cur = {};
  var changed = null;
  for (var k in patch) {
    if (!Object.prototype.hasOwnProperty.call(patch, k)) continue;
    if (!Object.prototype.hasOwnProperty.call(cur, k) || !optSame(cur[k], patch[k])) {
      if (!changed) changed = {};
      changed[k] = patch[k];
    }
    cur[k] = patch[k];
  }
  OPT[ns] = cur;
  if (!changed) return;          // 一个键都没变：一个字节都不用发
  try {
    fetch('/api/options', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ns: ns, data: changed })
    }).catch(function () {});
  } catch (e) {}
}

/* 安卓壳的崩溃回流：壳写不了项目目录，它的私有目录 SSH 又进不去。
   壳把异常原文放在 NB.getCrashLog()，网页这里取走 POST /api/crash，
   由 Python 服务写进 .cache/crash.log —— "壳里的事交给能写文件的那一侧"。 */
(function flushCrash() {
  try {
    var NB = (typeof NativeBridge !== 'undefined') ? NativeBridge : null;
    if (!NB || typeof NB.getCrashLog !== 'function') return;   // PC 浏览器直接跳过
    var text = NB.getCrashLog();
    if (!text) return;
    fetch('/api/crash', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: text })
    }).then(function () {
      if (typeof NB.clearCrashLog === 'function') NB.clearCrashLog();
    }).catch(function () {});   // 网络不通就留着，下次再试
  } catch (e) {}
})();

/* 诊断模式 ?test=1：右上角浮层显示壳状态，同一份数据 POST /api/crash 写文件。
   平时完全不出现，零开销；WebView 里没 console，这是远程排查的唯一窗口。 */
(function diagnostics() {
  if (!/[?&]test=1(&|$)/.test(location.search)) return;
  try {
    var NB = (typeof NativeBridge !== 'undefined') ? NativeBridge : null;
    var d = document.createElement('div');
    d.style.cssText = 'position:fixed;right:6px;top:6px;z-index:99999;background:#000e;color:#9fe8c9;'
      + 'font:12px monospace;padding:8px;border:1px solid #9fe8c9;max-width:60vw;white-space:pre-wrap';
    d.textContent = '壳诊断\nbridge=' + !!NB
      + '\nshell=' + (NB && NB.shellVersion ? NB.shellVersion() : '-')
      + '\nentry=' + (NB && NB.currentEntry ? NB.currentEntry() : '-')
      + '\nurl=' + location.href;
    document.body.appendChild(d);
    fetch('/api/crash', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '[diag] ' + d.textContent.replace(/\n/g, ' | ') })
    }).catch(function () {});
  } catch (e) {}
})();
