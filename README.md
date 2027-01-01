# Discy — Local Voice-Activated Discord Assistant Framework

**Discy** (pronounced *"disk-ee"*) is a local, privacy-first voice-activated Discord assistant framework built for Windows using **py-cord (DAVE E2EE voice)**, **faster-whisper** speech-to-text, and **Piper** offline text-to-speech.

Everything runs on your own PC with no paid speech APIs required. Work schedule lookup is included out of the box, and you can drop optional `.py` add-on modules into `features/` (or register handlers via `CommandRouter.register_handler()`).

## How It Works

```text
Discord voice (DAVE E2EE) -> VoiceSink (allowlist + RMS VAD + 48 kHz -> 16 kHz) -> faster-whisper -> CommandRouter -> text + Piper TTS playback
```

Only Discord users on your allowlist are buffered and transcribed. Everything else is ignored before transcription even runs.

---

## Quick Customization Map

Want to make Discy your own? Here is where every setting lives:

| What to Customize | File & Key |
| --- | --- |
| Bot display name in messages & commands | `config.json` -> `"bot_name"` (default `"Discy"`) |
| Spoken wake phrases | `config.json` -> `"wake_phrases"` (default `["hey discy", "discy", "hey disky", "disky"]`) |
| Whisper recognition hint | `config.json` -> `"whisper.initial_prompt"` (helps Whisper spell your wake word and common questions) |
| Voice model & speaking style | `voices\` folder (`.onnx` + `.onnx.json`) and `config.json` -> `"tts"` (`length_scale`, `noise_scale`, `noise_w_scale`, `sentence_silence`, `volume`) |
| Who can trigger voice commands | `config.json` -> `"allowed_user_ids"`, or `/allowuser` and `/removeuser` in Discord |
| Custom spoken commands | `features/` add-on (recommended) or `commands.py` -> `CommandRouter.register_handler(fn, priority=50)` returning `CommandResult` |
| Drop-in feature add-ons | Place a `.py` module in `features/` (see [features/README.md](features/README.md)) and restart with `start_bot.bat` |
| Example schedule data & default person | `schedule.json` (or `/setschedule`), plus `config.json` -> `"default_person"` and `"person_aliases"` |
| Voice disconnect toggle & timeout | `config.json` -> `"enable_disconnect_voice"` and `"disconnect_tts_timeout_seconds"` (see [features/disconnect.md](features/disconnect.md)) |

---

## Prerequisites (Windows)

1. **Python 3.12** — Download from [python.org](https://www.python.org/downloads/) and check **"Add python.exe to PATH"** during installation.
2. **FFmpeg** — Open PowerShell and run:
   ```powershell
   winget install Gyan.FFmpeg
   ```
   **Important:** Close and reopen PowerShell after installing FFmpeg so Windows picks up the new `PATH`. Verify with `ffmpeg -version`.
3. **Git** *(only needed by pip to fetch the pinned py-cord DAVE commit during setup)* — You do **not** need to use Git commands yourself. If `pip install` says Git is missing, install it with:
   ```powershell
   winget install Git.Git
   ```
   Then close and reopen PowerShell.

---

## Step 1: Create Your Discord Bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Open the **Bot** tab:
   - Click **Reset Token** and copy your token somewhere safe (you will paste it into `.env` in Step 4 — never share it or upload it to GitHub).
   - No privileged message-content intent is required for slash commands and voice.
3. Open **OAuth2 -> URL Generator**:
   - Under **Scopes**, check `bot` and `applications.commands`.
   - Under **Bot Permissions**, check:
     - `View Channels`
     - `Send Messages`
     - `Connect`
     - `Speak`
   - Open the generated URL in your browser and invite the bot to your Discord server.
4. Get your **Discord User ID**:
   - In Discord, open **User Settings -> Advanced** and turn on **Developer Mode**.
   - Right-click your profile picture -> **Copy User ID**.

---

## Step 2: Download the Project (No Git Required)

1. On this GitHub repository page, click the green **Code** button -> **Download ZIP**.
2. Right-click the downloaded `.zip` file -> **Extract All...** to a folder you like (for example, your Desktop).
3. Open the extracted folder in File Explorer, click the address bar, type `powershell`, and press Enter.

---

## Step 3: Set Up the Isolated Python Environment

Run these commands inside that PowerShell window:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

This keeps all dependencies isolated inside `.venv\` so they do not conflict with any other Python projects on your PC.

> **Why a pinned `py-cord` commit?** `requirements.txt` pins a specific `py-cord` commit that includes Discord's DAVE (end-to-end encrypted voice) receive support, paired with `davey` and `PyNaCl`.

---

## Step 4: Create Your Local Config Files

Copy the three `.example` files (keep the originals if you like, and make sure there are no extra `.txt` extensions):

```powershell
Copy-Item .env.example .env
Copy-Item config.example.json config.json
Copy-Item schedule.example.json schedule.json
```

Now edit each copy in Notepad:

1. **`.env`** — Replace `your_bot_token_here` with your real Discord bot token:
   ```text
   DISCORD_TOKEN=your_real_token_here
   ```
2. **`config.json`** — Replace `[0]` in `"allowed_user_ids"` with your numeric Discord User ID (an 18-digit integer with no quotes). Optionally set `"text_channel_id"` to a specific channel ID, or leave it as `0` to match `"text_channel_name"` (default `"general"`) and fall back to the voice channel's text chat.
   - **JSON tip:** Never put comments (`//` or `#`) inside `.json` files, and avoid trailing commas.
