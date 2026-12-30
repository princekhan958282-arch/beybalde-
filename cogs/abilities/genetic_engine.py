"""GeneticEngine — Unified multi-passive & multi-hit trait resolver.

Shared across AbilityEngine (PvP / Story) and Boss BladeKit so passive
damage reductions, KO bonuses/resistances, burst resistances, shatter
abilities, declarative `critical_hit` traits, and generic `multi_hit_attack`
traits never require per-Beyblade Python hardcoding or single-ability `break` limits.
"""
from __future__ import annotations

from typing import Any, Optional

from cogs.battle.constants import (
    CRITICAL_HIT_CHANCE,
    CRITICAL_HIT_DAMAGE_MULT,
    CRITICAL_HIT_DEF_IGNORE,
    MOVE_ATTACK,
    MOVE_SPECIAL,
)
from .legacy_convert import legacy_convert

MAX_KO_RESIST_PCT = 90.0
MAX_BURST_RESIST_PCT = 95.0

_VALID_CRIT_MOVES = frozenset({MOVE_ATTACK, MOVE_SPECIAL})


def _to_fraction(val: Any, default: float) -> float:
    try:
        num = float(default if val is None else val)
    except (TypeError, ValueError):
        return float(default)
    if num > 1.0:
        num /= 100.0
    return max(0.0, min(1.0, num))


