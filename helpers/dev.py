from __future__ import annotations

import discord
from discord import app_commands


def is_dev(interaction: discord.Interaction) -> bool:
    owner_ids = getattr(interaction.client, "owner_ids", None) or set()
    return interaction.user.id in owner_ids


class DevGroup(app_commands.Group):
    """Developer-only slash group: installs publicly but every command is owner-gated."""

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault(
            "allowed_installs",
            app_commands.AppInstallationType(guild=True, user=True),
        )
        kwargs.setdefault(
            "allowed_contexts",
            app_commands.AppCommandContext(
                guild=True, dm_channel=True, private_channel=True
            ),
        )
        super().__init__(**kwargs)  # type: ignore[arg-type]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_dev(interaction):
            raise app_commands.CheckFailure("Developer only.")
        return True
