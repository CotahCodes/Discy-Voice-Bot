"""Drop-in Voice-Activated Moderation feature module for Discy (v1.1.0).

Drop this file into features/ and restart Discy to enable:
- 6 instant moderation actions: mute, unmute, deafen, undeafen, disconnect, move
- Strict exact-normalized registered nicknames/aliases and channel matching
- Built-in + custom phrase templates sorted by specificity with negation guard
- Moderator allowlist, per-moderator cooldown, and role-hierarchy/self guards
- 10 administrator slash commands and /testcommand dry-run integration
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING

import discord

_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from commands import CommandResult
from listener import normalize_text

if TYPE_CHECKING:
    from bot import FeatureContext

FEATURE_NAME = "Voice-Activated Moderation"
FEATURE_DESCRIPTION = (
    "Moderator-only voice actions (mute, unmute, deafen, undeafen, disconnect, move) "
    "with strict nickname matching, custom templates, and 10 admin slash commands."
)

MODERATION_ACTION_NAME = "moderation"

DEFAULT_CONFIG = {
    "moderation_enabled": False,
    "moderator_user_ids": [],
    "moderation_cooldown_seconds": 3.0,
    "moderation_targets": {},
    "moderation_channel_aliases": {},
    "moderation_custom_commands": {
        "mute": [],
        "unmute": [],
        "deafen": [],
        "undeafen": [],
        "disconnect": [],
        "move": [],
    },
}

MODERATION_ACTIONS = ("mute", "unmute", "deafen", "undeafen", "disconnect", "move")

MODERATION_RESERVED_NAMES = frozenset({
    "voice",
    "call",
    "channel",
    "the call",
    "vc",
    "yourself",
    "bot",
    "me",
    "everyone",
    "all",
})

MODERATION_NEGATIONS = (
    "dont",
    "do not",
    "not",
    "never",
    "stop",
)

_MODERATION_LEADING_NEGATION_RE = re.compile(
    r"^(?:please\s+)?(?:dont|do not|not|never|stop)\b"
)

_MODERATION_ACTION_PRIORITY = {
    "unmute": 2,
    "undeafen": 2,
    "mute": 1,
    "deafen": 1,
    "disconnect": 1,
    "move": 1,
}

BUILTIN_MODERATION_TEMPLATES: dict[str, tuple[str, ...]] = {
    "mute": (
        "mute {user}",
        "server mute {user}",
    ),
    "unmute": (
        "unmute {user}",
        "un mute {user}",
        "server unmute {user}",
    ),
    "deafen": (
        "deafen {user}",
        "server deafen {user}",
    ),
    "undeafen": (
        "undeafen {user}",
        "un deafen {user}",
        "server undeafen {user}",
    ),
    "disconnect": (
        "disconnect {user}",
        "kick {user}",
        "kick {user} from voice",
        "kick {user} from the call",
        "disconnect {user} from voice",
        "remove {user} from voice",
    ),
    "move": (
        "move {user} to {channel}",
        "transfer {user} to {channel}",
        "send {user} to {channel}",
    ),
}

_PLACEHOLDER_TOKEN_RE = re.compile(r"(\{[^{}]+\})")


@dataclass(frozen=True)
class CompiledModerationTemplate:
    action: str
    raw_template: str
    template: str
    source: str
    pattern: re.Pattern
    literal_words: int
    literal_chars: int
    placeholder_count: int


def _matches_any(norm_text: str, phrases: tuple[str, ...]) -> bool:
    return any(
        re.search(rf"\b{re.escape(phrase)}\b", norm_text)
        for phrase in phrases
    )


def _strip_leading_the(norm_text: str) -> str:
    if norm_text.startswith("the "):
        return norm_text[4:].strip()
    return norm_text


def normalize_moderation_template(
    action: str,
    raw_template: str,
) -> tuple[str | None, str | None]:
    """Validate and normalize a moderation command template.

    Returns (normalized_template, error_message).
    For non-move actions, shorthand phrases without placeholders expand to "<phrase> {user}".
    """
    action_key = (action or "").strip().lower()
    if action_key not in MODERATION_ACTIONS:
        return None, f'Unknown moderation action "{action}".'

    raw = (raw_template or "").strip()
    if not raw:
        return None, "Template cannot be empty."

    parts = _PLACEHOLDER_TOKEN_RE.split(raw)
    tokens: list[tuple[str, str]] = []
    seen_placeholders: list[str] = []

    for part in parts:
        if not part:
            continue
        if part.startswith("{") and part.endswith("}"):
            name = part[1:-1].strip().lower()
            if name not in {"user", "channel"}:
                return None, f'Unsupported placeholder "{{{name}}}". Use only {{user}} or {{channel}}.'
            if name in seen_placeholders:
                return None, f'Duplicate placeholder "{{{name}}}" is not allowed.'
            seen_placeholders.append(name)
            tokens.append(("ph", f"{{{name}}}"))
        else:
            if "{" in part or "}" in part:
                return None, "Template contains an unmatched curly brace."
            norm_part = normalize_text(part)
            if norm_part:
                for word in norm_part.split():
                    tokens.append(("lit", word))

    if not seen_placeholders:
        if action_key == "move":
            return None, "Move templates must include both {user} and {channel} placeholders."
        if not any(kind == "lit" for kind, _ in tokens):
            return None, "Template must contain at least one command word."
        tokens.append(("ph", "{user}"))
        seen_placeholders.append("user")

    if action_key == "move":
        if set(seen_placeholders) != {"user", "channel"}:
            return None, "Move templates must include both {user} and {channel} placeholders."
        ph_indices = [idx for idx, (kind, _) in enumerate(tokens) if kind == "ph"]
        if ph_indices[1] - ph_indices[0] <= 1:
            return None, "Move templates need at least one word between {user} and {channel}."
    else:
        if "{channel}" in {f"{{{p}}}" for p in seen_placeholders}:
            return None, f'The {{channel}} placeholder is only allowed for the "move" action.'
        if "user" not in seen_placeholders:
            return None, "Template must include the {user} placeholder."

    if not any(kind == "lit" for kind, _ in tokens):
        return None, "Template must contain at least one command word."

    return " ".join(val for _, val in tokens), None


def _compile_single_template(
    action: str,
    raw_template: str,
    norm_template: str,
    source: str,
) -> CompiledModerationTemplate:
    pieces = norm_template.split()
    regex_parts: list[str] = []
    literal_words = 0
    literal_chars = 0
    placeholder_count = 0

    for piece in pieces:
        if piece == "{user}":
            regex_parts.append(r"(?P<user>.+?)")
            placeholder_count += 1
        elif piece == "{channel}":
            regex_parts.append(r"(?P<channel>.+?)")
            placeholder_count += 1
        else:
            regex_parts.append(re.escape(piece))
            literal_words += 1
            literal_chars += len(piece)

    body = r"\s+".join(regex_parts)
    pattern = re.compile(r"^(?:please\s+)?" + body + r"(?:\s+please)?$")
    return CompiledModerationTemplate(
        action=action,
        raw_template=raw_template,
        template=norm_template,
        source=source,
        pattern=pattern,
        literal_words=literal_words,
        literal_chars=literal_chars,
        placeholder_count=placeholder_count,
    )


def get_moderation_custom_commands(config: dict) -> dict[str, list[str]]:
    raw_custom = config.get("moderation_custom_commands")
    if not isinstance(raw_custom, dict):
        raw_custom = {}
    result: dict[str, list[str]] = {}
    for action in MODERATION_ACTIONS:
        items = raw_custom.get(action, [])
        if isinstance(items, list):
            result[action] = [str(x) for x in items if str(x).strip()]
        else:
            result[action] = []
    return result


def find_template_conflict(norm_template: str, config: dict) -> tuple[str, str] | None:
    """Return (existing_action, source) if norm_template already exists."""
    for action in MODERATION_ACTIONS:
        for raw in BUILTIN_MODERATION_TEMPLATES.get(action, ()):
            norm, err = normalize_moderation_template(action, raw)
            if err is None and norm == norm_template:
                return action, "built-in"

    custom = get_moderation_custom_commands(config)
    for action in MODERATION_ACTIONS:
        for raw in custom.get(action, []):
            norm, err = normalize_moderation_template(action, raw)
            if err is None and norm == norm_template:
                return action, "custom"

    return None


def compile_moderation_templates(config: dict) -> list[CompiledModerationTemplate]:
    compiled: list[CompiledModerationTemplate] = []
    seen: set[str] = set()

    for action in MODERATION_ACTIONS:
        for raw in BUILTIN_MODERATION_TEMPLATES.get(action, ()):
            norm, err = normalize_moderation_template(action, raw)
            if err is not None or norm is None or norm in seen:
                continue
            seen.add(norm)
            compiled.append(_compile_single_template(action, raw, norm, "built-in"))

    custom = get_moderation_custom_commands(config)
    for action in MODERATION_ACTIONS:
        for raw in custom.get(action, []):
            norm, err = normalize_moderation_template(action, raw)
            if err is not None or norm is None or norm in seen:
                continue
            seen.add(norm)
            compiled.append(_compile_single_template(action, raw, norm, "custom"))

    compiled.sort(
        key=lambda item: (
            item.literal_words,
            item.literal_chars,
            item.placeholder_count,
            _MODERATION_ACTION_PRIORITY.get(item.action, 0),
            1 if item.source == "built-in" else 0,
        ),
        reverse=True,
    )
    return compiled


def validate_moderation_nickname(
    nickname: str,
    aliases: list[str] | None,
    user_id: int,
    moderation_targets: dict,
) -> tuple[dict | None, str | None]:
    """Validate nickname/aliases against reserved words and other registered users."""
    clean_nick = " ".join((nickname or "").strip().split())
    norm_nick = normalize_text(clean_nick)
    if not norm_nick:
        return None, "Nickname must contain at least one letter or number."
    if norm_nick in MODERATION_RESERVED_NAMES:
        return None, f'"{clean_nick}" is a reserved word and cannot be registered as a nickname.'

    clean_aliases: list[str] = []
    seen_norms: set[str] = {norm_nick}
    for raw_alias in aliases or []:
        cleaned = " ".join((raw_alias or "").strip().split())
        if not cleaned:
            continue
        norm_alias = normalize_text(cleaned)
        if not norm_alias:
            return None, f'Alias "{cleaned}" must contain at least one letter or number.'
        if norm_alias in MODERATION_RESERVED_NAMES:
            return None, f'"{cleaned}" is a reserved word and cannot be registered as an alias.'
        if norm_alias in seen_norms:
            continue
        seen_norms.add(norm_alias)
        clean_aliases.append(cleaned)

    target_uid_str = str(user_id)
    for other_uid_str, other_entry in (moderation_targets or {}).items():
        if str(other_uid_str) == target_uid_str or not isinstance(other_entry, dict):
            continue
        other_values = [other_entry.get("nickname", "")] + list(other_entry.get("aliases", []) or [])
        for other_val in other_values:
            other_norm = normalize_text(str(other_val))
            if other_norm and other_norm in seen_norms:
                return (
                    None,
                    f'"{other_val}" is already registered to another user (<@{other_uid_str}>).',
                )

    return {"nickname": clean_nick, "aliases": clean_aliases}, None


def resolve_moderation_target(
    raw_user: str,
    moderation_targets: dict,
) -> tuple[int | None, str | None, str | None]:
    """Strictly resolve a normalized nickname/alias to (user_id, canonical_nickname, error_code)."""
    norm_user = normalize_text(raw_user)
    if not norm_user:
        return None, None, "unregistered_target"

    matches: dict[int, str] = {}
    for uid_str, entry in (moderation_targets or {}).items():
        if not isinstance(entry, dict):
            continue
        canonical = str(entry.get("nickname", "")).strip()
        if not canonical:
            continue
        candidates = [canonical] + [str(a) for a in (entry.get("aliases", []) or [])]
        if any(normalize_text(c) == norm_user for c in candidates if normalize_text(c)):
            try:
                uid = int(uid_str)
            except (TypeError, ValueError):
                continue
            matches[uid] = canonical

    if len(matches) == 1:
        uid, canonical = next(iter(matches.items()))
        return uid, canonical, None
    if len(matches) > 1:
        return None, None, "ambiguous_target"
    return None, None, "unregistered_target"


def resolve_moderation_channel(
    raw_channel: str,
    channels: list,
    channel_aliases: dict | None = None,
) -> tuple[object | None, str | None]:
    """Strictly resolve a voice/stage channel name or alias."""
    norm_query = normalize_text(raw_channel)
    query_stripped = _strip_leading_the(norm_query)
    if not norm_query:
        return None, "No target voice channel was specified."

    query_forms = {norm_query}
    if query_stripped:
        query_forms.add(query_stripped)

    aliases_map = channel_aliases if isinstance(channel_aliases, dict) else {}
    matched_by_id: dict[int, object] = {}

    for ch in channels or []:
        ch_id = getattr(ch, "id", None)
        ch_name = getattr(ch, "name", "")
        if ch_id is None:
            continue

        candidates: set[str] = set()
        norm_name = normalize_text(str(ch_name))
        if norm_name:
            candidates.add(norm_name)
            stripped_name = _strip_leading_the(norm_name)
            if stripped_name:
                candidates.add(stripped_name)

        for raw_alias in aliases_map.get(str(ch_id), []) or []:
            norm_alias = normalize_text(str(raw_alias))
            if norm_alias:
                candidates.add(norm_alias)
                stripped_alias = _strip_leading_the(norm_alias)
                if stripped_alias:
                    candidates.add(stripped_alias)

        if query_forms & candidates:
            matched_by_id[int(ch_id)] = ch

    if len(matched_by_id) == 1:
        return next(iter(matched_by_id.values())), None
    if len(matched_by_id) > 1:
        return None, f'Channel "{raw_channel}" is ambiguous across multiple voice channels.'
    return None, f'I could not find a voice channel named "{raw_channel}".'


def format_moderation_preview_reply(
    mod_action: str,
    canonical_nickname: str,
    channel_name: str | None = None,
) -> str:
    if mod_action == "mute":
        return f"Muted {canonical_nickname}."
    if mod_action == "unmute":
        return f"Unmuted {canonical_nickname}."
    if mod_action == "deafen":
        return f"Deafened {canonical_nickname}."
    if mod_action == "undeafen":
        return f"Undeafened {canonical_nickname}."
    if mod_action == "disconnect":
        return f"Disconnected {canonical_nickname} from voice."
    if mod_action == "move":
        if channel_name:
            return f"Moved {canonical_nickname} to {channel_name}."
        return f"Moved {canonical_nickname}."
    return f"Applied {mod_action} to {canonical_nickname}."


def setup(ctx: FeatureContext) -> None:
    """Register moderation command parsing, execution, /testcommand preview, and slash commands."""
    moderator_last_action: dict[int, float] = {}
    compiled_cache: dict[str, object] = {"key": None, "templates": []}

    def get_moderator_ids() -> set[int]:
        return {int(uid) for uid in ctx.config.get("moderator_user_ids", [])}

    def get_compiled_templates(cfg: dict) -> list[CompiledModerationTemplate]:
        custom = get_moderation_custom_commands(cfg)
        cache_key = tuple(
            (action, tuple(custom.get(action, [])))
            for action in MODERATION_ACTIONS
        )
        if cache_key != compiled_cache["key"]:
            compiled_cache["templates"] = compile_moderation_templates(cfg)
            compiled_cache["key"] = cache_key
        return compiled_cache["templates"]  # type: ignore[return-value]

    def handle_moderation_command(
        user_id: int,
        command_text: str,
        cfg: dict,
    ) -> CommandResult | None:
        if not cfg.get("moderation_enabled", False):
            return None
        if _MODERATION_LEADING_NEGATION_RE.match(command_text):
            return None

        for compiled in get_compiled_templates(cfg):
            match = compiled.pattern.fullmatch(command_text)
            if not match:
                continue

            if compiled.action == "move":
                pre_channel_text = command_text[: match.start("channel")]
                if _matches_any(pre_channel_text, MODERATION_NEGATIONS):
                    return None
            else:
                if _matches_any(command_text, MODERATION_NEGATIONS):
                    return None

            raw_user = normalize_text(match.group("user"))
            if not raw_user or raw_user in MODERATION_RESERVED_NAMES or raw_user == "the bot":
                return None

            raw_channel = None
            if "channel" in match.groupdict() and match.group("channel") is not None:
                raw_channel = normalize_text(match.group("channel")) or None

            target_uid, canonical_nick, error_code = resolve_moderation_target(
                raw_user,
                cfg.get("moderation_targets", {}),
            )

            payload = {
                "mod_action": compiled.action,
                "raw_user": raw_user,
                "raw_channel": raw_channel,
                "target_user_id": target_uid,
                "canonical_nickname": canonical_nick,
                "matched_template": compiled.raw_template,
                "matched_template_norm": compiled.template,
                "template_source": compiled.source,
                "error": error_code,
            }

            if error_code == "unregistered_target":
                reply = f'I do not have a registered moderation nickname for "{raw_user}".'
            elif error_code == "ambiguous_target":
                reply = f'The nickname "{raw_user}" matches multiple registered users.'
            else:
                reply = format_moderation_preview_reply(
                    compiled.action,
                    canonical_nick or raw_user,
                    raw_channel,
                )

            return CommandResult(reply=reply, action=MODERATION_ACTION_NAME, payload=payload)

        return None

    async def execute_moderation_action(
        speaker_user_id: int,
        vc,
        result: CommandResult,
    ) -> str:
        if ctx.is_shutting_down():
            return ""

        payload = result.payload or {}
        mod_action = str(payload.get("mod_action") or "").strip().lower()
        raw_user = str(payload.get("raw_user") or "").strip()
        raw_channel = payload.get("raw_channel")

        if not ctx.config.get("moderation_enabled", False):
            return "Voice moderation is currently disabled."

        if speaker_user_id not in get_moderator_ids():
            print(
                f"[Mod] Refused {mod_action or 'unknown'} from non-moderator user {speaker_user_id}."
            )
            return "You do not have permission to use voice moderation commands."

        err_code = payload.get("error")
        if err_code == "unregistered_target":
            print(f'[Mod] Unregistered target "{raw_user}" requested by {speaker_user_id}.')
            return f'I do not have a registered moderation nickname for "{raw_user}".'
        if err_code == "ambiguous_target":
            print(f'[Mod] Ambiguous target "{raw_user}" requested by {speaker_user_id}.')
            return f'The nickname "{raw_user}" matches multiple registered users.'

        target_user_id = payload.get("target_user_id")
        canonical_nick = str(payload.get("canonical_nickname") or raw_user).strip()
        if target_user_id is None:
            return f'I do not have a registered moderation nickname for "{raw_user}".'

        guild = getattr(vc, "guild", None)
        if guild is None:
            return "Voice moderation only works inside a server."

        target = await ctx.resolve_guild_member(guild, int(target_user_id))
        if target is None:
            return f"I could not find {canonical_nick} in this server."

        if guild.me is not None and target.id == guild.me.id:
            print(f"[Mod] Refused self-target {mod_action} from user {speaker_user_id}.")
            return "I cannot moderate myself."

        if target.voice is None or target.voice.channel is None:
            return f"{canonical_nick} is not in a voice channel."

        if guild.owner_id == target.id:
            return f"I cannot moderate {canonical_nick} because they are the server owner."

        if guild.me is not None and target.top_role >= guild.me.top_role:
            print(
                f"[Mod] Role hierarchy blocked {mod_action} on {canonical_nick} ({target.id})."
            )
            return (
                f"I cannot moderate {canonical_nick} because their role is equal to or higher than mine."
            )

        dest_channel = None
        if mod_action == "move":
            dest_channel, channel_err = resolve_moderation_channel(
                str(raw_channel or ""),
                ctx.get_guild_voice_and_stage_channels(guild),
                ctx.config.get("moderation_channel_aliases", {}),
            )
            if channel_err is not None or dest_channel is None:
                print(f"[Mod] Move target channel error: {channel_err}")
                return channel_err or f'I could not find a voice channel named "{raw_channel}".'
            if target.voice.channel.id == dest_channel.id:
                return f"{canonical_nick} is already in {dest_channel.name}."

        cooldown = max(0.0, float(ctx.config.get("moderation_cooldown_seconds", 3.0)))
        now = time.monotonic()
        last_ts = moderator_last_action.get(speaker_user_id)
        if cooldown > 0 and last_ts is not None and (now - last_ts) < cooldown:
            remaining = cooldown - (now - last_ts)
            print(
                f"[Mod] Cooldown active for moderator {speaker_user_id} "
                f"({remaining:.1f}s remaining) — ignoring {mod_action}."
            )
            return ""

        moderator_last_action[speaker_user_id] = now
        reason = f"Voice moderation ({mod_action}) by user {speaker_user_id}"

        try:
            if mod_action == "mute":
                await target.edit(mute=True, reason=reason)
            elif mod_action == "unmute":
                await target.edit(mute=False, reason=reason)
            elif mod_action == "deafen":
                await target.edit(deafen=True, reason=reason)
            elif mod_action == "undeafen":
                await target.edit(deafen=False, reason=reason)
            elif mod_action == "disconnect":
                await target.edit(voice_channel=None, reason=reason)
            elif mod_action == "move":
                await target.edit(voice_channel=dest_channel, reason=reason)
            else:
                return f'Unsupported moderation action "{mod_action}".'
        except discord.Forbidden:
            print(f"[Mod] Missing Discord permission to {mod_action} {canonical_nick} ({target.id}).")
            return f"I don't have permission to {mod_action} {canonical_nick}."
        except discord.HTTPException as e:
            print(f"[Mod] HTTPException during {mod_action} on {canonical_nick} ({target.id}): {e}")
            return f"Discord rejected the {mod_action} action for {canonical_nick}."

        dest_name = dest_channel.name if dest_channel is not None else None
        reply = format_moderation_preview_reply(mod_action, canonical_nick, dest_name)
        print(
            f'[Mod] Executed {mod_action} on "{canonical_nick}" ({target.id}) '
            f'by moderator {speaker_user_id} -> "{reply}"'
        )
        return reply

    def format_moderation_test(interaction_ctx, result: CommandResult) -> str:
        payload = result.payload or {}
        mod_action = payload.get("mod_action", "unknown")
        tmpl = payload.get("matched_template", "")
        tmpl_source = payload.get("template_source", "unknown")
        raw_user = payload.get("raw_user", "")
        raw_channel = payload.get("raw_channel")
        target_uid = payload.get("target_user_id")
        canonical_nick = payload.get("canonical_nickname")
        err_code = payload.get("error")
        caller_is_mod = interaction_ctx.author.id in get_moderator_ids()
        mod_enabled = bool(ctx.config.get("moderation_enabled", False))

        lines = [
            "**Moderation Dry-Run** *(no voice state was changed)*",
            f"• **Action:** `{mod_action}`",
            f"• **Matched template:** `{tmpl}` ({tmpl_source})",
            f"• **Parsed user text:** `{raw_user}`",
        ]
        if target_uid is not None and canonical_nick:
            lines.append(f"• **Resolved target:** **{canonical_nick}** (<@{target_uid}>)")
        elif err_code == "ambiguous_target":
            lines.append(f'• **Resolved target:** Error — ambiguous nickname `"{raw_user}"`')
        else:
            lines.append(f'• **Resolved target:** Error — `"{raw_user}"` is not a registered moderation nickname')

        if mod_action == "move":
            lines.append(f"• **Parsed channel text:** `{raw_channel or ''}`")
            dest_ch, ch_err = resolve_moderation_channel(
                str(raw_channel or ""),
                ctx.get_guild_voice_and_stage_channels(interaction_ctx.guild),
                ctx.config.get("moderation_channel_aliases", {}),
            )
            if dest_ch is not None and ch_err is None:
                lines.append(f"• **Resolved channel:** **{dest_ch.name}** (`{dest_ch.id}`)")
            else:
                lines.append(f"• **Resolved channel:** Error — {ch_err}")

        lines.append(f"• **Moderation enabled:** {'Yes' if mod_enabled else 'No'}")
        lines.append(f"• **Caller is moderator:** {'Yes' if caller_is_mod else 'No (would be refused)'}")
        lines.append("• **Execution mode:** Instant (no confirmation step)")
        return "\n".join(lines)

    def startup_summary() -> str:
        mod_state = "on" if ctx.config.get("moderation_enabled", False) else "off"
        return f"Mod: {mod_state} ({len(get_moderator_ids())} mods)"

    def _clear_prior_command(cmd_name: str) -> None:
        for existing in [
            c
            for c in list(ctx.bot.pending_application_commands)
            if getattr(c, "name", None) == cmd_name
        ]:
            ctx.bot.remove_application_command(existing)

    _clear_prior_command("addmod")

    @ctx.bot.slash_command(
        name="addmod",
        description="Admin: Add a member to the voice moderators list.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option("user", description="Member to grant voice moderation access.")
    async def addmod_cmd(interaction_ctx: discord.ApplicationContext, user: discord.Member):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderators.", ephemeral=True)
            return
        if user.bot:
            await interaction_ctx.respond("You cannot add a bot as a moderator.", ephemeral=True)
            return

        mods = get_moderator_ids()
        if user.id in mods:
            await interaction_ctx.respond(f"**{user.display_name}** is already a voice moderator.", ephemeral=True)
            return

        mods.add(user.id)
        ctx.config["moderator_user_ids"] = sorted(mods)
        ctx.save_config(ctx.config)

        extra_note = ""
        if user.id not in ctx.get_allowed_ids():
            extra_note = (
                " Note: they are not in the general voice whitelist (`/allowuser`) yet, "
                "so the bot won't listen to them until added there."
            )
        await interaction_ctx.respond(
            f"Added **{user.display_name}** to voice moderators (active immediately).{extra_note}",
            ephemeral=True,
        )

    _clear_prior_command("removemod")

    @ctx.bot.slash_command(
        name="removemod",
        description="Admin: Remove a user from the voice moderators list.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option("user", description="User to remove from voice moderators.")
    async def removemod_cmd(interaction_ctx: discord.ApplicationContext, user: discord.User):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderators.", ephemeral=True)
            return

        mods = get_moderator_ids()
        if user.id not in mods:
            await interaction_ctx.respond(f"**{user.display_name}** is not a voice moderator.", ephemeral=True)
            return

        mods.remove(user.id)
        ctx.config["moderator_user_ids"] = sorted(mods)
        ctx.save_config(ctx.config)
        moderator_last_action.pop(user.id, None)

        await interaction_ctx.respond(
            f"Removed **{user.display_name}** from voice moderators (active immediately).",
            ephemeral=True,
        )

    _clear_prior_command("listmods")

    @ctx.bot.slash_command(
        name="listmods",
        description="Admin: List configured voice moderators.",
    )
    @discord.default_permissions(administrator=True)
    async def listmods_cmd(interaction_ctx: discord.ApplicationContext):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can view moderators.", ephemeral=True)
            return

        mods = sorted(get_moderator_ids())
        if not mods:
            await interaction_ctx.respond("No voice moderators are currently configured.", ephemeral=True)
            return

        lines = []
        for uid in mods:
            member = interaction_ctx.guild.get_member(uid)
            if member is not None:
                lines.append(f"• **{member.display_name}** (<@{uid}>)")
            else:
                lines.append(f"• <@{uid}> (`{uid}`)")

        enabled_str = "Enabled" if ctx.config.get("moderation_enabled", False) else "Disabled"
        cooldown = ctx.config.get("moderation_cooldown_seconds", 3.0)
        await interaction_ctx.respond(
            f"**Voice Moderators** ({enabled_str}, cooldown: {cooldown}s):\n" + "\n".join(lines),
            ephemeral=True,
        )

    _clear_prior_command("moderation")

    @ctx.bot.slash_command(
        name="moderation",
        description="Admin: Enable or disable voice-activated moderation.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option("enabled", description="True to enable, False to disable.")
    async def moderation_cmd(interaction_ctx: discord.ApplicationContext, enabled: bool):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can toggle moderation.", ephemeral=True)
            return

        ctx.config["moderation_enabled"] = bool(enabled)
        ctx.save_config(ctx.config)
        state = "enabled" if enabled else "disabled"
        await interaction_ctx.respond(f"Voice-activated moderation is now **{state}**.", ephemeral=True)

    _clear_prior_command("setmodnick")

    @ctx.bot.slash_command(
        name="setmodnick",
        description="Admin: Register or update a member's strict moderation nickname and aliases.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option("user", description="Member to register.")
    @discord.option("nickname", description="Primary spoken nickname (e.g. Alex).")
    @discord.option(
        "aliases",
        description="Optional comma-separated aliases (e.g. Lex, Alexander).",
        required=False,
        default="",
    )
    async def setmodnick_cmd(
        interaction_ctx: discord.ApplicationContext,
        user: discord.Member,
        nickname: str,
        aliases: str = "",
    ):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderation nicknames.", ephemeral=True)
            return
        if user.bot:
            await interaction_ctx.respond("You cannot register a moderation nickname for a bot.", ephemeral=True)
            return

        alias_list = [part.strip() for part in (aliases or "").split(",") if part.strip()]
        targets = ctx.config.setdefault("moderation_targets", {})
        entry, err = validate_moderation_nickname(nickname, alias_list, user.id, targets)
        if err is not None or entry is None:
            await interaction_ctx.respond(err or "Invalid nickname or aliases.", ephemeral=True)
            return

        existed = str(user.id) in targets
        targets[str(user.id)] = entry
        ctx.save_config(ctx.config)

        alias_text = (
            f" (aliases: {', '.join(f'`{a}`' for a in entry['aliases'])})"
            if entry["aliases"]
            else ""
        )
        verb = "Updated" if existed else "Registered"
        await interaction_ctx.respond(
            f"{verb} moderation nickname for <@{user.id}>: **{entry['nickname']}**{alias_text}.",
            ephemeral=True,
        )

    _clear_prior_command("removemodnick")

    @ctx.bot.slash_command(
        name="removemodnick",
        description="Admin: Unregister a member's moderation nickname.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option("user", description="User to unregister.")
    async def removemodnick_cmd(interaction_ctx: discord.ApplicationContext, user: discord.User):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderation nicknames.", ephemeral=True)
            return

        targets = ctx.config.setdefault("moderation_targets", {})
        uid_str = str(user.id)
        removed = targets.pop(uid_str, None)
        if removed is None:
            await interaction_ctx.respond(
                f"<@{user.id}> does not have a registered moderation nickname.",
                ephemeral=True,
            )
            return

        ctx.save_config(ctx.config)
        old_nick = removed.get("nickname", "") if isinstance(removed, dict) else ""
        await interaction_ctx.respond(
            f"Removed moderation nickname **{old_nick}** for <@{user.id}>.",
            ephemeral=True,
        )

    _clear_prior_command("listmodnicks")

    @ctx.bot.slash_command(
        name="listmodnicks",
        description="Admin: List registered moderation nicknames and aliases.",
    )
    @discord.default_permissions(administrator=True)
    async def listmodnicks_cmd(interaction_ctx: discord.ApplicationContext):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can view moderation nicknames.", ephemeral=True)
            return

        targets = ctx.config.get("moderation_targets", {})
        if not targets:
            await interaction_ctx.respond(
                "No moderation nicknames are registered yet. Use `/setmodnick` to add one.",
                ephemeral=True,
            )
            return

        lines = []
        for uid_str, entry in sorted(
            targets.items(),
            key=lambda kv: str((kv[1] or {}).get("nickname", "")).lower(),
        ):
            if not isinstance(entry, dict):
                continue
            nick = entry.get("nickname", "")
            aliases = entry.get("aliases", []) or []
            alias_part = (
                f" | aliases: {', '.join(f'`{a}`' for a in aliases)}"
                if aliases
                else ""
            )
            lines.append(f"• **{nick}** — <@{uid_str}>{alias_part}")

        description = "\n".join(lines) or "No valid moderation nicknames found."
        if len(description) > 3900:
            description = description[:3890] + "\n..."

        embed = discord.Embed(
            title="Registered Moderation Nicknames",
            description=description,
            color=discord.Color.blurple(),
        )
        await interaction_ctx.respond(embed=embed, ephemeral=True)

    _clear_prior_command("addmodcmd")

    @ctx.bot.slash_command(
        name="addmodcmd",
        description="Admin: Add a custom voice moderation command template.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option(
        "action",
        description="Moderation action to trigger.",
        choices=list(MODERATION_ACTIONS),
    )
    @discord.option(
        "template",
        description='Phrase like "silence" or "yeet {user} out".',
    )
    async def addmodcmd_cmd(
        interaction_ctx: discord.ApplicationContext,
        action: str,
        template: str,
    ):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderation commands.", ephemeral=True)
            return

        norm_template, err = normalize_moderation_template(action, template)
        if err is not None or norm_template is None:
            await interaction_ctx.respond(err or "Invalid command template.", ephemeral=True)
            return

        conflict = find_template_conflict(norm_template, ctx.config)
        if conflict is not None:
            existing_action, existing_source = conflict
            await interaction_ctx.respond(
                f'Template `"{norm_template}"` already exists as a {existing_source} '
                f"`{existing_action}` command.",
                ephemeral=True,
            )
            return

        custom = get_moderation_custom_commands(ctx.config)
        custom[action].append(norm_template)
        ctx.config["moderation_custom_commands"] = custom
        ctx.save_config(ctx.config)

        await interaction_ctx.respond(
            f'Added custom `{action}` template: `"{norm_template}"` (active immediately).',
            ephemeral=True,
        )

    _clear_prior_command("removemodcmd")

    @ctx.bot.slash_command(
        name="removemodcmd",
        description="Admin: Remove a custom voice moderation command template.",
    )
    @discord.default_permissions(administrator=True)
    @discord.option(
        "action",
        description="Moderation action the template belongs to.",
        choices=list(MODERATION_ACTIONS),
    )
    @discord.option(
        "template",
        description="Custom template to remove.",
    )
    async def removemodcmd_cmd(
        interaction_ctx: discord.ApplicationContext,
        action: str,
        template: str,
    ):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can manage moderation commands.", ephemeral=True)
            return

        norm_template, err = normalize_moderation_template(action, template)
        if err is not None or norm_template is None:
            await interaction_ctx.respond(err or "Invalid command template.", ephemeral=True)
            return

        custom = get_moderation_custom_commands(ctx.config)
        action_list = custom.get(action, [])
        kept: list[str] = []
        removed_raw = None

        for item in action_list:
            item_norm, item_err = normalize_moderation_template(action, item)
            if removed_raw is None and item_err is None and item_norm == norm_template:
                removed_raw = item
            else:
                kept.append(item)

        if removed_raw is None:
            await interaction_ctx.respond(
                f'No custom `{action}` template matched `"{norm_template}"`. '
                "(Built-in templates cannot be removed.)",
                ephemeral=True,
            )
            return

        custom[action] = kept
        ctx.config["moderation_custom_commands"] = custom
        ctx.save_config(ctx.config)

        await interaction_ctx.respond(
            f'Removed custom `{action}` template: `"{removed_raw}"` (active immediately).',
            ephemeral=True,
        )

    _clear_prior_command("listmodcmds")

    @ctx.bot.slash_command(
        name="listmodcmds",
        description="Admin: Show built-in and custom voice moderation templates.",
    )
    @discord.default_permissions(administrator=True)
    async def listmodcmds_cmd(interaction_ctx: discord.ApplicationContext):
        if interaction_ctx.guild is None:
            await interaction_ctx.respond("This command only works inside a server.", ephemeral=True)
            return
        if not ctx.is_administrator(interaction_ctx.author):
            await interaction_ctx.respond("Only server administrators can view moderation commands.", ephemeral=True)
            return

        custom = get_moderation_custom_commands(ctx.config)
        enabled_str = "Enabled" if ctx.config.get("moderation_enabled", False) else "Disabled"
        embed = discord.Embed(
            title="Voice Moderation Command Templates",
            description=f"Status: **{enabled_str}** | Execution: **Instant** (no confirmation step)",
            color=discord.Color.blurple(),
        )

        for action in MODERATION_ACTIONS:
            builtins = BUILTIN_MODERATION_TEMPLATES.get(action, ())
            customs = custom.get(action, [])
            lines = []
            if builtins:
                lines.append("**Built-in:** " + ", ".join(f"`{t}`" for t in builtins))
            if customs:
                lines.append("**Custom:** " + ", ".join(f"`{t}`" for t in customs))
            else:
                lines.append("**Custom:** *none*")
            value = "\n".join(lines)
            if len(value) > 1000:
                value = value[:990] + "\n..."
            embed.add_field(name=action.capitalize(), value=value, inline=False)

        await interaction_ctx.respond(embed=embed, ephemeral=True)

    ctx.register_command_handler(handle_moderation_command, priority=50)
    ctx.register_action_handler(MODERATION_ACTION_NAME, execute_moderation_action)
    ctx.register_test_formatter(MODERATION_ACTION_NAME, format_moderation_test)
    ctx.register_startup_summary(startup_summary)