3. **`schedule.json`** — Optional example data. You can edit it in Notepad or update it inside Discord with `/setschedule`.

---

## Step 5: Download a Piper Starter Voice

1. Create a folder named `voices` inside the project folder (if it does not already exist).
2. Download the starter English voice **`en_US-lessac-medium`** from the [Piper voices repository on Hugging Face](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/lessac/medium):
   - `en_US-lessac-medium.onnx`
   - `en_US-lessac-medium.onnx.json`
3. Place **both** files inside the `voices\` folder.

When `tts.model_path` is left empty (`""`) in `config.json`, `tts.py` automatically picks the first `.onnx` file inside `voices\` and its matching `.onnx.json`. You can swap in any other Piper voice later (check its `MODEL_CARD` for license details).

---

## Step 6: Launch Discy

Double-click **`start_bot.bat`** (or run `.\start_bot.bat` from PowerShell).

On the first run, `faster-whisper` downloads the `base.en` model automatically. Wait until you see:

```text
Online as <YourBotName> ... | Bot Name: Discy | ... | TTS: piper ready (en_US-lessac-medium.onnx)
```

Join a voice channel with an allowlisted account — Discy auto-joins, waits briefly for the DAVE handshake, and starts listening. Say **"Hey Discy, disconnect"** or **"Hey Discy, when does Alex work Thursday?"** to test.

---

## Core Slash Commands

| Command | Who Can Use | What It Does |
| --- | --- | --- |
| `/join` | Authorized users / Admins | Manually summon Discy to your current voice channel (also clears a manual disconnect pause). |
| `/leave` | Authorized users / Admins | Disconnect Discy from the current voice channel and pause auto-rejoin until you leave or run `/join`. |
| `/disconnect` | Authorized users / Admins | Slash alias for `/leave`. |
| `/setschedule [replace]` | Admins (`Manage Server`) | Opens a pop-up modal to paste work schedules (`YYYY-MM-DD \| Start \| End` or `YYYY-MM-DD \| OFF`). |
| `/viewschedule [person]` | Authorized users / Admins | Displays the saved schedule embed (defaults to `config.json` `"default_person"`). |
| `/allowuser <member>` | Admins (`Manage Server`) | Adds a server member to the voice allowlist immediately and saves to `config.json`. |
| `/removeuser <member>` | Admins (`Manage Server`) | Removes a server member from the voice allowlist immediately. |
| `/listusers` | Admins (`Manage Server`) | Lists everyone currently authorized to trigger voice commands. |
| `/testcommand <phrase> [speak]` | Authorized users / Admins | Tests how Discy parses a phrase and previews its reply/action without needing a wake word (and without disconnecting voice). |
| `/features` | Authorized users / Admins | Lists loaded `features/*.py` add-on modules (or `None installed.`). |

---

## Feature Modules

Core setup steps above stay stable across releases. Drop-in `.py` add-ons live in `features/` (see [features/README.md](features/README.md) and [features/_template.py](features/_template.py)) and auto-load on startup:

| Module | Guide | Default | Extra Permissions |
| --- | --- | --- | --- |
| Voice & Slash Disconnect | [features/disconnect.md](features/disconnect.md) | Enabled (`enable_disconnect_voice: true`) | None beyond core `Connect` / `Speak` |
| Voice-Activated Moderation (`v1.1.0`) | [features/moderation.md](features/moderation.md) / [features/moderation.py](features/moderation.py) | **Optional / Off by Default** (`moderation_enabled: false`) | `Mute Members`, `Deafen Members`, `Move Members` (role above targets) |

### Optional Features / Add-Ons

- **Voice-Activated Moderation (`v1.1.0`) — Optional / Off by Default:** Drop-in moderator-only voice actions (`mute`, `unmute`, `deafen`, `undeafen`, `disconnect`, `move`) using strict registered nicknames, per-moderator cooldowns, and custom phrase templates. Requires `Mute Members`, `Deafen Members`, and `Move Members` permissions with the bot's role above moderated members. See [features/moderation.md](features/moderation.md) for setup.

<details>
<summary>Moderation add-on files &amp; quick start (10 admin slash commands)</summary>

- **Module file:** [features/moderation.py](features/moderation.py) (drop into `features/` with zero core edits; remove or prefix with `_` to uninstall).
- **Enable & configure:** Run `/moderation enabled:True`, `/addmod <member>`, and `/setmodnick <member> <nickname> [aliases]`, then preview safely with `/testcommand`.
- **Slash commands added:** `/addmod`, `/removemod`, `/listmods`, `/moderation`, `/setmodnick`, `/removemodnick`, `/listmodnicks`, `/addmodcmd`, `/removemodcmd`, `/listmodcmds`.

</details>

---

## Graceful Shutdown

When you press `Ctrl+C` or close the bot console window on Windows, Discy stops recording/playback, runs any registered feature shutdown hooks, and disconnects from active voice channels cleanly before exiting so the bot does not linger in voice.

---

## Troubleshooting

- **`ERROR: Set a valid DISCORD_TOKEN in your .env file first.`** — Make sure `.env` exists in the project root (not `.env.txt`) and has your real token after `DISCORD_TOKEN=`.
- **Slash commands do not appear in Discord** — Verify the bot was invited with the `applications.commands` OAuth2 scope. Discord may take a minute to sync commands on first launch.
- **No voice reply / `TTS: waiting for .onnx voice`** — Confirm **both** `en_US-lessac-medium.onnx` and `en_US-lessac-medium.onnx.json` are inside `voices\`.
- **`ffmpeg` not found or audio playback fails** — Install FFmpeg with `winget install Gyan.FFmpeg` and reopen PowerShell (or restart Windows) so `PATH` refreshes.
- **Bot joins voice but never logs `[Listener] Receiving decrypted audio packets`** — Confirm your Discord User ID is in `config.json` `"allowed_user_ids"` (or add yourself with `/allowuser`), and make sure your Discord mic is not muted.
- **Bot hears speech (`[Heard]`) but does not trigger (`[WAKE]`)** — Try adding phonetic spellings to `"wake_phrases"` and updating `"whisper.initial_prompt"` in `config.json`. You can also lower `"vad.rms_threshold"` slightly if your mic is quiet.
- **Bot keeps speaking in text chat? Missing permissions** — Grant `Send Messages` in the target text channel, or leave `text_channel_id` at `0` and check `text_channel_name`.
- **After saying "disconnect", Discy won't immediately jump back in** — That is intentional! Manual disconnect suppresses auto-rejoin until no allowlisted user remains in voice, or until you run `/join`.

---

## Security & Licensing

- **Keep secrets private:** `.gitignore` excludes `.env`, `config.json`, `schedule.json`, `.venv/`, `voices/`, `*.wav`, and local agent/log files. Never commit or share your real token, User/Channel IDs, or personal schedules.
- **License:** Project source code is intended for release under the **MIT License**. Note that downloaded **Piper voice models** carry their own third-party terms — always check each voice's `MODEL_CARD` file on Hugging Face before redistributing or using a voice commercially.

---

## Roadmap Ideas

Planned standalone improvements for future updates (not yet implemented). All custom feature add-ons are **optional**, do **not** come stock in the base model, and will live only in a dedicated [Optional Features / Add-Ons](#optional-features--add-ons) section where you can pick and choose only what you want:

### 1. Optional Selectable Voices

Offer a few curated optional voices directly in the repository so you can pick a custom voice easily without having to find and download voice files yourself.

<details>
<summary>Technical details: optional voice assets &amp; selection config</summary>

- **Optional voice assets (non-code):** Adds a small curated set of ready-to-pick voice models alongside the default `en_US-lessac-medium` starter voice, rather than a feature add-on module.
- **Config & licensing:** Keeps automatic `voices\` detection working out of the box while allowing straightforward switching via `voices\` and `config.json` (`"tts"` -> `"model_path"`), respecting each voice's `MODEL_CARD` license.

</details>

### 2. Moderation Follow-Ups

Core voice moderation shipped in `v1.1.0` as an optional add-on (`features/moderation.py`). Planned follow-ups improve how reliably spoken commands match targets and add an optional confirmation prompt before taking action.

<details>
<summary>Technical details: recognition clarity &amp; opt-in confirmation prompt</summary>

- **Recognition clarity / fuzzy matching:** Improve tolerance for slight speech-to-text variations on registered nicknames and command phrases while keeping strict safety guards against accidental matches.
- **Stock confirmation prompt (off by default):** Add a customizable confirmation-prompt option defaulted **OFF (`false`)** that server admins can enable and configure via Discord slash commands if wanted.

</details>

### 3. Voice-Controlled Music

An **optional custom add-on** (not included stock in the base model) for voice-controlled music playback (play, pause, skip, stop) directly in your voice channel. It belongs solely in the optional add-on features section so the base bot stays lightweight.

<details>
<summary>Technical details: standalone add-on scope &amp; playback path</summary>

- **Add-on only (non-stock):** Distributed strictly as a toggleable, drop-in `features/` module under [Optional Features / Add-Ons](#optional-features--add-ons) rather than baked into the base build.
- **Audio playback path:** Built around self-contained FFmpeg audio playback so core voice commands and dependencies stay lean if you leave this module uninstalled.

</details>

### 4. Simplified Build & Easy Setup Overhaul

Make the base project layout smaller and more straightforward, with an easier automated setup flow so new users can get Discy running with fewer manual steps.

<details>
<summary>Technical details: base setup &amp; layout overhaul</summary>

- **Base layout & setup overhaul:** Updates the core repository layout and setup flow itself (not a drop-in add-on module), consolidating helper scripts and automating `.venv` creation, dependency installation, starter voice setup, and template config generation.
- **Isolation & privacy preserved:** Keeps Python 3.12 `.venv` isolation intact and keeps `.env`, `config.json`, and `schedule.json` strictly local.

</details>

### 5. Per-Feature Response Channel Routing

Let you route replies from specific features to chosen text channels — for example, sending schedule answers to a `general` channel while keeping disconnect or moderation replies in a dedicated bot channel.

<details>
<summary>Technical details: per-response channel routing &amp; fallback behavior</summary>

- **Reply routing configuration:** Handles per-response channel routing in `config.json` (by feature or response type) instead of sending every text reply to one global channel.
- **Safe defaults & fallback:** Defaults to a single channel out of the box and falls back cleanly to the default text channel or voice channel text chat if a routed channel is unset or lacks `Send Messages` permission.

</details>
