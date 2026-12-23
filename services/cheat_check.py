from __future__ import annotations

import time
from dataclasses import dataclass
from itertools import pairwise

import aiohttp

from services import ep_sim, event_store

EPOCH_MS = 1600218000000
SONGS = {
    74: "Hitorinbo Envy",
    226: "Lost and Found",
    448: "Sage",
    47: "Melt",
    186: "Hatsune Creation Myth",
    488: "Memoria",
}
SONG_DIFFS = ("expert", "master", "append")

DEFAULT_ENERGY = 10
RECENT_DAYS = 60
REROLL_DAYS = 365 * 3
CLEAR_FLOOR = 3
EQUAL_HARD = 150
EQUAL_MEDIUM = 30
GAME_OVERHEAD = 15.0
RATE_CEILING_MULT = 3.0

NONE, SOFT, MEDIUM, HARD = 0, 1, 2, 3
_LEVELS = {NONE: "NOT SUSPICIOUS", SOFT: "SUSPICIOUS", MEDIUM: "SUSPICIOUS", HARD: "HIGHLY SUSPICIOUS"}


@dataclass
class EpTables:
    score: ep_sim.ScoreTables
    bonus: ep_sim.BonusTables
    gcu_by_key: dict[tuple[int, str | None], int]
    boosts: dict[int, int]


@dataclass
class ChartInfo:
    chart: ep_sim.Chart
    play_level: int
    song_coef: int
    length: float


@dataclass
class SongEp:
    music_id: int
    name: str
    difficulty: str
    score: int
    ep: int
    length: float


@dataclass
class EpResult:
    best: SongEp | None
    per_song: list[SongEp]
    bonus_pct: float
    energy: int
    rate: int


@dataclass
class Signal:
    name: str
    severity: int
    detail: str


_tables_cache: dict[tuple[str, int], EpTables] = {}
_charts_cache: dict[str, dict[tuple[int, str], ChartInfo]] = {}


async def _fetch_bytes(url: str) -> bytes | None:
    async with aiohttp.ClientSession() as session, session.get(url) as resp:
        return await resp.read() if resp.status == 200 else None


async def load_tables(sbuga, region: str, event_id: int) -> EpTables:
    key = (region, event_id)
    if key in _tables_cache:
        return _tables_cache[key]

    async def gm(file: str) -> list:
        return await sbuga.get_master(file, region)

    score = ep_sim.ScoreTables.from_master(
        await gm("ingameNotes"), await gm("ingameCombos"), await gm("ingamePlayLevels")
    )
    bonus = ep_sim.BonusTables.of(
        event_id,
        await gm("eventDeckBonuses"),
        await gm("eventCards"),
        await gm("eventRarityBonusRates"),
        await gm("eventHonorBonuses"),
        await gm("eventCardBonusLimits"),
    )
    gcu_by_key: dict[tuple[int, str | None], int] = {
        (g["gameCharacterId"], g["unit"]): g["id"] for g in await gm("gameCharacterUnits")
    }
    boosts = {b["costBoost"]: b["eventPointRate"] for b in await gm("boosts")}
    tables = EpTables(score, bonus, gcu_by_key, boosts)
    _tables_cache[key] = tables
    return tables


async def load_charts(pjsk, region: str) -> dict[tuple[int, str], ChartInfo]:
    if region in _charts_cache:
        return _charts_cache[region]
    out: dict[tuple[int, str], ChartInfo] = {}
    for mid in SONGS:
        music = pjsk.get_music(mid)
        if not music:
            continue
        levels = {d.difficulty: d.play_level for d in music.difficulties}
        for diff in SONG_DIFFS:
            level = levels.get(diff)
            if not level:
                continue
            raw = await _fetch_bytes(pjsk.chart_source_url(mid, diff, region))
            if not raw:
                continue
            chart = ep_sim.load_sus(raw.decode("utf-8", "replace"))
            if not chart.notes:
                continue
            length = chart.notes[-1][0]
            out[(mid, diff)] = ChartInfo(chart, level, ep_sim.event_rate(length + 5), length)
    _charts_cache[region] = out
    return out


def compute_ep(
    tables: EpTables,
    charts: dict[tuple[int, str], ChartInfo],
    power: int,
    member_rates: list[float],
    leader_rate: float,
    bonus_pct: float,
    energy: int,
) -> EpResult:
    rate = tables.boosts.get(energy) or tables.boosts.get(DEFAULT_ENERGY, 35)
    per: list[SongEp] = []
    for (mid, diff), ci in charts.items():
        score = ep_sim.max_ap_score(
            ci.chart, ci.play_level, tables.score, power, member_rates, leader_rate
        )
        ep = ep_sim.solo_ep(score, bonus_pct, ci.song_coef, rate)
        per.append(SongEp(mid, SONGS[mid], diff, score, ep, ci.length))
    per.sort(key=lambda s: s.ep, reverse=True)
    return EpResult(per[0] if per else None, per, bonus_pct, energy, rate)


def join_info(user_id: int) -> tuple[str, float]:
    ms = (user_id >> 22) + EPOCH_MS
    secs = ms / 1000
    return time.strftime("%Y-%m-%d", time.gmtime(secs)), (time.time() - secs) / 86400


