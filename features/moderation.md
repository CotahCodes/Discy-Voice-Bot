# Feature Module — Voice-Activated Moderation (`v1.1.0`)

**Status:** Optional Add-On (**Off by Default**)

Drop `features/moderation.py` into Discy's `features/` folder to let designated server moderators mute, unmute, deafen, undeafen, move, or disconnect voice members using spoken commands. It runs completely inside `features/` with **zero edits to core files** (`bot.py`, `commands.py`, or `listener.py`).

---

## What It Does

- Supports **6 instant voice moderation actions**: `mute`, `unmute`, `deafen`, `undeafen`, `disconnect`, and `move`.
- Keeps **moderator access separate** from regular voice speakers (`moderator_user_ids` vs. `allowed_user_ids`).
- Uses **strict registered nicknames and aliases** (`/setmodnick`) instead of Discord usernames so Whisper mishears will not target random members.
- Protects against accidental triggers with a **negation guard** (`don't`, `do not`, `not`, `never`, `stop`), **per-moderator cooldown** (`3.0s` default), **self-target / owner / role-hierarchy checks**, and bare bot self-disconnect priority (`"disconnect"` still disconnects Discy itself).
- Lets administrators add **custom command phrases** via `/addmodcmd` and preview everything safely with `/testcommand`.

---

## Drag-and-Drop Installation & Removal

### Install
1. Place [`moderation.py`](moderation.py) inside Discy's `features/` folder.
2. Restart Discy with `start_bot.bat`.
3. On startup, Discy merges the module's default keys into `config.json` (with `"moderation_enabled": false` so nothing activates unexpectedly) and prints `[Features] Loaded (1): Voice-Activated Moderation`.
4. Confirm in Discord with `/features`.

### Uninstall
1. Delete `features/moderation.py` (or rename it with a leading underscore like `_moderation.py`).
2. Restart Discy with `start_bot.bat`.

---

## Required Discord Permissions & Role Hierarchy

To moderate other users in voice channels, Discy's bot role needs these **Server Permissions** (in addition to core `View Channels`, `Send Messages`, `Connect`, and `Speak`):

- **Mute Members** (for `mute` / `unmute`)
- **Deafen Members** (for `deafen` / `undeafen`)
- **Move Members** (for `disconnect` / `move`)

> **Important Role Hierarchy Rule:** In Discord **Server Settings -> Roles**, Discy's highest role must sit **above** the highest role of any member you want to moderate. Discord also prevents bots from moderating the server owner.

---

## Quick Setup in Discord

Only server **Administrators** (`Administrator` permission) can run the moderation configuration slash commands:

1. **Turn moderation on:**
   ```text
   /moderation enabled:True
   ```
2. **Add a voice moderator** *(they must also be on `/allowuser` so Discy listens to their mic)*:
   ```text
   /addmod user:@ModeratorName
   ```
3. **Register target nicknames** *(strictly required before a member can be targeted by voice)*:
   ```text
   /setmodnick user:@Alex nickname:Alex aliases:Lex, Alexander
   ```
4. **Dry-run safely with `/testcommand`** *(never modifies Discord voice state)*:
   ```text
   /testcommand phrase:mute alex
   /testcommand phrase:move alex to Gaming
   ```

---

## Slash Commands Added

| Command | Arguments | What It Does |
| --- | --- | --- |
| `/moderation` | `enabled` (`True`/`False`) | Enables or disables voice moderation immediately. |
| `/addmod` | `user` (`Member`) | Adds a user to `moderator_user_ids`. |
| `/removemod` | `user` (`User`) | Removes a user from `moderator_user_ids`. |
| `/listmods` | — | Lists configured moderators, status, and cooldown. |
| `/setmodnick` | `user`, `nickname`, `[aliases]` | Registers/updates strict spoken nickname + comma-separated aliases (checks reserved words and collisions). |
| `/removemodnick` | `user` (`User`) | Unregisters a member's moderation nickname. |
| `/listmodnicks` | — | Shows all registered nicknames and aliases. |
| `/addmodcmd` | `action`, `template` | Adds a custom command template (e.g. `action:mute template:silence` or `action:disconnect template:yeet {user} out`). |
| `/removemodcmd` | `action`, `template` | Removes a custom template from `moderation_custom_commands`. |
| `/listmodcmds` | — | Displays all built-in and custom templates grouped by action. |

