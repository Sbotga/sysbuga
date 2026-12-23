from __future__ import annotations

import asyncio
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands
from rapidfuzz.distance import Levenshtein

from data.models import Event
from helpers import embeds, tools
from helpers.autocompletes import autocompletes
from helpers.dev import DevGroup
from helpers.emojis import emojis
from helpers.views import SbugaView
from services import cheat_check, ep_sim, event_store, isv

if TYPE_CHECKING:
    from cogs.information import InfoCog
    from main import SbugaBot

REGIONS = ["en", "jp", "tw", "kr", "cn"]

EVENT_REGIONS = event_store.EVENT_REGIONS
_MAX_TYPOS = 2
_MAX_RESULTS = 25
_DIFFS = ("easy", "normal", "hard", "expert", "master", "append")


@dataclass
class _Match:
    event_id: int
    user_id: int
    name: str
    rank: int | None
    score: int | None
    created_at: str | None
    distance: int


@dataclass
class _LbVerdict:
    user_id: int
    name: str
    player_rank: int | None
    event_rank: int | None
    verdict: str
    signals: list[cheat_check.Signal]


def _last_snapshot_rows(region: str, event_id: int) -> list[dict]:
    """The ranking + border rows of an event archive's most recent snapshot. Blocking."""
    last: dict | None = None
    for snap in event_store.iter_snapshots(region, event_id):
        last = snap
    if last is None:
        return []
    rows = list((last.get("ranking") or {}).get("rankings") or [])
    rows += (last.get("border") or {}).get("borderRankings") or []
    return rows


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _allowed_typos(query: str) -> int:
    return min(_MAX_TYPOS, max(0, len(query) - 1))


def _name_distance(query: str, name: str) -> int:
    """Edit distance of the query against the name, its leading slice, or any one token."""
    if not name:
        return 10**9
    candidates = [name, name[: len(query)], *name.split()]
    return min(Levenshtein.distance(query, c) for c in candidates)


def _parse_tier(raw: str) -> tuple[int, str] | None:
    """(tier, mode) from "500" / "500+" / "500-", or None if not a positive integer."""
    raw = raw.strip()
    mode = "exact"
    if raw.endswith("+"):
        mode, raw = "plus", raw[:-1].strip()
    elif raw.endswith("-"):
        mode, raw = "minus", raw[:-1].strip()
    if not raw.isdigit() or int(raw) < 1:
        return None
    return int(raw), mode


def _tier_ok(rank: int, value: int, mode: str) -> bool:
    if mode == "plus":
        return rank <= value
    if mode == "minus":
        return rank >= value
    return rank == value


def _load_name_entries(region: str, event_ids: list[int]) -> list[tuple[int, int, str]]:
    """(event id, userId, name) for every player saved across the given events. Blocking."""
    entries: list[tuple[int, int, str]] = []
    for event_id in event_ids:
        for uid_str, profile in event_store.read_profiles(region, event_id).items():
            name = profile.get("name")
            if not name:
                continue
            try:
                uid = int(uid_str)
            except (TypeError, ValueError):
                continue
            entries.append((event_id, uid, name))
    return entries


def _ranks_for_users(
    region: str, event_id: int, user_ids: set[int]
) -> dict[int, tuple[int, int, str]]:
    """userId -> (best overall rank reached, score there, snapshot time), for the given users."""
    best: dict[int, tuple[int, int, str]] = {}
    for snap in event_store.iter_snapshots(region, event_id):
        ranking = snap.get("ranking") or {}
        created = ranking.get("createdAt") or ""
        rows = list(ranking.get("rankings") or [])
        rows += (snap.get("border") or {}).get("borderRankings") or []
        for row in rows:
            uid, rank = row.get("userId"), row.get("rank")
            if uid is None or rank is None or uid not in user_ids:
                continue
            current = best.get(uid)
            if current is None or rank < current[0]:
                best[uid] = (rank, row.get("score") or 0, created)
    return best


def _search_entries(
    region: str,
    entries: list[tuple[int, int, str]],
    name_query: str,
    tier: tuple[int, str] | None,
) -> list[_Match]:
    """Fuzzy-match the name over the rosters, then read ranks only for matches. Blocking."""
    query = _normalize(name_query)
    if not query:
        return []
    allowed = _allowed_typos(query)
    candidates = [
        (event_id, uid, name, distance)
        for event_id, uid, name in entries
        if (distance := _name_distance(query, _normalize(name))) <= allowed
    ]
    if not candidates:
        return []
    by_event: dict[int, set[int]] = {}
    for event_id, uid, _, _ in candidates:
        by_event.setdefault(event_id, set()).add(uid)
    ranks: dict[tuple[int, int], tuple[int, int, str]] = {}
    for event_id, uids in by_event.items():
        for uid, info in _ranks_for_users(region, event_id, uids).items():
            ranks[(event_id, uid)] = info
    matches: list[_Match] = []
    for event_id, uid, name, distance in candidates:
        info = ranks.get((event_id, uid))
        rank = info[0] if info else None
        if tier is not None and (rank is None or not _tier_ok(rank, *tier)):
            continue
        matches.append(
            _Match(
                event_id=event_id,
                user_id=uid,
                name=name,
                rank=rank,
                score=info[1] if info else None,
                created_at=info[2] if info else None,
                distance=distance,
            )
        )
    matches.sort(
        key=lambda m: (m.distance, m.rank if m.rank is not None else 10**9, m.user_id)
    )
    seen: set[int] = set()
    deduped: list[_Match] = []
    for m in matches:
        if m.user_id in seen:
            continue
        seen.add(m.user_id)
        deduped.append(m)
    return deduped


