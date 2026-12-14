"""Request models and payload helpers for the admin token endpoints."""

import re
from typing import TYPE_CHECKING
import orjson
from fastapi.responses import Response
from pydantic import BaseModel, RootModel
from app.control.account.commands import (
    ListAccountsQuery,
)
from app.control.account.enums import AccountStatus



_TOKEN_TRANS = str.maketrans({
    "\u2010": "-", "\u2011": "-", "\u2012": "-",
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u00a0": " ", "\u2007": " ", "\u202f": " ",
    "\u200b": "", "\u200c": "", "\u200d": "", "\ufeff": "",
})
_STRIP_RE = re.compile(r"\s+")
if TYPE_CHECKING:
    from app.control.account.repository import AccountRepository


def _sanitize(value: str) -> str:
    tok = str(value or "").translate(_TOKEN_TRANS)
    tok = _STRIP_RE.sub("", tok)
    if tok.startswith("sso="):
        tok = tok[4:]
    return tok.encode("ascii", errors="ignore").decode("ascii")
def _mask(token: str) -> str:
    return f"{token[:8]}...{token[-8:]}" if len(token) > 20 else token
class ReplacePoolRequest(BaseModel):
    pool: str
    tokens: list[str]
    tags: list[str] = []
class TokenImportItem(BaseModel):
    token: str
    email: str | None = None
    tags: list[str] = []
class AddTokensRequest(BaseModel):
    tokens: list[str | TokenImportItem]
    pool: str = "basic"
    tags: list[str] = []
class EditTokenRequest(BaseModel):
    old_token: str
    token: str
    pool: str = "basic"
class ToggleTokenDisabledRequest(BaseModel):
    token: str
    disabled: bool
class ToggleTokensDisabledRequest(BaseModel):
    tokens: list[str]
    disabled: bool
class SaveTokensRequest(RootModel[dict[str, list[str | TokenImportItem]]]):
    """Bulk-save payload keyed by pool name."""
def _quota_brief(q: dict) -> dict:
    """Extract {auto, fast, expert, heavy, console} with only remaining/total from stored quota dict."""
    out = {}
    for mode in ("auto", "fast", "expert", "heavy", "console"):
        v = q.get(mode)
        if isinstance(v, dict):
            out[mode] = {
                "remaining": int(v.get("remaining", 0) or 0),
                "total": int(v.get("total", 0) or 0),
            }
    return out
def _serialize_record(r) -> dict:
    return {
        "token":       r.token,
        "email":       (r.ext or {}).get("email") or "",
        "pool":        r.pool or "basic",
        "status":      r.status,
        "created_at":  r.created_at,
        "quota":       _quota_brief(r.quota) if isinstance(r.quota, dict) else {},
        "use_count":   r.usage_use_count or 0,
        "fail_count":  r.usage_fail_count or 0,
        "last_used_at": r.last_use_at,
        "tags":        r.tags or [],
    }
def _json(data) -> Response:
    """orjson fast-path response."""
    return Response(content=orjson.dumps(data), media_type="application/json")
def _sanitize_email(value: str | None) -> str:
    return str(value or "").strip()
def _parse_token_import_item(item: str | TokenImportItem | dict) -> tuple[str, str, list[str]]:
    if isinstance(item, str):
        token_part, sep, email_part = item.partition("|")
        return _sanitize(token_part), _sanitize_email(email_part) if sep else "", []

    td = item.model_dump() if isinstance(item, TokenImportItem) else dict(item or {})
    token_val = str(td.get("token", ""))
    token_part, sep, email_part = token_val.partition("|")
    email_val = td.get("email")
    if sep and not email_val:
        email_val = email_part
    tags = td.get("tags") or []
    return _sanitize(token_part), _sanitize_email(email_val), tags if isinstance(tags, list) else []
def _account_ext(email: str) -> dict:
    return {"email": email} if email else {}
async def _list_all_records(repo: "AccountRepository") -> list:
    items: list = []
    page_num = 1
    while True:
        page = await repo.list_accounts(ListAccountsQuery(page=page_num, page_size=2000))
        items.extend(page.items)
        if page_num >= page.total_pages or not page.items:
            break
        page_num += 1
    return items
async def _list_token_payloads(repo: "AccountRepository") -> list[dict]:
    fast_list = getattr(repo, "list_token_payloads", None)
    if callable(fast_list):
        return await fast_list()
    return [_serialize_record(r) for r in await _list_all_records(repo)]
async def _list_invalid_tokens(repo: "AccountRepository") -> list[str]:
    fast_list = getattr(repo, "list_invalid_tokens", None)
    if callable(fast_list):
        return await fast_list()
    return [
        item["token"]
        for item in await _list_token_payloads(repo)
        if item.get("status") not in (
            AccountStatus.ACTIVE.value,
            AccountStatus.COOLING.value,
            AccountStatus.DISABLED.value,
        )
    ]
