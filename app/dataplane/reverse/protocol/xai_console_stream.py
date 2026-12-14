"""Console Responses SSE adapter and completion guards."""

from typing import Any
import orjson
from app.platform.errors import (
    UpstreamError,
    UpstreamResponseEmptyError,
    UpstreamStreamIncompleteError,
)



_LIFECYCLE_OUTPUT_ITEM_TYPES = frozenset({"message"})
_LIFECYCLE_CONTENT_PART_TYPES = frozenset({"output_text"})
class ConsoleStreamAdapter:
    """Parse console.x.ai SSE events and yield text tokens.

    文本事件直接转发；工具、推理和媒体事件只记录为上游活动，避免
    后续把“没有文本”误判成“没有响应”。
    """

    __slots__ = (
        "text_buf",
        "usage",
        "_done",
        "_terminal_seen",
        "_output_item_types",
        "_non_text_event_types",
    )

    def __init__(self) -> None:
        self.text_buf: list[str] = []
        self.usage: dict[str, Any] | None = None
        self._done = False
        self._terminal_seen = False
        self._output_item_types: set[str] = set()
        self._non_text_event_types: set[str] = set()

    def feed(self, event_type: str, data: str) -> list[str]:
        """解析一个 SSE 事件，返回文本 token 列表（通常 0 或 1 个）。"""
        if self._done:
            return []

        try:
            obj = orjson.loads(data)
        except (orjson.JSONDecodeError, ValueError):
            return []

        if event_type == "response.output_text.delta":
            delta = obj.get("delta", "")
            if delta:
                self.text_buf.append(delta)
                return [delta]

        elif event_type in {
            "response.output_item.added",
            "response.output_item.done",
        }:
            item = obj.get("item")
            if isinstance(item, dict):
                item_type = str(item.get("type") or "").strip()
                if item_type and item_type not in _LIFECYCLE_OUTPUT_ITEM_TYPES:
                    self._output_item_types.add(item_type)

        elif event_type in {
            "response.content_part.added",
            "response.content_part.done",
        }:
            part = obj.get("part")
            if isinstance(part, dict):
                part_type = str(part.get("type") or "").strip()
                if part_type and part_type not in _LIFECYCLE_CONTENT_PART_TYPES:
                    self._output_item_types.add(part_type)

        elif event_type.startswith("response.reasoning") or event_type.startswith(
            (
                "response.function_call",
                "response.custom_tool_call",
                "response.file_search_call",
                "response.web_search_call",
                "response.x_search_call",
                "response.image_generation_call",
                "response.code_interpreter_call",
                "response.computer_call",
                "response.output_audio",
                "response.refusal",
                "response.shell_call",
                "response.mcp_",
            )
        ):
            self._non_text_event_types.add(event_type)

        elif event_type == "response.completed":
            resp = obj.get("response", {})
            self.usage = resp.get("usage")
            self._done = True
            self._terminal_seen = True

        elif event_type in {
            "response.incomplete",
            "response.failed",
        }:
            # Both are protocol terminals; whether they carry usable output is
            # decided by the empty-response guard, not by truncation detection.
            self._terminal_seen = True
            self._done = True

        elif event_type == "error":
            msg = obj.get("message") or str(obj)
            raise UpstreamError(f"Console API error: {msg}", status=502)

        return []

    @property
    def full_text(self) -> str:
        return "".join(self.text_buf)

    @property
    def output_item_types(self) -> frozenset[str]:
        return frozenset(self._output_item_types)

    @property
    def has_non_text_output(self) -> bool:
        return bool(self._output_item_types or self._non_text_event_types)

    @property
    def is_empty_response(self) -> bool:
        return not self.full_text and not self.has_non_text_output

    @property
    def terminal_seen(self) -> bool:
        """Whether the upstream sent a terminal event (completed/incomplete/failed)."""
        return self._terminal_seen
def raise_if_empty_console_response(adapter: ConsoleStreamAdapter) -> None:
    if adapter.is_empty_response:
        raise UpstreamResponseEmptyError()
def raise_if_incomplete_console_response(adapter: ConsoleStreamAdapter) -> None:
    """Reject a stream that produced output but never reached a terminal event."""
    if adapter.terminal_seen or adapter.is_empty_response:
        return
    raise UpstreamStreamIncompleteError("console")
def classify_console_line(line: str) -> tuple[str, str]:
    """Parse a raw SSE line into (event_type, data).

    console.x.ai 使用标准 SSE 格式:
        event: response.output_text.delta
        data: {...}
    """
    line = line.strip()
    if not line:
        return "skip", ""
    if line.startswith("event:"):
        return "event", line[6:].strip()
    if line.startswith("data:"):
        data = line[5:].strip()
        if data == "[DONE]":
            return "done", ""
        return "data", data
    return "skip", ""