@dataclass
class Metrics:
    gph: float | None = None
    sustained: float | None = None
    best_rate: float | None = None
    mysekai: bool = False
    games: int | None = None


def event_series(region: str, event_id: int, user_id: int) -> tuple[list[tuple[int, int]], int | None]:
    series: list[tuple[int, int]] = []
    last: tuple[int, int | None] = (-1, None)
    for snap in event_store.iter_snapshots(region, event_id):
        ranking = snap.get("ranking") or {}
        created = _epoch(ranking.get("createdAt"))
        if created is None:
            continue
        rows = list(ranking.get("rankings") or [])
        rows += (snap.get("border") or {}).get("borderRankings") or []
        for row in rows:
            if row.get("userId") == user_id and row.get("score") is not None:
                series.append((created, int(row["score"])))
                if created >= last[0]:
                    last = (created, row.get("rank"))
                break
    series.sort()
    return series, last[1]


def _epoch(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int(
            time.mktime(time.strptime(iso.replace("Z", "+0000")[:19], "%Y-%m-%dT%H:%M:%S"))
        )
    except (ValueError, OverflowError):
        return None


def archive_metrics(
    series: list[tuple[int, int]], shortest_song: float, expected_ep: int
) -> Metrics:
    if len(series) < 3 or not expected_ep:
        return Metrics()
    gains = [
        (t1 - t0, s1 - s0)
        for (t0, s0), (t1, s1) in pairwise(series)
        if s1 > s0 and t1 > t0
    ]
    if not gains:
        return Metrics()
    total_ep = sum(g for _, g in gains)
    total_time = sum(dt for dt, _ in gains)
    est_games = total_ep / expected_ep
    gph = est_games / (total_time / 3600) if total_time else None
    best_rate = max(g / (dt / 60) for dt, g in gains)
    sustained = _sustained_rate(series)
    solo_minute = expected_ep / (shortest_song / 60)
    mysekai = best_rate > solo_minute * 1.2 and (
        sustained is None or sustained < _ceiling(shortest_song, expected_ep)
    )
    return Metrics(gph, sustained, best_rate, mysekai, int(est_games))


def _ceiling(shortest_song: float, expected_ep: int) -> float:
    return expected_ep * (3600 / (shortest_song + GAME_OVERHEAD)) / 60 * RATE_CEILING_MULT


def rate_signal(metrics: Metrics, shortest_song: float, expected_ep: int) -> Signal | None:
    if metrics.sustained is None or not expected_ep:
        return None
    ceiling = _ceiling(shortest_song, expected_ep)
    if metrics.sustained > ceiling:
        return Signal(
            "rate",
            HARD,
            f"sustained {metrics.sustained:.0f} EP/min, above the deck's max ~{ceiling:.0f} EP/min",
        )
    return None


def _sustained_rate(series: list[tuple[int, int]], window: int = 1800) -> float | None:
    best: float | None = None
    j = 0
    for i in range(len(series)):
        while series[i][0] - series[j][0] > window:
            j += 1
        dt = series[i][0] - series[j][0]
        if dt >= window * 0.5:
            rate = (series[i][1] - series[j][1]) / (dt / 60)
            best = rate if best is None else max(best, rate)
    return best


def clear_signal(clears: list[tuple[str, int, int, int]]) -> Signal:
    equal = [(d, clear) for d, clear, fc, ap in clears if clear >= CLEAR_FLOOR and clear == fc == ap]
    if not equal:
        return Signal("clears", NONE, "clear / FC / AP counts look human")
    biggest = max(c for _, c in equal)
    where = ", ".join(f"{d} ({c})" for d, c in equal)
    sev = HARD if biggest >= EQUAL_HARD else MEDIUM if biggest >= EQUAL_MEDIUM else SOFT
    return Signal("clears", sev, f"AP = FC = CLEAR on {where}")


def profile_signals(
    age_days: float,
    player_rank: int | None,
    char_ranks: list[int],
    clears: list[tuple[str, int, int, int]],
    event_rank: int | None,
) -> list[Signal]:
    out: list[Signal] = []
    max_cr = max(char_ranks) if char_ranks else 0
    if age_days < RECENT_DAYS:
        out.append(Signal("join", SOFT, f"account only {age_days:.0f} days old"))
    elif age_days > REROLL_DAYS and (player_rank or 0) < 150 and max_cr < 20:
        out.append(Signal("reroll", SOFT, "old account but low rank and character ranks"))
    total_clears = sum(c for _, c, _, _ in clears)
    if total_clears >= 100 and max_cr <= 3:
        out.append(
            Signal("consistency", MEDIUM, f"{total_clears} clears but top character rank {max_cr}")
        )
    if event_rank and event_rank <= 100 and (player_rank or 10**9) < 500:
        out.append(
            Signal("placement", SOFT, f"event rank T{event_rank} but player rank {player_rank}")
        )
    return out


def verdict(signals: list[Signal]) -> str:
    return _LEVELS[max((s.severity for s in signals), default=NONE)]
