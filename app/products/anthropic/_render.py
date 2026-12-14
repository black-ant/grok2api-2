"""SSE / message-response rendering shared by the Anthropic paths."""

import orjson



def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {orjson.dumps(data).decode()}\n\n"


def _finish_reason_to_stop_reason(finish_reason: str | None) -> str:
    mapping = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}
    return mapping.get(finish_reason or "stop", "end_turn")


def _build_message_response(
    msg_id:      str,
    model:       str,
    content:     list[dict],
    stop_reason: str,
    input_tokens:  int,
    output_tokens: int,
) -> dict:
    return {
        "id":            msg_id,
        "type":          "message",
        "role":          "assistant",
        "model":         model,
        "content":       content,
        "stop_reason":   stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens":  input_tokens,
            "output_tokens": output_tokens,
        },
    }



__all__ = ["_build_message_response", "_finish_reason_to_stop_reason", "_sse"]
