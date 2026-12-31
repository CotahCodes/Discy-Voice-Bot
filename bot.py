import asyncio
import copy
import ctypes
from dataclasses import dataclass
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any, Awaitable, Callable

import discord
from dotenv import load_dotenv

try:
    from discord.voice import VoiceClient
except (ImportError, AttributeError):
    from discord import VoiceClient

from commands import (
    CommandResult,
    CommandRouter,
    load_schedule,
    parse_schedule_text,
    save_schedule,
)
from listener import VoiceListener, VoiceSink

try:
    import tts as tts_module
except ImportError:
    tts_module = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = BASE_DIR / "config.example.json"
SCHEDULE_PATH = BASE_DIR / "schedule.json"
FEATURES_DIR = BASE_DIR / "features"

load_dotenv(BASE_DIR / ".env")
TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

_config_lock = threading.Lock()


def load_config() -> dict:
    with _config_lock:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        if EXAMPLE_CONFIG_PATH.exists():
            with open(EXAMPLE_CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}


def save_config(data: dict) -> None:
    with _config_lock:
        tmp_path = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, CONFIG_PATH)


def _deep_merge_defaults(target: dict, defaults: dict) -> bool:
    """Recursively add missing keys from defaults into target without overwriting."""
    changed = False
    for key, default_val in defaults.items():
        if key not in target:
            target[key] = copy.deepcopy(default_val)
            changed = True
        elif isinstance(target[key], dict) and isinstance(default_val, dict):
            if _deep_merge_defaults(target[key], default_val):
                changed = True
    return changed


config = load_config()
BOT_NAME = str(config.get("bot_name", "Discy")).strip() or "Discy"
DEFAULT_PERSON = str(config.get("default_person", "alex")).strip() or "alex"
DEFAULT_PERSON_LABEL = DEFAULT_PERSON.capitalize()

router = CommandRouter(get_config=lambda: config, schedule_path=SCHEDULE_PATH)
guild_locks: dict[int, asyncio.Lock] = {}
manual_disconnect_guilds: set[int] = set()
shutting_down = False
_shutdown_completed = False
_shutdown_task: asyncio.Task | None = None
_console_ctrl_handler_ref = None

_features_initialized = False
_action_handlers: dict[str, Callable[..., Awaitable[Any]]] = {}
_test_formatters: dict[str, Callable[..., str]] = {}
_shutdown_hooks: list[Callable[[], Awaitable[Any]]] = []
_startup_summary_callbacks: list[Callable[[], str | None]] = []
loaded_features: list[dict[str, str]] = []
failed_features: list[dict[str, str]] = []

intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot = discord.Bot(intents=intents)


def find_voice_client_for_user(user_id: int) -> VoiceClient | None:
    fallback = None
    for vc in bot.voice_clients:
        if not vc.is_connected() or vc.channel is None:
            continue
        if fallback is None:
            fallback = vc
        if any(m.id == user_id for m in vc.channel.members):
            return vc
    return fallback


async def resolve_reply_channel(vc: VoiceClient):
    configured_cid = config.get("text_channel_id")
    if configured_cid:
        ch = bot.get_channel(int(configured_cid))
        if ch is None:
            try:
                ch = await bot.fetch_channel(int(configured_cid))
            except Exception:
                ch = None
        if ch is not None:
            return ch

    target_name = str(config.get("text_channel_name", "general") or "").strip().lower()
    if target_name and vc.guild is not None:
        for ch in vc.guild.text_channels:
            if ch.name.lower() == target_name:
                return ch
        print(
            f"[Chat] No text channel named '#{target_name}' found in {vc.guild.name} "
            "— falling back to voice channel chat."
        )

    return vc.channel


async def speak_in_voice(
    vc: VoiceClient,
    reply: str,
    done_event: asyncio.Event | None = None,
    resume_after: bool = True,
) -> bool:
    if shutting_down:
        return False
    tts_cfg = config.get("tts", {})
    if tts_module is None or not tts_cfg.get("enabled", True):
        return False
    if vc.is_playing():
        return False

    try:
        wav_path = await asyncio.to_thread(tts_module.synthesize_to_wav, reply, config)
    except Exception as e:
        print(f"[TTS] Synthesis failed: {e}")
        return False

    if wav_path is None or not Path(wav_path).exists():
        return False

    if shutting_down or not vc.is_connected():
        try:
            Path(wav_path).unlink(missing_ok=True)
        except OSError:
            pass
        return False

    cooldown = float(tts_cfg.get("post_speech_cooldown_seconds", 0.8))
    volume = float(tts_cfg.get("volume", 1.0))

    def after_playing(error):
        if error:
            print(f"[TTS] Playback error: {error}")

        async def finalize_playback():
            try:
                if resume_after and cooldown > 0 and not shutting_down:
                    await asyncio.sleep(cooldown)
            finally:
                try:
                    Path(wav_path).unlink(missing_ok=True)
                except OSError:
                    pass
                if resume_after and not shutting_down:
                    listener.set_paused(False)
                if done_event is not None:
                    done_event.set()

        if bot.loop and not bot.loop.is_closed() and bot.loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(finalize_playback(), bot.loop)
                return
            except RuntimeError:
                pass
        try:
            Path(wav_path).unlink(missing_ok=True)
        except OSError:
            pass

    try:
        listener.set_paused(True)
        raw_source = discord.FFmpegPCMAudio(str(wav_path))
        source = discord.PCMVolumeTransformer(raw_source, volume=volume)
        vc.play(source, after=after_playing)
        return True
    except Exception as e:
        print(f"[TTS] Failed to start playback: {e}")
        listener.set_paused(False)
        try:
            Path(wav_path).unlink(missing_ok=True)
        except OSError:
            pass
        return False


