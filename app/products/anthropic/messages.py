"""Anthropic Messages API handler (/v1/messages).

Adapts Anthropic SDK requests to the internal Grok reverse-proxy pipeline,
then converts the response back to Anthropic Messages API format.

Reuses the same _stream_chat / StreamAdapter / ToolSieve machinery as
responses.py — only the input/output format conversion differs.
"""

import os
import time
from typing import Any, AsyncGenerator

import orjson

from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError
from app.control.model.registry import resolve as resolve_model
from app.dataplane.reverse.protocol.tool_prompt import (
    build_tool_system_prompt, extract_tool_names, inject_into_message,
)

from app.products._chat_shared import (
    _configured_retry_codes,
)
from app.products.openai.chat_message import _extract_message
from app.products._account_selection import selection_max_retries
from .messages_once import once_message
from .messages_stream import stream_messages


# ---------------------------------------------------------------------------
# ID helpers
# ---------------------------------------------------------------------------

def _make_msg_id() -> str:
    return f"msg_{int(time.time() * 1000)}{os.urandom(4).hex()}"


def _make_tool_id() -> str:
    return f"toolu_{int(time.time() * 1000)}{os.urandom(3).hex()}"


# ---------------------------------------------------------------------------
# SSE encoding (Anthropic event format)
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Request conversion: Anthropic → internal format
# ---------------------------------------------------------------------------

