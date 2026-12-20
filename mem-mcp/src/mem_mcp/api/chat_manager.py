"""Chat with your data: read-only tool registry, model presets and the job loop."""

PRESETS = (
    ("tiny", "Tiny - fastest"),
    ("small", "Small - balanced"),
    ("large", "Large - most capable"),
)


def _preset_config() -> dict:
    import common
    return {
        "tiny": (common.TINY_MODEL, common.TINY_LLM_URL),
        "small": (common.SMALL_MODEL, common.SMALL_LLM_URL),
        "large": (common.LARGE_MODEL, common.LARGE_LLM_URL),
    }


def chat_models() -> list[dict]:
    config = _preset_config()
    return [
        {"id": preset, "label": label, "model": config[preset][0]}
        for preset, label in PRESETS
        if config[preset][0] and config[preset][1]
    ]


def resolve_preset(preset: str) -> tuple[str, str]:
    if preset not in dict(PRESETS):
        raise ValueError(f"Unknown model preset: {preset}")
    model, base_url = _preset_config()[preset]
    if not model or not base_url:
        raise ValueError(f"Model preset '{preset}' is not configured.")
    return model, base_url