---

## Custom Command Phrase Examples

- **Shorthand (non-`move` actions):** Providing a phrase without placeholders automatically appends `{user}`:
  - `/addmodcmd action:mute template:silence` → saves `"silence {user}"`
- **Full placeholder template (non-`move`):**
  - `/addmodcmd action:disconnect template:yeet {user} out` → saves `"yeet {user} out"`
- **`move` templates (require both `{user}` and `{channel}`):**
  - `/addmodcmd action:move template:put {user} in {channel}`

---

<details>
<summary>Technical Reference: config.json keys, built-in templates, matching &amp; safety rules</summary>

### `config.json` Keys (Auto-Merged on Load)

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `"moderation_enabled"` | boolean | `false` | Master switch for voice moderation parsing/execution. |
| `"moderator_user_ids"` | list[int] | `[]` | Discord user IDs allowed to speak moderation commands. |
| `"moderation_cooldown_seconds"` | number | `3.0` | Minimum seconds (`time.monotonic()`) between moderation actions per moderator. |
| `"moderation_targets"` | object | `{}` | Maps stringified user ID → `{"nickname": "<Primary>", "aliases": ["..."]}`. |
| `"moderation_channel_aliases"` | object | `{}` | Optional map of stringified voice/stage channel ID → `["alias1", ...]`. |
| `"moderation_custom_commands"` | object | `{action: []}` | Custom templates per action (`mute`, `unmute`, `deafen`, `undeafen`, `disconnect`, `move`). |

### Built-In Templates

- **`mute`:** `"mute {user}"`, `"server mute {user}"`
- **`unmute`:** `"unmute {user}"`, `"un mute {user}"`, `"server unmute {user}"`
- **`deafen`:** `"deafen {user}"`, `"server deafen {user}"`
- **`undeafen`:** `"undeafen {user}"`, `"un deafen {user}"`, `"server undeafen {user}"`
- **`disconnect`:** `"disconnect {user}"`, `"kick {user}"`, `"kick {user} from voice"`, `"kick {user} from the call"`, `"disconnect {user} from voice"`, `"remove {user} from voice"`
- **`move`:** `"move {user} to {channel}"`, `"transfer {user} to {channel}"`, `"send {user} to {channel}"`

### Matching, Priority, & Guardrails

- **Router Priority:** Core bot self-disconnect runs at `priority=10`, moderation runs at `priority=50` (returning `CommandResult(action="moderation")`), and schedule queries run at `priority=100`. Bare `"disconnect"` always disconnects Discy itself; `"disconnect <nickname>"` disconnects that member without triggering `manual_disconnect_guilds`.
- **Specificity Sorting:** Compiled templates match longest/most-specific patterns first (highest literal word count → highest literal character length → placeholder count → `unmute`/`undeafen` prioritized over `mute`/`deafen`). Optional leading/trailing `"please"` is allowed.
- **Negation Guard:** Phrases containing leading or pre-target `"dont"`, `"do not"`, `"not"`, `"never"`, or `"stop"` are rejected with no action.
- **Strict Normalization & Reserved Words:** `normalize_text()` lowercases text, strips straight/curly apostrophes without inserting spaces, replaces other punctuation/emojis with spaces, and collapses whitespace. Reserved words (`voice`, `call`, `channel`, `the call`, `vc`, `yourself`, `bot`, `me`, `everyone`, `all`) cannot be registered or targeted.
- **Channel Matching (`move`):** Matches guild voice and stage channel names (with optional leading `"the "` stripped) plus `moderation_channel_aliases`, aborting cleanly if multiple channels share the same normalized name.

</details>
