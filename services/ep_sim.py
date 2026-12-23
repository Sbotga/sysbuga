from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass, field

from rg_converters import core as rg_core
from rg_converters.format import sus as rg_sus

SKILL_DURATION = 5.0
SKILL_COUNT = 6
FEVER_SCORE_FACTOR = 1.5
FEVER_NOTE_DIVISOR = 10
FALLBACK_FEVER = (0.55, 0.68)

_TICKS_PER_BEAT = 480
_COMBO_TICKS = 240
_SLIDE_POINTS = (
    rg_core.SlideStartPoint,
    rg_core.SlideRelayPoint,
    rg_core.SlideEndPoint,
)


@dataclass
class Chart:
    notes: list[tuple[float, str]] = field(default_factory=list)
    skills: list[float] = field(default_factory=list)
    fever: tuple[float, float] | None = None


def load_sus(text: str) -> Chart:
    score = rg_sus.load(text.encode("utf-8"))
    chart = Chart()
    fever_chance: float | None = None
    fever_start: float | None = None

    def at(beat: float) -> float:
        return score.time_at_beat(beat)

    for node in score.notes:
        if isinstance(node, rg_core.Single):
            if node.fake:
                continue
            flick = node.direction is not None
            if node.trace:
                kind = "friction_flick" if flick else "friction"
            else:
                kind = "flick" if flick else "normal"
            if node.critical:
                kind += "_critical"
            chart.notes.append((at(node.beat), kind))
        elif isinstance(node, rg_core.Slide):
            if node.fake:
                continue
            crit = "_critical" if node.critical else ""
            points = sorted(
                (p for p in node.connections if isinstance(p, _SLIDE_POINTS)),
                key=lambda p: p.beat,
            )
            if not points:
                continue
            for point in points:
                if (
                    isinstance(point, rg_core.SlideStartPoint)
                    and point.judgeType != "none"
                ):
                    kind = "friction_long" if point.judgeType == "trace" else "long"
                    chart.notes.append((at(point.beat), kind + crit))
                elif (
                    isinstance(point, rg_core.SlideEndPoint)
                    and point.judgeType != "none"
                ):
                    flick = point.direction is not None
                    if point.judgeType == "trace":
                        kind = "friction_flick" if flick else "friction_long"
                    else:
                        kind = "flick" if flick else "long"
                    chart.notes.append((at(point.beat), kind + crit))
                elif (
                    isinstance(point, rg_core.SlideRelayPoint)
                    and point.critical is not None
                    and not point.fake
                ):
                    tick_crit = "_critical" if point.critical else ""
                    chart.notes.append((at(point.beat), "long_mid" + tick_crit))
            start = round(points[0].beat * _TICKS_PER_BEAT)
            end = round(points[-1].beat * _TICKS_PER_BEAT)
            tick = (start // _COMBO_TICKS + 1) * _COMBO_TICKS
            while tick < end:
                chart.notes.append((at(tick / _TICKS_PER_BEAT), "long_combo_auto"))
                tick += _COMBO_TICKS
        elif isinstance(node, rg_core.Skill):
            chart.skills.append(at(node.beat))
        elif isinstance(node, rg_core.FeverChance):
            fever_chance = at(node.beat)
        elif isinstance(node, rg_core.FeverStart):
            fever_start = at(node.beat)

    chart.notes.sort()
    chart.skills = sorted(set(chart.skills))
    if fever_chance is not None and fever_start is not None:
        chart.fever = (fever_chance, fever_start)
    return chart


@dataclass
class ScoreTables:
    note: dict[str, float]
    combo: list[tuple[int, int, float]]
    level: dict[int, float]

    @classmethod
    def from_master(
        cls, ingame_notes: list, ingame_combos: list, ingame_play_levels: list
    ) -> ScoreTables:
        return cls(
            note={n["ingameNoteType"]: n["scoreCoefficient"] for n in ingame_notes},
            combo=sorted(
                (c["fromCount"], c["toCount"], c["scoreCoefficient"])
                for c in ingame_combos
            ),
            level={p["playLevel"]: p["scoreCoefficient"] for p in ingame_play_levels},
        )

    def combo_coef(self, combo: int) -> float:
        for lo, hi, coef in self.combo:
            if lo <= combo <= hi:
                return coef
        return self.combo[-1][2] if self.combo else 1.0


def _fever_marks(chart: Chart) -> tuple[float, float]:
    if chart.fever:
        return chart.fever
    times = [t for t, _ in chart.notes]
    first, span = times[0], max(times[-1] - times[0], 1e-6)
    return first + span * FALLBACK_FEVER[0], first + span * FALLBACK_FEVER[1]


def _fever_notes(chart: Chart) -> range:
    times = [t for t, _ in chart.notes]
    if not times:
        return range(0)
    first = bisect_left(times, _fever_marks(chart)[1])
    return range(
        first, min(first + max(1, len(times) // FEVER_NOTE_DIVISOR), len(times))
    )


def base_and_windows(
    chart: Chart, play_level: int, tables: ScoreTables
) -> tuple[float, list[float]]:
    """All-perfect score and per-skill-window score, each as a share of 4*power."""
    if not chart.notes:
        return 0.0, [0.0] * SKILL_COUNT
    level = tables.level.get(play_level, 1.0)
    weights = [tables.note.get(kind, 1.0) for _, kind in chart.notes]
    total_w = sum(weights) or 1.0
    fever = set(_fever_notes(chart))
    per_note = []
    for i, w in enumerate(weights):
        s = w * tables.combo_coef(i + 1) * level / total_w
        if i in fever:
            s *= FEVER_SCORE_FACTOR
        per_note.append(s)
    times = [t for t, _ in chart.notes]
    starts = chart.skills[:SKILL_COUNT]
    if not starts:
        first, span = times[0], max(times[-1] - times[0], 1e-6)
        starts = [first + span * (k + 0.5) / SKILL_COUNT for k in range(SKILL_COUNT)]
    windows = []
    for start in starts:
        lo = bisect_left(times, start)
        hi = bisect_left(times, start + SKILL_DURATION)
        windows.append(sum(per_note[lo:hi]))
    windows += [0.0] * (SKILL_COUNT - len(windows))
    return sum(per_note), windows


def max_ap_score(
    chart: Chart,
    play_level: int,
    tables: ScoreTables,
    power: int,
    member_rates: list[float],
    leader_rate: float,
) -> int:
    """Expected all-perfect score: windows 1-5 take the members in random order
    (each the mean member rate), the encore repeats the leader."""
    base, windows = base_and_windows(chart, play_level, tables)
    mean_member = sum(member_rates) / len(member_rates) if member_rates else 0.0
    skill = sum(windows[:5]) * mean_member / 100.0
    if len(windows) >= 6:
        skill += windows[5] * leader_rate / 100.0
    return int(4.0 * power * (base + skill))


def _f(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class BonusTables:
    deck_bonuses: list[dict]
    card_bonus: dict[int, float]
    card_leader_bonus: dict[int, float]
    rarity: dict[tuple[str, int], float]
    honor: list[dict]
    card_limit: int | None

    @classmethod
    def of(
        cls,
        event_id: int,
        event_deck_bonuses: list,
        event_cards: list,
        rarity_rates: list,
        event_honor_bonuses: list,
        event_card_bonus_limits: list,
    ) -> BonusTables:
        ec = [c for c in event_cards if c.get("eventId") == event_id]
        limit = next(
            (
                r.get("memberCountLimit")
                for r in event_card_bonus_limits
                if r.get("eventId") == event_id
            ),
            None,
        )
        return cls(
            deck_bonuses=[
                b for b in event_deck_bonuses if b.get("eventId") == event_id
            ],
            card_bonus={c["cardId"]: _f(c.get("bonusRate")) for c in ec},
            card_leader_bonus={c["cardId"]: _f(c.get("leaderBonusRate")) for c in ec},
            rarity={
                (r["cardRarityType"], r["masterRank"]): _f(r.get("bonusRate"))
                for r in rarity_rates
            },
            honor=[b for b in event_honor_bonuses if b.get("eventId") == event_id],
            card_limit=limit,
        )


def _gcu_id(pjsk, card, gcu_by_key: dict[tuple[int, str | None], int]) -> int | None:
    char = pjsk.get_character(card.character_id)
    unit = card.support_unit or (char.unit if char else None)
    return gcu_by_key.get((card.character_id, unit))


def _card_bonus_ids(deck_card_ids: list[int], bonus: BonusTables) -> set[int]:
    if bonus.card_limit is None:
        return {c for c in deck_card_ids if bonus.card_bonus.get(c, 0.0) > 0}
    ranked = sorted(
        (
            (i, c)
            for i, c in enumerate(deck_card_ids)
            if bonus.card_bonus.get(c, 0.0) > 0
        ),
        key=lambda x: (-bonus.card_bonus[x[1]], x[0]),
    )
    return {c for _, c in ranked[: bonus.card_limit]}


def event_bonus(
    pjsk,
    deck_card_ids: list[int],
    master_ranks: dict[int, int],
    main_honor_id: int | None,
    leader_character_id: int | None,
    bonus: BonusTables,
    gcu_by_key: dict[tuple[int, str | None], int],
) -> float:
    """Deck event bonus percent. A world-bloom support deck is not in a profile,
    so a world-bloom bonus is the main deck's part only."""
    card_ids = _card_bonus_ids(deck_card_ids, bonus)
    total = 0.0
    for i, cid in enumerate(deck_card_ids):
        card = pjsk.get_card(cid)
        if not card:
            continue
        gcu = _gcu_id(pjsk, card, gcu_by_key)
        both = [
            b
            for b in bonus.deck_bonuses
            if b.get("gameCharacterUnitId") == gcu and b.get("cardAttr") == card.attr
        ]
        unit = [
            b
            for b in bonus.deck_bonuses
            if b.get("gameCharacterUnitId") == gcu and b.get("cardAttr") is None
        ]
        attr = [
            b
            for b in bonus.deck_bonuses
            if b.get("cardAttr") == card.attr and b.get("gameCharacterUnitId") is None
        ]
        if both:
            total += max(_f(b.get("bonusRate")) for b in both)
        elif unit:
            total += max(_f(b.get("bonusRate")) for b in unit)
        elif attr:
            total += max(_f(b.get("bonusRate")) for b in attr)
        if cid in card_ids:
            total += bonus.card_bonus.get(cid, 0.0)
        if i == 0:
            total += bonus.card_leader_bonus.get(cid, 0.0)
        total += bonus.rarity.get(
            (card.card_rarity_type, master_ranks.get(cid, 0)), 0.0
        )
    if main_honor_id is not None and leader_character_id is not None:
        total += next(
            (
                _f(b.get("bonusRate"))
                for b in bonus.honor
                if b.get("honorId") == main_honor_id
                and b.get("leaderGameCharacterId") == leader_character_id
            ),
            0.0,
        )
    return total


def event_rate(duration: float) -> int:
    return min(130, math.floor((duration + 277) / 3.5))


def solo_ep(score: int, bonus_pct: float, song_coef: int, energy_rate: int) -> int:
    """Solo event points; energy_rate is the boost eventPointRate (10 energy -> 35),
    outside the floor so a gain is a multiple of it."""
    return energy_rate * math.floor(
        math.floor(song_coef + score / 20000) * (1.0 + bonus_pct / 100.0)
    )
