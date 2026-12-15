from __future__ import annotations

import asyncio
import hashlib
import io
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from helpers import best30_generate as b30gen
from helpers import embeds, unblock

if TYPE_CHECKING:
    from main import SbugaBot

PJSKB30_BASE = "https://pjskb30.app"
CLEARS_URL = PJSKB30_BASE + "/api/sync/clears/{discord_id}"
CHARTS_URL = PJSKB30_BASE + "/api/charts"
CHARTS_TTL = 300
JACKET_CACHE = Path("cache/b30_jackets")
SIZE = 30
FC_PENALTY = 1
COOLDOWN = 20

LOGIN_MSG = (
    "Please login on https://pjskb30.app with Discord and sync your best AP and FCs."
)


def _compute(charts: list[dict[str, Any]], clears: dict[str, str]):
    scored = []
    for c in charts:
        clear = clears.get(c["id"])
        if not clear:
            continue
        rating = c["constant"] - (FC_PENALTY if clear == "fc" else 0)
        scored.append((c, clear, rating))
    scored.sort(key=lambda e: (e[2], e[0]["constant"]), reverse=True)
    top = scored[:SIZE]
    rating = sum(e[2] for e in top) / SIZE if SIZE else 0.0
    return top, rating


def _today_mdy() -> str:
    now = datetime.now(tz=timezone.utc)
    return f"{now.month}/{now.day}/{now.year}"


class Best30Cog(commands.Cog):
    def __init__(self, bot: SbugaBot) -> None:
        self.bot = bot
        self._charts: list[dict[str, Any]] | None = None
        self._charts_at = 0.0
        self.cooldowns: dict[int, float] = {}
        JACKET_CACHE.mkdir(parents=True, exist_ok=True)

    async def _get_charts(self, session: aiohttp.ClientSession) -> list[dict[str, Any]]:
        now = time.time()
        charts = self._charts
        if charts is None or now - self._charts_at > CHARTS_TTL:
            async with session.get(CHARTS_URL) as resp:
                resp.raise_for_status()
                data = await resp.json()
            charts = data["charts"]
            self._charts = charts
            self._charts_at = now
        return charts

    async def _get_clears(
        self, session: aiohttp.ClientSession, discord_id: int
    ) -> dict[str, str]:
        async with session.get(CLEARS_URL.format(discord_id=discord_id)) as resp:
            if resp.status != 200:
                return {}
            data = await resp.json()
        clears = {cid: "ap" for cid in data.get("ap", [])}
        clears.update({cid: "fc" for cid in data.get("fc", [])})
        return clears

    async def _jackets(
        self, session: aiohttp.ClientSession, urls: list[str]
    ) -> dict[str, bytes]:
        out: dict[str, bytes] = {}

        async def one(url: str) -> None:
            path = JACKET_CACHE / f"{hashlib.sha1(url.encode()).hexdigest()}.img"
            try:
                out[url] = path.read_bytes()
                return
            except OSError:
                pass
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return
                    data = await resp.read()
            except aiohttp.ClientError:
                return
            out[url] = data
            try:
                path.write_bytes(data)
            except OSError:
                pass

        await asyncio.gather(*(one(u) for u in {u for u in urls if u}))
        return out

    @app_commands.command(
        name="b30", description="Generate your PJSK Best 30 from pjskb30.app."
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def b30(self, interaction: discord.Interaction) -> None:
        end = self.cooldowns.get(interaction.user.id, 0) + COOLDOWN
        if end > time.time():
            await interaction.response.send_message(
                embed=embeds.error_embed(f"Slow down. Try again <t:{int(end)}:R>."),
                ephemeral=True,
            )
            return
        self.cooldowns[interaction.user.id] = time.time()

        await interaction.response.defer(thinking=True)
        timings: dict[str, float] = {}
        t0 = time.perf_counter()
        async with aiohttp.ClientSession() as session:
            clears = await self._get_clears(session, interaction.user.id)
            timings["clears"] = time.perf_counter() - t0
            if not clears:
                await interaction.edit_original_response(content=LOGIN_MSG)
                return

            t = time.perf_counter()
            charts = await self._get_charts(session)
            timings["charts"] = time.perf_counter() - t

            t = time.perf_counter()
            top, rating = _compute(charts, clears)
            timings["compute"] = time.perf_counter() - t
            if not top:
                await interaction.edit_original_response(content=LOGIN_MSG)
                return

            t = time.perf_counter()
            jackets = await self._jackets(session, [c["jacket_url"] for c, _, _ in top])
            timings["jackets"] = time.perf_counter() - t

        entries = [
            b30gen.Entry(
                chart=b30gen.Chart(
                    id=c["id"],
                    title=c["title"],
                    title_original=c["title_original"],
                    difficulty=c["difficulty"],
                    level=c["level"],
                    is_plus=c["is_plus"],
                    constant=c["constant"],
                    jacket=jackets.get(c["jacket_url"]),
                ),
                clear=clear,
                rating=rate,
                rank=i + 1,
            )
            for i, (c, clear, rate) in enumerate(top)
        ]
        b30 = b30gen.B30(size=SIZE, entries=entries, rating=rating)
        opts = b30gen.Options(date_text=_today_mdy())

        t = time.perf_counter()
        png = await unblock.to_process_with_timeout(
            b30gen.render_best30_bytes, b30, opts, timeout=60
        )
        timings["render"] = time.perf_counter() - t
        total = time.perf_counter() - t0

        detail = " · ".join(f"{k} {v * 1000:.0f}ms" for k, v in timings.items())
        print(f"[b30] {interaction.user.id} total {total:.2f}s ({detail})")

        embed = embeds.embed(
            title="PJSK b30", description="Powered by https://pjskb30.app"
        )
        embed.set_image(url="attachment://b30.png")
        await interaction.edit_original_response(
            embed=embed, attachments=[discord.File(io.BytesIO(png), "b30.png")]
        )


async def setup(bot: SbugaBot) -> None:
    await bot.add_cog(Best30Cog(bot))
