"""Register optional model metadata consistently for migrations and imports."""

import importlib

MODEL_MODULES = (
    "bot.life.models", "bot.life.emoji.models", "bot.life.expression.models",
    "bot.life.person.models", "bot.life.memory.models", "bot.life.subagent.models",
    "bot.life.rollout.models", "bot.life.jargon.models", "bot.life.persona.models",
    "bot.life.heartflow.models", "bot.life.heartflow.focus.models",
    "bot.life.migration.models",
)


def register_models():
    """Load table declarations without starting optional feature services."""
    for module in MODEL_MODULES:
        importlib.import_module(module)
