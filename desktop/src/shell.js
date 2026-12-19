// 桌面壳注入脚本（with_initialization_script，文档创建时注入，能正常执行）。
// ★ 为什么这些逻辑不写在各自的 html 里：WebView2 用 NavigateToString（wry `with_html`）加载的页面
//   不执行内联 <script>（脚本节点在、但不跑），写在那里点了没反应。所以统一走初始化脚本。
// ★★ 但初始化脚本是在**文档创建时**跑的，那一刻 DOM 还没解析出来（getElementById 全是 null）。
//   凡是依赖 DOM 的绑定都必须等 DOMContentLoaded —— 第一版标签栏就栽在这，点标签毫无反应的根因。
//
// 三种角色，用壳传进来的标记区分：
//   __PVP_TABS__  → 窗口顶部的标签栏（tabs.html）：画标签、拖动区、− □ ×
//   __PVP_HOME__  → 入口首页（home.html）：四张卡片
//   其余 http(s) 页面 → 业务页，只打一个「我在壳里」的标记（web/lab.js 靠它不弹系统浏览器）
(function () {
  function ipc(m) {
    try { if (window.ipc && window.ipc.postMessage) window.ipc.postMessage(m); } catch (e) {}
  }

  function onReady(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  var isHttp = location.protocol === 'http:' || location.protocol === 'https:';

  if (isHttp) {
    // 业务页：不注入任何按钮（窗口按钮统一在标签栏右侧，位置才不会各页漂移）
    window.__PVP_SHELL__ = true;
    return;
  }
  if (window.__PVP_TABS__) {
    injectTabs();
  } else if (window.__PVP_HOME__) {
    injectHome();
  } else if (window.__PVP_SETTINGS__) {
    injectSettings();
  }

  // ------------------------------------------------ 标签栏
  function injectTabs() {
    var bar = null, box = null, queued = null, inited = false;

    // 壳调用：__pvpTabs.render([[id, 标题, 可关闭], ...], 当前标签 id)
    // 壳可能在 DOM 就绪前就调用（启动时立刻 render 一次），所以先存着，就绪后补画。
    window.__pvpTabs = {
      render: function (list, activeId) {
        queued = [list || [], activeId];
        if (inited) draw();
      }
    };

    function draw() {
      if (!queued || !box) return;
      var list = queued[0], activeId = queued[1];
      box.textContent = '';

      // 固定「首页」标签（同安卓 POC）：不占标签位、也关不掉；activeId=0 表示停在首页
      var hb = document.createElement('div');
      hb.className = 'homebtn' + (activeId === 0 ? ' on' : '');
      hb.textContent = '首页';
      hb.title = '回到首页（选入口）';
      hb.setAttribute('data-id', '0');
      hb.addEventListener('mousedown', function (e) {
        if (e.button !== 0) return;
        e.stopPropagation();
        ipc('tab:select:0');
      });
      box.appendChild(hb);

      list.forEach(function (it) {
        var id = it[0], title = it[1], closable = it[2];
        var el = document.createElement('div');
        el.className = 'tab' + (id === activeId ? ' on' : '');
        el.setAttribute('data-id', String(id));
        el.title = title;

        var t = document.createElement('span');
        t.className = 't';
        t.textContent = title;
        el.appendChild(t);

        if (closable) {
          var x = document.createElement('span');
          x.className = 'x';
          x.title = '关闭这个标签（同时停掉它的服务）';
          x.innerHTML = '<svg width="8" height="8" viewBox="0 0 10 10"><path d="M0 0l10 10M10 0L0 10" stroke="currentColor" stroke-width="1.5"/></svg>';
          x.addEventListener('mousedown', function (e) {
            e.stopPropagation();
            e.preventDefault();
            ipc('tab:close:' + id);
          });
          el.appendChild(x);
        }

        el.addEventListener('mousedown', function (e) {
          if (e.button !== 0) return;
          if (e.target.closest && e.target.closest('.x')) return;
          ipc('tab:select:' + id);
        });

        box.appendChild(el);
        if (id === activeId) {
          // 新标签可能滚出可视区
          try { el.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (e2) {}
        }
      });
    }

    onReady(function () {
      bar = document.getElementById('bar');
      box = document.getElementById('tabs');
      inited = true;

      // 空白处拖动窗口、双击最大化（标签和按钮上不触发）
      if (bar) {
        bar.addEventListener('mousedown', function (e) {
          if (e.button !== 0) return;
          if (e.target.closest && e.target.closest('.tab,button,.homebtn')) return;
          ipc('win:drag');
        });
        bar.addEventListener('dblclick', function (e) {
          if (e.target.closest && e.target.closest('.tab,button,.homebtn')) return;
          ipc('win:max');
        });
      }

      Array.prototype.forEach.call(document.querySelectorAll('#wbtns button'), function (b) {
        b.addEventListener('click', function () { ipc(b.getAttribute('data-a')); });
      });
      var gear = document.getElementById('gear');
      if (gear) gear.addEventListener('click', function (e) {
        e.stopPropagation();
        ipc('settings:open');
      });

      draw();
    });
  }

  // ------------------------------------------------ 首页（四张入口卡片）
  // 点一次卡片 = 新开一个独立实例（同安卓 POC），所以可能有好几个正在启动：
  // inflight 记「还没回话的启动数」，>0 时卡片压暗；每收到一次 __pvpStatus 就减一。
  function injectHome() {
    var cards = [];
    var inflight = 0;

    function paint() {
      var s = document.getElementById('status');
      if (!s) return;
      for (var i = 0; i < cards.length; i++) {
        if (inflight > 0) cards[i].classList.add('busy');
        else cards[i].classList.remove('busy');
      }
    }

    window.__pvpStatus = function (text, isErr) {
      if (inflight > 0) inflight--;
      var s = document.getElementById('status');
      if (s) {
        s.textContent = text || '';
        s.className = isErr ? 'err' : '';
      }
      paint();
    };

    function bind() {
      if (!document.querySelector('.card')) return;
      cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
      cards.forEach(function (c) {
        c.addEventListener('click', function () {
          var name = c.querySelector('h2').textContent;
          inflight++;
          paint();
          var s = document.getElementById('status');
          if (s) { s.textContent = '正在启动「' + name + '」…'; s.className = ''; }
          ipc('entry:' + c.getAttribute('data-entry'));
        });
      });
      paint();
    }

    onReady(bind);
  }

  // ------------------------------------------------ 设置弹层（覆盖内容区，不切标签）
  function injectSettings() {
    function applyTheme(t) {
      try { document.documentElement.setAttribute('data-theme', t); } catch (e) {}
      var bs = document.querySelectorAll('.theme');
      for (var i = 0; i < bs.length; i++) {
        bs[i].classList.toggle('active', bs[i].getAttribute('data-opt') === t);
      }
    }
    // 壳传入当前皮肤（初始化脚本里先设 window.__PVP_SKIN__）
    applyTheme(window.__PVP_SKIN__ || 'green');
    window.__pvpSettingsTheme = applyTheme;
    var adv = false;
    function setView(next) {
      adv = !!next;
      var m = document.getElementById('main-view');
      var a = document.getElementById('adv-view');
      var t = document.getElementById('ttl');
      var bk = document.getElementById('back');
      if (m) m.style.display = adv ? 'none' : '';
      if (a) a.style.display = adv ? '' : 'none';
      if (t) t.textContent = adv ? '高级设置' : '设置';
      if (bk) bk.style.display = adv ? '' : 'none';
      var body = document.querySelector('.body');
      if (body) body.scrollTop = 0;
    }
    window.__pvpSettingsBack = function () {
      if (adv) { setView(false); return true; }
      return false;
    };
    onReady(function () {
      Array.prototype.forEach.call(document.querySelectorAll('.theme'), function (b) {
        b.addEventListener('click', function () {
          var t = b.getAttribute('data-opt');
          applyTheme(t);
          ipc('settings:theme:' + t);
        });
      });
      Array.prototype.forEach.call(document.querySelectorAll('[data-action]'), function (b) {
        b.addEventListener('click', function () {
          var a = b.getAttribute('data-action');
          if (a === 'advanced') { setView(true); return; }
          if (a === 'back') { setView(false); return; }
          ipc('settings:' + a);
        });
      });
    });
  }
})();