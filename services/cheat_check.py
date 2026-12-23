from __future__ import annotations

import time
from dataclasses import dataclass
from itertools import pairwise
from statistics import median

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
EVENT_EARLY_DAYS = 2
EQUAL_HARD = 150
EQUAL_MEDIUM = 30
HOUR_WINDOW = 3600
SUSTAINED_WINDOW = 21600
PEAK_EP_GAP = 120
RUN_GAP = 70
RUN_MAX = 45
BREAK_GAP = 1800
AUTO_MIN_SPAN = 3600
AUTO_TOL = 0.03
AUTO_DROP = 0.7
STEADY_RATE = 25
STEADY_HOURS = 20
STEADY_SOFT = 0.95
STEADY_MED = 0.97
SUSTAINED_IMPOSSIBLE = 34
NOSLEEP_SOFT_H = 120
NOSLEEP_MED_H = 192

NONE, SOFT, MEDIUM, HARD, IMPOSSIBLE = 0, 1, 2, 3, 4
_WEIGHTS = {SOFT: 1, MEDIUM: 3, HARD: 6, IMPOSSIBLE: 6}
HIGHLY_AT = 6
SUSPICIOUS_AT = 3
POS_HUMAN = 3
POS_CHARRANK = 3
RANK_POSITIVES = ((500, 6), (400, 4), (300, 2))
NOT_SUSPICIOUS = "NOT SUSPICIOUS"
SUSPICIOUS = "SUSPICIOUS"
HIGHLY_SUSPICIOUS = "HIGHLY SUSPICIOUS"

# AP == FC == CLEAR severity cap per difficulty; easy/normal/hard are AP-able by anyone.
EQUAL_WEIGHT = {"expert": MEDIUM, "master": HARD, "append": HARD}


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
        (g["gameCharacterId"], g["unit"]): g["id"]
        for g in await gm("gameCharacterUnits")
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
            out[(mid, diff)] = ChartInfo(
                chart, level, ep_sim.event_rate(length + 5), length
            )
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
    peak_gph: float | None = None
    sustained_gph: float | None = None
    decay: float | None = None
    longest_run: int | None = None
    session_hours: float | None = None
    active_hours: int | None = None
    peak_ep_gain: int | None = None
    gains: int | None = None


def event_series(
    region: str, event_id: int, user_id: int
) -> tuple[list[tuple[int, int]], int | None]:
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


def event_series_batch(
    region: str, event_id: int, user_ids: list[int]
) -> dict[int, tuple[list[tuple[int, int]], int | None]]:
    """Every requested user's score series + last rank, built in one pass over the archive (the
    per-user event_series would re-stream the whole 160MB file once per user)."""
    wanted = set(user_ids)
    series: dict[int, list[tuple[int, int]]] = {u: [] for u in wanted}
    last: dict[int, tuple[int, int | None]] = {u: (-1, None) for u in wanted}
    for snap in event_store.iter_snapshots(region, event_id):
        ranking = snap.get("ranking") or {}
        created = _epoch(ranking.get("createdAt"))
        if created is None:
            continue
        rows = list(ranking.get("rankings") or [])
        rows += (snap.get("border") or {}).get("borderRankings") or []
        for row in rows:
            uid = row.get("userId")
            if uid in wanted and row.get("score") is not None:
                series[uid].append((created, int(row["score"])))
                if created >= last[uid][0]:
                    last[uid] = (created, row.get("rank"))
    return {u: (sorted(series[u]), last[u][1]) for u in wanted}