def resistance_percentage_points(raw: Any) -> float:
    """Read old fractional resistance and modern percentage-point metadata.

    Legacy native Beys author e.g. 0.35 for 35%; newer Beys author 35.
    Preserve whole percentage points, including exactly 1. Normalize before
    summing/capping, so either notation follows the same battle rules.
    """
    try:
        pct = float(raw or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(pct * 100, 10) if 0 < pct < 1 else max(0.0, pct)


def _norm_moves(raw: Any) -> tuple[str, ...]:
    if not raw:
        return (MOVE_ATTACK, MOVE_SPECIAL)
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        return (MOVE_ATTACK, MOVE_SPECIAL)
    out: list[str] = []
    for item in items:
        m = str(item or "").strip().casefold()
        if m in _VALID_CRIT_MOVES and m not in out:
            out.append(m)
    return tuple(out) or (MOVE_ATTACK, MOVE_SPECIAL)


def _norm_hit_scales(raw: Any, hits: int) -> list[float]:
    hits = max(1, int(hits or 1))
    if isinstance(raw, (list, tuple)) and raw:
        scales: list[float] = []
        for entry in raw:
            try:
                scales.append(max(0.0, float(entry)))
            except (TypeError, ValueError):
                scales.append(0.85)
        while len(scales) < hits:
            scales.append(scales[-1])
        return scales[:hits]
    if hits == 1:
        return [1.0]
    return [1.0] + [0.85] * (hits - 1)


def _static_abilities(blade: Optional[dict]) -> list[dict]:
    if not isinstance(blade, dict):
        return []
    if blade.get("custom"):
        try:
            from utils.custom_bey import balanced_definition
            blade = balanced_definition(blade)
        except Exception:
            pass
    abs_ = blade.get("abilities")
    if isinstance(abs_, list) and abs_:
        return [ab for ab in abs_ if isinstance(ab, dict)]
    single = blade.get("ability")
    return [single] if isinstance(single, dict) else []


def normalize_crit_op(op: dict, ab_name: str = "Critical Hit") -> dict:
    """Normalize a declarative `critical_hit` op dict into canonical fields."""
    chance = _to_fraction(op.get("chance"), CRITICAL_HIT_CHANCE)
    try:
        dmg_mult = max(1.0, float(op.get("dmg_mult", CRITICAL_HIT_DAMAGE_MULT) or CRITICAL_HIT_DAMAGE_MULT))
    except (TypeError, ValueError):
        dmg_mult = float(CRITICAL_HIT_DAMAGE_MULT)
    def_ignore = _to_fraction(op.get("def_ignore"), CRITICAL_HIT_DEF_IGNORE)
    return {
        "chance": chance,
        "dmg_mult": dmg_mult,
        "def_ignore": def_ignore,
        "moves": _norm_moves(op.get("moves")),
        "per_hit": bool(op.get("per_hit", False)),
        "label": str(op.get("label") or ab_name or "Critical Hit"),
    }


def normalize_multihit_op(op: dict, ab_name: str = "Multi-Hit") -> dict:
    """Normalize a declarative `multi_hit_attack` op dict into canonical fields."""
    try:
        hits = max(1, int(op.get("hits", 1) or 1))
    except (TypeError, ValueError):
        hits = 1
    try:
        counter_mult = max(1.0, float(op.get("counter_mult", 1.0) or 1.0))
    except (TypeError, ValueError):
        counter_mult = 1.0
    try:
        turns = max(0, int(op.get("turns", 0) or 0))
    except (TypeError, ValueError):
        turns = 0
    return {
        "hits": hits,
        "hit_scales": _norm_hit_scales(op.get("hit_scales"), hits),
        "counter_mult": counter_mult,
        "label": str(op.get("label") or ab_name or "Multi-Hit"),
        "sub_label": str(op.get("sub_label") or op.get("sublabel") or "Sub-Hit"),
        "emoji": str(op.get("emoji") or "💥"),
        "activate_passives": bool(op.get("activate_passives", True)),
        "on_zero": bool(op.get("on_zero", False)),
        "turns": turns,
    }


class GeneticEngine:
    """Single passive-trait, multi-hit, and critical-hit resolver attached to AbilityEngine."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.crit_windows: dict[str, list[dict]] = {}
        self.multi_hit_windows: dict[str, list[dict]] = {}

    def ensure_state(self) -> None:
        if not hasattr(self, "crit_windows"):
            self.crit_windows = {}
        if not hasattr(self, "multi_hit_windows"):
            self.multi_hit_windows = {}

    def _is_silenced(self, key: str) -> bool:
        if not key or self.engine is None:
            return False
        silenced = getattr(getattr(self.engine, "st", None), "is_silenced", None)
        return bool(callable(silenced) and silenced(key))

    def _active_abilities(self, key: str, blade: Optional[dict]) -> list[dict]:
        if not blade or self._is_silenced(key):
            return []
        if self.engine is not None and hasattr(self.engine, "_get_abilities"):
            return list(self.engine._get_abilities(blade, key))
        return _static_abilities(blade)

    def _active_rules(self, key: str, blade: Optional[dict]) -> list[tuple[int, dict]]:
        if not blade or self._is_silenced(key):
            return []
        if self.engine is not None and hasattr(self.engine, "_rules_for"):
            return list(self.engine._rules_for(blade, key))
        rules: list[tuple[int, dict]] = []
        rid = 0
        for ab in _static_abilities(blade):
            src = ab.get("rules") if isinstance(ab.get("rules"), list) else legacy_convert(ab)
            for rule in src:
                if isinstance(rule, dict):
                    copy_rule = dict(rule)
                    copy_rule.setdefault("_name", ab.get("name", blade.get("name", "Ability")))
                    rules.append((rid, copy_rule))
                    rid += 1
        return rules

    def _conds_ok(self, rule: dict, key: str, move: str = "", matchup: str = "") -> bool:
        conds = rule.get("if") or []
        if not conds:
            return True
        if self.engine is None or not hasattr(self.engine, "_check"):
            return False
        okey = self.engine._other_key(key)
        return all(isinstance(c, dict) and self.engine._check(c, key, okey, move, matchup) for c in conds)

    # ── Multi-passive accumulators (no early `break` limits) ─────────────────

    def passive_damage_reductions(self, key: str, blade: Optional[dict]) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        for ab in self._active_abilities(key, blade):
            try:
                red = float(ab.get("passive_damage_reduction", 0) or 0)
            except (TypeError, ValueError):
                red = 0.0
            if red > 0:
                out.append((str(ab.get("name", "Passive")), red))
        return out

    def knockout_bonuses(self, key: str, blade: Optional[dict]) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        for ab in self._active_abilities(key, blade):
            try:
                chance = float(ab.get("knockout_chance_bonus", 0) or 0)
            except (TypeError, ValueError):
                chance = 0.0
            if chance > 0:
                out.append((str(ab.get("name", "Knockout")), chance))
        return out

    def knockout_resistance_pct(self, key: str, blade: Optional[dict]) -> tuple[float, list[str]]:
        total = 0.0
        names: list[str] = []
        for ab in self._active_abilities(key, blade):
            pct = resistance_percentage_points(ab.get("knockout_resistance_pct", 0))
            if pct > 0:
                total += pct
                names.append(str(ab.get("name", "Knockout Resistance")))
        return min(MAX_KO_RESIST_PCT, total), names

    @staticmethod
    def static_burst_resistance_pct(blade: Optional[dict]) -> float:
        total = 0.0
        for ab in _static_abilities(blade):
            pct = resistance_percentage_points(ab.get("burst_resistance_pct", 0))
            if pct > 0:
                total += pct
        return min(MAX_BURST_RESIST_PCT, total)

    def burst_resistance_pct(self, key: str, blade: Optional[dict]) -> float:
        total = 0.0
        for ab in self._active_abilities(key, blade):
            pct = resistance_percentage_points(ab.get("burst_resistance_pct", 0))
            if pct > 0:
                total += pct
        return min(MAX_BURST_RESIST_PCT, total)

    def shatter_abilities(self, key: str, blade: Optional[dict]) -> list[dict]:
        return [
            ab for ab in self._active_abilities(key, blade)
            if ab.get("trigger") == "on_attack_or_special"
        ]

    # ── Generic Critical Hit trait resolution ────────────────────────────────

    @staticmethod
    def static_critical_hit_specs(blade: Optional[dict], move: str) -> list[dict]:
        """Collect all declarative `critical_hit` specs from a blade without runtime state."""
        mv = str(move or "").strip().casefold()
        if mv not in _VALID_CRIT_MOVES or not isinstance(blade, dict):
            return []
        specs: list[dict] = []
        for ab in _static_abilities(blade):
            ab_name = str(ab.get("name", blade.get("name", "Critical Hit")))
            rules = ab.get("rules") if isinstance(ab.get("rules"), list) else legacy_convert(ab)
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                if rule.get("when") not in ("passive", "setup"):
                    continue
                for op in rule.get("do") or []:
                    if isinstance(op, dict) and op.get("op") == "critical_hit":
                        spec = normalize_crit_op(op, rule.get("_name", ab_name))
                        if mv in spec["moves"]:
                            specs.append(spec)
        return specs

    def critical_hit_specs(self, key: str, blade: Optional[dict], move: str, *, matchup: str = "") -> list[dict]:
        """Return active `critical_hit` specs for `key` on `move`, honoring silence & ability disables."""
        self.ensure_state()
        mv = str(move or "").strip().casefold()
        if mv not in _VALID_CRIT_MOVES or self._is_silenced(key):
            return []
        specs: list[dict] = []
        for _rid, rule in self._active_rules(key, blade):
            if rule.get("when") not in ("passive", "setup"):
                continue
            if not self._conds_ok(rule, key, mv, matchup):
                continue
            ab_name = str(rule.get("_name") or (blade or {}).get("name", "Critical Hit"))
            for op in rule.get("do") or []:
                if isinstance(op, dict) and op.get("op") == "critical_hit":
                    spec = normalize_crit_op(op, ab_name)
                    if mv in spec["moves"]:
                        specs.append(spec)
        for win in self.crit_windows.get(key, []):
            if win.get("turns", 0) > 0 and mv in win.get("moves", _VALID_CRIT_MOVES):
                specs.append(dict(win))
        return specs

    # ── Generic Multi-Hit Attack & Counter resolution ────────────────────────

    def _collect_multihit_cfgs(self, key: str, blade: Optional[dict]) -> list[dict]:
        self.ensure_state()
        if self._is_silenced(key):
            return []
        cfgs: list[dict] = []
        has_authored_mh = False
        for _rid, rule in self._active_rules(key, blade):
            if rule.get("when") not in ("passive", "setup"):
                continue
            ab_name = str(rule.get("_name") or (blade or {}).get("name", "Multi-Hit"))
            rule_mh = [
                op for op in (rule.get("do") or [])
                if isinstance(op, dict) and op.get("op") == "multi_hit_attack"
            ]
            if rule_mh:
                has_authored_mh = True
            else:
                continue
            if not self._conds_ok(rule, key, MOVE_ATTACK, ""):
                continue
            for op in rule_mh:
                cfgs.append(normalize_multihit_op(op, ab_name))

        for win in self.multi_hit_windows.get(key, []):
            if win.get("turns", 0) > 0:
                cfgs.append(dict(win))

        if not has_authored_mh and getattr(self.engine, "unleash_hound_active", {}).get(key):
            # Compatibility fallback for harness blades that flip unleash_hound_active
            # directly without an authored `multi_hit_attack` rule in their JSON.
            unfiltered = any(
                isinstance(op, dict) and op.get("op") == "multi_hit_attack"
                for ab in _static_abilities(blade)
                for rule in (ab.get("rules") or [])
                for op in (rule.get("do") or [])
            )
            if not unfiltered:
                cfgs.append({
                    "hits": 3,
                    "hit_scales": [1.0, 0.85, 0.85],
                    "counter_mult": 2.7,
                    "label": "Triple Bite",
                    "sub_label": "Shadow Clone",
                    "emoji": "🐺",
                    "activate_passives": True,
                    "on_zero": False,
                    "turns": 0,
                })
        return cfgs

    def attack_multi_hit_cfg(self, key: str, blade: Optional[dict]) -> Optional[dict]:
        """Return combined multi-hit Attack configuration, or None if single-hit."""
        cfgs = [c for c in self._collect_multihit_cfgs(key, blade) if c.get("hits", 1) > 1]
        if not cfgs:
            return None
        if len(cfgs) == 1:
            return cfgs[0]
        combined_scales = list(cfgs[0]["hit_scales"])
        for extra in cfgs[1:]:
            combined_scales.extend(extra["hit_scales"][1:])
        return {
            "hits": len(combined_scales),
            "hit_scales": combined_scales,
            "counter_mult": max(c["counter_mult"] for c in cfgs),
            "label": " + ".join(dict.fromkeys(c["label"] for c in cfgs)),
            "sub_label": cfgs[0]["sub_label"],
            "emoji": cfgs[0]["emoji"],
            "activate_passives": any(c["activate_passives"] for c in cfgs),
            "on_zero": any(c["on_zero"] for c in cfgs),
            "turns": max(c.get("turns", 0) for c in cfgs),
        }

    def counter_multi_hit_cfg(self, key: str, blade: Optional[dict]) -> Optional[dict]:
        """Return combined defense-counter multiplier configuration, or None."""
        cfgs = [c for c in self._collect_multihit_cfgs(key, blade) if c.get("counter_mult", 1.0) > 1.0]
        if not cfgs:
            return None
        total_mult = 1.0
        for cfg in cfgs:
            total_mult *= float(cfg["counter_mult"])
        return {
            "counter_mult": total_mult,
            "label": " + ".join(dict.fromkeys(c["label"] for c in cfgs)),
            "emoji": cfgs[0]["emoji"],
        }

    # ── Execution & lifecycle ────────────────────────────────────────────────

    def execute(self, kind: str, op: dict, ab_name: str, key: str, logs: list[str]) -> bool:
        """Execute a genetic op from AbilityEngine._run_ops. Returns True if handled."""
        self.ensure_state()
        if kind == "critical_hit":
            turns = int(op.get("turns", 0) or 0)
            if turns <= 0:
                return True  # static/passive spec is read directly by critical_hit_specs()
            spec = normalize_crit_op(op, ab_name)
            spec["turns"] = turns
            windows = [w for w in self.crit_windows.get(key, []) if w.get("label") != spec["label"]]
            windows.append(spec)
            self.crit_windows[key] = windows
            logs.append(
                f"  ⚡ **{spec['label']}** — +{int(round(spec['chance'] * 100))}% Critical Hit chance for {turns} turns!"
            )
            return True

        if kind == "multi_hit_attack":
            cfg = normalize_multihit_op(op, ab_name)
            turns = cfg["turns"]
            if turns <= 0:
                return True  # passive spec is read dynamically by attack_multi_hit_cfg()
            windows = [w for w in self.multi_hit_windows.get(key, []) if w.get("label") != cfg["label"]]
            windows.append(cfg)
            self.multi_hit_windows[key] = windows
            logs.append(
                f"  {cfg['emoji']} **{cfg['label']}** — {cfg['hits']}-hit Attack unleashed for {turns} rounds!"
            )
            return True

        if kind == "unleash_hound":
            dur = int(op.get("duration", 6))
            self.engine.unleash_hound_active[key] = True
            self.engine.clone_duration[key] = dur
            logs.append(
                f"🐺 **{ab_name}** — Cerberus summons two invulnerable shadow clones for {dur} rounds!"
            )
            return True

        return False

    def tick(self) -> list[str]:
        """Decrement timed genetic crit/multi-hit windows at round end."""
        self.ensure_state()
        for store in (self.crit_windows, self.multi_hit_windows):
            for k in list(store.keys()):
                kept: list[dict] = []
                for entry in store[k]:
                    left = int(entry.get("turns", 0)) - 1
                    if left > 0:
                        entry["turns"] = left
                        kept.append(entry)
                if kept:
                    store[k] = kept
                else:
                    store.pop(k, None)
        return []
