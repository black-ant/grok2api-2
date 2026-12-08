"""Model registry — all supported model variants defined in one place."""

from .enums import Capability, ModeId, Tier
from .spec import ModelSpec

# ---------------------------------------------------------------------------
# Master model list.
# Add new models here; no other files need to change.
# ---------------------------------------------------------------------------

# fmt: off
MODELS: tuple[ModelSpec, ...] = (
    # === Chat ==============================================================

    ModelSpec("grok-chat-fast",                             ModeId.FAST,   Tier.BASIC, Capability.CHAT, True, "Grok Chat Fast"),
    ModelSpec("grok-chat-auto",                             ModeId.AUTO,   Tier.SUPER, Capability.CHAT, True, "Grok Chat Auto"),
    ModelSpec("grok-chat-expert",                           ModeId.EXPERT, Tier.SUPER, Capability.CHAT, True, "Grok Chat Expert"),
    ModelSpec("grok-chat-heavy",                            ModeId.HEAVY,  Tier.HEAVY, Capability.CHAT, True, "Grok Chat Heavy"),
    ModelSpec(
        "grok-composer-2.5-fast",
        ModeId.FAST,
        Tier.BASIC,
        Capability.CHAT,
        True,
        "Grok Composer 2.5 Fast",
        supported_in_api=False,
        availability_note="Requires the remote Build OAuth provider; no local Build gateway is available.",
    ),
    ModelSpec(
        "grok-4.7",
        ModeId.FAST,
        Tier.BASIC,
        Capability.CHAT,
        True,
        "Grok 4.7 (Build Catalog)",
        supported_in_api=False,
        availability_note="Requires the remote Build OAuth provider; no local Build gateway is available.",
    ),

    # Basic fast; auto/expert require Super+
    ModelSpec("grok-4.20-0309-non-reasoning",           ModeId.FAST,     Tier.BASIC, Capability.CHAT,       True, "Grok 4.20 0309 Non-Reasoning"),
    ModelSpec("grok-4.20-0309",                         ModeId.AUTO,     Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 0309"),
    ModelSpec("grok-4.20-0309-reasoning",               ModeId.EXPERT,   Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 0309 Reasoning"),
    # Basic+
    ModelSpec("grok-4.20-0309-non-reasoning-super",     ModeId.FAST,     Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 0309 Non-Reasoning Super"),
    ModelSpec("grok-4.20-0309-super",                   ModeId.AUTO,     Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 0309 Super"),
    ModelSpec("grok-4.20-0309-reasoning-super",         ModeId.EXPERT,   Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 0309 Reasoning Super"),
    # Heavy+
    ModelSpec("grok-4.20-0309-non-reasoning-heavy",     ModeId.FAST,     Tier.HEAVY, Capability.CHAT,       True, "Grok 4.20 0309 Non-Reasoning Heavy"),
    ModelSpec("grok-4.20-0309-heavy",                   ModeId.AUTO,     Tier.HEAVY, Capability.CHAT,       True, "Grok 4.20 0309 Heavy"),
    ModelSpec("grok-4.20-0309-reasoning-heavy",         ModeId.EXPERT,   Tier.HEAVY, Capability.CHAT,       True, "Grok 4.20 0309 Reasoning Heavy"),
    ModelSpec("grok-4.20-multi-agent-0309",             ModeId.HEAVY,    Tier.HEAVY, Capability.CHAT,       True, "Grok 4.20 Multi-Agent 0309"),

    # --- 硬优先级反向选池 (heavy → super → basic) ---
    ModelSpec("grok-4.20-fast",                         ModeId.FAST,     Tier.BASIC, Capability.CHAT,       True, "Grok 4.20 Fast",          prefer_best=True),
    ModelSpec("grok-4.3-fast",                          ModeId.FAST,     Tier.BASIC, Capability.CHAT,       True, "Grok 4.3 Fast",           prefer_best=True),
    ModelSpec("grok-4.20-auto",                         ModeId.AUTO,     Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 Auto",          prefer_best=True),
    ModelSpec("grok-4.20-expert",                       ModeId.EXPERT,   Tier.SUPER, Capability.CHAT,       True, "Grok 4.20 Expert",        prefer_best=True),
    ModelSpec("grok-4.20-heavy",                        ModeId.HEAVY,    Tier.HEAVY, Capability.CHAT,       True, "Grok 4.20 Heavy",         prefer_best=True),

    # === grok-4.3 (grok-420-computer-use-sa) ==================================
    # Super+（basic 池不支持此模式）
    ModelSpec("grok-4.3-beta",                          ModeId.GROK_4_3, Tier.SUPER, Capability.CHAT,       True, "Grok 4.3 Beta"),

    # === Image ==============================================================

    # Basic fast
    ModelSpec("grok-imagine-image-lite",                ModeId.FAST,     Tier.BASIC, Capability.IMAGE,      True, "Grok Imagine Image Lite"),
    # Super+ — 带参考图时同名走编辑链路，因此同时声明生成与编辑能力。
    ModelSpec("grok-imagine-image",                     ModeId.AUTO,     Tier.SUPER, Capability.IMAGE | Capability.IMAGE_EDIT, True, "Grok Imagine Image"),
    ModelSpec("grok-imagine-image-pro",                 ModeId.AUTO,     Tier.SUPER, Capability.IMAGE | Capability.IMAGE_EDIT, True, "Grok Imagine Image Pro"),

    # === Image Edit =========================================================

    # Basic+
    ModelSpec("grok-imagine-image-edit",                ModeId.AUTO,     Tier.BASIC, Capability.IMAGE_EDIT, True, "Grok Imagine Image Edit"),

    # === Video ==============================================================

    # Super+
    ModelSpec("grok-imagine-video",                     ModeId.AUTO,     Tier.SUPER, Capability.VIDEO,      True, "Grok Imagine Video"),

    # === Console Chat (console.x.ai/v1/responses) ===========================
    # 通过 console.x.ai 路由，使用 grok.com SSO token，免费账号可用
    # basic pool 即可（不消耗 grok.com 配额，走 console API 独立配额）
    ModelSpec("grok-4.3",                               ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.3 (Console)"),
    ModelSpec("grok-4.3-console",                       ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.3 (Console)"),
    ModelSpec("grok-4.3-low",                           ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.3 Low Thinking"),
    ModelSpec("grok-4.3-medium",                        ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.3 Medium Thinking"),
    ModelSpec("grok-4.3-high",                          ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.3 High Thinking"),
    ModelSpec("grok-4.5",                               ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.5 (Console)"),
    ModelSpec("grok-4.5-console",                       ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.5 (Console Compatibility)"),
    ModelSpec("grok-4.5-low",                           ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.5 Low Thinking"),
    ModelSpec("grok-4.5-medium",                        ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.5 Medium Thinking"),
    ModelSpec("grok-4.5-high",                          ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.5 High Thinking"),
    ModelSpec("grok-4.6",                               ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.6 (Console)"),
    ModelSpec("grok-4.6-low",                           ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.6 Low Thinking"),
    ModelSpec("grok-4.6-medium",                        ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.6 Medium Thinking"),
    ModelSpec("grok-4.6-high",                          ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.6 High Thinking"),
    ModelSpec("grok-4.6-xhigh",                         ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.6 XHigh Thinking"),
    ModelSpec("grok-4.20-0309-reasoning-console",       ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 0309 Reasoning (Console)"),
    ModelSpec("grok-4.20-0309-console",                 ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 0309 (Console)"),
    ModelSpec("grok-4.20-multi-agent-console",          ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 Multi-Agent (Console)"),
    ModelSpec("grok-4.20-multi-agent-low",              ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 Multi-Agent Low"),
    ModelSpec("grok-4.20-multi-agent-medium",           ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 Multi-Agent Medium"),
    ModelSpec("grok-4.20-multi-agent-high",             ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 Multi-Agent High"),
    ModelSpec("grok-4.20-multi-agent-xhigh",            ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 Multi-Agent XHigh"),
    ModelSpec("grok-4.20-0309-non-reasoning-console",   ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok 4.20 0309 Non-Reasoning (Console)"),
    ModelSpec("grok-build-0.1",                         ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok Build 0.1 (Console)"),
    ModelSpec("grok-build-console",                     ModeId.CONSOLE,  Tier.BASIC, Capability.CONSOLE_CHAT, True, "Grok Build 0.1 (Console)"),

    # === Console Media Catalog ==============================================
    # These IDs are present in the remote Console catalog and have local
    # media/audio gateway entry points.
    ModelSpec("grok-imagine-image-quality",             ModeId.CONSOLE,  Tier.BASIC, Capability.IMAGE | Capability.IMAGE_EDIT, True, "Grok Imagine Image Quality"),
    ModelSpec("grok-imagine-image-2.0",                 ModeId.CONSOLE,  Tier.BASIC, Capability.IMAGE | Capability.IMAGE_EDIT, True, "Grok Imagine Image 2.0"),
    ModelSpec("grok-imagine-image-quality-2.0",         ModeId.CONSOLE,  Tier.BASIC, Capability.IMAGE | Capability.IMAGE_EDIT, True, "Grok Imagine Image Quality 2.0"),
    ModelSpec("grok-imagine-video-1.5",                 ModeId.CONSOLE,  Tier.BASIC, Capability.VIDEO, True, "Grok Imagine Video 1.5"),
    ModelSpec("grok-voice-latest",                     ModeId.CONSOLE,  Tier.BASIC, Capability.VOICE | Capability.TTS | Capability.REALTIME, True, "Grok Voice Latest"),
    ModelSpec("grok-voice-think-fast-2.0",              ModeId.CONSOLE,  Tier.BASIC, Capability.VOICE | Capability.TTS | Capability.REALTIME, True, "Grok Voice Think Fast 2.0"),
    ModelSpec("grok-voice-think-fast-1.0",              ModeId.CONSOLE,  Tier.BASIC, Capability.VOICE | Capability.TTS | Capability.REALTIME, True, "Grok Voice Think Fast 1.0"),
    ModelSpec("grok-stt",                               ModeId.CONSOLE,  Tier.BASIC, Capability.VOICE | Capability.STT, True, "Grok Speech To Text"),
)
# fmt: on

# ---------------------------------------------------------------------------
# Internal lookup structures — built once at import time.
# ---------------------------------------------------------------------------

_BY_NAME: dict[str, ModelSpec] = {m.model_name: m for m in MODELS}

_BY_CAP: dict[int, list[ModelSpec]] = {}
for _m in MODELS:
    _BY_CAP.setdefault(int(_m.capability), []).append(_m)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def disabled_models() -> frozenset[str]:
    """Return operator-disabled model names from configuration.

    ``models.disabled`` is hot-reloaded by the admin model controls, so the
    check is evaluated per call instead of being baked into ``MODELS``.
    """
    from app.platform.config.snapshot import get_config

    raw = get_config("models.disabled", [])
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    if not isinstance(raw, (list, tuple, set)):
        return frozenset()
    return frozenset(str(item).strip() for item in raw if str(item).strip())


def is_disabled(model_name: str) -> bool:
    return str(model_name or "").strip() in disabled_models()


def is_usable(spec: ModelSpec | None) -> bool:
    """Return whether *spec* may take part in routing right now."""
    return spec is not None and spec.enabled and not is_disabled(spec.model_name)


def get(model_name: str) -> ModelSpec | None:
    """Return the spec for *model_name*, or ``None`` if not registered."""
    return _BY_NAME.get(model_name)


def resolve(model_name: str) -> ModelSpec:
    """Return the spec for *model_name*; raise ``ValueError`` if unknown."""
    spec = _BY_NAME.get(model_name)
    if spec is None:
        raise ValueError(f"Unknown model: {model_name!r}")
    return spec


def list_enabled() -> list[ModelSpec]:
    """Return all enabled models in registration order."""
    disabled = disabled_models()
    return [m for m in MODELS if m.enabled and m.model_name not in disabled]


def list_by_capability(cap: Capability) -> list[ModelSpec]:
    """Return enabled models that include *cap* in their capability mask."""
    disabled = disabled_models()
    return [
        m
        for m in MODELS
        if m.enabled and m.model_name not in disabled and bool(m.capability & cap)
    ]


_ACCESS_BY_POOL: tuple[tuple[str, int], ...] = (
    ("basic", 0),
    ("super", 1),
    ("heavy", 2),
)

ACCESS_NOTES: dict[str, str] = {
    "free": "免费账号可用",
    "super": "需要 Super 订阅账号",
    "heavy": "需要 Heavy 订阅账号",
    "unavailable": "无本地网关或当前版本不支持",
}


def access_tier(spec: ModelSpec) -> str:
    """Return the lowest account tier that can actually serve *spec*.

    ``free`` means a basic-only account can route it. ``super``/``heavy`` mean
    the model needs a subscription pool, and ``unavailable`` means no local
    gateway exists (catalog-only).
    """
    if not spec.supported_in_api or not spec.enabled:
        return "unavailable"

    from app.control.account.quota_defaults import supports_mode

    candidates = spec.pool_candidates()
    mode_id = int(spec.mode_id)
    for pool_name, pool_id in _ACCESS_BY_POOL:
        if pool_id in candidates and supports_mode(pool_name, mode_id):
            return "free" if pool_name == "basic" else pool_name
    return "unavailable"


def access_note(spec: ModelSpec) -> str:
    return ACCESS_NOTES[access_tier(spec)]


__all__ = [
    "ACCESS_NOTES",
    "MODELS",
    "access_note",
    "access_tier",
    "disabled_models",
    "get",
    "is_disabled",
    "is_usable",
    "list_by_capability",
    "list_enabled",
    "resolve",
]
