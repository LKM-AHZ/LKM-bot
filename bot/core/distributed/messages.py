"""Restore only declared message component models from shared JSON state."""

from bot.core.message import components


def restore_components(values):
    """Validate serialized components without importing caller-selected classes.

    Args:
        values: JSON message component objects with their model type names.

    Returns:
        Typed components accepted by the local message model registry.

    Raises:
        ValueError: If the type is unknown or the payload fails validation.
    """
    models = {value.__name__.lower(): value for value in vars(components).values()
              if isinstance(value, type) and issubclass(value, components.BaseMessageComponent)}
    result = []
    for value in values:
        model = models.get(str(value.get("type", "")).lower())
        if model is None:
            raise ValueError("Unknown shared message component type")
        result.append(model.model_validate(value))
    return result
