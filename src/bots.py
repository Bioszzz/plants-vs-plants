# -*- coding: utf-8 -*-
"""
bots.py —— 电脑对手（热座版 main.py、联机服务端 netserver.py、多开试玩台共用）

两档强度：
  · 随机（RandomBotController）—— 保留 v0.77 起的随机出牌行为，不追求强度；
  · 初级（NoviceBotController）—— 会算代价、看数值、选克制目标的启发式人机。

共同约束：
  · 只走 Controller 决策口，不偷看对手当前暗牌 / 未答选择；
  · 不自己改引擎状态，不算另一套规则公式（代价一律 game.cost_of）；
  · 随机只用于「差不多的近优选项里挑一个」，且用独立派生的局部 RNG
    （种子来自 rng_seed / 回合 / 座位），不碰 game.rng，重放仍可复现；
  · 继承 SyncController：引擎下发问题后在 poll() 当场算完，不占并发等待。

★ BotController 保留为 RandomBotController 的别名：老脚本调它仍是原来的随机人机。
  新代码用 make_bot(level) 选档，默认初级。
"""
import random
from types import SimpleNamespace

from engine import SyncController
from plants_data import PLANTS, EMPTY, ATTR_NONE, named_match_any

BOT_LEVELS = (
    ("novice", "初级"),
    ("random", "随机"),
)
DEFAULT_BOT_LEVEL = "novice"


def bot_levels():
    """给界面用的等级表（深拷贝成新 dict，前端不碰模块常量）。"""
    return [{"value": v, "label": lab} for v, lab in BOT_LEVELS]


def normalize_bot_level(value):
    """脏数据 / 旧调用不传 → 默认初级；只认登记过的档位。"""
    s = str(value or "").strip().lower()
    for v, _lab in BOT_LEVELS:
        if s == v:
            return v
    return DEFAULT_BOT_LEVEL


def make_bot(level=None):
    lv = normalize_bot_level(level)
    if lv == "random":
        return RandomBotController()
    return NoviceBotController()


# ======================================================================
#  随机人机（保留旧行为）
# ======================================================================
class RandomBotController(SyncController):

    def notify(self, text):
        pass  # 电脑保持安静；想看引擎发给它的所有广播，把这行改成 print(text)

    def choose_plant(self, game, player):
        """【v0.77】随机出一株"现在出得起"的植物。"""
        ok = []
        for name in game.playable:
            spec = PLANTS.get(name)
            if spec is None:
                continue
            if player.seeds < game.cost_of(spec, player):
                continue
            if spec.cost_hp > 0 and player.hp - spec.cost_hp <= 0:
                continue
            ok.append(name)
        if not ok:
            return "种子"
        return game.rng.choice(ok)

    def choose_release(self, game, player):
        return True

    def choose_target(self, game, player, candidates, shot=0, shots=0):
        return min(candidates, key=lambda t: t.hp)

    def choose_targets(self, game, player, candidates, count):
        return sorted(candidates, key=lambda t: t.hp)[:count]

    def choose_charge(self, game, player):
        return player.seeds

    def choose_water_hp(self, game, player):
        return True

    def choose_water_def(self, game, player, water):
        return water


# 兼容旧导入：以前主入口 / 老脚本都叫 BotController，含义仍是随机人机。
BotController = RandomBotController


