"""DJ permission logic (duck-typed so it is easy to test)."""
from __future__ import annotations

from typing import Any


def is_dj(member: Any, settings: dict[str, Any]) -> bool:
    """Admins, members with Manage Server and holders of the configured DJ role are DJs."""
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    role_id = settings.get("dj_role_id")
    return bool(role_id and any(role.id == role_id for role in getattr(member, "roles", [])))


def humans_in_channel(channel: Any) -> list[Any]:
    return [m for m in getattr(channel, "members", []) if not m.bot]


def can_control(member: Any, settings: dict[str, Any], voice_channel: Any = None) -> bool:
    """Whether ``member`` may use playback controls (skip, stop, volume, effects, seek...).

    * DJ-only mode off  -> everybody in the voice channel.
    * DJ-only mode on   -> DJs, or a member who is alone with the bot.
    """
    if not settings.get("dj_only"):
        return True
    if is_dj(member, settings):
        return True
    if voice_channel is not None:
        humans = humans_in_channel(voice_channel)
        return len(humans) == 1 and humans[0].id == member.id
    return False
