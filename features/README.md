# Discy Drop-In Feature Modules

Place optional `.py` add-on modules in this `features/` folder to extend Discy without editing `bot.py` or `commands.py`.

## How It Works

- On startup (before connecting to Discord), `bot.py` scans `features/*.py` in alphabetical order.
- Files starting with `_` (including `_template.py` and `__init__.py`) are skipped automatically.
- If a module fails to import or run `setup(ctx)`, Discy logs a clear warning and continues running the base bot normally.
- Run `/features` in Discord to check which add-on modules are currently loaded.

## Installing or Removing an Add-On

1. Copy a feature `.py` file into `features/` (start from [`_template.py`](_template.py) if writing your own).
2. Restart Discy with `start_bot.bat`.
3. If the module defines `DEFAULT_CONFIG`, any missing keys are merged into your local `config.json` automatically without overwriting existing settings.
4. To uninstall an add-on, remove its `.py` file from `features/` (or prefix its filename with `_`) and restart Discy.

## Module Structure & `FeatureContext` API

Each feature module can define:

- `FEATURE_NAME` (`str`): Human-readable add-on title shown in logs and `/features`.
- `FEATURE_DESCRIPTION` (`str`): Short one-line description.
- `DEFAULT_CONFIG` (`dict`, optional): Missing keys are recursively merged into `config.json` on load.
- `setup(ctx)` (`Callable`): Entry point called once at startup with a `FeatureContext` instance.

### Available `FeatureContext` Fields & Methods

| Attribute / Method | Purpose |
| --- | --- |
| `ctx.bot` | The `discord.Bot` instance (for registering `@ctx.bot.slash_command(...)` commands). |
| `ctx.config` / `ctx.save_config(data=None)` | Live config dict and atomic `config.json` saver. |
| `ctx.router` | The `CommandRouter` instance. |
| `ctx.register_command_handler(fn, priority=50)` | Register a voice command parser `fn(user_id, command_text, config) -> CommandResult | None` (core disconnect is `10`, schedule lookup is `100`). |
| `ctx.register_action_handler(action, async_fn)` | Register an async handler `async_fn(user_id, vc, result)` for custom `CommandResult.action` values. |
| `ctx.register_test_formatter(action, fn)` | Register a `/testcommand` dry-run formatter `fn(ctx, result) -> str`. |
| `ctx.register_shutdown_hook(async_fn)` | Register an async cleanup coroutine run during graceful shutdown. |
| `ctx.register_startup_summary(fn)` | Register a `fn() -> str` callback logged after `on_ready`. |
| `ctx.is_authorized`, `ctx.get_allowed_ids`, `ctx.is_administrator` | Existing permission and allowlist helpers. |
| `ctx.get_guild_voice_and_stage_channels`, `ctx.resolve_guild_member` | Guild voice/stage channel and member lookup helpers. |
| `ctx.find_voice_client_for_user`, `ctx.speak_in_voice` | Voice client lookup and TTS playback helpers. |
| `ctx.manual_disconnect_guilds`, `ctx.is_shutting_down()` | Voice disconnect suppression set and shutdown state check. |