def _iso_epoch(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except (ValueError, TypeError):
        return None


async def _autocomplete_region(interaction: discord.Interaction) -> str:
    region = getattr(interaction.namespace, "region", None) or "default"
    if region == "default" or region not in EVENT_REGIONS:
        try:
            region = await interaction.client.user_data.get_settings(  # type: ignore[attr-defined]
                interaction.user.id, "default_region"
            )
        except Exception:
            region = "en"
    return region if region in EVENT_REGIONS else "en"


async def _archive_event_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    pjsk = getattr(interaction.client, "pjsk", None)
    if pjsk is None:
        return []
    region = await _autocomplete_region(interaction)
    ids = event_store.list_archived_events(region)
    ids.sort(
        key=lambda eid: (
            (pjsk.get_event(eid).start_at or 0) if pjsk.get_event(eid) else 0,
            eid,
        ),
        reverse=True,
    )
    cur = current.strip().lower()
    out: list[app_commands.Choice[str]] = []
    for eid in ids:
        event = pjsk.get_event(eid)
        label = f"({eid}) {event.name}" if event else f"Event {eid}"
        if not cur or cur in label.lower() or cur in str(eid):
            out.append(app_commands.Choice(name=label[:100], value=str(eid)))
        if len(out) >= 25:
            break
    return out


class DevCog(commands.Cog):
    def __init__(self, bot: SbugaBot) -> None:
        self.bot = bot

    def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.author.id in (self.bot.owner_ids or set())

    dev = DevGroup(name="dev", description="Developer-only tools.")

    async def _resolve_region(
        self, interaction: discord.Interaction, region: str
    ) -> str | None:
        region = region.lower().strip()
        if region == "default":
            region = await self.bot.user_data.get_settings(  # type: ignore[union-attr]
                interaction.user.id, "default_region"
            )
        if region not in EVENT_REGIONS:
            await interaction.edit_original_response(
                embed=embeds.error_embed(f"Region `{region.upper()}` isn't supported.")
            )
            return None
        return region

    def _event_start(self, event_id: int) -> int:
        event = self.bot.pjsk.get_event(event_id)  # type: ignore[union-attr]
        return (event.start_at or 0) if event else 0

    async def _resolve_event_id(self, region: str, event: str | None) -> int | None:
        if event is None:
            ids = event_store.list_archived_events(region)
            if not ids:
                return None
            return max(ids, key=lambda eid: (self._event_start(eid), eid))
        event = event.strip()
        if event.isdigit():
            return int(event)
        return self.bot.pjsk.best_event_id(event)  # type: ignore[union-attr]

    def _detail_embed(
        self,
        event: Event | None,
        event_id: int,
        region: str,
        match: _Match,
        tier: str | None,
    ) -> discord.Embed:
        name = event.name if event else f"Event {event_id}"
        embed = embeds.embed(title=name, color=discord.Color.blurple())
        if event and event.logo_url:
            embed.set_thumbnail(url=event.logo_url)
        lines = [
            f"**Player:** {tools.escape_md(match.name) if match.name else '*(no name)*'}",
            f"**User ID:** `{match.user_id}`",
        ]
        if match.rank is not None:
            lines.append(f"**Best Rank:** T{match.rank}")
            if match.score is not None:
                lines.append(f"**Score:** `{match.score:,}`")
        else:
            lines.append("**Best Rank:** untracked")
        epoch = _iso_epoch(match.created_at)
        if epoch is not None:
            lines.append(f"**Last Seen:** <t:{epoch}:R>")
        embed.description = "\n".join(lines)
        footer = f"{region.upper()} - archive"
        if tier is not None:
            footer += f" - tier {tier}"
        embed.set_footer(text=footer)
        return embed

    @dev.command(
        name="search_user",
        description="(DEV ONLY) Search a player in an event's leaderboard archive.",
    )
    @app_commands.describe(
        name="player name to search",
        event="event to search",
        tier="only at this tier (or tier+ for this tier or higher, and tier- for this tier or lower)",
        region="Game server region.",
        ephemeral="private response, default off",
    )
    @app_commands.autocomplete(
        event=_archive_event_autocomplete,
        region=autocompletes.pjsk_region(EVENT_REGIONS),
    )
    async def search_user(
        self,
        interaction: discord.Interaction,
        name: str,
        event: str | None = None,
        tier: str | None = None,
        region: str = "default",
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        resolved = await self._resolve_region(interaction, region)
        if resolved is None:
            return

        tier_spec: tuple[int, str] | None = None
        if tier is not None:
            tier_spec = _parse_tier(tier)
            if tier_spec is None:
                await interaction.edit_original_response(
                    embed=embeds.error_embed(
                        "Tier must be a number, optionally with `+` or `-`."
                    )
                )
                return

        if event is None:
            event_ids = sorted(
                event_store.list_archived_events(resolved),
                key=lambda eid: (self._event_start(eid), eid),
                reverse=True,
            )
        else:
            one = await self._resolve_event_id(resolved, event)
            if one is None or one not in event_store.list_archived_events(resolved):
                await interaction.edit_original_response(
                    embed=embeds.error_embed(f"No archived event matches `{event}`.")
                )
                return
            event_ids = [one]
        if not event_ids:
            await interaction.edit_original_response(
                embed=embeds.error_embed("No archived events for this region yet.")
            )
            return

        await interaction.edit_original_response(
            content=f"Loading {len(event_ids)} event"
            f"{'s' if len(event_ids) != 1 else ''}..."
        )
        entries = await asyncio.to_thread(_load_name_entries, resolved, event_ids)
        if not entries:
            await interaction.edit_original_response(
                content=None,
                embed=embeds.error_embed("No players in those archives."),
            )
            return

        await interaction.edit_original_response(
            content=f"Searching {len(entries):,} players..."
        )
        matches = await asyncio.to_thread(
            _search_entries, resolved, entries, name, tier_spec
        )

        if not matches:
            extra = f" at tier {tier}" if tier is not None else ""
            await interaction.edit_original_response(
                content=None,
                embed=embeds.error_embed(
                    f"No match for `{tools.escape_md(name)}`{extra}."
                ),
            )
            return
        if len(matches) == 1:
            match = matches[0]
            await interaction.edit_original_response(
                content=None,
                embed=self._detail_embed(
                    self.bot.pjsk.get_event(match.event_id),  # type: ignore[union-attr]
                    match.event_id,
                    resolved,
                    match,
                    tier,
                ),
            )
            return

        matches = matches[:_MAX_RESULTS]
        view = _ArchiveUserView(
            cog=self,
            region=resolved,
            tier=tier,
            matches=matches,
            restrict_to=interaction.user.id,
        )
        await interaction.edit_original_response(
            content=None,
            embed=embeds.embed(
                title="Multiple matches",
                description=(
                    f"**{len(matches)}** matches for "
                    f"`{tools.escape_md(name)}`. Please choose one:"
                ),
                color=discord.Color.blurple(),
            ),
            view=view,
        )
        view.message = await interaction.original_response()

    @dev.command(
        name="analyze_event_user",
        description="(DEV ONLY) Analyze a player's event stats for signs of cheating.",
    )
    @app_commands.describe(
        user="PJSK game user id",
        event="event to analyze (default: the region's latest)",
        region="Game server region.",
        ephemeral="private response, default off",
    )
    @app_commands.autocomplete(
        event=_archive_event_autocomplete,
        region=autocompletes.pjsk_region(EVENT_REGIONS),
    )
    async def analyze_event_user(
        self,
        interaction: discord.Interaction,
        user: str,
        event: str | None = None,
        region: str = "default",
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        if not user.strip().isdigit():
            await interaction.edit_original_response(
                embed=embeds.error_embed("User id must be a number.")
            )
            return
        resolved = await self._resolve_region(interaction, region)
        if resolved is None:
            return
        event_id = await self._resolve_event_id(resolved, event)
        if event_id is None:
            await interaction.edit_original_response(
                embed=embeds.error_embed("No event found for this region.")
            )
            return
        await self._run_user_analysis(
            interaction, int(user.strip()), resolved, event_id
        )

    @staticmethod
    def _profile_facts(
        profile: dict,
    ) -> tuple[dict, list[int], list[tuple[str, int, int, int]]]:
        user_obj = profile["user"]
        char_ranks = sorted(
            (c.get("characterRank", 0) for c in profile.get("userCharacters", [])),
            reverse=True,
        )
        clear_rows = {
            d["musicDifficultyType"]: d
            for d in profile.get("userMusicDifficultyClearCount", [])
            if "musicDifficultyType" in d
        }
        clears = [
            (
                d,
                clear_rows[d].get("liveClear", 0),
                clear_rows[d].get("fullCombo", 0),
                clear_rows[d].get("allPerfect", 0),
            )
            for d in _DIFFS
            if d in clear_rows
        ]
        return user_obj, char_ranks, clears

    def _event_days(self, event_id: int) -> float:
        start = self._event_start(event_id)
        return (time.time() * 1000 - start) / 86_400_000 if start else 10**9

    async def _run_user_analysis(
        self,
        interaction: discord.Interaction,
        user_id: int,
        region: str,
        event_id: int,
    ) -> None:
        try:
            resp = await self.bot.sbuga.get_profile(user_id, region, fresh=True)  # type: ignore[union-attr]
        except Exception:
            resp = None
        profile = resp.profile if resp else None
        if not profile or not profile.get("user"):
            await interaction.edit_original_response(
                embed=embeds.error_embed("Not found.")
            )
            return

        info = cast("InfoCog | None", self.bot.get_cog("InfoCog"))
        if info is None:
            await interaction.edit_original_response(
                embed=embeds.error_embed("Information cog isn't loaded.")
            )
            return

        await interaction.edit_original_response(content="Analyzing...")
        data = await info._isv_build(str(user_id), region, False, fresh=False)
        tables = await cheat_check.load_tables(self.bot.sbuga, region, event_id)  # type: ignore[union-attr]
        charts = await cheat_check.load_charts(self.bot.pjsk, region)  # type: ignore[union-attr]
        if not charts:
            await interaction.edit_original_response(
                content=None,
                embed=embeds.error_embed("No charts available for this region."),
            )
            return

        user_obj, char_ranks, clears = self._profile_facts(profile)
        ucards = {c["cardId"]: c for c in profile.get("userCards", []) if "cardId" in c}
        master_ranks = {cid: (c.get("masterRank") or 0) for cid, c in ucards.items()}
        honor = (profile.get("userProfileHonors") or [{}])[0].get("honorId")
        lead = (
            data.member_cards.get(data.leader_id)
            if data.leader_id is not None
            else None
        )
        bonus_pct = ep_sim.event_bonus(
            self.bot.pjsk,  # type: ignore[union-attr]
            data.member_ids,
            master_ranks,
            honor,
            lead.character_id if lead else None,
            tables.bonus,
            tables.gcu_by_key,
        )
        power = (profile.get("totalPower") or {}).get("totalPower") or 0
        join_date, age_days = cheat_check.join_info(user_id)

        series: list[tuple[int, int]] = []
        event_rank: int | None = None
        if event_id in event_store.list_archived_events(region):
            series, event_rank = await asyncio.to_thread(
                cheat_check.event_series, region, event_id, user_id
            )

        view = _AnalyzeView(
            cog=self,
            event=self.bot.pjsk.get_event(event_id),  # type: ignore[union-attr]
            tables=tables,
            charts=charts,
            power=power,
            data=data,
            bonus_pct=bonus_pct,
            series=series,
            event_days=self._event_days(event_id),
            clears=clears,
            username=user_obj.get("name", ""),
            user_id=user_id,
            player_rank=user_obj.get("rank"),
            join_date=join_date,
            age_days=age_days,
            char_ranks=char_ranks,
            event_rank=event_rank,
            region=region,
            restrict_to=interaction.user.id,
        )
        await interaction.edit_original_response(
            content=None, embed=view.render_embed(), view=view
        )
        view.message = await interaction.original_response()

    async def _event_lb_rows(
        self, region: str, event_id: int
    ) -> list[tuple[int | None, int, str | None]]:
        """(rank, user_id, name) for an event's leaderboard - top 100 + border tiers, the best rank
        per user. The live event comes from the worker's latest poll; a past one from its archive."""
        cur = await event_store.read_current_event(region)
        rows: list[dict] = []
        if cur and cur.event_id == event_id:
            for block in (cur.top_100, cur.border):
                if not block:
                    continue
                rows += block.get("rankings") or []
                rows += block.get("borderRankings") or []
        else:
            rows = await asyncio.to_thread(_last_snapshot_rows, region, event_id)
        best: dict[int, tuple[int | None, int, str | None]] = {}
        for r in rows:
            uid = r.get("userId")
            if uid is None:
                continue
            uid = int(uid)
            rank = r.get("rank")
            prev = best.get(uid)
            if prev is None or (
                rank is not None and (prev[0] is None or rank < prev[0])
            ):
                best[uid] = (rank, uid, r.get("name"))
        return sorted(best.values(), key=lambda t: (t[0] is None, t[0] or 0))

    async def _user_verdict(
        self,
        user_id: int,
        region: str,
        event_days: float,
        series: list[tuple[int, int]],
        event_rank: int | None,
    ) -> _LbVerdict | None:
        try:
            resp = await self.bot.sbuga.get_profile(user_id, region)  # type: ignore[union-attr]
        except Exception:
            return None
        profile = resp.profile if resp else None
        if not profile or not profile.get("user"):
            return None
        user_obj, char_ranks, clears = self._profile_facts(profile)
        join_date, age_days = cheat_check.join_info(user_id)
        _, signals, _, verdict = cheat_check.assess(
            age_days=age_days,
            player_rank=user_obj.get("rank"),
            char_ranks=char_ranks,
            clears=clears,
            event_rank=event_rank,
            region=region,
            join_date=join_date,
            event_days=event_days,
            series=series,
        )
        return _LbVerdict(
            user_id,
            user_obj.get("name", ""),
            user_obj.get("rank"),
            event_rank,
            verdict,
            [s for s in signals if s.severity],
        )

    @dev.command(
        name="analyze_event_lb",
        description="(DEV ONLY) Scan a whole event leaderboard and flag suspicious players.",
    )
    @app_commands.describe(
        event="event to scan (default: the region's latest)",
        region="Game server region.",
        ephemeral="private response, default off",
    )
    @app_commands.autocomplete(
        event=_archive_event_autocomplete,
        region=autocompletes.pjsk_region(EVENT_REGIONS),
    )
    async def analyze_event_lb(
        self,
        interaction: discord.Interaction,
        event: str | None = None,
        region: str = "default",
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        resolved = await self._resolve_region(interaction, region)
        if resolved is None:
            return
        event_id = await self._resolve_event_id(resolved, event)
        if event_id is None:
            await interaction.edit_original_response(
                embed=embeds.error_embed("No event found for this region.")
            )
            return
        rows = await self._event_lb_rows(resolved, event_id)
        if not rows:
            await interaction.edit_original_response(
                embed=embeds.error_embed("No leaderboard data for this event.")
            )
            return

        await interaction.edit_original_response(
            content=f"Analyzing {len(rows)} players..."
        )
        event_days = self._event_days(event_id)
        user_ids = [uid for _, uid, _ in rows]
        series_map = await asyncio.to_thread(
            cheat_check.event_series_batch, resolved, event_id, user_ids
        )
        sem = asyncio.Semaphore(8)

        async def analyze(uid: int) -> _LbVerdict | None:
            series, event_rank = series_map.get(uid, ([], None))
            async with sem:
                return await self._user_verdict(
                    uid, resolved, event_days, series, event_rank
                )

        results = [
            r for r in await asyncio.gather(*(analyze(u) for u in user_ids)) if r
        ]
        order = {cheat_check.HIGHLY_SUSPICIOUS: 0, cheat_check.SUSPICIOUS: 1}
        flagged = sorted(
            (r for r in results if r.verdict != cheat_check.NOT_SUSPICIOUS),
            key=lambda r: (order.get(r.verdict, 2), r.event_rank or 10**9),
        )

        ev = self.bot.pjsk.get_event(event_id)  # type: ignore[union-attr]
        title = f"{ev.name if ev else f'Event {event_id}'} - LB Scan"
        highly = sum(1 for r in flagged if r.verdict == cheat_check.HIGHLY_SUSPICIOUS)
        summary = (
            f"Scanned **{len(results)}** players: "
            f"**{highly}** highly suspicious, **{len(flagged) - highly}** suspicious."
        )
        if not flagged:
            em = embeds.embed(title=title, color=discord.Color.green())
            em.description = f"{summary}\nNothing flagged."
            await interaction.edit_original_response(content=None, embed=em)
            return

        lines: list[str] = []
        for r in flagged:
            tag = "🔴" if r.verdict == cheat_check.HIGHLY_SUSPICIOUS else "🟡"
            rk = f"T{r.event_rank}" if r.event_rank else "T?"
            reason = (
                max(r.signals, key=lambda s: s.severity).detail if r.signals else ""
            )
            name = tools.escape_md(r.name) if r.name else str(r.user_id)
            lines.append(f"{tag} `{rk}` {name} - `{r.user_id}`\n{reason}")

        body, shown = "", 0
        for line in lines:
            if len(summary) + len(body) + len(line) + 2 > 3900:
                break
            body += line + "\n\n"
            shown += 1
        if shown < len(lines):
            body += f"… +{len(lines) - shown} more"
        em = embeds.embed(title=title, color=discord.Color.orange())
        em.description = f"{summary}\n\n{body.strip()}"
        if ev and ev.logo_url:
            em.set_thumbnail(url=ev.logo_url)
        await interaction.edit_original_response(content=None, embed=em)

    @dev.command(
        name="analyze_event_user_tier",
        description="(DEV ONLY) Analyze the player at a given event tier for signs of cheating.",
    )
    @app_commands.describe(
        tier="event tier (rank) to analyze, e.g. 50",
        event="event to analyze (default: the region's latest)",
        region="Game server region.",
        ephemeral="private response, default off",
    )
    @app_commands.autocomplete(
        event=_archive_event_autocomplete,
        region=autocompletes.pjsk_region(EVENT_REGIONS),
    )
    async def analyze_event_user_tier(
        self,
        interaction: discord.Interaction,
        tier: int,
        event: str | None = None,
        region: str = "default",
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        if tier < 1:
            await interaction.edit_original_response(
                embed=embeds.error_embed("Tier must be 1 or higher.")
            )
            return
        resolved = await self._resolve_region(interaction, region)
        if resolved is None:
            return
        event_id = await self._resolve_event_id(resolved, event)
        if event_id is None:
            await interaction.edit_original_response(
                embed=embeds.error_embed("No event found for this region.")
            )
            return
        rows = await self._event_lb_rows(resolved, event_id)
        match = next((uid for rank, uid, _ in rows if rank == tier), None)
        if match is None:
            await interaction.edit_original_response(
                embed=embeds.error_embed(f"No player at tier {tier} for this event.")
            )
            return
        await self._run_user_analysis(interaction, match, resolved, event_id)

    @commands.command()
    async def eval(self, ctx: commands.Context) -> None:
        cmd = ctx.message.content.split("\n")
        del cmd[0]
        if cmd and cmd[-1] == "```":
            del cmd[-1]
        if cmd:
            del cmd[0]
        code = "\n".join(cmd)
        try:
            indented = "".join(f"\n    {line}" for line in code.split("\n")).strip()
            # exec into an explicit namespace: a function's locals() isn't a live dict, so
            # defining __ex there and re-reading via locals() loses it (KeyError: '__ex')
            scope = {**globals(), **locals()}
            exec(f"async def __ex(ctx):\n    {indented}", scope)
            await scope["__ex"](ctx)
        except Exception as e:
            result = "".join(traceback.format_exception(e)).replace("`", "\\`")
            await ctx.reply(f"**Eval failed:**\n```python\n{result}\n```")
            await ctx.message.add_reaction("❌")
        else:
            await ctx.message.add_reaction("✅")

    @dev.command(
        name="prepare_restart",
        description="(DEV ONLY) Flag the bot to restart at the next opportunity.",
    )
    @app_commands.describe(
        ephemeral="Only you can see the reply (default: visible to everyone)."
    )
    async def prepare_restart(
        self, interaction: discord.Interaction, ephemeral: bool = False
    ) -> None:
        self.bot.restarting = True
        await interaction.response.send_message(
            embed=embeds.embed("Ok. (give it a moment before the actual restart)"),
            ephemeral=ephemeral,
        )

    @dev.command(
        name="cancel_restart", description="(DEV ONLY) Cancel a pending restart."
    )
    @app_commands.describe(
        ephemeral="Only you can see the reply (default: visible to everyone)."
    )
    async def cancel_restart(
        self, interaction: discord.Interaction, ephemeral: bool = False
    ) -> None:
        self.bot.restarting = False
        await interaction.response.send_message(
            embed=embeds.embed("Ok.."), ephemeral=ephemeral
        )

    @commands.command()
    async def sync(self, ctx: commands.Context, guild: int | None = None) -> None:
        msg = await ctx.reply("Hold on...")
        if guild:
            cmds = await self.bot.tree.sync(guild=discord.Object(id=guild))
            self.bot.app_commands.extend(cmds)
            await msg.edit(content=f"Synced {len(cmds)} commands to guild {guild}.")
        else:
            self.bot.app_commands = await self._sync_global()
            await msg.edit(
                content=f"Synced {len(self.bot.app_commands)} global commands."
            )

    async def _sync_global(self) -> list[app_commands.AppCommand]:
        """tree.sync() but keeping the activity's entry point command since bulk
        updates are not allowed to drop it (error 50240) and the tree doesn't
        know about it"""
        tree = self.bot.tree
        app_id = self.bot.application_id
        assert app_id is not None
        existing = await self.bot.http.get_global_commands(app_id)
        entry_points = [c for c in existing if c.get("type") == 4]
        payload = [c.to_dict(tree) for c in tree._get_all_commands(guild=None)]
        payload.extend(entry_points)  # type: ignore[arg-type]  # TypedDict vs Dict
        data = await self.bot.http.bulk_upsert_global_commands(app_id, payload=payload)
        return [app_commands.AppCommand(data=d, state=tree._state) for d in data]

    @dev.command(name="reload", description="(DEV ONLY) Reload a cog.")
    @app_commands.describe(
        cog="Cog name under cogs/ (e.g. events).",
        ephemeral="private response, default off",
    )
    async def reload(
        self, interaction: discord.Interaction, cog: str, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        await self._extension_action(
            interaction, self.bot.reload_extension, cog, "Reload", ephemeral
        )

    @dev.command(name="load", description="(DEV ONLY) Load a cog.")
    @app_commands.describe(
        cog="Cog name under cogs/ (e.g. events).",
        ephemeral="private response, default off",
    )
    async def load(
        self, interaction: discord.Interaction, cog: str, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        await self._extension_action(
            interaction, self.bot.load_extension, cog, "Load", ephemeral
        )

    @dev.command(name="unload", description="(DEV ONLY) Unload a cog.")
    @app_commands.describe(
        cog="Cog name under cogs/ (e.g. events).",
        ephemeral="private response, default off",
    )
    async def unload(
        self, interaction: discord.Interaction, cog: str, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        await self._extension_action(
            interaction, self.bot.unload_extension, cog, "Unload", ephemeral
        )

    async def _extension_action(
        self,
        interaction: discord.Interaction,
        action: Callable[[str], Awaitable[None]],
        cog: str,
        verb: str,
        ephemeral: bool,
    ) -> None:
        try:
            await action(f"cogs.{cog}")
            await interaction.followup.send(
                embed=embeds.success_embed(f"{verb}ed `{cog}`!"), ephemeral=ephemeral
            )
        except Exception as e:
            await interaction.followup.send(
                embed=embeds.error_embed(f"{verb} failed for `{cog}`.\n```{e}```"),
                ephemeral=ephemeral,
            )

    @dev.command(
        name="update_constants", description="(DEV ONLY) Re-download chart constants."
    )
    @app_commands.describe(
        ephemeral="Only you can see the reply (default: visible to everyone)."
    )
    async def update_constants(
        self, interaction: discord.Interaction, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            assert self.bot.constants
            await self.bot.constants.update()
            constants = self.bot.constants
            await interaction.followup.send(
                embed=embeds.success_embed(
                    f"**Constants:** `{len(constants.constants)}` charts\n"
                    f"**Overrides:** `{len(constants.constants_override)}` charts",
                    title="Constants Updated",
                ),
                ephemeral=ephemeral,
            )
        except Exception as e:
            await interaction.followup.send(
                embed=embeds.error_embed(
                    f"Failed to update constants.\n```{e}```",
                    title="Update Failed",
                ),
                ephemeral=ephemeral,
            )

    @dev.command(
        name="chart_clip_status", description="(DEV ONLY) Chart-clip cache status."
    )
    @app_commands.describe(
        ephemeral="Only you can see the reply (default: visible to everyone)."
    )
    async def chart_clip_status(
        self, interaction: discord.Interaction, ephemeral: bool = False
    ) -> None:
        from services import chart_cache

        s = chart_cache.stats()
        labels = {
            "chart": "Charts",
            "chart_append": "Chart Appends",
            "chart_expert": "Chart Experts",
        }
        pools = "\n".join(
            f"**{labels.get(t, t)}:** {have}/{target}"
            for t, (have, target) in s["pools"].items()
        )
        if s["generated"]:
            gen = (
                f"**Generated this session:** {s['generated']}\n"
                f"**Avg time per clip:** {s['avg_per_clip']:.1f}s "
                f"(rendering {chart_cache.FILL_CONCURRENCY} at once)\n"
                f"**Avg time for 1 clip:** {s['avg_one_clip']:.1f}s"
            )
        else:
            gen = "None generated so far."
        await interaction.response.send_message(
            embed=embeds.embed(
                title="Chart Clip Cache",
                description=f"{pools}\n\n{gen}",
                color=discord.Color.blurple(),
            ),
            ephemeral=ephemeral,
        )

    @dev.command(
        name="refresh",
        description="(DEV ONLY) Refresh PJSK data + constants from sbuga.",
    )
    @app_commands.describe(
        ephemeral="Only you can see the reply (default: visible to everyone)."
    )
    async def refresh(
        self, interaction: discord.Interaction, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            assert self.bot.pjsk and self.bot.constants
            await self.bot.pjsk.refresh(force=True)
            await self.bot.constants.update()
            await interaction.followup.send(
                embed=embeds.success_embed(
                    "Refreshed data!", title="Refresh Successful"
                ),
                ephemeral=ephemeral,
            )
        except Exception as e:
            await interaction.followup.send(
                embed=embeds.error_embed(
                    f"Failed to refresh.\n```{e}```", title="Refresh Failed"
                ),
                ephemeral=ephemeral,
            )

    @dev.command(name="ban", description="(DEV ONLY) Ban a user from the bot.")
    @app_commands.describe(
        user="User to ban.",
        ephemeral="private response, default off",
    )
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        await self.bot.user_data.set_banned(user.id, True)  # type: ignore[union-attr]
        self.bot.cache.discord_bans.pop(user.id, None)
        await interaction.followup.send(
            embed=embeds.embed(f"Banned {user.display_name}."), ephemeral=ephemeral
        )

    @dev.command(name="unban", description="(DEV ONLY) Unban a user from the bot.")
    @app_commands.describe(
        user="User to unban.",
        ephemeral="private response, default off",
    )
    async def unban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        await self.bot.user_data.set_banned(user.id, False)  # type: ignore[union-attr]
        self.bot.cache.discord_bans.pop(user.id, None)
        await interaction.followup.send(
            embed=embeds.embed(f"Unbanned {user.display_name}."), ephemeral=ephemeral
        )

    @dev.command(
        name="accounts", description="(DEV ONLY) Show a user's linked PJSK accounts."
    )
    @app_commands.describe(
        user_id="Discord user id.",
        ephemeral="private response, default off",
    )
    async def accounts(
        self, interaction: discord.Interaction, user_id: str, ephemeral: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        if not user_id.isdigit():
            await interaction.followup.send(
                embed=embeds.error_embed("User id must be a number."),
                ephemeral=ephemeral,
            )
            return
        uid = int(user_id)
        embed = discord.Embed(
            title="PJSK Linked Accounts", color=discord.Color.blurple()
        )
        lines = []
        for region in REGIONS:
            pjsk_id = await self.bot.user_data.get_pjsk_id(uid, region)  # type: ignore[union-attr]
            lines.append(
                f"**{region.upper()}:** {'`' + str(pjsk_id) + '`' if pjsk_id else 'Not Linked'}"
            )
        embed.description = "\n".join(lines)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @dev.command(
        name="dev_link", description="(DEV ONLY) Link a PJSK account to a user."
    )
    @app_commands.describe(
        user="Discord user to link.",
        account_id="PJSK account id.",
        region="Region (en/jp/tw/kr/cn).",
        ephemeral="private response, default off",
    )
    async def dev_link(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        account_id: str,
        region: str,
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        if not account_id.isdigit():
            await interaction.followup.send(
                embed=embeds.error_embed("Account id must be a number."),
                ephemeral=ephemeral,
            )
            return
        await self.bot.user_data.update_pjsk_id(
            user.id, int(account_id), region.lower()
        )  # type: ignore[union-attr]
        await interaction.followup.send(
            embed=embeds.success_embed(
                f"Linked {user.display_name} → `{account_id}` ({region.upper()})."
            ),
            ephemeral=ephemeral,
        )

    @dev.command(
        name="guess_reset", description="(DEV ONLY) Reset a user's guessing stats."
    )
    @app_commands.describe(
        user="User whose stats to reset.",
        key="Guess key.",
        stat="Stat to reset, or 'all'.",
        ephemeral="private response, default off",
    )
    async def guess_reset(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        key: str,
        stat: str,
        ephemeral: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            await self.bot.user_data.reset_guesses(
                user.id, key, None if stat == "all" else stat
            )  # type: ignore[union-attr]
            await interaction.followup.send(
                embed=embeds.success_embed(f"Reset guess stats. Key: `{stat}`"),
                ephemeral=ephemeral,
            )
        except Exception as e:
            await interaction.followup.send(
                embed=embeds.error_embed(f"Failed to reset.\n```{e}```"),
                ephemeral=ephemeral,
            )


class _ArchiveUserView(SbugaView):
    """Dropdown of the players an archive search matched; picking one shows their detail."""

    def __init__(
        self,
        *,
        cog: DevCog,
        region: str,
        tier: str | None,
        matches: list[_Match],
        restrict_to: int,
    ) -> None:
        super().__init__(timeout=180, restrict_to=restrict_to)
        self.cog = cog
        self.region = region
        self.tier = tier
        self._matches = {f"{m.event_id}:{m.user_id}": m for m in matches}
        options = [
            discord.SelectOption(
                label=(m.name or str(m.user_id))[:100],
                value=key,
                description=self._option_description(m)[:100],
            )
            for key, m in self._matches.items()
        ]
        self.select: discord.ui.Select = discord.ui.Select(
            placeholder="Pick a player...", options=options
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    def _option_description(self, match: _Match) -> str:
        event = self.cog.bot.pjsk.get_event(match.event_id)  # type: ignore[union-attr]
        event_name = event.name if event else f"Event {match.event_id}"
        if match.rank is not None and match.score is not None:
            tier = f"T{match.rank} - {match.score:,}"
        elif match.rank is not None:
            tier = f"T{match.rank}"
        else:
            tier = "No tracked tier"
        return f"{event_name} - {tier}"

    async def _on_select(self, interaction: discord.Interaction) -> None:
        match = self._matches[self.select.values[0]]
        event = self.cog.bot.pjsk.get_event(match.event_id)  # type: ignore[union-attr]
        await interaction.response.edit_message(
            embed=self.cog._detail_embed(
                event, match.event_id, self.region, match, self.tier
            ),
            view=self,
        )


_VERDICT_COLORS = {
    "HIGHLY SUSPICIOUS": discord.Color.red(),
    "SUSPICIOUS": discord.Color.gold(),
    "NOT SUSPICIOUS": discord.Color.green(),
}


class _AnalyzeSkillsModal(discord.ui.Modal, title="Set Skill Levels"):
    def __init__(self, view: _AnalyzeView) -> None:
        super().__init__()
        self.panel = view
        self._inputs: dict[int, discord.ui.TextInput] = {}
        for slot, cid in enumerate(view.data.member_ids, start=1):
            card = view.data.member_cards.get(cid)
            name = card.prefix if card and card.prefix else f"Card {cid}"
            field = discord.ui.TextInput(
                label=f"{slot}. {name}"[:45],
                default=str(view.data.skill_levels.get(cid, 4)),
                placeholder="1-4",
                min_length=1,
                max_length=1,
            )
            self.add_item(field)
            self._inputs[cid] = field

    async def on_submit(self, interaction: discord.Interaction) -> None:
        for cid, field in self._inputs.items():
            value = field.value.strip()
            if value.isdigit():
                self.panel.data.skill_levels[cid] = max(1, min(4, int(value)))
        await interaction.response.edit_message(
            embed=self.panel.render_embed(), view=self.panel
        )


class _EnergySelect(discord.ui.Select):
    def __init__(self, view: _AnalyzeView) -> None:
        self.panel = view
        energies = sorted(e for e in view.tables.boosts if e >= 1)
        options = [
            discord.SelectOption(
                label=f"{e} energy (x{view.tables.boosts[e]})",
                value=str(e),
                default=(e == view.energy),
            )
            for e in energies
        ][:25]
        super().__init__(placeholder="Energy spent", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        self.panel.energy = int(self.values[0])
        for option in self.options:
            option.default = int(option.value) == self.panel.energy
        await interaction.response.edit_message(
            embed=self.panel.render_embed(), view=self.panel
        )


class _AnalyzeView(SbugaView):
    def __init__(
        self,
        *,
        cog: DevCog,
        event: Event | None,
        tables: cheat_check.EpTables,
        charts: dict[tuple[int, str], cheat_check.ChartInfo],
        power: int,
        data: Any,
        bonus_pct: float,
        series: list[tuple[int, int]],
        event_days: float,
        clears: list[tuple[str, int, int, int]],
        username: str,
        user_id: int,
        player_rank: int | None,
        join_date: str,
        age_days: float,
        char_ranks: list[int],
        event_rank: int | None,
        region: str,
        restrict_to: int,
    ) -> None:
        super().__init__(timeout=300, restrict_to=restrict_to)
        self.cog = cog
        self.event = event
        self.tables = tables
        self.charts = charts
        self.power = power
        self.data = data
        self.bonus_pct = bonus_pct
        self.series = series
        self.event_days = event_days
        self.clears = clears
        self.username = username
        self.user_id = user_id
        self.player_rank = player_rank
        self.join_date = join_date
        self.age_days = age_days
        self.char_ranks = char_ranks
        self.event_rank = event_rank
        self.region = region
        self.energy = cheat_check.DEFAULT_ENERGY
        self.add_item(_EnergySelect(self))

    @discord.ui.button(label="Set Skill Levels", style=discord.ButtonStyle.secondary)
    async def set_skills(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(_AnalyzeSkillsModal(self))

    def _compute(
        self,
    ) -> tuple[
        cheat_check.EpResult,
        cheat_check.Metrics,
        list[cheat_check.Signal],
        list[str],
        str,
    ]:
        d = self.data
        per_card, _ = isv.deck_isv(
            d.skills,
            d.skill_levels,
            d.ranks,
            d.unit_counts,
            d.member_unit_sets,
            d.leader_id,
        )
        member_rates = [per_card.get(c, 0.0) for c in d.member_ids]
        leader_rate = per_card.get(d.leader_id, 0.0) if d.leader_id is not None else 0.0
        ep = cheat_check.compute_ep(
            self.tables,
            self.charts,
            self.power,
            member_rates,
            leader_rate,
            self.bonus_pct,
            self.energy,
        )
        metrics, signals, positives, verdict = cheat_check.assess(
            age_days=self.age_days,
            player_rank=self.player_rank,
            char_ranks=self.char_ranks,
            clears=self.clears,
            event_rank=self.event_rank,
            region=self.region,
            join_date=self.join_date,
            event_days=self.event_days,
            series=self.series,
        )
        return ep, metrics, signals, positives, verdict

    def render_embed(self) -> discord.Embed:
        ep, metrics, signals, positives, verdict = self._compute()
        title = f"{tools.escape_md(self.username) or self.user_id} - Event Analysis"
        em = embeds.embed(title=title, color=_VERDICT_COLORS[verdict])
        if self.event and self.event.logo_url:
            em.set_thumbnail(url=self.event.logo_url)
        lines = [
            f"**Verdict: {verdict}**",
            "",
            f"**User ID:** `{self.user_id}`",
            f"**Player Rank:** {self.player_rank or '?'}    **Power:** {self.power:,}",
            f"**Joined:** {self.join_date} ({self.age_days:.0f}d ago)",
        ]
        if self.char_ranks:
            lines.append(
                f"**Top Character Ranks:** {', '.join(str(r) for r in self.char_ranks[:5])}"
            )
        if self.event_rank:
            lines.append(f"**Event Rank:** T{self.event_rank}")
        em.description = "\n".join(lines)

        clear_lines = []
        for diff, clr, fc, ap in self.clears:
            mark = " ⚠" if clr >= cheat_check.CLEAR_FLOOR and clr == fc == ap else ""
            icon = emojis.difficulty_colors.get(diff, f"`{diff}`")
            clear_lines.append(f"{icon} {clr}/{fc}/{ap}{mark}")
        if clear_lines:
            em.add_field(name="Clears/FCs/APs", value="\n".join(clear_lines), inline=False)

        if ep.best:
            top = "\n".join(
                f"{s.name} [{s.difficulty}] - {s.ep:,} EP" for s in ep.per_song[:3]
            )
            em.add_field(
                name=f"Max Solo EP (bonus {self.bonus_pct:.0f}%, {self.energy} energy x{ep.rate})",
                value=f"**Best: {ep.best.ep:,} EP/game**\n{top}",
                inline=False,
            )

        if self.series:
            act = []
            if metrics.sustained_gph is not None:
                flat = (
                    f" ({metrics.decay:.0%} flat)" if metrics.decay is not None else ""
                )
                act.append(f"**Sustained (6h):** {metrics.sustained_gph:.0f}/hr{flat}")
            if metrics.peak_gph is not None:
                act.append(f"**Peak GPH:** {metrics.peak_gph:.0f}/hr")
            if metrics.peak_ep_gain is not None:
                act.append(f"**Peak EP gain:** {metrics.peak_ep_gain:,}")
            if metrics.longest_run is not None:
                act.append(f"**Longest minute-run:** {metrics.longest_run}")
            if metrics.session_hours is not None:
                act.append(f"**Longest session:** {metrics.session_hours:.0f}h")
            if metrics.gains is not None:
                act.append(f"**Tracked gains:** {metrics.gains}")
            em.add_field(
                name="Activity",
                value="\n".join(act) or "No gains recorded.",
                inline=False,
            )
        else:
            em.add_field(
                name="Activity",
                value="No archive data for this player.",
                inline=False,
            )

        em.add_field(
            name="Positive Signals",
            value="\n".join(f"- {p}" for p, _ in positives) if positives else "None.",
            inline=False,
        )
        sig_lines = [f"- {s.detail}" for s in signals if s.severity]
        em.add_field(
            name="Signals",
            value="\n".join(sig_lines) if sig_lines else "Nothing notable.",
            inline=False,
        )
        return em


async def setup(bot: SbugaBot) -> None:
    await bot.add_cog(DevCog(bot))
