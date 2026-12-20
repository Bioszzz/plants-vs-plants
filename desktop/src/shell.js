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
    // 初始化脚本在文档创建瞬间 DOM 可能还没 <html>；DOM 就绪后再补一次当前皮肤，
    // 保证换肤后刷新/跳转不会回到默认色。
    onReady(function () {
      try {
        if (window.__PVP_SKIN__) {
          document.documentElement.setAttribute('data-theme', window.__PVP_SKIN__);
        }
      } catch (e) {}
    });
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
    var maxBtn = null, maxed = false;
    // 参考 git-graph-writer 的窗口按钮：最大化 □，最大化后换成「还原」双框图标
    var ICON_MAX = '<svg viewBox="0 0 12 12" width="12" height="12" fill="none" aria-hidden="true"><rect x="2.2" y="2.2" width="7.6" height="7.6" rx="0.6" stroke="currentColor" stroke-width="1.1"/></svg>';
    var ICON_RESTORE = '<svg viewBox="0 0 12 12" width="12" height="12" fill="none" aria-hidden="true"><rect x="2" y="4" width="6" height="6" rx="0.5" stroke="currentColor" stroke-width="1.1"/><path d="M4.2 4 V2.2 H9.8 V7.8 H8" stroke="currentColor" stroke-width="1.1"/></svg>';

    function setMaxed(v) {
      maxed = !!v;
      if (!maxBtn) return;
      maxBtn.innerHTML = maxed ? ICON_RESTORE : ICON_MAX;
      maxBtn.title = maxed ? '还原' : '最大化';
      maxBtn.setAttribute('aria-label', maxBtn.title);
      maxBtn.classList.toggle('maxed', maxed);
    }
    window.__pvpSetMax = setMaxed;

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
          x.title = '关闭这个标签页（服务仍在后台运行，可在首页停止）';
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
          setMaxed(!maxed);
          ipc('win:max');
        });
      }

      maxBtn = document.querySelector('#wbtns button[data-a="win:max"]');
      setMaxed(maxed);
      Array.prototype.forEach.call(document.querySelectorAll('#wbtns button'), function (b) {
        b.addEventListener('click', function () {
          var a = b.getAttribute('data-a');
          if (a === 'win:max') setMaxed(!maxed);
          ipc(a);
        });
      });
      var gear = document.getElementById('gear');
      if (gear) gear.addEventListener('click', function (e) {
        e.stopPropagation();
        ipc('settings:open');
      });

      draw();
    });
  }

  // ------------------------------------------------ 首页（入口卡片 + 实例列表）
  // 壳推送全量实例状态：{instances:[{key,entry,seq,port,state,err,seats:[...]}]}
  // 对齐安卓 POC：每张入口卡下面列实例；运行中→切过去/停止，已停止/出错→重开/移除。
  function injectHome() {
    var state = { instances: [] };
    var ready = false;
    var LABELS = { webui: '客户端', host: '房主控制台', lab: '多开试玩台', codex: '植物图鉴' };
    var STATE_TEXT = { starting: '启动中…', running: '运行中', stopped: '已停止', error: '启动失败' };

    function el(tag, cls, text) {
      var x = document.createElement(tag);
      if (cls) x.className = cls;
      if (text !== undefined && text !== null) x.textContent = text;
      return x;
    }
    function mkBtn(text, cmd, cls) {
      var b = el('button', cls || '', text);
      b.type = 'button';
      b.setAttribute('data-cmd', cmd);
      return b;
    }

    window.__pvpHome = {
      render: function (s) {
        state = (s && s.instances) ? s : { instances: [] };
        if (ready) draw();
      }
    };

    function draw() {
      var byEntry = {};
      (state.instances || []).forEach(function (it) {
        if (!byEntry[it.entry]) byEntry[it.entry] = [];
        byEntry[it.entry].push(it);
      });
      ['webui', 'host', 'lab', 'codex'].forEach(function (entry) {
        var box = document.getElementById('insts-' + entry);
        if (!box) return;
        box.textContent = '';
        var list = (byEntry[entry] || []).slice().sort(function (a, b) {
          return (a.seq || 0) - (b.seq || 0);
        });
        list.forEach(function (it) {
          var row = el('div', 'inst');
          var main = el('div', 'inst-main');
          main.appendChild(el('span', 'inst-name', (LABELS[entry] || entry) + ' #' + it.seq));
          if (it.port > 0) main.appendChild(el('span', 'inst-port', '127.0.0.1:' + it.port));
          main.appendChild(el('span', 'chip ' + (it.state || ''),
            STATE_TEXT[it.state] || it.state || ''));

          var acts = el('div', 'inst-actions');
          if (it.state === 'running') {
            acts.appendChild(mkBtn('切过去', 'svc:open:' + it.key));
            acts.appendChild(mkBtn('停止', 'svc:stop:' + it.key, 'stop'));
          } else if (it.state === 'starting') {
            acts.appendChild(mkBtn('停止', 'svc:stop:' + it.key, 'stop'));
          } else if (it.state === 'stopped') {
            acts.appendChild(mkBtn('重开', 'svc:start:' + it.key));
            acts.appendChild(mkBtn('移除', 'svc:forget:' + it.key));
          } else if (it.state === 'error') {
            acts.appendChild(mkBtn('重试', 'svc:start:' + it.key));
            acts.appendChild(mkBtn('移除', 'svc:forget:' + it.key));
          }
          main.appendChild(acts);
          row.appendChild(main);

          if (it.state === 'error' && it.err) {
            var er = el('div', 'inst-err');
            er.appendChild(el('span', '', it.err));
            row.appendChild(er);
          }

          if (it.state === 'running' && it.seats && it.seats.length) {
            var seats = el('div', 'seats');
            it.seats.forEach(function (s) {
              var sr = el('div', 'seat-row');
              sr.appendChild(el('span', 'seat-name',
                '座位' + s.idx + (s.name ? ' · ' + s.name : '')));
              sr.appendChild(el('span', 'seat-port', '127.0.0.1:' + s.port));
              sr.appendChild(mkBtn('打开', 'seat:open:' + it.key + ':' + s.idx));
              seats.appendChild(sr);
            });
            row.appendChild(seats);
          }
          box.appendChild(row);
        });
      });
    }

    onReady(function () {
      ready = true;
      var grid = document.getElementById('grid');
      if (grid) {
        grid.addEventListener('click', function (e) {
          var b = e.target && e.target.closest ? e.target.closest('button[data-cmd]') : null;
          if (!b) return;
          ipc(b.getAttribute('data-cmd'));
        });
      }
      draw();
    });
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
    function clampZoom(v) {
      v = parseInt(v, 10);
      if (!isFinite(v)) v = 150;
      v = Math.round(v / 5) * 5;
      return Math.max(50, Math.min(200, v));
    }
    function applyZoomControl(v, send) {
      var range = document.getElementById('zoom-range');
      var val = document.getElementById('zoom-val');
      var p = clampZoom(v);
      if (range) range.value = String(p);
      if (val) val.textContent = p + '%';
      if (send) ipc('settings:zoom:' + p);
      return p;
    }
    onReady(function () {
      var range = document.getElementById('zoom-range');
      var zreset = document.getElementById('zoom-reset');
      var def = zreset ? clampZoom(zreset.getAttribute('data-default')) : 150;
      if (range) {
        range.addEventListener('input', function () { applyZoomControl(range.value, true); });
        range.addEventListener('change', function () { applyZoomControl(range.value, true); });
      }
      Array.prototype.forEach.call(document.querySelectorAll('[data-zoom]'), function (b) {
        b.addEventListener('click', function () {
          applyZoomControl(clampZoom(range ? range.value : 150) + parseInt(b.getAttribute('data-zoom'), 10), true);
        });
      });
      if (zreset) zreset.addEventListener('click', function () { applyZoomControl(def, true); });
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