# Feature Module — Voice & Slash Disconnect

This standalone guide documents Discy's disconnect module (included in `v1.0.0`). It lets authorized speakers dismiss the bot cleanly by voice or slash command, optionally speak a short confirmation line before leaving, and prevent immediate auto-rejoin afterward.

## What It Does

- Matches exact, anchored spoken disconnect phrases **after** stripping the wake phrase (so casual sentences like *"don't leave yet"* or *"tell me when Alex leaves work"* do **not** accidentally kick the bot).
- Speaks `"Disconnecting."` and waits for playback to finish (up to `disconnect_tts_timeout_seconds`) before closing the voice connection.
- Adds the guild to `manual_disconnect_guilds` so the bot does not immediately auto-rejoin while you are still sitting in the voice channel. Auto-rejoin resumes once no allowlisted users remain in voice, or immediately when you run `/join`.
- Provides `/disconnect` as a slash command alias for `/leave`.
- Lets you test phrases safely via `/testcommand` without disconnecting the bot.

## Extra Discord Permissions Required

**None.** This module only uses the core `Connect` and `Speak` permissions (and `Send Messages` if `send_text_reply` is enabled).

## Config Keys (`config.json`)

Add or edit these top-level keys in your local `config.json`:

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `"enable_disconnect_voice"` | boolean | `true` | Turns spoken disconnect triggers on or off. Does **not** disable `/leave` or `/disconnect`. |
| `"disconnect_tts_timeout_seconds"` | number | `4.0` | Maximum seconds to wait for the goodbye TTS clip to finish playing before disconnecting anyway. |

Example snippet:

```json
"enable_disconnect_voice": true,
"disconnect_tts_timeout_seconds": 4.0
```

## Slash Commands

| Command | Who Can Use | Behavior |
| --- | --- | --- |
| `/disconnect` | Authorized users / Admins | Immediately disconnects from the current voice channel and suppresses auto-rejoin until everyone leaves or `/join` is run. |
| `/leave` | Authorized users / Admins | Same shared handler as `/disconnect`. |

## Supported Voice Phrases & Negations

Defined in `commands.py` (`DISCONNECT_PHRASES` and `DISCONNECT_NEGATIONS`). Matching is **anchored** (`fullmatch`) on normalized text after the wake phrase is stripped, so extra words before or after the phrase will not trigger a disconnect.

**Exact `DISCONNECT_PHRASES`:**
- `"disconnect"`
- `"leave"`
- `"leave voice"`
- `"leave the call"`
- `"leave channel"`
- `"hang up"`
- `"power down"`
- `"goodbye"`
- `"go to sleep"`
- `"sleep"`
- `"log off"`
- `"logoff"`

**Exact `DISCONNECT_NEGATIONS`** (if any of these appear, disconnect is blocked):
- `"dont"`
- `"do not"`
- `"not"`
- `"never"`

To customize the phrases, negations, or goodbye text (`DISCONNECT_REPLY`), edit the `# --- Voice disconnect command configuration ---` block near the top of `commands.py`.

## Testing & Verification

### 1. Preview Safely with `/testcommand`

`/testcommand` previews the matched reply and `action` **without leaving voice**:

- `/testcommand phrase:disconnect` -> `**Discy would say:** "Disconnecting." (action: disconnect)`
- `/testcommand phrase:go to sleep` -> `**Discy would say:** "Disconnecting." (action: disconnect)`
- `/testcommand phrase:don't disconnect` -> `No command matched "don't disconnect".`

*(Note: `/testcommand` runs with `strip_wake=False`, so omit the wake phrase when testing inside Discord.)*

### 2. Live Voice Test

1. Join a voice channel with an allowlisted account and wait for Discy to join and log `[Voice] Listening...`.
2. Say: **"Hey Discy, go to sleep."**
3. Confirm Discy sends `"Disconnecting."` (if text replies are enabled), speaks the line, disconnects cleanly, and does **not** immediately rejoin.
4. Say or run `/join` when you want Discy back in voice right away.

## How to Disable Voice Disconnect Only

If you want to keep `/leave` and `/disconnect` working as slash commands while turning off the **voice** trigger completely:

1. Open `config.json`.
2. Set `"enable_disconnect_voice": false`.
3. Restart Discy with `start_bot.bat`.

Spoken phrases like `"Hey Discy, disconnect"` will now be ignored, while `/leave` and `/disconnect` remain available.
