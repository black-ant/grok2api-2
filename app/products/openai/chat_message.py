"""OpenAI-message flattening for the reverse chat protocol."""

import re

from app.dataplane.reverse.protocol.tool_prompt import tool_calls_to_xml


_SOURCES_STRIP_RE = re.compile(
    r"(?:^|\r?\n\r?\n)## Sources\r?\n\[grok2api-sources\]: #\r?\n[\s\S]*$"
)


def _strip_generated_artifacts(text: str, *, strip_sources: bool = False) -> str:
    """Remove generated assistant artifacts before reusing conversation history."""
    if not text or not isinstance(text, str):
        return text
    if strip_sources:
        text = _SOURCES_STRIP_RE.sub("", text)
    return text.strip()


def _extract_message(messages: list[dict]) -> tuple[str, list[str]]:
    """Flatten OpenAI messages into a single prompt string + file attachments."""
    parts: list[str] = []
    files: list[str] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content") or ""
        tool_calls = msg.get("tool_calls")

        # ── role=tool: tool execution result ─────────────────────────────────
        if role == "tool":
            tool_call_id = msg.get("tool_call_id", "")
            label = (
                f"[tool result for {tool_call_id}]" if tool_call_id else "[tool result]"
            )
            text = content.strip() if isinstance(content, str) else ""
            if text:
                parts.append(f"{label}:\n{text}")
            continue

        # ── role=assistant with tool_calls: reconstruct as XML ────────────────
        if role == "assistant" and tool_calls:
            xml = tool_calls_to_xml(tool_calls)
            # Prepend any accompanying text content (rare but valid)
            text = content.strip() if isinstance(content, str) else ""
            if text:
                parts.append(f"[assistant]: {text}\n{xml}")
            else:
                parts.append(f"[assistant]:\n{xml}")
            continue

        # ── 剥离前轮 assistant 消息中 grok2api 注入的 Sources 段落 ────────────
        if role == "assistant" and isinstance(content, str):
            content = _strip_generated_artifacts(content, strip_sources=True)

        # ── normal content handling ───────────────────────────────────────────
        if isinstance(content, str):
            cleaned = _strip_generated_artifacts(content.strip())
            if cleaned:
                parts.append(f"[{role}]: {cleaned}")
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text") or ""
                    text = _strip_generated_artifacts(
                        text.strip(),
                        strip_sources=(role == "assistant"),
                    )
                    if text:
                        parts.append(f"[{role}]: {text}")
                elif btype == "image_url":
                    url = (block.get("image_url") or {}).get("url", "")
                    if url:
                        files.append(url)
                elif btype in ("input_audio", "file"):
                    inner = block.get(btype) or {}
                    data = inner.get("data") or inner.get("file_data", "")
                    if data:
                        files.append(data)

    return "\n\n".join(parts), files


__all__ = ["_extract_message", "_strip_generated_artifacts"]
