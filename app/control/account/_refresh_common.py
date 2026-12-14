"""Shared result type, constants and helpers for the refresh service."""

from dataclasses import dataclass

from .models import AccountRecord, QuotaWindow
from .quota_defaults import (
    IMAGE_EDIT_MODE_ID,
    IMAGE_PRO_MODE_ID,
    IMAGE_QUOTA_EXT_KEY,
    IMAGE_VIDEO_720P_MODE_ID,
    IMAGE_VIDEO_MODE_ID,
    infer_pool,
)



@dataclass
class RefreshResult:
    checked: int = 0
    refreshed: int = 0
    recovered: int = 0
    expired: int = 0
    disabled: int = 0
    rate_limited: int = 0
    failed: int = 0

    def merge(self, other: "RefreshResult") -> None:
        self.checked += other.checked
        self.refreshed += other.refreshed
        self.recovered += other.recovered
        self.expired += other.expired
        self.disabled += other.disabled
        self.rate_limited += other.rate_limited
        self.failed += other.failed


_MODE_KEYS = {
    0: "quota_auto",
    1: "quota_fast",
    2: "quota_expert",
    3: "quota_heavy",
    4: "quota_grok_4_3",
    5: "quota_console",  # console.x.ai 独立配额
}


_IMAGE_EXT_MODE_KEYS = {
    IMAGE_PRO_MODE_ID: 'image_pro',
    IMAGE_EDIT_MODE_ID: 'image_edit',
    IMAGE_VIDEO_MODE_ID: 'video',
    IMAGE_VIDEO_720P_MODE_ID: 'video_720p',
}


def _image_quota_ext_patch(record: AccountRecord, windows: dict[int, QuotaWindow]) -> dict:
    group = dict((record.ext or {}).get(IMAGE_QUOTA_EXT_KEY) or {})
    changed = False
    for mode_id, mode_key in _IMAGE_EXT_MODE_KEYS.items():
        window = windows.get(mode_id)
        if window is None:
            continue
        group[mode_key] = window.to_dict()
        changed = True
    return {IMAGE_QUOTA_EXT_KEY: group} if changed else {}


def _infer_pool_from_live_windows(windows: dict[int, QuotaWindow]) -> str | None:
    """Infer pool only from quota totals that identify an entitlement tier."""
    auto_win = windows.get(0)
    if auto_win is not None:
        inferred = infer_pool(windows)  # type: ignore[arg-type]
        if inferred != "basic" or auto_win.total == 20:
            return inferred

    for mode_id in (2, 4):
        win = windows.get(mode_id)
        if win is None:
            continue
        if win.total == 150:
            return "heavy"
        if win.total == 50:
            return "super"
    return None