async def speak_and_wait(
    vc: VoiceClient,
    reply: str,
    timeout: float = 4.0,
) -> None:
    done_event = asyncio.Event()
    started = await speak_in_voice(
        vc,
        reply,
        done_event=done_event,
        resume_after=False,
    )
    if started:
        try:
            await asyncio.wait_for(done_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            print("[TTS] Disconnect playback timed out — proceeding with disconnect.")


async def _send_reply_text(vc: VoiceClient, text: str) -> None:
    if not text or not config.get("send_text_reply", True):
        return
    target_channel = await resolve_reply_channel(vc)
    if target_channel is not None:
        try:
            await target_channel.send(text)
        except discord.Forbidden:
            print(
                f"[Chat] Missing 'Send Messages' permission in #{target_channel.name} "
                f"— enable Send Messages on the {BOT_NAME} role."
            )
        except Exception as e:
            print(f"[Chat] Failed to send message: {e}")


async def respond_in_discord(user_id: int, result: CommandResult) -> None:
    if shutting_down:
        return
    vc = find_voice_client_for_user(user_id)
    if vc is None or not vc.is_connected():
        return

    reply = result.reply or ""

    if result.action == "disconnect":
        await _send_reply_text(vc, reply)
        timeout = float(config.get("disconnect_tts_timeout_seconds", 4.0))
        guild = vc.guild
        if guild is not None:
            async with get_guild_lock(guild.id):
                vc = guild.voice_client
                if vc is None or not vc.is_connected():
                    return
                manual_disconnect_guilds.add(guild.id)
                listener.set_paused(True)
                if reply:
                    await speak_and_wait(vc, reply, timeout=timeout)
                await stop_and_disconnect(vc, manual=True)
        else:
            listener.set_paused(True)
            if reply:
                await speak_and_wait(vc, reply, timeout=timeout)
            await stop_and_disconnect(vc, manual=True)
        return

    if result.action and result.action in _action_handlers:
        try:
            action_reply = await _action_handlers[result.action](user_id, vc, result)
        except Exception as e:
            print(f'[Feature] Error running action handler "{result.action}": {e}')
            return
        if isinstance(action_reply, str) and action_reply:
            await _send_reply_text(vc, action_reply)
            await speak_in_voice(vc, action_reply)
        return

    if reply:
        await _send_reply_text(vc, reply)
        await speak_in_voice(vc, reply)


def on_transcript(user_id: int, text: str, matched: bool) -> None:
    if not matched or shutting_down:
        return
    result = router.handle_transcript(user_id, text, strip_wake=True)
    if result is not None and (result.reply or result.action):
        action_suffix = f" [action={result.action}]" if result.action else ""
        print(f'[Reply] "{result.reply or ""}"{action_suffix}')
        if bot.loop and bot.loop.is_running():
            asyncio.run_coroutine_threadsafe(
                respond_in_discord(user_id, result),
                bot.loop,
            )


listener = VoiceListener(config, on_transcript=on_transcript)


def get_guild_lock(guild_id: int) -> asyncio.Lock:
    lock = guild_locks.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        guild_locks[guild_id] = lock
    return lock


def get_allowed_ids() -> set[int]:
    return {int(uid) for uid in config.get("allowed_user_ids", [])}


def is_admin(member: discord.Member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and perms.manage_guild)


def is_administrator(member: discord.Member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and perms.administrator)


def is_authorized(member: discord.Member) -> bool:
    return member.id in get_allowed_ids() or is_admin(member)


def get_guild_voice_and_stage_channels(guild: discord.Guild) -> list:
    return list(guild.voice_channels) + list(getattr(guild, "stage_channels", []))


async def resolve_guild_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    for ch in get_guild_voice_and_stage_channels(guild):
        for m in getattr(ch, "members", []):
            if m.id == user_id:
                return m
    try:
        return await guild.fetch_member(user_id)
    except (discord.NotFound, discord.HTTPException):
        return None


def is_shutting_down() -> bool:
    return shutting_down


def has_allowed_member(channel) -> bool:
    if channel is None:
        return False
    allowed = get_allowed_ids()
    return any((not m.bot and m.id in allowed) for m in channel.members)


def has_allowed_member_in_guild(guild: discord.Guild) -> bool:
    return any(has_allowed_member(ch) for ch in guild.voice_channels)


def format_date_label(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d")
        return f"{dt.strftime('%a, %b')} {dt.day}"
    except ValueError:
        return iso_date


class ScheduleModal(discord.ui.Modal):
    def __init__(self, replace: bool = False):
        super().__init__(title="Upload Work Schedule")
        self.replace = replace
        default_name = str(config.get("default_person", "alex")).capitalize()
        self.add_item(
            discord.ui.InputText(
                label="Person",
                value=default_name,
                required=True,
                max_length=40,
            )
        )
        self.add_item(
            discord.ui.InputText(
                label="Schedule (YYYY-MM-DD | Start | End)",
                style=discord.InputTextStyle.long,
                placeholder="2026-12-28 | 2:00 PM | 10:00 PM\n2026-12-29 | OFF",
                required=True,
            )
        )

    async def callback(self, interaction: discord.Interaction):
        person_raw = (self.children[0].value or "").strip()
        person_key = person_raw.lower()
        display_name = person_key.capitalize()
        raw_schedule = self.children[1].value or ""

        if not person_key:
            await interaction.response.send_message(
                "Please enter a valid person name.",
                ephemeral=True,
            )
            return

        entries, skipped = parse_schedule_text(raw_schedule)
        if not entries:
            await interaction.response.send_message(
                "No valid schedule lines found. Use one line per day like:\n"
                "`2026-12-28 | 2:00 PM | 10:00 PM`\n"
                "`2026-12-29 | OFF`",
                ephemeral=True,
            )
            return

        schedule = load_schedule(SCHEDULE_PATH)
        if self.replace or person_key not in schedule:
            schedule[person_key] = entries
        else:
            schedule[person_key].update(entries)
        save_schedule(SCHEDULE_PATH, schedule)

        lines = []
        for iso_date in sorted(entries.keys()):
            shift = entries[iso_date]
            start = shift["start"]
            end = shift["end"]
            if start.upper() == "OFF" and (not end or end.upper() == "OFF"):
                lines.append(f"• **{format_date_label(iso_date)}** — OFF")
            elif end:
                lines.append(f"• **{format_date_label(iso_date)}** — {start} to {end}")
            else:
                lines.append(f"• **{format_date_label(iso_date)}** — starts {start}")

        action = "Replaced" if self.replace else "Saved"
        msg = f"{action} **{len(entries)}** day(s) for **{display_name}**:\n" + "\n".join(lines)
        if skipped:
            msg += "\n\n**Skipped unrecognized line(s):**\n" + "\n".join(
                f"• `{s}`" for s in skipped[:5]
            )
        if len(msg) > 1900:
            msg = msg[:1890] + "\n..."

        await interaction.response.send_message(msg, ephemeral=True)


async def start_listening(vc: VoiceClient) -> None:
    if shutting_down:
        return
    delay = float(config.get("dave_handshake_delay_seconds", 1.5))
    await asyncio.sleep(delay)

    if shutting_down or not vc.is_connected() or getattr(vc, "recording", False):
        return

    listener.reset_buffers()
    listener.set_paused(False)
    sink = VoiceSink(listener)

    async def on_recording_stopped(stopped_sink, *args):
        pass

    vc.start_recording(sink, on_recording_stopped)
    print(
        f"[Voice] Listening in #{vc.channel.name} ({vc.guild.name}) "
        f"| allowed IDs: {sorted(listener.allowed_user_ids)}"
    )


async def stop_and_disconnect(vc: VoiceClient, manual: bool = False) -> None:
    channel_name = vc.channel.name if vc.channel else "unknown"
    if manual and vc.guild is not None:
        manual_disconnect_guilds.add(vc.guild.id)
    listener.set_paused(False)
    try:
        if vc.is_playing():
            vc.stop()
    except Exception as e:
        print(f"[Voice] Warning while stopping playback: {e}")
    try:
        if getattr(vc, "recording", False):
            vc.stop_recording()
    except Exception as e:
        print(f"[Voice] Warning while stopping recording: {e}")

    try:
        await vc.disconnect(force=False)
    except Exception:
        await vc.disconnect(force=True)
    print(f"[Voice] Disconnected from #{channel_name}")


@bot.event
async def on_ready():
    tts_state = (
        tts_module.get_status_label(config)
        if tts_module is not None
        else "tts.py not found (chat-only mode)"
    )
    chat_target = config.get("text_channel_id") or f"#{config.get('text_channel_name', 'general')}"
    print(
        f"Online as {bot.user} (ID: {bot.user.id}) "
        f"| Bot Name: {BOT_NAME} "
        f"| Allowed speakers: {sorted(get_allowed_ids())} "
        f"| Chat: {chat_target} | TTS: {tts_state}"
    )
    if loaded_features:
        names = ", ".join(f["name"] for f in loaded_features)
        print(f"[Features] Loaded ({len(loaded_features)}): {names}")
    for summary_fn in list(_startup_summary_callbacks):
        try:
            line = summary_fn()
            if line:
                print(f"[Feature] {line}")
        except Exception as e:
            print(f"[Feature] Startup summary callback error: {e}")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    if shutting_down or member.bot or before.channel == after.channel:
        return

    async with get_guild_lock(member.guild.id):
        if shutting_down:
            return
        vc = member.guild.voice_client
        allowed = get_allowed_ids()

        if member.guild.id in manual_disconnect_guilds:
            if not has_allowed_member_in_guild(member.guild):
                manual_disconnect_guilds.discard(member.guild.id)
            return

        if after.channel is not None and member.id in allowed:
            if vc is None or not vc.is_connected():
                vc = await after.channel.connect()
                if shutting_down:
                    await stop_and_disconnect(vc, manual=True)
                    return
                await start_listening(vc)
            elif vc.channel != after.channel and not has_allowed_member(vc.channel):
                await stop_and_disconnect(vc)
                await asyncio.sleep(0.5)
                if shutting_down:
                    return
                vc = await after.channel.connect()
                if shutting_down:
                    await stop_and_disconnect(vc, manual=True)
                    return
                await start_listening(vc)
        elif vc is not None and vc.is_connected() and not has_allowed_member(vc.channel):
            await stop_and_disconnect(vc)


@bot.slash_command(
    name="join",
    description=f"Manually summon {BOT_NAME} to your current voice channel.",
)
async def join_cmd(ctx: discord.ApplicationContext):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if shutting_down:
        await ctx.respond(f"{BOT_NAME} is shutting down.", ephemeral=True)
        return
    if not is_authorized(ctx.author):
        await ctx.respond(f"You do not have permission to summon {BOT_NAME}.", ephemeral=True)
        return
    if ctx.author.voice is None or ctx.author.voice.channel is None:
        await ctx.respond("Join a voice channel first.", ephemeral=True)
        return

    target = ctx.author.voice.channel
    await ctx.defer(ephemeral=True)

    async with get_guild_lock(ctx.guild.id):
        manual_disconnect_guilds.discard(ctx.guild.id)
        vc = ctx.guild.voice_client
        if vc is not None and vc.is_connected():
            if vc.channel == target and getattr(vc, "recording", False):
                await ctx.followup.send(f"Already listening in **{target.name}**.", ephemeral=True)
                return
            await stop_and_disconnect(vc)
            await asyncio.sleep(0.5)

        vc = await target.connect()
        await start_listening(vc)

    await ctx.followup.send(f"Joined **{target.name}** and listening.", ephemeral=True)


async def handle_disconnect_command(ctx: discord.ApplicationContext):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_authorized(ctx.author):
        await ctx.respond(f"You do not have permission to dismiss {BOT_NAME}.", ephemeral=True)
        return

    async with get_guild_lock(ctx.guild.id):
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            await ctx.respond("Not currently in a voice channel.", ephemeral=True)
            return
        await stop_and_disconnect(vc, manual=True)

    await ctx.respond("Disconnected from voice.", ephemeral=True)


@bot.slash_command(
    name="leave",
    description=f"Disconnect {BOT_NAME} from the current voice channel.",
)
async def leave_cmd(ctx: discord.ApplicationContext):
    await handle_disconnect_command(ctx)


@bot.slash_command(
    name="disconnect",
    description=f"Disconnect {BOT_NAME} from the current voice channel.",
)
async def disconnect_cmd(ctx: discord.ApplicationContext):
    await handle_disconnect_command(ctx)


@bot.slash_command(
    name="setschedule",
    description="Admin: Open a pop-up box to paste a work schedule.",
)
@discord.default_permissions(manage_guild=True)
@discord.option(
    "replace",
    description="True to wipe old dates for this person first; False to merge/update.",
    required=False,
    default=False,
)
async def setschedule_cmd(ctx: discord.ApplicationContext, replace: bool = False):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_admin(ctx.author):
        await ctx.respond("Only admins with Manage Server can update schedules.", ephemeral=True)
        return

    await ctx.send_modal(ScheduleModal(replace=replace))


@bot.slash_command(
    name="viewschedule",
    description="View the currently saved work schedule.",
)
@discord.option(
    "person",
    description=f"Person's name (leave blank for {DEFAULT_PERSON_LABEL}).",
    required=False,
    default="",
)
async def viewschedule_cmd(ctx: discord.ApplicationContext, person: str = ""):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_authorized(ctx.author):
        await ctx.respond("You do not have permission to view schedules.", ephemeral=True)
        return

    person_key = (person.strip() or str(config.get("default_person", "alex"))).lower()
    display_name = person_key.capitalize()
    schedule = load_schedule(SCHEDULE_PATH)
    person_entries = schedule.get(person_key, {})

    if not person_entries:
        await ctx.respond(
            f"No schedule saved for **{display_name}** yet. Use `/setschedule` to paste one.",
            ephemeral=True,
        )
        return

    lines = []
    for iso_date in sorted(person_entries.keys()):
        shift = person_entries[iso_date]
        start = shift.get("start", "").strip()
        end = shift.get("end", "").strip()
        if start.upper() == "OFF" and (not end or end.upper() == "OFF"):
            lines.append(f"• **{format_date_label(iso_date)}** (`{iso_date}`) — OFF")
        elif end:
            lines.append(f"• **{format_date_label(iso_date)}** (`{iso_date}`) — {start} to {end}")
        else:
            lines.append(f"• **{format_date_label(iso_date)}** (`{iso_date}`) — starts {start}")

    description = "\n".join(lines)
    if len(description) > 3900:
        description = description[:3890] + "\n..."

    embed = discord.Embed(
        title=f"{display_name}'s Saved Schedule",
        description=description,
        color=discord.Color.blurple(),
    )
    await ctx.respond(embed=embed, ephemeral=True)


@bot.slash_command(
    name="allowuser",
    description=f"Admin: Let another member auto-summon and talk to {BOT_NAME}.",
)
@discord.default_permissions(manage_guild=True)
@discord.option("member", description="Member to authorize.")
async def allowuser_cmd(ctx: discord.ApplicationContext, member: discord.Member):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_admin(ctx.author):
        await ctx.respond("Only admins with Manage Server can manage users.", ephemeral=True)
        return
    if member.bot:
        await ctx.respond("You cannot authorize a bot.", ephemeral=True)
        return

    allowed = get_allowed_ids()
    if member.id in allowed:
        await ctx.respond(f"**{member.display_name}** is already authorized.", ephemeral=True)
        return

    allowed.add(member.id)
    config["allowed_user_ids"] = sorted(allowed)
    save_config(config)
    listener.set_allowed_users(allowed)

    await ctx.respond(
        f"Added **{member.display_name}** to {BOT_NAME}'s voice whitelist (active immediately).",
        ephemeral=True,
    )


@bot.slash_command(
    name="removeuser",
    description=f"Admin: Remove a member from {BOT_NAME}'s voice whitelist.",
)
@discord.default_permissions(manage_guild=True)
@discord.option("member", description="Member to remove.")
async def removeuser_cmd(ctx: discord.ApplicationContext, member: discord.Member):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_admin(ctx.author):
        await ctx.respond("Only admins with Manage Server can manage users.", ephemeral=True)
        return

    allowed = get_allowed_ids()
    if member.id not in allowed:
        await ctx.respond(f"**{member.display_name}** is not on the whitelist.", ephemeral=True)
        return

    allowed.remove(member.id)
    config["allowed_user_ids"] = sorted(allowed)
    save_config(config)
    listener.set_allowed_users(allowed)

    note = ""
    if not allowed:
        note = " Note: the whitelist is now empty, so no one can trigger voice commands until someone is added."
    await ctx.respond(
        f"Removed **{member.display_name}** from {BOT_NAME}'s voice whitelist.{note}",
        ephemeral=True,
    )


@bot.slash_command(
    name="listusers",
    description=f"Admin: Show everyone authorized to activate {BOT_NAME}.",
)
@discord.default_permissions(manage_guild=True)
async def listusers_cmd(ctx: discord.ApplicationContext):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_admin(ctx.author):
        await ctx.respond("Only admins with Manage Server can view the whitelist.", ephemeral=True)
        return

    allowed = sorted(get_allowed_ids())
    if not allowed:
        await ctx.respond("No users are currently authorized.", ephemeral=True)
        return

    lines = []
    for uid in allowed:
        member = ctx.guild.get_member(uid)
        if member is not None:
            lines.append(f"• **{member.display_name}** (<@{uid}>)")
        else:
            lines.append(f"• <@{uid}> (`{uid}`)")

    await ctx.respond(
        f"**Authorized {BOT_NAME} Users:**\n" + "\n".join(lines),
        ephemeral=True,
    )


@bot.slash_command(
    name="testcommand",
    description=f"Test how {BOT_NAME} answers a command phrase.",
)
@discord.option("phrase", description=f"Example: when does {DEFAULT_PERSON_LABEL} close Thursday")
@discord.option(
    "speak",
    description="Set True to also speak the answer in your active voice call.",
    required=False,
    default=False,
)
async def testcommand_cmd(
    ctx: discord.ApplicationContext,
    phrase: str,
    speak: bool = False,
):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_authorized(ctx.author):
        await ctx.respond("You do not have permission to test commands.", ephemeral=True)
        return

    result = router.handle_transcript(ctx.author.id, phrase, strip_wake=False)
    if result is None or (not result.reply and not result.action):
        await ctx.respond(
            f'No command matched `"{phrase}"`. Try `when does {DEFAULT_PERSON_LABEL} get off work Thursday`, `when does {DEFAULT_PERSON_LABEL} go to work`, or `disconnect`.',
            ephemeral=True,
        )
        return

    if result.action and result.action in _test_formatters:
        try:
            formatted = _test_formatters[result.action](ctx, result)
        except Exception as e:
            formatted = f'Error formatting dry-run for action `{result.action}`: {e}'
        if speak and result.reply:
            vc = ctx.guild.voice_client
            if vc is not None and vc.is_connected():
                started = await speak_in_voice(vc, result.reply)
                formatted += "\n*(Speaking preview in voice.)*" if started else "\n*(Could not speak — check PowerShell for TTS status.)*"
            else:
                formatted += "\n*(Not in a voice channel, text preview only.)*"
        await ctx.respond(formatted, ephemeral=True)
        return

    reply_text = result.reply or ""
    action_note = f" (action: {result.action})" if result.action else ""
    extra = ""
    if speak and reply_text:
        vc = ctx.guild.voice_client
        if vc is not None and vc.is_connected():
            started = await speak_in_voice(vc, reply_text)
            extra = " *(Speaking in voice.)*" if started else " *(Could not speak — check PowerShell for TTS status.)*"
        else:
            extra = " *(Not in a voice channel, text preview only.)*"

    if reply_text:
        msg = f'**{BOT_NAME} would say:** "{reply_text}"{action_note}{extra}'
    else:
        msg = f"**{BOT_NAME} detected action:** `{result.action}`{extra}"
    await ctx.respond(msg, ephemeral=True)


@bot.slash_command(
    name="features",
    description=f"List loaded {BOT_NAME} feature add-on modules.",
)
async def features_cmd(ctx: discord.ApplicationContext):
    if ctx.guild is None:
        await ctx.respond("This command only works inside a server.", ephemeral=True)
        return
    if not is_authorized(ctx.author):
        await ctx.respond("You do not have permission to view feature modules.", ephemeral=True)
        return

    if not loaded_features and not failed_features:
        await ctx.respond(
            f"None installed. Drop `.py` add-on modules into `features/` and restart {BOT_NAME}.",
            ephemeral=True,
        )
        return

    lines = []
    if loaded_features:
        lines.append(f"**Loaded Feature Modules ({len(loaded_features)}):**")
        for item in loaded_features:
            desc = f" — {item['description']}" if item["description"] else ""
            lines.append(f"• **{item['name']}** (`{item['filename']}`){desc}")
    else:
        lines.append("**Loaded Feature Modules:** None installed.")

    if failed_features:
        lines.append(f"\n**Failed to Load ({len(failed_features)}):**")
        for item in failed_features:
            lines.append(f"• `{item['filename']}` — {item['error']}")

    msg = "\n".join(lines)
    if len(msg) > 1900:
        msg = msg[:1890] + "\n..."
    await ctx.respond(msg, ephemeral=True)


@dataclass
class FeatureContext:
    bot: discord.Bot
    config: dict
    save_config: Callable[..., None]
    router: CommandRouter
    is_authorized: Callable[[discord.Member], bool]
    get_allowed_ids: Callable[[], set[int]]
    is_administrator: Callable[[discord.Member], bool]
    get_guild_voice_and_stage_channels: Callable[[discord.Guild], list]
    resolve_guild_member: Callable[[discord.Guild, int], Awaitable[discord.Member | None]]
    find_voice_client_for_user: Callable[[int], VoiceClient | None]
    speak_in_voice: Callable[..., Awaitable[bool]]
    manual_disconnect_guilds: set[int]
    is_shutting_down: Callable[[], bool]

    def register_command_handler(
        self,
        fn: Callable[[int, str, dict], CommandResult | None],
        priority: int = 50,
    ) -> None:
        self.router.register_handler(fn, priority=priority)

    def register_action_handler(
        self,
        action: str,
        async_fn: Callable[..., Awaitable[Any]],
    ) -> None:
        _action_handlers[str(action)] = async_fn

    def register_test_formatter(
        self,
        action: str,
        fn: Callable[..., str],
    ) -> None:
        _test_formatters[str(action)] = fn

    def register_shutdown_hook(
        self,
        async_fn: Callable[[], Awaitable[Any]],
    ) -> None:
        _shutdown_hooks.append(async_fn)

    def register_startup_summary(
        self,
        fn: Callable[[], str | None],
    ) -> None:
        _startup_summary_callbacks.append(fn)


def _save_feature_config(data: dict | None = None) -> None:
    save_config(config if data is None else data)


def build_feature_context() -> FeatureContext:
    return FeatureContext(
        bot=bot,
        config=config,
        save_config=_save_feature_config,
        router=router,
        is_authorized=is_authorized,
        get_allowed_ids=get_allowed_ids,
        is_administrator=is_administrator,
        get_guild_voice_and_stage_channels=get_guild_voice_and_stage_channels,
        resolve_guild_member=resolve_guild_member,
        find_voice_client_for_user=find_voice_client_for_user,
        speak_in_voice=speak_in_voice,
        manual_disconnect_guilds=manual_disconnect_guilds,
        is_shutting_down=is_shutting_down,
    )


def reset_features() -> None:
    """Clear registered plugin hooks and restore core router handlers."""
    global _features_initialized
    _action_handlers.clear()
    _test_formatters.clear()
    _shutdown_hooks.clear()
    _startup_summary_callbacks.clear()
    loaded_features.clear()
    failed_features.clear()
    router._handler_seq = 0
    router._registered_handlers.clear()
    router.register_handler(router._handle_disconnect, priority=10)
    router.register_handler(router._handle_schedule_query, priority=100)
    _features_initialized = False


def load_features(
    features_dir: Path | None = None,
    persist_config: bool = True,
    reset: bool = False,
) -> list[dict[str, str]]:
    """Auto-discover and initialize features/*.py add-ons (skipping _* files)."""
    global _features_initialized
    if reset:
        reset_features()

    target_dir = features_dir or FEATURES_DIR
    ctx = build_feature_context()
    config_changed = False

    if target_dir.is_dir():
        for path in sorted(target_dir.glob("*.py"), key=lambda p: p.name.lower()):
            if path.name.startswith("_"):
                continue

            module_name = f"discy_feature_{path.stem}"
            prev_handlers = list(router._registered_handlers)
            prev_seq = router._handler_seq
            prev_actions = dict(_action_handlers)
            prev_formatters = dict(_test_formatters)
            prev_shutdown = list(_shutdown_hooks)
            prev_summaries = list(_startup_summary_callbacks)

            try:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"Could not build module spec for {path.name}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)

                default_cfg = getattr(module, "DEFAULT_CONFIG", None)
                if isinstance(default_cfg, dict):
                    if _deep_merge_defaults(config, default_cfg):
                        config_changed = True

                setup_fn = getattr(module, "setup", None)
                if callable(setup_fn):
                    setup_fn(ctx)
                else:
                    raise AttributeError(f"{path.name} does not define a callable setup(ctx) function")

                loaded_features.append(
                    {
                        "name": str(getattr(module, "FEATURE_NAME", path.stem)).strip() or path.stem,
                        "filename": path.name,
                        "description": str(getattr(module, "FEATURE_DESCRIPTION", "")).strip(),
                    }
                )
            except Exception as e:
                sys.modules.pop(module_name, None)
                router._registered_handlers = prev_handlers
                router._handler_seq = prev_seq
                router._handlers = [item[2] for item in prev_handlers]
                _action_handlers.clear()
                _action_handlers.update(prev_actions)
                _test_formatters.clear()
                _test_formatters.update(prev_formatters)
                _shutdown_hooks[:] = prev_shutdown
                _startup_summary_callbacks[:] = prev_summaries
                failed_features.append({"filename": path.name, "error": str(e)})
                print(f"[Features] Warning: failed to load features/{path.name}: {e}")

    if config_changed and persist_config and CONFIG_PATH.exists():
        save_config(config)

    _features_initialized = True
    return list(loaded_features)


async def shutdown_bot(reason: str = "shutdown") -> None:
    """Idempotently disconnect all active voice clients, run hooks, and close client."""
    global shutting_down, _shutdown_completed, _shutdown_task

    if _shutdown_completed:
        return

    current_task = asyncio.current_task()
    if _shutdown_task is not None and _shutdown_task is not current_task and not _shutdown_task.done():
        await asyncio.shield(_shutdown_task)
        return

    async def _do_shutdown() -> None:
        global shutting_down, _shutdown_completed
        shutting_down = True
        listener.set_paused(True)

        voice_clients = [vc for vc in list(bot.voice_clients) if vc is not None]
        connected_vcs = [
            vc for vc in voice_clients if getattr(vc, "is_connected", lambda: False)()
        ]

        if connected_vcs:
            print(
                f"[Shutdown] Shutting down ({reason}): disconnecting from "
                f"{len(connected_vcs)} voice channel(s)..."
            )
        else:
            print(f"[Shutdown] Shutting down ({reason})...")

        async def _disconnect_one(vc) -> None:
            guild = getattr(vc, "guild", None)
            if guild is not None:
                manual_disconnect_guilds.add(guild.id)

            try:
                if getattr(vc, "is_playing", lambda: False)():
                    vc.stop()
            except Exception as e:
                print(f"[Shutdown] Warning while stopping playback: {e}")

            try:
                if getattr(vc, "recording", False):
                    vc.stop_recording()
            except Exception as e:
                print(f"[Shutdown] Warning while stopping recording: {e}")

            try:
                await asyncio.wait_for(vc.disconnect(force=True), timeout=2.5)
            except asyncio.TimeoutError:
                ch_name = getattr(getattr(vc, "channel", None), "name", "unknown")
                print(f"[Shutdown] Timed out disconnecting from #{ch_name}.")
            except Exception as e:
                print(f"[Shutdown] Error disconnecting voice client: {e}")

        if connected_vcs:
            await asyncio.gather(
                *(_disconnect_one(vc) for vc in connected_vcs),
                return_exceptions=True,
            )

        for hook in list(_shutdown_hooks):
            try:
                await asyncio.wait_for(hook(), timeout=2.0)
            except asyncio.TimeoutError:
                print("[Shutdown] Feature shutdown hook timed out.")
            except Exception as e:
                print(f"[Shutdown] Feature shutdown hook error: {e}")

        try:
            if not bot.is_closed():
                await asyncio.wait_for(bot.close(), timeout=2.5)
        except asyncio.TimeoutError:
            print("[Shutdown] Timed out closing Discord client.")
        except Exception as e:
            print(f"[Shutdown] Error closing Discord client: {e}")

        _shutdown_completed = True

    if current_task is not None and _shutdown_task is None:
        _shutdown_task = current_task
        try:
            await _do_shutdown()
        finally:
            if _shutdown_task is current_task:
                _shutdown_task = None
    else:
        await _do_shutdown()


def register_windows_console_handler() -> bool:
    """Register a Windows console close/interrupt handler via ctypes."""
    global _console_ctrl_handler_ref
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return False
    if _console_ctrl_handler_ref is not None:
        return True

    try:
        from ctypes import wintypes

        HANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        CTRL_C_EVENT = 0
        CTRL_BREAK_EVENT = 1
        CTRL_CLOSE_EVENT = 2
        CTRL_LOGOFF_EVENT = 5
        CTRL_SHUTDOWN_EVENT = 6
        reason_map = {
            CTRL_C_EVENT: "Ctrl+C",
            CTRL_BREAK_EVENT: "Ctrl+Break",
            CTRL_CLOSE_EVENT: "console close",
            CTRL_LOGOFF_EVENT: "logoff",
            CTRL_SHUTDOWN_EVENT: "system shutdown",
        }

        def _ctrl_handler(ctrl_type: int) -> bool:
            if ctrl_type not in reason_map:
                return False
            reason = reason_map[ctrl_type]
            global shutting_down
            shutting_down = True
            try:
                loop = bot.loop
                if loop is not None and not loop.is_closed() and loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(shutdown_bot(reason), loop)
                    timeout = (
                        3.5
                        if ctrl_type in {CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT}
                        else 4.0
                    )
                    try:
                        fut.result(timeout=timeout)
                    except Exception:
                        pass
                    return True
            except Exception:
                pass
            return False

        callback = HANDLER_ROUTINE(_ctrl_handler)
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleCtrlHandler.argtypes = [HANDLER_ROUTINE, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        if kernel32.SetConsoleCtrlHandler(callback, True):
            _console_ctrl_handler_ref = callback
            return True
    except Exception as e:
        print(f"[Shutdown] Could not register Windows console handler: {e}")
    return False


def unregister_windows_console_handler() -> None:
    global _console_ctrl_handler_ref
    if _console_ctrl_handler_ref is None:
        return
    try:
        if sys.platform == "win32" and hasattr(ctypes, "windll"):
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_ctrl_handler_ref, False)
    except Exception:
        pass
    finally:
        _console_ctrl_handler_ref = None


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    def _on_sigterm(signum, frame):
        global shutting_down
        shutting_down = True
        if not loop.is_closed() and loop.is_running():
            try:
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(shutdown_bot("SIGTERM"), loop=loop)
                )
            except RuntimeError:
                pass

    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None:
        try:
            signal.signal(sigterm, _on_sigterm)
        except (ValueError, OSError):
            pass


def _cleanup_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    if loop.is_closed():
        return
    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception:
        pass
    finally:
        loop.close()


def run_bot(token: str) -> None:
    if not _features_initialized:
        load_features()
    loop = bot.loop
    register_windows_console_handler()
    _install_signal_handlers(loop)
    try:
        try:
            loop.run_until_complete(bot.start(token))
        except KeyboardInterrupt:
            if not loop.is_closed():
                loop.run_until_complete(shutdown_bot("Ctrl+C"))
    finally:
        unregister_windows_console_handler()
        if not loop.is_closed():
            if not _shutdown_completed:
                try:
                    loop.run_until_complete(shutdown_bot("exit"))
                except Exception:
                    pass
            _cleanup_event_loop(loop)


load_features()


if __name__ == "__main__":
    if not CONFIG_PATH.exists():
        print("ERROR: config.json not found. Copy config.example.json to config.json first.")
        sys.exit(1)
    if not TOKEN or TOKEN in {"your_bot_token_here", "your_discord_bot_token_here"}:
        print("ERROR: Set a valid DISCORD_TOKEN in your .env file first.")
        sys.exit(1)

    listener.load_model()
    listener.start_worker()
    try:
        run_bot(TOKEN)
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop_worker()
