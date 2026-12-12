/* 【v0.78】服务自退出 —— 四个页面共用这一份。
 *
 * 四个页面只有按钮上的 data-msg 不同，逻辑完全一样，所以不各写一段：
 * 以后要改（比如加个"正在退出"倒计时），只改这里，四页自动跟上。
 *
 * ★ 只停"本服务这一个实例"，不是杀进程。安卓 POC 里一个进程同时跑着
 *   网页版/房主/试玩台/图鉴好几个实例，杀进程会把它们一起带走。
 * ★ 服务端收到 /__exit 后延时 0.2 秒才 shutdown，先让这次响应发出去。
 */
(function () {
  var b = document.getElementById("btn-exit");
  if (!b) return;

  // 【v0.83.5】房主控制台绑 0.0.0.0，非本机的写操作要带口令（k=…）。
  //   本机打开时地址里没有 k，原样发就行，行为不变。
  function withKey(url) {
    var m = location.search.match(/[?&]k=([^&]+)/);
    if (!m) return url;
    return url + (url.indexOf("?") < 0 ? "?" : "&") + "k=" + m[1];
  }

  b.addEventListener("click", function () {
    var msg = b.getAttribute("data-msg") || "退出这个服务？";
    if (!confirm(msg)) return;
    b.disabled = true;
    b.textContent = "退出中…";
    fetch(withKey("/__exit"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      b.textContent = "已退出";
    }).catch(function () {
      b.textContent = "退出失败";
      b.disabled = false;
    });
  });
})();
