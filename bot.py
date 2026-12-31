import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading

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
SCHEDULE_PATH = BASE_DIR / "schedule.json"

load_dotenv(BASE_DIR / ".env")
TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

_config_lock = threading.Lock()


def load_config() -> dict:
    with _config_lock:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)


def save_config(data: dict) -> None:
    with _config_lock:
        tmp_path = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, CONFIG_PATH)


config = load_config()
BOT_NAME = str(config.get("bot_name", "Discy")).strip() or "Discy"
DEFAULT_PERSON = str(config.get("default_person", "alex")).strip() or "alex"
DEFAULT_PERSON_LABEL = DEFAULT_PERSON.capitalize()

router = CommandRouter(get_config=lambda: config, schedule_path=SCHEDULE_PATH)
guild_locks: dict[int, asyncio.Lock] = {}
manual_disconnect_guilds: set[int] = set()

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

    if not vc.is_connected():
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
                if resume_after and cooldown > 0:
                    await asyncio.sleep(cooldown)
            finally:
                try:
                    Path(wav_path).unlink(missing_ok=True)
                except OSError:
                    pass
                if resume_after:
                    listener.set_paused(False)
                if done_event is not None:
                    done_event.set()

        asyncio.run_coroutine_threadsafe(finalize_playback(), bot.loop)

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


async def respond_in_discord(user_id: int, result: CommandResult) -> None:
    vc = find_voice_client_for_user(user_id)
    if vc is None or not vc.is_connected():
        return

    reply = result.reply or ""
    if reply and config.get("send_text_reply", True):
        target_channel = await resolve_reply_channel(vc)
        if target_channel is not None:
            try:
                await target_channel.send(reply)
            except discord.Forbidden:
                print(
                    f"[Chat] Missing 'Send Messages' permission in #{target_channel.name} "
                    f"— enable Send Messages on the {BOT_NAME} role."
                )
            except Exception as e:
                print(f"[Chat] Failed to send message: {e}")

    if result.action == "disconnect":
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

    if reply:
        await speak_in_voice(vc, reply)


def on_transcript(user_id: int, text: str, matched: bool) -> None:
    if not matched:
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


def is_authorized(member: discord.Member) -> bool:
    return member.id in get_allowed_ids() or is_admin(member)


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
    delay = float(config.get("dave_handshake_delay_seconds", 1.5))
    await asyncio.sleep(delay)

    if not vc.is_connected() or getattr(vc, "recording", False):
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


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    if member.bot or before.channel == after.channel:
        return

    async with get_guild_lock(member.guild.id):
        vc = member.guild.voice_client
        allowed = get_allowed_ids()

        if member.guild.id in manual_disconnect_guilds:
            if not has_allowed_member_in_guild(member.guild):
                manual_disconnect_guilds.discard(member.guild.id)
            return

        if after.channel is not None and member.id in allowed:
            if vc is None or not vc.is_connected():
                vc = await after.channel.connect()
                await start_listening(vc)
            elif vc.channel != after.channel and not has_allowed_member(vc.channel):
                await stop_and_disconnect(vc)
                await asyncio.sleep(0.5)
                vc = await after.channel.connect()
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


if __name__ == "__main__":
    if not TOKEN or TOKEN in {"your_bot_token_here", "your_discord_bot_token_here"}:
        print("ERROR: Set a valid DISCORD_TOKEN in your .env file first.")
        sys.exit(1)

    listener.load_model()
    listener.start_worker()
    try:
        bot.run(TOKEN)
    finally:
        listener.stop_worker()
