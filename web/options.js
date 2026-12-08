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

/** 合并 patch 进 ns，并异步 POST 落盘。调用方不用等回执。 */
function optSet(ns, patch) {
  var cur = OPT[ns];
  if (!cur || typeof cur !== 'object') cur = {};
  for (var k in patch) if (Object.prototype.hasOwnProperty.call(patch, k)) cur[k] = patch[k];
  OPT[ns] = cur;
  try {
    fetch('/api/options', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ns: ns, data: cur })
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