def _epoch(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int(
            time.mktime(
                time.strptime(iso.replace("Z", "+0000")[:19], "%Y-%m-%dT%H:%M:%S")
            )
        )
    except (ValueError, OverflowError):
        return None


def archive_metrics(series: list[tuple[int, int]]) -> Metrics:
    if len(series) < 3:
        return Metrics()
    gt = [(t1, s1 - s0) for (_, s0), (t1, s1) in pairwise(series) if s1 > s0]
    if len(gt) < 2:
        return Metrics()
    times = [t for t, _ in gt]
    longest = run = 1
    for a, b in pairwise(times):
        run = run + 1 if b - a <= RUN_GAP else 1
        longest = max(longest, run)
    auto = _auto_flags(gt)
    manual = [t for (t, _), is_auto in zip(gt, auto) if not is_auto]
    r1 = _window_gph(manual, HOUR_WINDOW) if len(manual) >= 2 else 0.0
    r6 = _window_gph(manual, SUSTAINED_WINDOW) if len(manual) >= 2 else 0.0
    hourly: dict[int, int] = {}
    for t in times:
        hourly[t // 3600] = hourly.get(t // 3600, 0) + 1
    return Metrics(
        peak_gph=max(hourly.values(), default=0),
        sustained_gph=round(r6, 1),
        decay=round(r6 / r1, 2) if r1 else None,
        longest_run=longest,
        session_hours=round(_manual_session(gt, auto) / 3600, 1),
        active_hours=_active_hours(manual),
        peak_ep_gain=max(
            (
                s1 - s0
                for (t0, s0), (t1, s1) in pairwise(series)
                if s1 > s0 and t1 - t0 <= PEAK_EP_GAP
            ),
            default=None,
        ),
        gains=len(gt),
    )


def _active_hours(times: list[int]) -> int:
    perh: dict[int, int] = {}
    for t in times:
        perh[t // 3600] = perh.get(t // 3600, 0) + 1
    return sum(1 for c in perh.values() if c >= 5)


def _auto_flags(gt: list[tuple[int, int]]) -> list[bool]:
    auto = [False] * len(gt)
    i, n = 0, len(gt)
    while i < n:
        j, base = i, gt[i][1]
        while j + 1 < n and base and abs(gt[j + 1][1] - base) <= AUTO_TOL * base:
            j += 1
        if j > i and gt[j][0] - gt[i][0] >= AUTO_MIN_SPAN:
            plateau = median([gt[k][1] for k in range(i, j + 1)])
            prior = [gt[k][1] for k in range(max(0, i - 10), i)]
            ref = median(prior) if prior else plateau
            if ref and plateau <= AUTO_DROP * ref:
                for k in range(i, j + 1):
                    auto[k] = True
        i = j + 1
    return auto


def _manual_session(gt: list[tuple[int, int]], auto: list[bool]) -> int:
    best = 0
    start: int | None = None
    prev = 0
    for (t, _), is_auto in zip(gt, auto):
        if is_auto:
            if start is not None:
                best = max(best, prev - start)
            start = None
            continue
        if start is None:
            start = t
        elif t - prev > BREAK_GAP:
            best = max(best, prev - start)
            start = t
        prev = t
    if start is not None:
        best = max(best, prev - start)
    return best


def _window_gph(times: list[int], window: int) -> float:
    best = 0
    j = 0
    for i in range(len(times)):
        while times[i] - times[j] > window:
            j += 1
        best = max(best, i - j + 1)
    return best / (window / 3600)


def run_signal(metrics: Metrics) -> Signal | None:
    if metrics.longest_run is None or metrics.longest_run < RUN_MAX:
        return None
    return Signal(
        "gph",
        IMPOSSIBLE,
        f"{metrics.longest_run} straight minutes of score gains (MySekai can't sustain this)",
    )


def pace_signal(metrics: Metrics) -> Signal | None:
    if metrics.sustained_gph is None or metrics.sustained_gph <= SUSTAINED_IMPOSSIBLE:
        return None
    return Signal(
        "pace",
        IMPOSSIBLE,
        f"{metrics.sustained_gph:.0f} games/hr sustained over 6h (faster than games can be played)",
    )


def nosleep_signal(metrics: Metrics) -> Signal | None:
    h = metrics.session_hours
    if h is None or h < NOSLEEP_SOFT_H:
        return None
    sev = MEDIUM if h >= NOSLEEP_MED_H else SOFT
    return Signal("nosleep", sev, f"{h / 24:.1f} days of play with no real break")


def steady_signal(metrics: Metrics) -> Signal | None:
    if (
        metrics.sustained_gph is None
        or metrics.decay is None
        or metrics.active_hours is None
        or metrics.sustained_gph < STEADY_RATE
        or metrics.active_hours < STEADY_HOURS
    ):
        return None
    if metrics.decay >= STEADY_MED:
        sev = MEDIUM
    elif metrics.decay >= STEADY_SOFT:
        sev = SOFT
    else:
        return None
    return Signal(
        "steady",
        sev,
        f"manual {metrics.sustained_gph:.0f}/hr held {metrics.decay:.0%} flat over 6h+, no auto (scripted-looking)",
    )


def _equal_severity(diff: str, count: int) -> int:
    base = EQUAL_WEIGHT.get(diff)
    if base is None or count < CLEAR_FLOOR:
        return NONE
    if base == HARD:
        return HARD if count >= EQUAL_HARD else MEDIUM
    return MEDIUM if count >= EQUAL_MEDIUM else SOFT


def clear_signal(clears: list[tuple[str, int, int, int]]) -> Signal:
    flagged: list[tuple[str, int]] = []
    sev = NONE
    for diff, clear, fc, ap in clears:
        if clear == fc == ap:
            s = _equal_severity(diff, clear)
            if s > NONE:
                flagged.append((diff, clear))
                sev = max(sev, s)
    if not flagged:
        return Signal("clears", NONE, "")
    where = ", ".join(f"{d} ({c})" for d, c in flagged)
    return Signal("clears", sev, f"AP = FC = CLEAR on {where}")


def profile_signals(
    age_days: float,
    player_rank: int | None,
    char_ranks: list[int],
    clears: list[tuple[str, int, int, int]],
    event_rank: int | None,
    region: str,
    join_date: str,
    event_days: float = 10**9,
) -> list[Signal]:
    out: list[Signal] = []
    max_cr = max(char_ranks) if char_ranks else 0
    rank = player_rank or 10**9
    total_clears = sum(c for _, c, _, _ in clears)
    master_clears = next((c for d, c, _, _ in clears if d == "master"), 0)
    top = bool(event_rank and event_rank <= 100)
    if age_days < RECENT_DAYS:
        out.append(Signal("join", SOFT, f"account only {age_days:.0f} days old"))
    elif region == "en" and join_date.startswith("2021-12"):
        score = (rank < 150) * 2 + (max_cr < 20) * 2 + (master_clears < 20) + top * 2
        if score >= 4:
            out.append(
                Signal(
                    "reroll",
                    MEDIUM,
                    f"Probable reroll (account creation date); player rank {player_rank}, top char {max_cr}",
                )
            )
    elif age_days > REROLL_DAYS and rank < 150 and max_cr < 20:
        out.append(
            Signal("reroll", SOFT, "old account but low rank and character ranks")
        )
    if total_clears >= 100 and max_cr <= 3:
        out.append(
            Signal(
                "consistency",
                MEDIUM,
                f"{total_clears} clears but top character rank {max_cr}",
            )
        )
    if top and player_rank is not None:
        if player_rank < 100:
            out.append(
                Signal(
                    "rank",
                    HARD,
                    f"very low player rank ({player_rank}) at event rank T{event_rank}",
                )
            )
        elif player_rank < 200 and event_days >= EVENT_EARLY_DAYS:
            out.append(
                Signal(
                    "rank",
                    SOFT,
                    f"low player rank ({player_rank}) at event rank T{event_rank}",
                )
            )
    return out


def positive_signals(
    player_rank: int | None,
    char_ranks: list[int],
    clears: list[tuple[str, int, int, int]],
) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    by_diff = {d: (clear, fc, ap) for d, clear, fc, ap in clears}
    for diff in ("append", "master", "expert"):
        row = by_diff.get(diff)
        if row and row[0] >= 50 and row[2] < row[0]:
            out.append(
                (
                    f"{diff}: {row[0] - row[2]} clears not APed (human skill curve)",
                    POS_HUMAN,
                )
            )
            break
    max_cr = max(char_ranks) if char_ranks else 0
    if max_cr >= 100:
        out.append((f"high character ranks (top {max_cr})", POS_CHARRANK))
    rank = player_rank or 0
    for threshold, weight in RANK_POSITIVES:
        if rank >= threshold:
            out.append((f"player rank {rank}", weight))
            break
    return out


def verdict(
    signals: list[Signal], positives: list[tuple[str, int]] | None = None
) -> str:
    negs = [s for s in signals if s.severity > NONE]
    impossible = any(s.severity == IMPOSSIBLE for s in negs)
    if impossible and len(negs) >= 2:
        return HIGHLY_SUSPICIOUS
    score = sum(_WEIGHTS[s.severity] for s in negs) - sum(
        w for _, w in (positives or [])
    )
    if score >= HIGHLY_AT:
        return HIGHLY_SUSPICIOUS
    if score >= SUSPICIOUS_AT:
        return SUSPICIOUS
    return NOT_SUSPICIOUS


def assess(
    *,
    age_days: float,
    player_rank: int | None,
    char_ranks: list[int],
    clears: list[tuple[str, int, int, int]],
    event_rank: int | None,
    region: str,
    join_date: str,
    event_days: float,
    series: list[tuple[int, int]],
) -> tuple[Metrics, list[Signal], list[tuple[str, int]], str]:
    """The whole verdict in one place: profile + clears + archive-activity signals, the positives,
    and the final verdict string. Shared by the single-user view and the leaderboard scan."""
    signals = [
        clear_signal(clears),
        *profile_signals(
            age_days,
            player_rank,
            char_ranks,
            clears,
            event_rank,
            region,
            join_date,
            event_days,
        ),
    ]
    metrics = archive_metrics(series)
    for sig in (
        run_signal(metrics),
        pace_signal(metrics),
        nosleep_signal(metrics),
        steady_signal(metrics),
    ):
        if sig:
            signals.append(sig)
    positives = positive_signals(player_rank, char_ranks, clears)
    return metrics, signals, positives, verdict(signals, positives)
