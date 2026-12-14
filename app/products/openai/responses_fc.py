"""Function-call output items and their SSE events for /v1/responses."""

from ._format import format_sse, make_resp_id


def _build_fc_items(calls: list) -> list[dict]:
    """Allocate stable IDs and build function_call output items for response.completed."""
    return [
        {
            "id":        make_resp_id("fc"),
            "type":      "function_call",
            "call_id":   tc.call_id,
            "name":      tc.name,
            "arguments": tc.arguments,
            "status":    "completed",
        }
        for tc in calls
    ]


async def _emit_fc_events(items: list[dict], base_idx: int):
    """Async generator — yields SSE events for pre-built function_call items.

    Using pre-built items ensures the IDs in the streaming events match those
    in the final response.completed payload.
    """
    for i, item in enumerate(items):
        out_idx    = base_idx + i
        fc_item_id = item["id"]
        yield format_sse("response.output_item.added", {
            "type":         "response.output_item.added",
            "output_index": out_idx,
            "item": {
                "id":        fc_item_id,
                "type":      "function_call",
                "call_id":   item["call_id"],
                "name":      item["name"],
                "arguments": "",
                "status":    "in_progress",
            },
        })
        yield format_sse("response.function_call_arguments.delta", {
            "type":         "response.function_call_arguments.delta",
            "item_id":      fc_item_id,
            "output_index": out_idx,
            "delta":        item["arguments"],
        })
        yield format_sse("response.function_call_arguments.done", {
            "type":         "response.function_call_arguments.done",
            "item_id":      fc_item_id,
            "output_index": out_idx,
            "arguments":    item["arguments"],
        })
        yield format_sse("response.output_item.done", {
            "type":         "response.output_item.done",
            "output_index": out_idx,
            "item":         item,
        })


__all__ = ["_build_fc_items", "_emit_fc_events"]