# ======================================================================
#  初级人机：数值评估 + 目标排序 + 关键决策口全覆盖
# ======================================================================
class NoviceBotController(SyncController):
    """初级电脑：不搜索、不读暗牌，只按公开场面与牌面数值做稳定选择。

    设计目标是「明显强于随机，但仍然是初级」：
      · 出牌：按牌面价值 / 代价挑最划算的，低种时优先攒种；
      · 目标：优先打非队友、优先能击杀 / 打穿、其次打威胁最大的；
      · 连击分配：按边际收益分给多个目标，不把子弹全堆给第一个；
      · 充能 / 水滴：留有余量，只花在防御或关键充能上；
      · 所有特殊口（刀、电、勾取、猫尾草、队友、复活、瓜分）显式作答。
    """

    # 引擎只给 wants_state=True 的控制器发 notify_state（见 Game.say_state）；
    # 不开的话 `_last_plants` 永远是空的，人机看不到对手上一回合出的牌。
    wants_state = True

    def __init__(self):
        self._cur_q = None       # 当前正在回答的 Question（给代理题找真正出手那株）
        self._last_plants = {}   # 上一回合公示的植物名：{玩家 idx: 植物名}
        self._pick_history = {}  # 自己最近出过的牌（按玩家 idx）：给连切自伤等兜底
        self._charge_plan = {}   # (回合, 玩家idx, 植物名) -> 出牌时算好的充能数

    def notify_state(self, text, state):
        """记下公开场面里各人上一回合出的植物（只读公示信息，不碰暗牌）。

        为什么需要：出牌阶段开始时本回合植物已清空、对手还没亮牌，但上一回合
        的镜像是已知的。记着它，才能避开「和对面出同名植物 → 同级免疫」，
        并估计对手下一回合大概会摆什么防御。
        """
        if not isinstance(state, dict):
            return
        seen = {}
        for d in state.get("players") or []:
            if not isinstance(d, dict):
                continue
            pl = d.get("plant")
            name = pl.get("name") if isinstance(pl, dict) else None
            # ★ 出牌阶段场面会先清空 plant=None；不能拿它覆盖上一回合已知的卡。
            if name:
                seen[d.get("idx")] = name
        if seen:
            self._last_plants.update(seen)

    def poll(self):
        # SyncController.poll 会先把 _q 清掉再调 choose_*；
        # 这里先留一份副本，choose_* 里用 _source(game, player) 找真正出手的植物。
        self._cur_q = getattr(self, "_q", None)
        try:
            return super().poll()
        finally:
            self._cur_q = None

    def notify(self, text):
        pass

    # ------------------------------------------------------------------
    #  通用工具
    # ------------------------------------------------------------------
    @staticmethod
    def _tagged(game, tag):
        if not tag:
            return None
        for p in game.players:
            if p.tag == tag:
                return p
        return None

    def _source(self, game, player):
        """找这道题真正对应的「植物持有者 + FieldPlant」。

        ★ 普通题 q.player 就是持有者；被[勾取]/[聚电]的代理题 q.player 是支配者，
          真正出手的是 own.from 那位玩家的植物 —— 目标价值必须按那株的数值算。
        """
        q = self._cur_q
        if q is not None:
            own = q.payload.get("own") or {}
            owner = self._tagged(game, own.get("from"))
            if owner is not None and owner.field is not None:
                return owner, owner.field
        return player, getattr(player, "field", None)

    def _enemies(self, game, me):
        return [p for p in game.players
                if p.alive and p is not me and not game.same_team(me, p)]

    def _others_alive(self, game, me):
        return [p for p in game.players if p.alive and p is not me]

    def _ally_value_ok(self, game, me, p):
        return p.alive and game.same_team(me, p)

    @staticmethod
    def _spec_of_field(field):
        if field is None:
            return EMPTY
        spec = getattr(field, "spec", None)
        return spec if spec is not None else EMPTY

    def _is_revivable(self, game, me):
        for p in game.players:
            if p is me or p.hp > 0 or p.death_snapshot is None:
                continue
            if p.death_snapshot.get("round", game.round) < game.round:
                return True
        return False

    # ------------------------------------------------------------------
    #  模拟：只做数值推演，绝不改真实 Game / Player / FieldPlant
    # ------------------------------------------------------------------
    def _simulate(self, atk, aspec, abao, target, target_field, shots,
                  att_flash=False):
        """近似推演 shots 发命中打在 target 身上的结果。

        返回 {"damage": 半命数, "kills": 0/1, "steal": 夺种数, "broke": bool,
              "pen": 打穿防御的富余削防}。
        只覆盖引擎命中链里对选目标最重要的几步：免疫、超防、穿透/绕过、
        噬魂门槛、不破防、普通削防。特殊钩子不逐条复刻（初级不做全量搜索）。
        """
        out = {"damage": 0, "kills": 0, "steal": 0, "broke": False, "pen": 0}
        if shots <= 0 or target is None or not getattr(target, "alive", True):
            return out
        dspec = self._spec_of_field(target_field)
        if target_field is None or dspec is EMPTY:
            # 无植物 = 直接裸打
            dspec = SimpleNamespace(
                name="", no="", defense=SimpleNamespace(
                    tags=(), immune_attrs=(), immune_plants=(), insulate=False,
                    fang=0),
                attack=SimpleNamespace(bao=0))
            dfang, daux, dinert, dfield = 0, 0, True, None
        else:
            dfield = target_field
            dinert = bool(getattr(dfield, "inert", False)
                          or getattr(dfield, "cut_gone", False))
            dfang = 0 if dinert else int(getattr(dfield, "fang", 0) or 0)
            daux = 0 if dinert else int(getattr(dfield, "fang_aux", 0) or 0)
        ddef = dspec.defense
        hp = int(getattr(target, "hp", 0) or 0)
        seeds = int(getattr(target, "seeds", 0) or 0)
        super_def = int(getattr(target, "super_def", 0) or 0)

        # ① 植物免疫 / 同级免疫 / 属性免疫 / 绝缘
        if not dinert and aspec.name and aspec.name in getattr(
                ddef, "immune_plants", ()):
            return out
        dempty = dfield is None or bool(getattr(dfield, "cut_gone", False)) \
            or dspec is EMPTY
        if aspec.name and aspec.name == dspec.name and not dempty:
            return out
        if not dinert and getattr(atk, "attr", ATTR_NONE) in getattr(
                ddef, "immune_attrs", ()):
            return out
        if (not dinert and getattr(ddef, "insulate", False)
                and getattr(atk, "electric", False)):
            return out
        # ② 超防闸门（在削防之前；普通攻击只有显式无视超防 / 闪电一击才绕得过）
        if super_def > 0 and not (getattr(atk, "super_pierce", False) or att_flash):
            return out

        # ③ 绕过防御：穿透 / 无视标签 / 特殊克制
        bypass = bool(getattr(atk, "pierce", False))
        if not bypass and not dinert:
            tags = getattr(ddef, "tags", ())
            ignored = atk.ignored_tags() if hasattr(atk, "ignored_tags") else ()
            if set(tags) & set(ignored):
                bypass = True
            elif dspec.name in getattr(atk, "ignore_plants", ()):
                bypass = True
        is_devour = bool(getattr(atk, "is_devour", False)
                         or getattr(atk, "devour", 0)
                         or getattr(atk, "devour_full", False))
        eff_fang = 0 if dinert else max(0, dfang - daux)

        # ④ 噬魂：暴当门槛、不削防、伤恒定/全吞
        if is_devour:
            if not bypass and int(getattr(atk, "bao", 0)) <= eff_fang:
                return out
            for _ in range(shots):
                if hp <= 0:
                    break
                if getattr(atk, "devour_full", False):
                    bite = hp
                    out["steal"] += seeds
                    seeds = 0
                else:
                    bite = int(getattr(atk, "damage", 1) or 1)
                    take = int(seeds * float(getattr(atk, "devour", 0) or 0))
                    out["steal"] += take
                    seeds -= take
                take_hp = min(hp, bite)
                hp -= take_hp
                out["damage"] += take_hp
            out["broke"] = out["damage"] > 0
            out["kills"] = 1 if hp <= 0 else 0
            return out

        # ⑤ 绕过 / 穿透：每一发直接落人
        if bypass:
            for _ in range(shots):
                if hp <= 0:
                    break
                bite = int(getattr(atk, "damage", 1) or 1)
                take_hp = min(hp, bite)
                hp -= take_hp
                out["damage"] += take_hp
            out["broke"] = out["damage"] > 0
            out["kills"] = 1 if hp <= 0 else 0
            return out

        # ⑥ [不破防]（163 火西瓜）：暴当门槛、成立直接伤、不削防
        if bool(getattr(aspec, "no_break", False)):
            if int(getattr(atk, "bao", 0)) > eff_fang:
                for _ in range(shots):
                    if hp <= 0:
                        break
                    bite = int(getattr(atk, "damage", 1) or 1)
                    take_hp = min(hp, bite)
                    hp -= take_hp
                    out["damage"] += take_hp
                out["broke"] = out["damage"] > 0
            out["kills"] = 1 if hp <= 0 else 0
            return out

        # ⑦ 普通削防 / 破防：每发先减 fang，fang < 0 才落人
        fang = dfang
        total_cut = 0
        for _ in range(shots):
            if hp <= 0:
                break
            cut = int(abao)
            fang -= cut
            total_cut += cut
            if fang < 0:
                out["broke"] = True
                bite = int(getattr(atk, "damage", 1) or 1)
                take_hp = min(hp, bite)
                hp -= take_hp
                out["damage"] += take_hp
        out["kills"] = 1 if hp <= 0 else 0
        out["pen"] = max(0, total_cut - dfang)
        return out

    def _fake_target_fields(self, spec=None):
        """评估用假人：默认是「1 条命、防 1」的平均靶；传入 spec 则用该株防御。"""
        if spec is None:
            d = SimpleNamespace(
                name="", no="",
                defense=SimpleNamespace(tags=(), immune_attrs=(), immune_plants=(),
                                        insulate=False, fang=1),
                attack=SimpleNamespace(bao=0, lian=1, san=0, damage=2,
                                       attr=ATTR_NONE, pierce=False,
                                       super_pierce=False, is_devour=False,
                                       devour=0, devour_full=False,
                                       splash=0, flash=False, electric=False),
                group_all=False, named_hit=(), named_void=(), no_break=False,
                knife=False, destroy_all=False, revive_one=False, heal=0,
                seed_gain=0, water_gain=0, fire_gain=0, super_def=0,
                immune_turns=0, aux_def_gain=0, link_friend=False, link_gate=False,
                charge=False, charge_tag=None, charge_bao=None,
                threshold_charge=None, feedback_value=0, fishy_gain=0,
                mult_gain=0, seed_on_damage=False, absorb_targets=(),)
            fang = 1
        else:
            d = spec
            fang = max(0, int(spec.defense.fang))
        f = SimpleNamespace(spec=d, fang=fang, fang_aux=0, inert=False,
                            cut_gone=False, bao=getattr(d.attack, "bao", 0),
                            player=None)
        p = SimpleNamespace(hp=2, seeds=2, super_def=0, alive=True)
        return p, f

    @staticmethod
    def _has_offense(spec):
        a = spec.attack
        return (getattr(a, "attr", ATTR_NONE) != ATTR_NONE
                or getattr(a, "pierce", False)
                or getattr(a, "is_devour", False)
                or getattr(a, "devour", 0)
                or getattr(a, "devour_full", False))

    def _named_allows(self, att_spec, def_spec):
        """群攻点名卡（玉米 / 火龙果）能不能直接打到这株防御。"""
        if getattr(att_spec, "group_all", False):
            nh = getattr(att_spec, "named_hit", ()) or ()
            if nh and def_spec is not None and getattr(def_spec, "name", ""):
                return named_match_any(nh, def_spec)
        return True

    def _named_voids(self, att_spec, def_spec):
        nv = getattr(att_spec, "named_void", ()) or ()
        return bool(nv and def_spec is not None
                    and getattr(def_spec, "name", "")
                    and named_match_any(nv, def_spec))

    @staticmethod
    def _charge_stats(game, spec, spent):
        """充 spent 颗后这株的 (防御, 暴击, 是否带闪电一击)。

        不复制规则公式：分段阈值直接问引擎；普通充能按植物自己的 charge_bao
        换算（和 _do_charge 同口径）。
        """
        spent = max(0, int(spent or 0))
        if not getattr(spec, "charge", False):
            return (max(0, int(spec.defense.fang)),
                    int(spec.attack.bao),
                    bool(getattr(spec.attack, "flash", False)))
        if getattr(spec, "threshold_charge", None) is not None:
            fang, bao, flash = game._threshold_charge_effect(spec, spent)
            return int(fang), int(bao), bool(flash)
        fang = spent
        bao = int(spec.attack.bao)
        if getattr(spec, "charge_bao", None) is not None:
            bao += spent + int(spec.charge_bao)
        return fang, bao, bool(getattr(spec.attack, "flash", False))

    def _max_eff_charge(self, game, spec, budget):
        """对手最多会充多少（按效果最大化，而不是故意充成偶数/6 浪费）。"""
        budget = max(0, int(budget or 0))
        if not getattr(spec, "charge", False) or budget <= 0:
            return 0
        if getattr(spec, "threshold_charge", None) is not None:
            t = spec.threshold_charge
            hi = int(t.get("hi", 5))
            odd_from = int(t.get("odd_from", 7))
            if budget <= hi:
                return budget
            if budget <= hi + 1 and budget < odd_from:
                return hi            # X=6 按 5 算，不如只花 5
            if budget >= odd_from:
                return budget if budget % 2 == 1 else max(odd_from, budget - 1)
            return hi
        return budget

    def _foe_neutralizes(self, foe_spec, my_spec):
        """对手这张牌会不会先把我的植物弄成[空]（不让我出手 / 防御归零）。"""
        if foe_spec is None or my_spec is None:
            return False
        if self._named_voids(foe_spec, my_spec):
            return True
        if getattr(foe_spec, "destroy_all", False):
            return True
        return my_spec.name in (getattr(foe_spec, "absorb_targets", ()) or ())

    def _sim_attack(self, att_spec, def_spec, def_fang=None, att_charge=0,
                    def_charge=0, game=None):
        """att_spec 打 def_spec 的近似结果（不读暗牌，只看牌面 + 充能数）。"""
        zero = {"damage": 0, "kills": 0, "steal": 0, "broke": False,
                "pen": 0, "void": False}
        if att_spec is None or def_spec is None:
            return zero
        zero["void"] = self._named_voids(att_spec, def_spec)
        if not self._has_offense(att_spec):
            return zero
        if not self._named_allows(att_spec, def_spec):
            return zero
        target, tfield = self._fake_target_fields(def_spec)
        # 超防：猫尾草/闪电草等释放后自带，非闪击/无视超防的普通攻击整下作废。
        target.super_def = 1 if getattr(def_spec, "super_def", 0) else 0
        a = att_spec.attack
        shots = max(1, int(getattr(a, "lian", 1) or 1))
        abao = int(getattr(a, "bao", 0))
        aflash = bool(getattr(a, "flash", False))
        if game is not None and getattr(att_spec, "charge", False):
            _af, abao, aflash = self._charge_stats(game, att_spec, att_charge)
        if def_fang is None and game is not None \
                and getattr(def_spec, "charge", False):
            dfang, _db, _dfl = self._charge_stats(game, def_spec, def_charge)
            tfield.fang = dfang
        elif def_fang is not None:
            tfield.fang = int(def_fang)
        return self._simulate(a, att_spec, abao, target, tfield, shots,
                              att_flash=aflash)

    def _likely_foe_groups(self, game, me, max_prior=None):
        """估计每个敌人下一回合可能摆出的防御/攻击（只用公开信息）。

        返回 [(enemy, [(PlantSpec, 权重, 对手充能数), ...]), ...]。
        · 对手当前种子数下所有合法牌都进先验，上回合实际出过的牌占 0.45 权重；
        · 充能植物按「对手把剩余种子尽量充进去」估计——否则 30 种子局里的
          聚电蓝莓会被当成暴0防5，人机会以为随便一张牌都安全。
        """
        groups = []
        for e in self._enemies(game, me):
            if not e.alive:
                continue
            aff = {}
            for name in game.playable:
                s = PLANTS.get(name)
                if s is None:
                    continue
                if s.cost_seed > e.seeds:
                    continue
                if s.cost_hp > 0 and e.hp - s.cost_hp <= 0:
                    continue
                aff[s.name] = s
            if not aff:
                seed = PLANTS.get("种子")
                if seed is not None:
                    aff[seed.name] = seed
            if not aff:
                continue
            arr = sorted(aff.values(), key=lambda s: (s.cost_seed, s.name))
            if max_prior and len(arr) > max_prior:
                k = len(arr) - 1
                arr = [arr[round(i * k / (max_prior - 1))]
                       for i in range(max_prior)]
            last = self._last_plants.get(e.idx)
            last = last if last in aff else None
            last_w = 0.45 if last else 0.0
            # 先按「威胁度」给基础权重：有余种可充的充能株（尤其能闪电一击的
            # 聚电蓝莓）和贵牌更可能被对手拿来当回合核心，不能和白菜/小菠萝
            # 等概率对待——否则 1 张能秒人的牌权重只有 2%，人机会当成不存在。
            rows = []
            for s in arr:
                budget = max(0, int(e.seeds) - int(s.cost_seed))
                opp_charge = self._max_eff_charge(game, s, budget) \
                    if getattr(s, "charge", False) else 0
                raw = 1.0 + 0.22 * min(30, opp_charge) \
                    + 0.03 * min(30, int(s.cost_seed))
                if getattr(s, "charge", False):
                    _f, _b, opp_flash = self._charge_stats(
                        game, s, opp_charge)
                    # 带闪电一击的无视超防：猫尾草/闪电草这类超防墙在它面前
                    # 会被直接绕过（蓝莓还能先把闪电草/猫尾草吸走），必须重点防。
                    if opp_flash:
                        raw += 12.0
                elif getattr(s.attack, "super_pierce", False) \
                        or getattr(s.attack, "flash", False):
                    raw += 1.5
                rows.append((s, opp_charge, raw))
            raw_sum = sum(r[2] for r in rows) or 1.0
            w = {s.name: (1.0 - last_w) * raw / raw_sum
                 for s, _oc, raw in rows}
            if last:
                w[last] = w.get(last, 0.0) + last_w
            prior = []
            for s, opp_charge, _raw in rows:
                wt = w.get(s.name, 0.0)
                if wt <= 0:
                    continue
                prior.append((s, wt, opp_charge))
            groups.append((e, prior))
        return groups

    # ------------------------------------------------------------------
    #  价值评估
    # ------------------------------------------------------------------
    def _threat(self, game, p, me):
        """某位玩家的威胁值：血、种、资源、当前植物综合看。越强越该优先处理。"""
        if p is None or not p.alive:
            return 0.0
        if p is me:
            return -100.0
        ally = game.same_team(me, p)
        sc = p.hp * 2.4 + p.seeds * 0.65 + p.water * 1.0 + p.fire * 0.4 \
            + p.super_def * 2.0
        f = p.field
        spec = self._spec_of_field(f)
        if spec is not EMPTY and not getattr(f, "inert", False) \
                and not getattr(f, "cut_gone", False):
            a, d = spec.attack, spec.defense
            sc += min(16, max(0, f.fang)) * 0.28
            if a.attr != ATTR_NONE:
                sc += min(8.0, a.bao * 0.38 + max(0, a.lian - 1) * 0.55
                          + (a.san or 0) * 0.5)
            if spec.heal or spec.seed_gain or spec.water_gain:
                sc += 0.8
            if spec.knife or spec.destroy_all or spec.revive_one:
                sc += 3.5
            if spec.link_friend or spec.link_gate:
                sc += 1.5
            if spec.charge:
                sc += 1.2
            if spec.super_def:
                sc += 1.5
            if spec.feedback_value:
                sc += 0.5
        return -25.0 - sc if ally else sc

    def _spec_value(self, spec, game, me, player=None, budget_after=0,
                    groups=None, charge_spent=0, meta=None):
        """把一张牌折成「本回合收益」分数（不含出牌耗种）。

        ★ 2026-12-20 第三次修（用户实测反馈后）：
          1) 充能不是「白送的潜力」：聚电蓝莓等充能株按真正充 X 颗后的
             暴/防/闪电一击来算，也要扣回种子机会成本；对手的充能株同样按
             「会把余种充进去」估威胁（30 种子局的聚电蓝莓不再是暴0防5）；
          2) 对手能【聚电/废除/毁灭】我的候选时（如蓝莓收走猫尾草/闪电草），
             我的植物先成[空]——防御归零、这一回合也打不出去，不能当没发生；
          3) 打穿防御的富余削防、以及「把对手植物废掉/毁掉」本身都算价值，
             避免垃圾时间只挑评分饱和的白菜/小菠萝。
        """
        if spec is EMPTY:
            if meta is not None:
                meta.update(safe_prob=0.0, kill_prob=0.0)
            return -99.0
        enemies = self._enemies(game, me)
        if groups is None:
            groups = self._likely_foe_groups(game, me)
        a, d = spec.attack, spec.defense
        my_hp = max(1, int(getattr(player, "hp", 2) or 2))
        charge_spent = max(0, int(charge_spent or 0))
        if not getattr(spec, "charge", False):
            charge_spent = 0

        # ---- 输出：对每个敌人的所有可负担牌做分布，算击杀概率 / 预期伤害
        kill_ps = []
        dmg_exps = []
        pen_exps = []
        counter_ps = []
        for enemy, prior in groups:
            ehp = max(1, int(getattr(enemy, "hp", 2) or 2))
            kp = 0.0
            de = 0.0
            pe = 0.0
            cp = 0.0
            for dspec, wt, opp_charge in prior:
                if self._foe_neutralizes(dspec, spec):
                    # 对手先把我们弄成[空]：这一回合打不出去；但对手的出牌
                    # 若被我们的点名废除/毁灭反过来克制，则我们也不挨打。
                    if self._foe_neutralizes(spec, dspec):
                        cp += wt
                    continue
                if self._foe_neutralizes(spec, dspec):
                    cp += wt
                    # 我们把它弄成[空]后它的植物不再出手，也打不出伤害。
                    # 但它原本的防御仍可能挡住我们的其他效果（点名除外）。
                sim = self._sim_attack(spec, dspec, att_charge=charge_spent,
                                       def_charge=opp_charge, game=game)
                dmg = float(sim.get("damage", 0) or 0)
                if dmg >= ehp:
                    kp += wt
                val = min(dmg, ehp)
                if sim.get("void"):
                    val += 0.8
                val += 0.25 * min(8.0, float(sim.get("pen", 0) or 0))
                de += wt * val
                pe += wt * float(sim.get("pen", 0) or 0)
            kill_ps.append(min(1.0, kp))
            dmg_exps.append(de)
            pen_exps.append(pe)
            counter_ps.append(min(1.0, cp))
        if kill_ps:
            if spec.group_all:
                kill_prob = min(1.0, sum(kill_ps))
                exp_dmg = sum(dmg_exps)
                exp_pen = sum(pen_exps)
                counter_p = min(1.0, sum(counter_ps))
            else:
                kill_prob = max(kill_ps)
                exp_dmg = max(dmg_exps)
                exp_pen = max(pen_exps)
                counter_p = max(counter_ps)
        else:
            kill_prob = exp_dmg = exp_pen = counter_p = 0.0

        # ---- 生存：每个敌人按自己的出牌分布打我，估算被打死概率
        safe_prob = 1.0
        inc_exp = 0.0
        for _enemy, prior in groups:
            die_p = 0.0
            hurt_p = 0.0
            for dspec, wt, opp_charge in prior:
                if self._foe_neutralizes(spec, dspec):
                    continue        # 我们的牌先把它弄成[空]，它打不出来
                if self._foe_neutralizes(dspec, spec):
                    # 它先把我们弄成[空]：防御归零（我们的充能防也救不了）
                    sim = self._sim_attack(dspec, spec, def_fang=0,
                                           att_charge=opp_charge,
                                           def_charge=0, game=game)
                else:
                    sim = self._sim_attack(dspec, spec, att_charge=opp_charge,
                                           def_charge=charge_spent, game=game)
                dmg = float(sim.get("damage", 0) or 0)
                if sim.get("void"):
                    dmg += 1.0
                inc_exp += wt * min(my_hp, dmg)
                if dmg >= my_hp:
                    die_p += wt
                elif dmg > 0:
                    hurt_p += wt
            # 掉半条命不立刻死，但下一回合更容易被收掉，折一部分风险
            die_p = min(1.0, die_p + hurt_p * 0.30)
            safe_prob *= max(0.0, 1.0 - die_p)

        # ---- 综合：命 > 击杀/反制 > 节奏；大血量/高暴不再被 2 点血封顶吃掉
        v = 4.2 * safe_prob
        v += 2.0 * kill_prob
        v += 0.7 * kill_prob * safe_prob
        v += 0.18 * exp_dmg
        v += 0.30 * min(10.0, exp_pen)
        v += 0.85 * counter_p
        v -= 0.18 * min(my_hp, inc_exp)
        if charge_spent:
            # 充能花掉的种子不是白给的（留种也有价值），但低于「保命/击杀」收益。
            v -= 0.085 * charge_spent

        # ---- 机制收益（按实际局面给，不按词条长度白送）
        if spec.knife:
            v += 0.25
        if spec.destroy_all:
            v += 0.8 * safe_prob + 0.3 * max(1, len(enemies))
        if spec.heal:
            missing = max(0, 2 - my_hp)
            if missing:
                v += min(missing, spec.heal) * 0.55
            elif my_hp <= 2:
                v += 0.1
        if spec.revive_one and player is not None:
            v += 0.25 if self._is_revivable(game, player) else 0.05
        if spec.seed_gain:
            v += spec.seed_gain * 0.75 * max(0.0, safe_prob)
            # ★ 2026-12-20 防「零种龟缩」：手里只剩 0~1 颗种子时，木盾/地盾的
            #   safe_prob≈1 会白拿 4.2 分，把「种子」压得永远出不了场——对手
            #   只要一直攒种，人机就永远举盾到死。低种时先破局攒种，再谈防守；
            #   同时也让两个低种人机在镜像局里不至于卡死在「种子↔草莓」互免。
            if player is not None and int(getattr(player, "seeds", 0) or 0) <= 1:
                v += 1.8
        if spec.water_gain:
            v += spec.water_gain * 0.2
        if spec.fire_gain:
            # 这些可玩株的 fire_gain 都是「给其余每个人 +N 火种」——纯副作用
            v -= 0.22 * spec.fire_gain * max(1, len(enemies))
        if spec.super_def:
            v += spec.super_def * 0.15
        if spec.immune_turns:
            v += spec.immune_turns * 0.15
        if spec.aux_def_gain:
            v += spec.aux_def_gain * 0.08
        if spec.link_friend or spec.link_gate:
            v += 0.15
        if spec.charge and getattr(spec, "charge_tag", None):
            # 人参果这类延迟埋雷既拖节奏又容易把自己/队友炸进去，初级不主动碰
            v -= 1.4
        # 点名解牌（玉米等）：对面上回合真出过名单内植物、且我们能干净处理
        # （废除它/它没攻击/它打不死我们）时给解牌奖励——否则这类牌会被
        # 高防通用牌一直压着，实战看起来像「不敢用玉米」。
        nh = getattr(spec, "named_hit", ()) or ()
        nv = getattr(spec, "named_void", ()) or ()
        if nh or nv:
            matches = 0
            for enemy, _prior in groups:
                ls = PLANTS.get(self._last_plants.get(enemy.idx))
                if ls is None:
                    continue
                targeted = bool(
                    self._named_voids(spec, ls)
                    or (nh and named_match_any(nh, ls)))
                if not targeted:
                    continue
                if self._foe_neutralizes(spec, ls) \
                        or not self._has_offense(ls):
                    matches += 1
                    continue
                opp_c = 0
                if getattr(ls, "charge", False):
                    opp_c = self._max_eff_charge(
                        game, ls, max(0, int(enemy.seeds) - int(ls.cost_seed)))
                back = self._sim_attack(ls, spec, att_charge=opp_c, game=game)
                if not back.get("kills"):
                    matches += 1
            if matches:
                v += min(5.5, 4.0 * matches)
        if spec.fishy_gain or spec.mult_gain:
            if enemies:
                v += (spec.fishy_gain + spec.mult_gain) * 0.25
        if spec.feedback_value:
            v += 0.15
        # ---- 代价 / 副作用
        if spec.cost_hp:
            v -= spec.cost_hp * 0.35
            if player is not None and my_hp - spec.cost_hp <= 1:
                v -= 0.8
        if spec.self_wound_hp:
            v -= spec.self_wound_hp * 0.7
            if player is not None and my_hp - spec.self_wound_hp <= 1:
                v -= 0.9
        if spec.weak_blood:
            v -= 0.3
        if meta is not None:
            meta.update(safe_prob=safe_prob, kill_prob=kill_prob,
                        exp_pen=exp_pen)
        return v

    def _target_score(self, game, me, afield, target, shots=1, atk=None):
        """打 target 这么多发的价值（含击杀、打穿、夺种、威胁权重）。"""
        if target is None or target is me or not target.alive or afield is None:
            return -1e9
        spec = afield.spec
        attack = atk if atk is not None else spec.attack
        sim = self._simulate(attack, spec, afield.bao, target, target.field, shots)
        threat = max(0.0, self._threat(game, target, me))
        val = sim["damage"] * 2.4 + sim["steal"] * 1.0
        if sim["broke"]:
            val += 0.8
        if sim["kills"]:
            val += 3.0 + threat * 0.35
        if spec.seed_on_damage:
            val += min(shots, sim["damage"]) * 0.8
        if spec.attack.heal_on_kill and sim["kills"]:
            val += spec.attack.heal_on_kill * 1.4
        if game.same_team(me, target):
            return -100.0 - val
        return val

    def _remove_value(self, game, me, target):
        """刀叶切掉 target 这株植物的价值（含对方威胁）。"""
        if target is None or not target.alive or target is me:
            return -1e9
        f = target.field
        spec = self._spec_of_field(f)
        if spec is EMPTY or getattr(f, "cut_gone", False):
            return -50.0
        v = 2.5 + max(0.0, self._threat(game, target, me))
        # 注意这里只看牌面价值，不把“当对手”的负号带进来
        v += max(0.0, self._spec_value(spec, game, me, None, 0))
        if game.same_team(me, target):
            return -100.0 - v
        return v

    def _local_rng(self, game, player, salt=0):
        """独立派生的局部随机（不碰 game.rng）。同种子/回合/座位必得同一结果。"""
        mix = (int(game.rng_seed or 0) * 1000003
               + int(game.round) * 97 + int(player.idx) * 13
               + int(player.seeds) * 7 + int(salt) * 31) & 0x7fffffff
        return random.Random(mix)

    def _weighted_pick(self, rnd, items_weights):
        total = sum(w for _x, w in items_weights)
        if total <= 0:
            return items_weights[0][0]
        pick = rnd.random() * total
        acc = 0.0
        for x, w in items_weights:
            acc += w
            if pick <= acc:
                return x
        return items_weights[-1][0]

    def _charge_spends(self, game, spec, budget):
        """候选充能数：普通充能逐颗试（大预算只补一个全充）；分段阈值跳过偶数档。"""
        budget = max(0, int(budget or 0))
        if not getattr(spec, "charge", False) or budget <= 0:
            return [0]
        if getattr(spec, "threshold_charge", None) is not None:
            vals = {0}
            for x in range(0, min(budget, 5) + 1):
                vals.add(x)
            if budget >= 7:
                for x in range(7, min(budget, 41) + 1, 2):
                    vals.add(x)
                odd = budget if budget % 2 else budget - 1
                if odd >= 7:
                    vals.add(odd)
            return sorted(vals)
        vals = set(range(0, min(budget, 30) + 1))
        if budget > 30:
            vals.add(budget)
        return sorted(vals)

    def _best_charge_spend(self, game, player, spec, budget, groups,
                           meta=None):
        """对一张充能牌找本回合最划算的充能数，返回 (spent, 评分)。"""
        budget = max(0, int(budget or 0))
        best_x, best_v, best_m = 0, None, None
        for x in self._charge_spends(game, spec, budget):
            m = {}
            v = self._spec_value(spec, game, player, player=player,
                                 budget_after=budget - x, groups=groups,
                                 charge_spent=x, meta=m)
            if best_v is None or v > best_v + 1e-9:
                best_x, best_v, best_m = x, v, m
        if meta is not None and best_m:
            meta.update(best_m)
        return best_x, (0.0 if best_v is None else best_v)

    # ------------------------------------------------------------------
    #  出牌 / 释放
    # ------------------------------------------------------------------
    def choose_plant(self, game, player):
        hist = self._pick_history.setdefault(player.idx, [])

        def done(name):
            hist.append(name)
            del hist[:-5]
            return name

        legal = []
        for order_i, name in enumerate(game.playable):
            spec = PLANTS.get(name)
            if spec is None:
                continue
            cost = game.cost_of(spec, player)
            if player.seeds < cost:
                continue
            if spec.cost_hp > 0 and player.hp - spec.cost_hp <= 0:
                continue
            # 自伤牌会直接把自己扣死，不选（释放阶段还有一道保险）
            if spec.self_wound_hp and player.hp - spec.self_wound_hp <= 0:
                continue
            legal.append((name, spec, cost, order_i))
        if not legal:
            return done("种子")

        names = [x[0] for x in legal]
        enemies = self._enemies(game, player)
        groups = self._likely_foe_groups(game, player)
        # 对手上回合出过的同名卡：本回合再出会吃「同级免疫」，适当扣分
        opp_last = {self._last_plants.get(e.idx) for e in enemies}
        opp_last.discard(None)
        my_last = self._last_plants.get(player.idx)
        # 小刀叶/大刀叶：同一玩家连出第三次会自扣半条命；最近两张都是刀就躲开
        knife_names = {n for n in game.playable
                       if getattr(PLANTS.get(n), "knife", False)}
        recent_knives = sum(1 for n in hist[-2:] if n in knife_names)
        scored = []
        charge_plans = {}
        for name, spec, cost, order_i in legal:
            budget_after = max(0, player.seeds - cost)
            meta = {}
            if getattr(spec, "charge", False):
                spent, gross = self._best_charge_spend(
                    game, player, spec, budget_after, groups, meta=meta)
                charge_plans[name] = spent
            else:
                gross = self._spec_value(spec, game, player, player=player,
                                         budget_after=budget_after,
                                         groups=groups, meta=meta)
            score = gross - cost * 0.12
            # 「同名会吃同级免疫」只对会出手的牌成立；种子/木盾/地盾/仙桃这类
            # 不攻击的功能牌，对面也出它并不会让效果互相抵消——尤其别因为
            # 对手上回合出了「种子」就扣「种子」的分，那会把零种人机彻底焊死。
            if name in opp_last and self._has_offense(spec):
                score -= 0.9
            # 别每回合复读同一张（种子 / 木盾这种基础牌除外），逼自己按局面换招
            if name == my_last and name not in ("种子", "木盾"):
                score -= 0.45
            if spec.cost_hp > 0 and player.hp - spec.cost_hp <= 1:
                score -= 0.45
            if spec.knife and recent_knives >= 2:
                score -= 3.0
            # 低种/余种仅 0~1 时把全部身家押在一张大牌上（如 9 种闪电草）：
            # 下回合只能出 0 费牌，等于把节奏交回去。当前每颗种的线性扣分
            # 0.12 太轻，单列一笔「清空种子库」的流动性惩罚。
            total_spent = int(cost) + int(charge_plans.get(name, 0) or 0)
            if total_spent >= 6 and int(player.seeds) - total_spent <= 1:
                score -= 1.6
                meta["all_in"] = True
            scored.append((score, name, order_i, meta))
        if not scored:
            return done("种子" if "种子" in names else legal[0][0])
        scored.sort(key=lambda x: (-x[0], x[2]))
        # 只在近优选项里随机挑：差距拉得太开的牌不选；如果分差大且
        # 安全性明显不如第一名（例如会被聚电蓝莓吸走成空的超防墙），
        # 也不塞进随机池——随机是用来破镜像/换招的，不是拿命抖机灵。
        top = scored[0][0]
        top_safe = scored[0][3].get("safe_prob", 1.0)
        near = []
        for item in scored[:4]:
            s, n, i, m = item
            if m.get("all_in"):
                continue        # 清空种子库的牌不进随机池：别为了换招把余种抖没
            if top - s > 1.2:
                continue
            if top - s <= 0.5 or m.get("safe_prob", 1.0) >= top_safe - 0.06:
                near.append(item)
        if not near:
            near = [scored[0]]
        if len(near) == 1:
            picked = near[0][1]
        else:
            # ★ 独立派生 RNG：不消耗 game.rng，固定种子重放时结果完全一致
            rnd = self._local_rng(game, player, salt=2)
            weights = [max(0.25, 1.0 - (top - s) / 0.8)
                       for s, _n, _i, _m in near]
            picked = self._weighted_pick(rnd, list(zip(
                [n for _s, n, _i, _m in near], weights)))
        if picked in charge_plans:
            self._charge_plan[(int(game.round), int(player.idx), picked)] = \
                int(charge_plans[picked])
        return done(picked)

    def choose_release(self, game, player):
        f = player.field
        spec = self._spec_of_field(f)
        # 自伤牌如果释放会直接把自己扣死，就不释放（属性归零但保命）
        if spec is not EMPTY and spec.self_wound_hp:
            if player.hp <= spec.self_wound_hp:
                return False
        return True

    # ------------------------------------------------------------------
    #  充能 / 水滴
    # ------------------------------------------------------------------
    def _charge_budget(self, player):
        q = self._cur_q
        if q is not None:
            own = q.payload.get("own") or {}
            if own.get("seeds") is not None:
                try:
                    return max(0, int(own["seeds"]))
                except (TypeError, ValueError):
                    pass
        return max(0, int(player.seeds or 0))

    def choose_charge(self, game, player):
        owner, f = self._source(game, player)
        me = owner if owner is not None else player
        spec = self._spec_of_field(f)
        budget = self._charge_budget(player)
        if budget <= 0 or spec is EMPTY or not getattr(spec, "charge", False):
            return 0
        # 出牌时已经把「这张牌充多少最划算」算好（和选牌时的防御/击杀预测同源），
        # 这里直接兑现；直接调用 choose_charge 的测试/旧路径再现场算一次。
        key = (int(game.round), int(me.idx), spec.name)
        plan = self._charge_plan.get(key)
        if plan is not None:
            return max(0, min(budget, int(plan)))
        groups = self._likely_foe_groups(game, me)
        spent, _v = self._best_charge_spend(game, me, spec, budget, groups)
        return max(0, min(budget, int(spent)))

    def choose_water_hp(self, game, player):
        # 水滴换半条命：只要付得起就抵（生命比 1 点水更硬）
        return player.water > 0

    def _max_affordable_attack(self, game, p):
        best = 0.0
        for name in game.playable:
            spec = PLANTS.get(name)
            if spec is None:
                continue
            a = spec.attack
            if a.attr == ATTR_NONE and not getattr(a, "pierce", False) \
                    and not getattr(a, "is_devour", False):
                continue
            if spec.cost_hp and p.hp <= spec.cost_hp:
                continue
            cost = game.cost_of(spec, p)
            if cost > p.seeds:
                continue
            power = max(a.bao, 1 if a.attr != ATTR_NONE else 0) \
                + min(3, max(0, a.lian - 1)) * 0.35
            if a.pierce or getattr(a, "super_pierce", False):
                power += 1.0
            best = max(best, power)
        return min(best, 10.0)

    def choose_water_def(self, game, player, water):
        budget = max(0, min(int(water or 0), int(player.water or 0)))
        if budget <= 0 or player.field is None:
            return 0
        threat = 0.0
        for e in self._enemies(game, player):
            threat = max(threat, self._max_affordable_attack(game, e))
        # 大约顶到对手最大单发暴击 + 1，挡住“刚好打穿”；残血再多垫一点
        need = max(0, int(round(min(threat, 8.0))) + 1 - int(player.field.fang))
        if player.hp <= 1:
            need += 2
        return max(0, min(budget, need))

    # ------------------------------------------------------------------
    #  选目标 / 连击分配
    # ------------------------------------------------------------------
    def choose_target(self, game, player, candidates, shot=0, shots=0):
        cands = [c for c in candidates if c is not None and c.alive]
        if not cands:
            return candidates[0]
        _owner, f = self._source(game, player)
        if f is None:
            return min(cands, key=lambda t: (t.hp, t.idx))
        n = max(1, shots - shot + 1) if shots else 1
        return max(cands, key=lambda t: (self._target_score(game, player, f, t, n), -t.idx))

    def choose_targets(self, game, player, candidates, count):
        cands = [c for c in candidates if c is not None and c.alive]
        if not cands:
            return []
        _owner, f = self._source(game, player)
        if f is None:
            return sorted(cands, key=lambda t: (t.hp, t.idx))[:max(0, count)]
        ranked = sorted(cands, key=lambda t: (
            self._target_score(game, player, f, t, 1), -t.idx), reverse=True)
        spec = f.spec
        if getattr(spec, "group_all", False):
            # 群攻可空选：只打有正收益的非队友，0~N 都合法
            return [t for t in ranked if not game.same_team(player, t)
                    and self._target_score(game, player, f, t, 1) > 0.2]
        n = min(max(0, count), len(ranked))
        # 必须选满 count 时，哪怕收益很低也要补足（确定性顺序）
        return ranked[:n]

    def choose_burst_split(self, game, player, candidates, shots):
        cands = [c for c in candidates if c is not None and c.alive]
        if not cands or shots <= 0:
            return [(candidates[0], shots)] if candidates else []
        _owner, f = self._source(game, player)
        if f is None:
            return [(cands[0], shots)]
        n = int(shots)
        # 动态规划：dp[k] = 前 i 个目标共分 k 发时的最大收益
        neg = -1e18
        dp = [0.0] + [neg] * n
        picks = [[]]
        for c in cands:
            vals = [self._target_score(game, player, f, c, k) if k > 0 else 0.0
                    for k in range(n + 1)]
            ndp = [neg] * (n + 1)
            npicks = [None] * (n + 1)
            for used in range(n + 1):
                if dp[used] <= neg / 2:
                    continue
                for k in range(0, n - used + 1):
                    v = dp[used] + vals[k]
                    # 同分时保持先到先得（更早的目标 / 更少的拆分）稳定
                    if v > ndp[used + k] + 1e-9:
                        ndp[used + k] = v
                        npicks[used + k] = picks[used] + [(c, k)]
            dp, picks = ndp, npicks
        chosen = picks[n] or []
        # ★ SyncController.poll 需要 [(Player, 发数), ...]，出口再折成编号；
        #   这里返回编号会让引擎 t.idx 直接 AttributeError（2026-12-20 实测）。
        out = [(c, k) for c, k in chosen if k > 0]
        if not out:
            out = [(cands[0], n)]
        # 保证合计 = n
        total = sum(k for _c, k in out)
        if total != n:
            out = [(cands[0], n)]
        return out

    def choose_splash(self, game, player, candidates, target=None):
        _owner, f = self._source(game, player)
        if f is None or not candidates:
            return []
        atk = f.spec.attack.splash_attack()
        picked = []
        for s in candidates:
            if s is None or not s.alive:
                continue
            if game.same_team(player, s):
                continue
            if self._target_score(game, player, f, s, 1, atk=atk) > 0.25:
                picked.append(s)
        return picked

    def choose_flash(self, game, player, candidates, target=None):
        _owner, f = self._source(game, player)
        if f is None or not candidates:
            return None
        atk = f.spec.attack.flash_chain_attack()
        best, best_v = None, 0.25
        for s in candidates:
            if s is None or not s.alive or game.same_team(player, s):
                continue
            v = self._target_score(game, player, f, s, 1, atk=atk)
            if v > best_v + 1e-9:
                best, best_v = s, v
        return best

    def choose_cat_split(self, game, player, left, right, shots):
        n = max(0, int(shots or 0))
        if n <= 0:
            return [0, 0]
        _owner, f = self._source(game, player)
        if f is None:
            return [n, 0]
        best = None
        best_k = n
        for k in range(n + 1):
            v = 0.0
            if k > 0:
                v += self._target_score(game, player, f, left, k)
            if n - k > 0:
                v += self._target_score(game, player, f, right, n - k)
            if best is None or v > best + 1e-9:
                best, best_k = v, k
        return [best_k, n - best_k]

    # ------------------------------------------------------------------
    #  刀 / 电 / 勾取 / 队友 / 复活 / 瓜分
    # ------------------------------------------------------------------
    def choose_cut_target(self, game, player, candidates):
        cands = [c for c in candidates if c is not None and c.alive]
        if not cands:
            return None
        best, best_v = None, 0.0
        for c in cands:
            v = self._remove_value(game, player, c)
            if v > best_v + 1e-9:
                best, best_v = c, v
        return best

    def choose_cut_mode(self, game, player, target, same):
        same = list(same or [])
        if len(same) <= 1 or target is None:
            return "single"
        total = 0.0
        for c in same:
            v = self._remove_value(game, player, c)
            if v < 0:          # 连切会打到队友 → 只切这一株
                return "single"
            total += v
        single_v = self._remove_value(game, player, target)
        return "all" if total > single_v + 1.0 else "single"

    def choose_cut_half(self, game, player, targets):
        # 全切会把目标整株作废（负面效果也随之不生效）；初级只选最稳的全切。
        return False

    def choose_cut_help(self, game, player, candidates):
        # 只有选了切一半才会走到；保留自己 + 队友
        return [c for c in candidates
                if c is not None and (c is player or game.same_team(player, c))]

    def choose_absorb(self, game, player, candidates):
        cands = [c for c in candidates if c is not None and c.alive]
        if not cands:
            return []
        _owner, f = self._source(game, player)
        spec = self._spec_of_field(f)
        pick_n = int(getattr(spec, "hook_same", 0) or 0)
        if pick_n > 0:
            # 牛角菱勾取：必须恰好选 pick_n 株同名；否则空表 = 走攻击形态
            groups = {}
            for c in cands:
                fc = c.field
                sfc = self._spec_of_field(fc)
                if sfc is EMPTY:
                    continue
                groups.setdefault(sfc.name, []).append(c)
            best_group = None
            best_val = 0.0
            for name in sorted(groups):
                group = groups[name]
                if len(group) < pick_n:
                    continue
                # 避开反馈湮灭 / 不可控自爆目标，初级不玩这种风险组合
                if any(getattr(self._spec_of_field(c.field), "feedback_value", 0)
                       for c in group[:pick_n]):
                    continue
                # 只勾敌人，不抢队友植物
                enemies = [c for c in group if not game.same_team(player, c)]
                if len(enemies) < pick_n:
                    continue
                enemies.sort(key=lambda c: (-self._remove_value(game, player, c), c.idx))
                chosen = enemies[:pick_n]
                val = sum(self._remove_value(game, player, c) for c in chosen)
                if val > best_val + 1e-9:
                    best_group, best_val = chosen, val
            if best_group is None:
                return []
            return best_group
        # 聚电：只勾非队友、且确实在可聚电名单里的高价值目标
        allowed = set(getattr(spec, "absorb_targets", ()) or ())
        picked = []
        for c in cands:
            if game.same_team(player, c):
                continue
            cs = self._spec_of_field(c.field)
            if allowed and cs.name not in allowed:
                continue
            if self._remove_value(game, player, c) > 0.2:
                picked.append(c)
        return picked

    def choose_friend(self, game, player, candidates, gates, allow_empty):
        cands = [c for c in candidates if c is not None and c.alive]
        gate = gates[0] if gates else None
        # 优先连已经同队的队友（只加辅助防、不强行并队）
        allies = [c for c in cands if game.same_team(player, c)]
        if allies:
            allies.sort(key=lambda c: (c.hp, -c.idx))
            return allies[0], gate
        if gates:
            # 猪笼草门在场：必须连人，门只能选给定的那一株；目标先选门持有者
            t = gate if gate in cands else (cands[0] if cands else None)
            return t, gate
        if allow_empty or not cands:
            return None, None
        return cands[0], None

    def choose_seed_heir(self, game, player, candidates, total, defaults):
        cands = [c for c in candidates if c is not None and c.alive]
        total = max(0, int(total or 0))
        if not cands or total <= 0:
            return []
        mates = [c for c in cands if game.same_team(player, c)]
        pool = mates if mates else cands
        # 队友之间平均分；没有队友时给威胁最低的对手（尽量不助长强者）
        if not mates:
            pool = [min(cands, key=lambda c: (self._threat(game, c, player), c.idx))]
        base, rem = divmod(total, len(pool))
        out = []
        for i, c in enumerate(pool):
            n = base + (1 if i < rem else 0)
            if n > 0:
                out.append((c, n))
        # 保底：极端情况下确保合计一定等于 total
        got = sum(n for _c, n in out)
        if got != total:
            out.append((pool[0], total - got))
        return out

    def choose_revive(self, game, player, candidates):
        cands = [c for c in candidates if c is not None]
        if not cands:
            return ("heal", None)
        # 自己血线危险先加血；否则优先进攻性复活（复活者会和自己连成队友）
        if player.hp <= 1:
            return ("heal", None)
        def score(c):
            snap = c.death_snapshot or {}
            seeds = snap.get("seeds", 0) if isinstance(snap, dict) else 0
            hp = snap.get("hp_start", 2) if isinstance(snap, dict) else 2
            return (1 if game.same_team(player, c) else 0,
                    seeds * 0.6 + hp * 0.4, -c.idx)
        best = max(cands, key=score)
        snap = best.death_snapshot or {}
        seeds = snap.get("seeds", 0) if isinstance(snap, dict) else 0
        if game.same_team(player, best) or seeds >= 3:
            return ("revive", best)
        return ("heal", None)

    def choose_law_pick(self, game, player, payload):
        """【未发版】98 酒稞草：[法则审判] 二选一。
        ① 种子×2 vs ② 现在 +2 + 下局结束回合再 +2（共 +4）→ 种子≥4 选 ①，否则选 ②。"""
        s = int(payload.get("seeds", 0) or 0)
        return "double" if s * 2 >= s + 4 else "grow"