def _anthropic_content_to_internal(content: Any, role: str) -> list[dict]:
    """Convert Anthropic content (string or block list) to internal message list.

    Returns a list of internal messages (may be multiple when tool_result
    blocks need to become separate tool-role messages).
    """
    if isinstance(content, str):
        return [{"role": role, "content": content}]

    if not isinstance(content, list):
        return []

    # Check if content contains tool_use blocks (assistant calling tools)
    has_tool_use = any(
        isinstance(b, dict) and b.get("type") == "tool_use"
        for b in content
    )

    # Check if content contains tool_result blocks (user returning results)
    tool_result_blocks = [
        b for b in content
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]

    if tool_result_blocks:
        # Each tool_result → a separate tool-role message
        messages = []
        for block in tool_result_blocks:
            result_content = block.get("content", "")
            if isinstance(result_content, list):
                # array of text blocks → join
                result_content = "\n".join(
                    b.get("text", "") for b in result_content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            messages.append({
                "role":         "tool",
                "tool_call_id": block.get("tool_use_id", ""),
                "content":      result_content or "",
            })
        return messages

    if has_tool_use:
        # Build assistant message with tool_calls
        text_parts: list[str] = []
        tool_calls: list[dict] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                tool_calls.append({
                    "id":   block.get("id", _make_tool_id()),
                    "type": "function",
                    "function": {
                        "name":      block.get("name", ""),
                        "arguments": orjson.dumps(block.get("input") or {}).decode(),
                    },
                })
        msg: dict = {
            "role":       "assistant",
            "content":    " ".join(text_parts) if text_parts else None,
            "tool_calls": tool_calls,
        }
        return [msg]

    # Normal content: text + image + document blocks
    normalized: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = (block.get("text") or "").strip()
            if text:
                normalized.append({"type": "text", "text": text})
        elif btype == "image":
            source = block.get("source") or {}
            src_type = source.get("type", "")
            if src_type == "base64":
                media = source.get("media_type", "image/jpeg")
                data  = source.get("data", "")
                normalized.append({
                    "type":      "image_url",
                    "image_url": {"url": f"data:{media};base64,{data}"},
                })
            elif src_type == "url":
                normalized.append({
                    "type":      "image_url",
                    "image_url": {"url": source.get("url", "")},
                })
        elif btype == "document":
            source = block.get("source") or {}
            src_type = source.get("type", "")
            if src_type == "base64":
                media = source.get("media_type", "application/pdf")
                data  = source.get("data", "")
                normalized.append({
                    "type": "file",
                    "file": {"data": f"data:{media};base64,{data}"},
                })

    if not normalized:
        return []
    return [{"role": role, "content": normalized}]


def _parse_anthropic_messages(
    messages: list[dict],
    system:   str | list | None,
) -> list[dict]:
    """Convert Anthropic messages + system prompt to internal format."""
    internal: list[dict] = []

    # System prompt
    if system:
        if isinstance(system, str):
            system_text = system
        elif isinstance(system, list):
            system_text = "\n".join(
                b.get("text", "") for b in system
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            system_text = str(system)
        if system_text.strip():
            internal.append({"role": "system", "content": system_text})

    for msg in messages:
        role    = msg.get("role", "user")
        content = msg.get("content", "")
        internal.extend(_anthropic_content_to_internal(content, role))

    return internal


def _convert_tools(tools: list[dict]) -> list[dict]:
    """Convert Anthropic tool definitions to internal Chat Completions format.

    Anthropic:  {name, description, input_schema}
    Internal:   {type:"function", function:{name, description, parameters}}
    """
    result = []
    for tool in tools:
        result.append({
            "type": "function",
            "function": {
                "name":        tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters":  tool.get("input_schema"),
            },
        })
    return result


def _convert_tool_choice(tool_choice: Any) -> Any:
    """Map Anthropic tool_choice → internal format."""
    if tool_choice is None:
        return "auto"
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict):
        tc_type = tool_choice.get("type", "auto")
        if tc_type == "auto":
            return "auto"
        if tc_type == "any":
            return "required"
        if tc_type == "tool":
            return {"type": "function", "function": {"name": tool_choice.get("name", "")}}
    return "auto"


# ---------------------------------------------------------------------------
# Response format helpers
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------

async def create(
    *,
    model:        str,
    messages:     list[dict],
    system:       str | list | None = None,
    stream:       bool,
    emit_think:   bool,
    temperature:  float,
    top_p:        float,
    tools:        list[dict] | None = None,
    tool_choice:  Any = None,
) -> dict | AsyncGenerator[str, None]:

    cfg     = get_config()
    spec    = resolve_model(model)

    # Build internal message list
    internal_messages = _parse_anthropic_messages(messages, system)
    internal_message, files = _extract_message(internal_messages)
    if not internal_message.strip():
        raise UpstreamError("Empty message after extraction", status=400)

    # Tool injection
    tool_names: list[str] = []
    internal_tool_choice: Any = None
    if tools:
        chat_tools       = _convert_tools(tools)
        tool_names       = extract_tool_names(chat_tools)
        internal_tool_choice = _convert_tool_choice(tool_choice)
        tool_prompt      = build_tool_system_prompt(chat_tools, internal_tool_choice)
        internal_message = inject_into_message(internal_message, tool_prompt)
        logger.info("messages tool injection: tool_names={} choice={}", tool_names, internal_tool_choice)

    from app.dataplane.account import _directory as _acct_dir
    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")
    directory = _acct_dir

    max_retries = selection_max_retries()
    retry_codes = _configured_retry_codes(cfg)
    timeout_s   = cfg.get_float("chat.timeout", 120.0)
    msg_id      = _make_msg_id()

    # -------------------------------------------------------------------------
    # Console 模型路由 — 走 console.x.ai，输出转为 Anthropic Messages 格式
    # -------------------------------------------------------------------------
    if spec.is_console_chat():
        from .console_messages import create as console_messages_create
        return await console_messages_create(
            model=model,
            messages=internal_messages,
            stream=stream,
            emit_think=emit_think,
            temperature=temperature,
            top_p=top_p,
            msg_id=msg_id,
        )

    # -------------------------------------------------------------------------
    # Streaming (grok.com path)
    # -------------------------------------------------------------------------
    common = dict(
        model=model,
        spec=spec,
        internal_message=internal_message,
        files=files,
        tool_names=tool_names,
        directory=directory,
        max_retries=max_retries,
        retry_codes=retry_codes,
        msg_id=msg_id,
        timeout_s=timeout_s,
        emit_think=emit_think,
    )
    if stream:
        return stream_messages(**common)

    return await once_message(cfg=cfg, **common)




__all__ = ["create"]
