/* 植物斗争 —— 选植物偏好与排序（纯逻辑，不碰 DOM）
 *
 * 配置落在 .cache/options.json 的 picker 段（options.js 的 optGet/optSet）：
 *   deck   : ["聚电蓝莓", "木盾", ...]  自配卡组（顺序就是选牌时的显示顺序）
 *   deckOn : true                      选牌时是否只看自配卡组
 *   sort   : "default" | "freq"       全部牌池的排序方式（默认编号顺序）
 *   use    : { "聚电蓝莓": 12, ... }    本机使用次数
 *
 * 规则：
 *   · 自配卡组里已经不存在/本局不可用的名字直接忽略，不报错；
 *   · 自配卡组为空（或与当前可用牌没有交集）时回落到全部牌池，并给出提示；
 *   · 默认排序：按植物编号数值升序，无编号的排最后；
 *   · 常用排序：使用次数多的在前；同频时低耗种优先，再低耗命优先，最后保持原顺序。
 *   · 卡组顺序优先于排序：选了「我的卡组」就按玩家排的顺序，不再按常用重排。
 */
(function (root) {
  'use strict';

  var MAX_USE = 1000000000;

  function isName(v) { return typeof v === 'string' && v.length > 0; }

  function cleanDeck(list) {
    var out = [], seen = {};
    if (!Array.isArray(list)) return out;
    list.forEach(function (n) {
      if (isName(n) && !seen[n]) { seen[n] = true; out.push(n); }
    });
    return out;
  }

  function cleanUse(raw) {
    var out = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
    Object.keys(raw).forEach(function (k) {
      var n = Number(raw[k]);
      if (isName(k) && isFinite(n) && n > 0) {
        out[k] = Math.min(MAX_USE, Math.floor(n));
      }
    });
    return out;
  }

  function parse(raw) {
    raw = (raw && typeof raw === 'object') ? raw : {};
    return {
      deck: cleanDeck(raw.deck),
      deckOn: !!raw.deckOn,
      sort: raw.sort === 'freq' ? 'freq' : 'default',
      use: cleanUse(raw.use)
    };
  }

  function useCount(use, name) {
    if (!use || typeof use !== 'object') return 0;
    var n = Number(use[name]);
    return isFinite(n) && n > 0 ? Math.floor(n) : 0;
  }

  function noKey(p) {
    var n = parseInt(p && p.no, 10);
    return isFinite(n) ? n : 1e15;
  }

  function sortPlants(list, mode, use) {
    var arr = (list || []).slice();
    var order = {};
    arr.forEach(function (p, i) { order[p.name] = i; });
    if (mode === 'freq') {
      return arr.sort(function (a, b) {
        var ua = useCount(use, a.name), ub = useCount(use, b.name);
        if (ua !== ub) return ub - ua;
        var sa = Number(a.cost_seed) || 0, sb = Number(b.cost_seed) || 0;
        if (sa !== sb) return sa - sb;
        var ha = Number(a.cost_hp) || 0, hb = Number(b.cost_hp) || 0;
        if (ha !== hb) return ha - hb;
        return (order[a.name] - order[b.name]) || 0;
      });
    }
    return arr.sort(function (a, b) {
      var na = noKey(a), nb = noKey(b);
      if (na !== nb) return na - nb;
      return (order[a.name] - order[b.name]) || 0;
    });
  }

  function deckPlants(list, deck) {
    var by = {}, out = [], seen = {};
    (list || []).forEach(function (p) { by[p.name] = p; });
    cleanDeck(deck).forEach(function (n) {
      if (by[n] && !seen[n]) { seen[n] = true; out.push(by[n]); }
    });
    return out;
  }

  function plan(list, raw) {
    var o = parse(raw);
    var all = Array.isArray(list) ? list.slice() : [];
    var deckList = deckPlants(all, o.deck);
    if (o.deckOn && deckList.length) {
      return {
        items: deckList, deckActive: true, deckFallback: false,
        deckEmpty: false, order: 'deck', opts: o
      };
    }
    return {
      items: sortPlants(all, o.sort, o.use),
      deckActive: false,
      deckFallback: o.deckOn,
      deckEmpty: o.deck.length === 0,
      order: o.sort,
      opts: o
    };
  }

  function bumpUse(use, name) {
    var out = cleanUse(use);
    if (isName(name)) out[name] = Math.min(MAX_USE, (out[name] || 0) + 1);
    return out;
  }

  function addDeck(deck, name) {
    var out = cleanDeck(deck);
    if (isName(name) && out.indexOf(name) < 0) out.push(name);
    return out;
  }

  function removeDeck(deck, name) {
    return cleanDeck(deck).filter(function (n) { return n !== name; });
  }

  function moveDeck(deck, idx, delta) {
    var out = cleanDeck(deck);
    var j = idx + delta;
    if (idx < 0 || idx >= out.length || j < 0 || j >= out.length) return out;
    var tmp = out[idx];
    out[idx] = out[j];
    out[j] = tmp;
    return out;
  }

  function moveDeckTo(deck, from, to) {
    var out = cleanDeck(deck);
    if (from < 0 || from >= out.length) return out;
    if (to < 0) to = 0;
    if (to >= out.length) to = out.length - 1;
    if (from === to) return out;
    var item = out.splice(from, 1)[0];
    out.splice(to, 0, item);
    return out;
  }

  var api = {
    parse: parse,
    useCount: useCount,
    sortPlants: sortPlants,
    deckPlants: deckPlants,
    plan: plan,
    bumpUse: bumpUse,
    addDeck: addDeck,
    removeDeck: removeDeck,
    moveDeck: moveDeck,
    moveDeckTo: moveDeckTo
  };

  root.Picker = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);