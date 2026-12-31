"""Minimal starter template for a Discy drop-in feature add-on.

Files starting with "_" are ignored by the feature loader. Copy this file to
features/<your_feature>.py (without a leading underscore) and restart Discy.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

from commands import CommandResult

if TYPE_CHECKING:
    from bot import FeatureContext

FEATURE_NAME = "Example Coin Flip"
FEATURE_DESCRIPTION = "Minimal sample add-on ignored while named _template.py."

# Missing keys are merged into config.json automatically without overwriting
# existing user settings.
DEFAULT_CONFIG = {
    "example_coin_flip_enabled": False,
}


def setup(ctx: FeatureContext) -> None:
    """Register handlers, slash commands, or hooks when Discy loads this file."""

    def handle_coin_flip(user_id: int, command_text: str, config: dict) -> CommandResult | None:
        if not config.get("example_coin_flip_enabled", False):
            return None
        if command_text in {"flip a coin", "coin flip"}:
            return CommandResult(
                reply="Flipping a coin.",
                action="example_coin_flip",
                payload={"requested_by": user_id},
            )
        return None

    async def execute_coin_flip(user_id: int, vc, result: CommandResult) -> str:
        side = random.choice(["heads", "tails"])
        return f"It landed on {side}."

    def format_coin_flip_test(interaction_ctx, result: CommandResult) -> str:
        return "**Example Coin Flip Dry-Run:** Would flip a coin in voice/chat."

    def startup_summary() -> str:
        enabled = "enabled" if ctx.config.get("example_coin_flip_enabled", False) else "disabled"
        return f"{FEATURE_NAME}: {enabled}"

    async def on_shutdown() -> None:
        pass

    # Core disconnect runs at priority=10 and schedule lookup at priority=100.
    ctx.register_command_handler(handle_coin_flip, priority=50)
    ctx.register_action_handler("example_coin_flip", execute_coin_flip)
    ctx.register_test_formatter("example_coin_flip", format_coin_flip_test)
    ctx.register_startup_summary(startup_summary)
    ctx.register_shutdown_hook(on_shutdown)
