"""OpenAI Responses API handler (/v1/responses).

Unsupported request fields are silently discarded.
Streaming emits standard Responses API SSE events.
"""

from typing import Any, AsyncGenerator

from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError
from app.control.model.registry import resolve as resolve_model
from app.products._account_selection import selection_max_retries
from .responses_once import once_response
from .responses_stream import stream_events
from app.products._routing import RoutingSession

from app.products._chat_shared import (
    _configured_retry_codes,
    _set_request_log_routing,
)
from .chat_message import _extract_message
from ._format import (
    make_resp_id,
)
from app.dataplane.reverse.protocol.tool_prompt import (
    build_tool_system_prompt, extract_tool_names, inject_into_message,
)


# ---------------------------------------------------------------------------
# Tool format normalisation
# ---------------------------------------------------------------------------

def _to_chat_tools(tools: list[dict]) -> list[dict]:
    """Normalise Responses API tool format → Chat Completions format.

    Responses API:  {type, name, description, parameters}       (flat)
    Chat Completions: {type, function: {name, description, parameters}}

    Already-wrapped tools are passed through unchanged so this is safe to
    call regardless of which format the caller used.
    """
    normalised = []
    for tool in tools:
        if tool.get("type") == "function" and "function" not in tool and "name" in tool:
            normalised.append({
                "type": "function",
                "function": {
                    "name":        tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters":  tool.get("parameters"),
                },
            })
        else:
            normalised.append(tool)
    return normalised


# ---------------------------------------------------------------------------
# Tool call helpers (Responses API format)
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Input normalisation
# ---------------------------------------------------------------------------

def _parse_input(input_val: str | list) -> list[dict]:
    """Convert Responses API input to our internal messages list.

    Handles message, function_call, and function_call_output item types.
    function_call → assistant message with tool_calls
    function_call_output → tool result message
    """
    if isinstance(input_val, str):
        return [{"role": "user", "content": input_val}]

    messages: list[dict] = []
    for item in input_val:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "message" if "role" in item else None)

        if item_type == "function_call":
            # Reconstruct as assistant message with tool_calls (Chat Completions format)
            call_id = item.get("call_id", "")
            name    = item.get("name", "")
            args    = item.get("arguments", "{}")
            messages.append({
                "role":    "assistant",
                "content": None,
                "tool_calls": [{
                    "id":   call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }],
            })
            continue

        if item_type == "function_call_output":
            # Reconstruct as tool result message
            call_id = item.get("call_id", "")
            output  = item.get("output", "")
            messages.append({
                "role":         "tool",
                "tool_call_id": call_id,
                "content":      output,
            })
            continue

        if item_type != "message":
            continue  # skip reasoning items, etc.

        role    = item.get("role", "user")
        content = item.get("content", "")

        if isinstance(content, list):
            normalized: list[dict] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type", "")
                if ptype in ("input_text", "output_text"):
                    normalized.append({"type": "text", "text": part.get("text", "")})
                elif ptype == "image":
                    src = part.get("image_url") or part.get("source") or {}
                    url = src.get("url", "")
                    if url:
                        normalized.append({"type": "image_url", "image_url": {"url": url}})
                elif ptype == "input_image":
                    src = part.get("image_url") or part.get("source") or {}
                    if isinstance(src, dict):
                        url = src.get("url", "")
                    else:
                        url = str(src or "")
                    if url:
                        normalized.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    normalized.append(part)
            content = normalized

        messages.append({"role": role, "content": content})
    return messages


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------

async def create(
    *,
    model:        str,
    input_val:    str | list,
    instructions: str | None,
    stream:       bool,
    emit_think:   bool,
    temperature:  float,
    top_p:        float,
    reasoning_effort: str | None = None,
    tools:        list[dict] | None = None,
    tool_choice:  Any = None,
    request_log_routing: dict[str, Any] | None = None,
) -> dict | AsyncGenerator[str, None]:

    cfg     = get_config()
    spec    = resolve_model(model)
    _set_request_log_routing(request_log_routing, model=model)

    messages: list[dict] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})
    messages.extend(_parse_input(input_val))

    message, files = _extract_message(messages)
    if not message.strip():
        raise UpstreamError("Empty message after extraction", status=400)

    # Tool prompt injection — only modify the message text, never the Grok payload
    # Normalise to Chat Completions format first (Responses API uses a flat structure)
    tool_names: list[str] = []
    if tools:
        chat_tools = _to_chat_tools(tools)
        tool_names = extract_tool_names(chat_tools)
        tool_prompt = build_tool_system_prompt(chat_tools, tool_choice)
        message = inject_into_message(message, tool_prompt)
        logger.info("responses tool injection: tool_names={} choice={}", tool_names, tool_choice)

    from app.dataplane.account import _directory as _acct_dir
    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")
    directory = _acct_dir

    max_retries  = selection_max_retries()
    retry_codes  = _configured_retry_codes(cfg)
    response_id  = make_resp_id("resp")
    reasoning_id = make_resp_id("rs")
    message_id   = make_resp_id("msg")
    timeout_s    = cfg.get_float("chat.timeout", 120.0)

    # -------------------------------------------------------------------------
    # Console 模型路由 — 走 console.x.ai/v1/responses，输出转为 Responses API 格式
    # -------------------------------------------------------------------------
    if spec.is_console_chat():
        from .console_responses import create as console_responses_create
        return await console_responses_create(
            model=model,
            messages=messages,
            stream=stream,
            emit_think=emit_think,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            top_p=top_p,
            response_id=response_id,
            reasoning_id=reasoning_id,
            message_id=message_id,
            request_log_routing=request_log_routing,
        )

    route_session = RoutingSession.from_model(model, routing=request_log_routing)

    # -------------------------------------------------------------------------
    # Streaming (grok.com path)
    # -------------------------------------------------------------------------

    common = dict(
        model=model,
        spec=spec,
        message=message,
        files=files,
        tool_names=tool_names,
        directory=directory,
        max_retries=max_retries,
        retry_codes=retry_codes,
        response_id=response_id,
        reasoning_id=reasoning_id,
        message_id=message_id,
        timeout_s=timeout_s,
        request_log_routing=request_log_routing,
        route_session=route_session,
        emit_think=emit_think,
    )
    if stream:
        return stream_events(**common)

    return await once_response(**common)


__all__ = ["create"]
