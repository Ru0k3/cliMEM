"""Protocol translation: Anthropic Messages + OpenAI Responses <-> Chat Completions.

cliMEM's upstream hop speaks OpenAI Chat Completions only. This module lets
Claude Code (``POST /v1/messages``, Anthropic Messages API) and Codex
(``POST /v1/responses``, OpenAI Responses API) use the same proxy pipeline:
requests are translated to a Chat Completions body, the upstream reply
(streamed or not) is translated back. Pure functions + small stream state
machines; all I/O, caps, auth, fallback and memory live in ``proxy.py``.

Supported subset (anything else is dropped, never silently faked):

Anthropic Messages
  - ``system`` as string or text blocks (``cache_control`` ignored).
  - Message content blocks: ``text``, ``image`` (base64 -> data URI, url ->
    ``image_url``; the upstream model must support vision or it will error),
    ``tool_use``, ``tool_result`` (text content; ``is_error`` becomes an
    ``Error:`` prefix), plain-text ``document`` blocks.
  - ``tools`` (custom tools only), ``tool_choice`` auto/any/tool/none,
    ``disable_parallel_tool_use``, ``max_tokens``, ``temperature``,
    ``top_p``, ``stop_sequences``, ``stream``.
  - Replies: text + ``tool_use`` blocks, ``stop_reason`` mapping, usage.
    Streaming: message_start / content_block_* (text_delta,
    input_json_delta) / message_delta / message_stop, ``error`` events.
  - NOT supported: ``thinking``/``redacted_thinking`` blocks and the
    ``thinking`` request config (dropped; upstream reasoning is not
    surfaced), server tools (web_search etc., dropped), ``top_k``,
    citations, images inside ``tool_result``, ``count_tokens`` endpoint,
    prompt-cache accounting beyond reporting cached tokens if upstream
    reports them.

OpenAI Responses
  - ``input`` as string or items: ``message`` (input_text/output_text/
    input_image parts), ``function_call``, ``function_call_output``,
    ``custom_tool_call``/``custom_tool_call_output`` (custom tools are
    wrapped as a function with one string ``input`` argument and unwrapped
    on the way back; their input streams as one delta at item close
    because JSON argument fragments are not raw input).
  - ``instructions``, function/custom ``tools``, ``tool_choice``,
    ``max_output_tokens``, ``temperature``, ``top_p``,
    ``parallel_tool_calls``, ``text.format`` json_schema, ``stream``.
  - Replies: ``message`` / ``function_call`` / ``custom_tool_call`` output
    items, usage, ``status`` completed/incomplete. Streaming:
    response.created/in_progress, output_item.added/done,
    content_part.added/done, output_text.delta/done,
    function_call_arguments.delta/done, custom_tool_call_input.delta/done,
    response.completed/incomplete, ``error`` events.
  - NOT supported: ``previous_response_id`` (rejected with 400 -- cliMEM
    stores nothing, send full ``input``), ``store`` (ignored, response ids
    are not retrievable), reasoning items/config (dropped), built-in tools
    (web_search, file_search, code_interpreter, namespace/MCP tools --
    dropped), ``input_file`` parts, background mode, websockets.

Both: one upstream choice (``n`` > 1 is not requested), tool-call argument
JSON that does not parse is passed through raw for Responses and wrapped as
``{"_unparsed_arguments": ...}`` for Anthropic (whose ``input`` must be an
object). Usage is only as accurate as the upstream reports; streaming asks
upstream for ``stream_options.include_usage``.
"""

import json
import time
import uuid


class TranslateError(ValueError):
    """Client request cannot be translated; proxy maps this to HTTP 400."""


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def sse_event(name: str, obj: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _copy_number(src: dict, dst: dict, src_key: str, dst_key: str) -> None:
    if _is_number(src.get(src_key)):
        dst[dst_key] = src[src_key]


# ---------------------------------------------------------------- errors

_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error", 401: "authentication_error",
    403: "permission_error", 404: "not_found_error",
    413: "request_too_large", 429: "rate_limit_error",
    529: "overloaded_error",
}
_OPENAI_ERROR_TYPES = {
    400: "invalid_request_error", 401: "invalid_request_error",
    403: "invalid_request_error", 404: "invalid_request_error",
    413: "invalid_request_error", 429: "rate_limit_error",
}


def anthropic_error(status: int, message: str) -> dict:
    return {"type": "error", "error": {
        "type": _ANTHROPIC_ERROR_TYPES.get(status, "api_error"),
        "message": message,
    }}


def openai_error(status: int, message: str) -> dict:
    kind = _OPENAI_ERROR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")
    return {"error": {"message": message, "type": kind, "param": None, "code": None}}


def extract_error_message(payload: bytes) -> str | None:
    """Best-effort message from an upstream error body, either shape."""
    try:
        obj = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    error = obj.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    if isinstance(error, str):
        return error
    if isinstance(obj.get("message"), str):
        return obj["message"]
    if isinstance(obj.get("detail"), str):
        return obj["detail"]
    return None


# ------------------------------------------------------- shared chat bits

def _text_of_content(content) -> str:
    """Plain text from a chat message content (string or parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("text", "output_text", "refusal"):
                text = part.get("text") or part.get("refusal")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _tool_calls_of(message: dict) -> list[dict]:
    """Normalized [{id, name, arguments(str)}] from a chat message."""
    calls = []
    raw = message.get("tool_calls")
    if isinstance(raw, list):
        for call in raw:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            args = fn.get("arguments")
            calls.append({
                "id": call.get("id") if isinstance(call.get("id"), str) and call["id"] else _id("call"),
                "name": fn.get("name") if isinstance(fn.get("name"), str) else "",
                "arguments": args if isinstance(args, str) else json.dumps(args or {}),
            })
    legacy = message.get("function_call")
    if isinstance(legacy, dict) and not calls:
        args = legacy.get("arguments")
        calls.append({
            "id": _id("call"),
            "name": legacy.get("name") if isinstance(legacy.get("name"), str) else "",
            "arguments": args if isinstance(args, str) else json.dumps(args or {}),
        })
    return calls


def _usage_of(obj: dict) -> dict:
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0))
    completion = usage.get("completion_tokens", usage.get("output_tokens", 0))
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    return {
        "input": prompt if isinstance(prompt, int) else 0,
        "output": completion if isinstance(completion, int) else 0,
        "cached": cached if isinstance(cached, int) else 0,
    }


def _choice(obj: dict) -> tuple[dict, str | None]:
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise TranslateError("upstream response has no choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        message = choices[0].get("delta") if isinstance(choices[0].get("delta"), dict) else {}
    finish = choices[0].get("finish_reason")
    return message, finish if isinstance(finish, str) else None


# --------------------------------------------------- Anthropic -> chat

def _anthropic_blocks_text(blocks) -> str:
    if isinstance(blocks, str):
        return blocks
    if isinstance(blocks, list):
        return "\n\n".join(
            b["text"] for b in blocks
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return ""


def _anthropic_image_part(block: dict) -> dict | None:
    source = block.get("source")
    if not isinstance(source, dict):
        return None
    if source.get("type") == "base64" and isinstance(source.get("data"), str):
        media = source.get("media_type") if isinstance(source.get("media_type"), str) else "image/png"
        return {"type": "image_url",
                "image_url": {"url": f"data:{media};base64,{source['data']}"}}
    if source.get("type") == "url" and isinstance(source.get("url"), str):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def _anthropic_message(message: dict) -> list[dict]:
    role = message.get("role")
    if role not in ("user", "assistant", "system"):
        raise TranslateError(f"unsupported message role: {role!r}")
    content = message.get("content")
    if isinstance(content, str) or content is None:
        return [{"role": role, "content": content or ""}]
    if not isinstance(content, list):
        raise TranslateError("message content must be a string or a list of blocks")

    text_parts, image_parts, tool_calls, tool_results = [], [], [], []
    for block in content:
        if not isinstance(block, dict):
            raise TranslateError("content blocks must be objects")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif kind == "image":
            part = _anthropic_image_part(block)
            if part:
                image_parts.append(part)
        elif kind == "document":
            source = block.get("source")
            if isinstance(source, dict) and source.get("type") == "text" \
                    and isinstance(source.get("data"), str):
                text_parts.append(source["data"])
            # Other document sources (PDF/base64) have no chat equivalent.
        elif kind == "tool_use":
            tool_calls.append({
                "id": block.get("id") if isinstance(block.get("id"), str) and block["id"] else _id("toolu"),
                "type": "function",
                "function": {
                    "name": block.get("name") if isinstance(block.get("name"), str) else "",
                    "arguments": json.dumps(block.get("input") or {}),
                },
            })
        elif kind == "tool_result":
            inner = block.get("content")
            text = inner if isinstance(inner, str) else _anthropic_blocks_text(inner)
            if block.get("is_error"):
                text = f"Error: {text}" if text else "Error"
            tool_results.append({
                "role": "tool",
                "tool_call_id": block.get("tool_use_id") if isinstance(block.get("tool_use_id"), str) else "",
                "content": text,
            })
        # thinking/redacted_thinking/server blocks: dropped (see docstring).

    out = list(tool_results)  # tool replies must precede any new user text
    if tool_calls or text_parts or image_parts or not tool_results:
        if image_parts:
            parts = [{"type": "text", "text": t} for t in text_parts] + image_parts
            msg_content: object = parts
        else:
            msg_content = "".join(text_parts)
        msg = {"role": role, "content": msg_content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        out.append(msg)
    return out


def anthropic_to_chat(body: dict) -> tuple[dict, str]:
    model = body.get("model") or "proxy"
    if not isinstance(model, str):
        raise TranslateError("model must be a string")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise TranslateError("messages must be a non-empty list")
    if not all(isinstance(m, dict) for m in messages):
        raise TranslateError("messages must be a list of objects")

    chat_messages = []
    system = _anthropic_blocks_text(body.get("system"))
    if system:
        chat_messages.append({"role": "system", "content": system})
    for message in messages:
        chat_messages.extend(_anthropic_message(message))

    chat: dict = {"model": model, "messages": chat_messages,
                  "stream": bool(body.get("stream", False))}
    _copy_number(body, chat, "max_tokens", "max_tokens")
    _copy_number(body, chat, "temperature", "temperature")
    _copy_number(body, chat, "top_p", "top_p")
    stops = body.get("stop_sequences")
    if isinstance(stops, list) and stops and all(isinstance(s, str) for s in stops):
        chat["stop"] = stops

    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise TranslateError("tools must be a list")
        chat_tools = []
        for tool in tools:
            if not isinstance(tool, dict):
                raise TranslateError("tools must be a list of objects")
            if tool.get("type") not in (None, "custom"):
                continue  # server tools have no chat equivalent
            if not isinstance(tool.get("name"), str) or not tool["name"]:
                raise TranslateError("each tool needs a name")
            chat_tools.append({"type": "function", "function": {
                "name": tool["name"],
                "description": tool.get("description") if isinstance(tool.get("description"), str) else "",
                "parameters": tool.get("input_schema") if isinstance(tool.get("input_schema"), dict)
                else {"type": "object", "properties": {}},
            }})
        if chat_tools:
            chat["tools"] = chat_tools

    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind == "auto":
            chat["tool_choice"] = "auto"
        elif kind == "any":
            chat["tool_choice"] = "required"
        elif kind == "none":
            chat["tool_choice"] = "none"
        elif kind == "tool" and isinstance(choice.get("name"), str):
            chat["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
        if choice.get("disable_parallel_tool_use"):
            chat["parallel_tool_calls"] = False
    return chat, model


# --------------------------------------------------- chat -> Anthropic

_STOP_REASONS = {
    "stop": "end_turn", "tool_calls": "tool_use", "function_call": "tool_use",
    "length": "max_tokens", "content_filter": "refusal",
}


def _anthropic_stop_reason(finish: str | None, has_tools: bool) -> str:
    if has_tools and finish in (None, "stop"):
        return "tool_use"
    return _STOP_REASONS.get(finish or "", "end_turn")


def _tool_input(arguments: str) -> dict:
    try:
        parsed = json.loads(arguments) if arguments.strip() else {}
    except ValueError:
        return {"_unparsed_arguments": arguments}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def chat_to_anthropic(obj: dict, model: str) -> dict:
    message, finish = _choice(obj)
    calls = _tool_calls_of(message)
    content = []
    text = _text_of_content(message.get("content"))
    if text:
        content.append({"type": "text", "text": text})
    for call in calls:
        content.append({"type": "tool_use", "id": call["id"], "name": call["name"],
                        "input": _tool_input(call["arguments"])})
    if not content:
        content.append({"type": "text", "text": ""})
    usage = _usage_of(obj)
    return {
        "id": _id("msg"), "type": "message", "role": "assistant", "model": model,
        "content": content,
        "stop_reason": _anthropic_stop_reason(finish, bool(calls)),
        "stop_sequence": None,
        "usage": {"input_tokens": usage["input"], "output_tokens": usage["output"],
                  "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": usage["cached"]},
    }


# --------------------------------------------------- Responses -> chat

def _responses_content(content) -> object:
    """Responses message content -> chat content (string or parts)."""
    if isinstance(content, str) or content is None:
        return content or ""
    if not isinstance(content, list):
        raise TranslateError("message content must be a string or a list of parts")
    texts, parts = [], []
    for part in content:
        if not isinstance(part, dict):
            raise TranslateError("content parts must be objects")
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text") and isinstance(part.get("text"), str):
            texts.append(part["text"])
            parts.append({"type": "text", "text": part["text"]})
        elif kind == "refusal" and isinstance(part.get("refusal"), str):
            texts.append(part["refusal"])
            parts.append({"type": "text", "text": part["refusal"]})
        elif kind == "input_image" and isinstance(part.get("image_url"), str):
            parts.append({"type": "image_url", "image_url": {"url": part["image_url"]}})
        # input_file and friends: dropped (see docstring).
    if any(p["type"] == "image_url" for p in parts):
        return parts
    return "".join(texts)


def responses_to_chat(body: dict) -> tuple[dict, str, set]:
    model = body.get("model") or "proxy"
    if not isinstance(model, str):
        raise TranslateError("model must be a string")
    if body.get("previous_response_id"):
        raise TranslateError(
            "previous_response_id is not supported; send the full input history")

    messages: list[dict] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        if raw_input:
            messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        pending_calls: list[dict] = []

        def flush_calls():
            if pending_calls:
                messages.append({"role": "assistant", "content": "",
                                 "tool_calls": list(pending_calls)})
                pending_calls.clear()

        for item in raw_input:
            if not isinstance(item, dict):
                raise TranslateError("input items must be objects")
            kind = item.get("type", "message")
            if kind == "message":
                flush_calls()
                role = item.get("role", "user")
                if role not in ("user", "assistant", "system", "developer"):
                    raise TranslateError(f"unsupported message role: {role!r}")
                messages.append({
                    "role": "system" if role == "developer" else role,
                    "content": _responses_content(item.get("content")),
                })
            elif kind in ("function_call", "custom_tool_call"):
                if kind == "function_call":
                    args = item.get("arguments")
                    arguments = args if isinstance(args, str) else json.dumps(args or {})
                else:
                    arguments = json.dumps({"input": item.get("input") or ""})
                pending_calls.append({
                    "id": item.get("call_id") or item.get("id") or _id("call"),
                    "type": "function",
                    "function": {
                        "name": item.get("name") if isinstance(item.get("name"), str) else "",
                        "arguments": arguments,
                    },
                })
            elif kind in ("function_call_output", "custom_tool_call_output"):
                flush_calls()
                output = item.get("output")
                text = output if isinstance(output, str) else _text_of_content(
                    [{"type": "text", "text": p.get("text")}
                     for p in output if isinstance(p, dict)] if isinstance(output, list) else [])
                messages.append({"role": "tool",
                                 "tool_call_id": item.get("call_id") or "",
                                 "content": text})
            # reasoning / item_reference / built-in tool items: dropped.
        flush_calls()
    elif raw_input is not None:
        raise TranslateError("input must be a string or a list of items")
    if not messages:
        raise TranslateError("input must contain at least one message")

    chat: dict = {"model": model, "messages": messages,
                  "stream": bool(body.get("stream", False))}
    _copy_number(body, chat, "max_output_tokens", "max_tokens")
    _copy_number(body, chat, "temperature", "temperature")
    _copy_number(body, chat, "top_p", "top_p")
    if isinstance(body.get("parallel_tool_calls"), bool):
        chat["parallel_tool_calls"] = body["parallel_tool_calls"]

    text_cfg = body.get("text")
    fmt = text_cfg.get("format") if isinstance(text_cfg, dict) else None
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        chat["response_format"] = {"type": "json_schema", "json_schema": {
            "name": fmt.get("name") or "response",
            "schema": fmt.get("schema") or {},
            "strict": bool(fmt.get("strict", False)),
        }}
    elif isinstance(fmt, dict) and fmt.get("type") == "json_object":
        chat["response_format"] = {"type": "json_object"}

    custom_tools: set = set()
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise TranslateError("tools must be a list")
        chat_tools = []
        for tool in tools:
            if not isinstance(tool, dict):
                raise TranslateError("tools must be a list of objects")
            kind = tool.get("type")
            if kind == "function":
                if not isinstance(tool.get("name"), str) or not tool["name"]:
                    raise TranslateError("each function tool needs a name")
                fn = {"name": tool["name"],
                      "description": tool.get("description") if isinstance(tool.get("description"), str) else "",
                      "parameters": tool.get("parameters") if isinstance(tool.get("parameters"), dict)
                      else {"type": "object", "properties": {}}}
                if isinstance(tool.get("strict"), bool):
                    fn["strict"] = tool["strict"]
                chat_tools.append({"type": "function", "function": fn})
            elif kind == "custom":
                if not isinstance(tool.get("name"), str) or not tool["name"]:
                    raise TranslateError("each custom tool needs a name")
                custom_tools.add(tool["name"])
                description = tool.get("description") if isinstance(tool.get("description"), str) else ""
                chat_tools.append({"type": "function", "function": {
                    "name": tool["name"],
                    "description": (description + "\nPut the complete raw tool input "
                                    "in the `input` string argument.").strip(),
                    "parameters": {"type": "object",
                                   "properties": {"input": {"type": "string"}},
                                   "required": ["input"], "additionalProperties": False},
                }})
            # Built-in / namespace tools: dropped (see docstring).
        if chat_tools:
            chat["tools"] = chat_tools

    choice = body.get("tool_choice")
    if isinstance(choice, str) and choice in ("auto", "none", "required"):
        chat["tool_choice"] = choice
    elif isinstance(choice, dict) and choice.get("type") in ("function", "custom") \
            and isinstance(choice.get("name"), str):
        chat["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
    return chat, model, custom_tools


# --------------------------------------------------- chat -> Responses

def _custom_input(arguments: str) -> str:
    try:
        parsed = json.loads(arguments) if arguments.strip() else {}
    except ValueError:
        return arguments
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    return arguments


def _response_object(model: str, output: list, usage: dict, finish: str | None,
                     echo: dict | None, status: str | None = None,
                     response_id: str | None = None) -> dict:
    echo = echo or {}
    incomplete = finish == "length"
    return {
        "id": response_id or _id("resp"), "object": "response",
        "created_at": int(time.time()),
        "status": status or ("incomplete" if incomplete else "completed"),
        "error": None,
        "incomplete_details": {"reason": "max_output_tokens"} if incomplete and not status else None,
        "instructions": echo.get("instructions"),
        "max_output_tokens": echo.get("max_output_tokens"),
        "model": model, "output": output,
        "parallel_tool_calls": echo.get("parallel_tool_calls", True),
        "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": False,
        "temperature": echo.get("temperature"),
        "text": {"format": {"type": "text"}},
        "tool_choice": echo.get("tool_choice", "auto"),
        "tools": echo.get("tools") or [],
        "top_p": echo.get("top_p"),
        "truncation": "disabled",
        "usage": {
            "input_tokens": usage["input"], "output_tokens": usage["output"],
            "total_tokens": usage["input"] + usage["output"],
            "input_tokens_details": {"cached_tokens": usage["cached"]},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        "metadata": echo.get("metadata") if isinstance(echo.get("metadata"), dict) else {},
    }


def _output_items(text: str, calls: list[dict], custom_tools: set) -> list[dict]:
    output = []
    if text or not calls:
        output.append({"id": _id("msg"), "type": "message", "status": "completed",
                       "role": "assistant",
                       "content": [{"type": "output_text", "text": text,
                                    "annotations": []}]})
    for call in calls:
        if call["name"] in custom_tools:
            output.append({"id": _id("ctc"), "type": "custom_tool_call",
                           "status": "completed", "call_id": call["id"],
                           "name": call["name"],
                           "input": _custom_input(call["arguments"])})
        else:
            output.append({"id": _id("fc"), "type": "function_call",
                           "status": "completed", "call_id": call["id"],
                           "name": call["name"], "arguments": call["arguments"]})
    return output


def chat_to_responses(obj: dict, model: str, custom_tools: set,
                      echo: dict | None = None) -> dict:
    message, finish = _choice(obj)
    output = _output_items(_text_of_content(message.get("content")),
                           _tool_calls_of(message), custom_tools)
    return _response_object(model, output, _usage_of(obj), finish, echo)


# --------------------------------------------- upstream SSE chunk parsing

class SseParser:
    """Incremental SSE -> parsed JSON chunk dicts. Malformed/oversized
    events are skipped, never fatal. ``[DONE]`` yields the string itself."""

    def __init__(self, max_event_chars: int = 1024 * 1024):
        self._buffer = ""
        self._data: list[str] = []
        self._data_chars = 0
        self._overflow = False
        self._cap = max_event_chars

    def feed(self, text: str) -> list:
        self._buffer += text
        out = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            out.extend(self._line(line.rstrip("\r")))
        if len(self._buffer) > self._cap:
            self._buffer = ""
            self._overflow = True
        return out

    def finish(self) -> list:
        out = []
        if self._buffer:
            out.extend(self._line(self._buffer.rstrip("\r")))
            self._buffer = ""
        out.extend(self._dispatch())
        return out

    def _line(self, line: str) -> list:
        if line == "":
            return self._dispatch()
        if line.startswith("data:"):
            payload = line[5:].lstrip(" ") if line[5:6] == " " else line[5:]
            self._data_chars += len(payload) + 1
            if self._data_chars > self._cap:
                self._overflow = True
                self._data = []
            elif not self._overflow:
                self._data.append(payload)
        return []

    def _dispatch(self) -> list:
        data, self._data = self._data, []
        self._data_chars = 0
        overflow, self._overflow = self._overflow, False
        if overflow or not data:
            return []
        payload = "\n".join(data).strip()
        if payload == "[DONE]":
            return ["[DONE]"]
        try:
            obj = json.loads(payload)
        except (ValueError, RecursionError):
            return []
        return [obj] if isinstance(obj, dict) else []


def assemble_chat(chunks: list[dict]) -> dict:
    """Fold streamed chat chunks into one chat-completion object (used when
    upstream streams despite ``stream: false``)."""
    text, finish, usage = [], None, {}
    calls: dict[int, dict] = {}
    for chunk in chunks:
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for text_delta, tool_deltas, chunk_finish in [_chunk_parts(chunk)]:
            if text_delta:
                text.append(text_delta)
            for delta in tool_deltas:
                call = calls.setdefault(delta["index"],
                                        {"id": "", "name": "", "arguments": []})
                if delta["id"]:
                    call["id"] = delta["id"]
                if delta["name"]:
                    call["name"] = delta["name"]
                call["arguments"].append(delta["arguments"])
            if chunk_finish:
                finish = chunk_finish
    message: dict = {"role": "assistant", "content": "".join(text)}
    if calls:
        message["tool_calls"] = [{
            "id": calls[i]["id"] or _id("call"), "type": "function",
            "function": {"name": calls[i]["name"],
                         "arguments": "".join(calls[i]["arguments"])},
        } for i in sorted(calls)]
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": usage}


def _chunk_parts(chunk: dict) -> tuple[str, list[dict], str | None]:
    """(text delta, tool deltas, finish_reason) from one chat chunk."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "", [], None
    choice = choices[0]
    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    if not delta and isinstance(choice.get("message"), dict):
        delta = choice["message"]
    text = _text_of_content(delta.get("content"))
    if isinstance(delta.get("refusal"), str):
        text += delta["refusal"]
    tools = []
    raw = delta.get("tool_calls")
    if isinstance(raw, list):
        for position, call in enumerate(raw):
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            index = call.get("index")
            tools.append({
                "index": index if isinstance(index, int) else position,
                "id": call.get("id") if isinstance(call.get("id"), str) else "",
                "name": fn.get("name") if isinstance(fn.get("name"), str) else "",
                "arguments": fn.get("arguments") if isinstance(fn.get("arguments"), str) else "",
            })
    legacy = delta.get("function_call")
    if isinstance(legacy, dict) and not tools:
        tools.append({"index": 0, "id": "",
                      "name": legacy.get("name") if isinstance(legacy.get("name"), str) else "",
                      "arguments": legacy.get("arguments") if isinstance(legacy.get("arguments"), str) else ""})
    finish = choice.get("finish_reason")
    return text, tools, finish if isinstance(finish, str) else None


class _StreamBase:
    """Shared accumulation: text, tool calls by upstream index, usage."""

    def __init__(self, model: str):
        self.model = model
        self.text_parts: list[str] = []
        self.calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.usage = {"input": 0, "output": 0, "cached": 0}
        self.failed = False
        self._finished = False

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    def _absorb(self, chunk: dict) -> tuple[str, list[dict]]:
        if isinstance(chunk.get("usage"), dict):
            self.usage = _usage_of(chunk)
        text, tools, finish = _chunk_parts(chunk)
        if text:
            self.text_parts.append(text)
        if finish:
            self.finish_reason = finish
        for delta in tools:
            call = self.calls.setdefault(delta["index"], {
                "id": "", "name": "", "arguments": [], "started": False,
                "closed": False, "buffered": []})
            if delta["id"]:
                call["id"] = delta["id"]
            if delta["name"]:
                call["name"] = delta["name"]
        return text, tools

    def _final_calls(self) -> list[dict]:
        return [{"id": self.calls[i]["id"] or _id("call"),
                 "name": self.calls[i]["name"],
                 "arguments": "".join(self.calls[i]["arguments"])}
                for i in sorted(self.calls)]


# ------------------------------------------------- Anthropic streaming

class AnthropicStream(_StreamBase):
    def __init__(self, model: str):
        super().__init__(model)
        self._msg_id = _id("msg")
        self._next_index = 0
        self._open: tuple[str, int] | None = None  # (kind, block index)
        self._tool_block: dict[int, int] = {}

    def start(self) -> bytes:
        return sse_event("message_start", {"type": "message_start", "message": {
            "id": self._msg_id, "type": "message", "role": "assistant",
            "model": self.model, "content": [], "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0}}})

    def _close_open(self, events: list[bytes]) -> None:
        if self._open is not None:
            events.append(sse_event("content_block_stop", {
                "type": "content_block_stop", "index": self._open[1]}))
            self._open = None

    def feed(self, chunk: dict) -> bytes:
        if self._finished or self.failed:
            return b""
        text, tools = self._absorb(chunk)
        events: list[bytes] = []
        if text:
            if self._open is None or self._open[0] != "text":
                self._close_open(events)
                index = self._next_index
                self._next_index += 1
                self._open = ("text", index)
                events.append(sse_event("content_block_start", {
                    "type": "content_block_start", "index": index,
                    "content_block": {"type": "text", "text": ""}}))
            events.append(sse_event("content_block_delta", {
                "type": "content_block_delta", "index": self._open[1],
                "delta": {"type": "text_delta", "text": text}}))
        for delta in tools:
            call = self.calls[delta["index"]]
            call["arguments"].append(delta["arguments"])
            if not call["started"]:
                if not call["name"]:
                    call["buffered"].append(delta["arguments"])
                    continue  # wait for the name; block start needs it
                self._close_open(events)
                index = self._next_index
                self._next_index += 1
                self._tool_block[delta["index"]] = index
                self._open = ("tool", index)
                call["started"] = True
                events.append(sse_event("content_block_start", {
                    "type": "content_block_start", "index": index,
                    "content_block": {"type": "tool_use",
                                      "id": call["id"] or _id("toolu"),
                                      "name": call["name"], "input": {}}}))
                for fragment in call["buffered"]:
                    if fragment:
                        events.append(self._input_delta(index, fragment))
                call["buffered"] = []
                if delta["arguments"]:
                    events.append(self._input_delta(index, delta["arguments"]))
            elif delta["arguments"] and self._open == (
                    "tool", self._tool_block[delta["index"]]):
                # Interleaved deltas for an already-closed block cannot be
                # represented; providers emit tool calls sequentially.
                events.append(self._input_delta(
                    self._tool_block[delta["index"]], delta["arguments"]))
        return b"".join(events)

    @staticmethod
    def _input_delta(index: int, fragment: str) -> bytes:
        return sse_event("content_block_delta", {
            "type": "content_block_delta", "index": index,
            "delta": {"type": "input_json_delta", "partial_json": fragment}})

    def finish(self) -> bytes:
        if self._finished or self.failed:
            return b""
        self._finished = True
        events: list[bytes] = []
        # Flush tool calls that never got a name from upstream.
        for index in sorted(self.calls):
            call = self.calls[index]
            if not call["started"]:
                self._close_open(events)
                block = self._next_index
                self._next_index += 1
                self._open = ("tool", block)
                call["started"] = True
                events.append(sse_event("content_block_start", {
                    "type": "content_block_start", "index": block,
                    "content_block": {"type": "tool_use",
                                      "id": call["id"] or _id("toolu"),
                                      "name": call["name"] or "unknown_tool",
                                      "input": {}}}))
                arguments = "".join(call["arguments"])
                if arguments:
                    events.append(self._input_delta(block, arguments))
        if self._next_index == 0:  # empty reply: still one text block
            events.append(sse_event("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "text", "text": ""}}))
            self._open = ("text", 0)
            self._next_index = 1
        self._close_open(events)
        events.append(sse_event("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": _anthropic_stop_reason(
                self.finish_reason, bool(self.calls)), "stop_sequence": None},
            "usage": {"input_tokens": self.usage["input"],
                      "output_tokens": self.usage["output"],
                      "cache_read_input_tokens": self.usage["cached"]}}))
        events.append(sse_event("message_stop", {"type": "message_stop"}))
        return b"".join(events)

    def error(self, status: int, message: str) -> bytes:
        if self._finished or self.failed:
            return b""
        self.failed = True
        return sse_event("error", anthropic_error(status, message))


# ------------------------------------------------- Responses streaming

class ResponsesStream(_StreamBase):
    def __init__(self, model: str, custom_tools: set, echo: dict | None = None):
        super().__init__(model)
        self._custom = custom_tools
        self._echo = echo or {}
        self._response_id = _id("resp")
        self._seq = 0
        self._output: list[dict] = []
        self._open: dict | None = None  # {kind, output_index, item_id, call_index?}

    def _event(self, name: str, obj: dict) -> bytes:
        obj = {"type": name, **obj, "sequence_number": self._seq}
        self._seq += 1
        return sse_event(name, obj)

    def _envelope(self, status: str, output: list) -> dict:
        return _response_object(self.model, output, self.usage,
                                self.finish_reason, self._echo, status=status,
                                response_id=self._response_id)

    def start(self) -> bytes:
        envelope = self._envelope("in_progress", [])
        return (self._event("response.created", {"response": envelope})
                + self._event("response.in_progress", {"response": envelope}))

    def _close_open(self, events: list[bytes]) -> None:
        if self._open is None:
            return
        open_item, self._open = self._open, None
        index, item_id = open_item["output_index"], open_item["item_id"]
        if open_item["kind"] == "message":
            text = "".join(open_item["text"])
            part = {"type": "output_text", "text": text, "annotations": []}
            events.append(self._event("response.output_text.done", {
                "item_id": item_id, "output_index": index, "content_index": 0,
                "text": text, "logprobs": []}))
            events.append(self._event("response.content_part.done", {
                "item_id": item_id, "output_index": index, "content_index": 0,
                "part": part}))
            item = {"id": item_id, "type": "message", "status": "completed",
                    "role": "assistant", "content": [part]}
        else:
            call = self.calls[open_item["call_index"]]
            arguments = "".join(call["arguments"])
            if open_item["kind"] == "custom_tool_call":
                tool_input = _custom_input(arguments)
                if tool_input:
                    events.append(self._event("response.custom_tool_call_input.delta", {
                        "item_id": item_id, "output_index": index,
                        "delta": tool_input}))
                events.append(self._event("response.custom_tool_call_input.done", {
                    "item_id": item_id, "output_index": index,
                    "input": tool_input}))
                item = {"id": item_id, "type": "custom_tool_call",
                        "status": "completed", "call_id": call["id"] or _id("call"),
                        "name": call["name"], "input": tool_input}
            else:
                events.append(self._event("response.function_call_arguments.done", {
                    "item_id": item_id, "output_index": index,
                    "name": call["name"], "arguments": arguments}))
                item = {"id": item_id, "type": "function_call",
                        "status": "completed", "call_id": call["id"] or _id("call"),
                        "name": call["name"], "arguments": arguments}
        self._output.append(item)
        events.append(self._event("response.output_item.done", {
            "output_index": index, "item": item}))

    def feed(self, chunk: dict) -> bytes:
        if self._finished or self.failed:
            return b""
        text, tools = self._absorb(chunk)
        events: list[bytes] = []
        if text:
            if self._open is None or self._open["kind"] != "message":
                self._close_open(events)
                item_id = _id("msg")
                index = len(self._output)
                self._open = {"kind": "message", "output_index": index,
                              "item_id": item_id, "text": []}
                events.append(self._event("response.output_item.added", {
                    "output_index": index,
                    "item": {"id": item_id, "type": "message",
                             "status": "in_progress", "role": "assistant",
                             "content": []}}))
                events.append(self._event("response.content_part.added", {
                    "item_id": item_id, "output_index": index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}}))
            self._open["text"].append(text)
            events.append(self._event("response.output_text.delta", {
                "item_id": self._open["item_id"],
                "output_index": self._open["output_index"],
                "content_index": 0, "delta": text, "logprobs": []}))
        for delta in tools:
            call = self.calls[delta["index"]]
            call["arguments"].append(delta["arguments"])
            if not call["started"]:
                if not call["name"]:
                    continue  # arguments buffered in call; start needs name
                self._close_open(events)
                kind = "custom_tool_call" if call["name"] in self._custom else "function_call"
                item_id = _id("ctc" if kind == "custom_tool_call" else "fc")
                index = len(self._output)
                self._open = {"kind": kind, "output_index": index,
                              "item_id": item_id, "call_index": delta["index"]}
                call["started"] = True
                item = {"id": item_id, "type": kind, "status": "in_progress",
                        "call_id": call["id"] or _id("call"), "name": call["name"]}
                item["input" if kind == "custom_tool_call" else "arguments"] = ""
                events.append(self._event("response.output_item.added", {
                    "output_index": index, "item": item}))
                buffered = "".join(call["arguments"])
                if buffered and kind == "function_call":
                    events.append(self._args_delta(item_id, index, buffered))
            elif delta["arguments"] and self._open is not None \
                    and self._open.get("call_index") == delta["index"] \
                    and self._open["kind"] == "function_call":
                events.append(self._args_delta(
                    self._open["item_id"], self._open["output_index"],
                    delta["arguments"]))
        return b"".join(events)

    def _args_delta(self, item_id: str, index: int, fragment: str) -> bytes:
        return self._event("response.function_call_arguments.delta", {
            "item_id": item_id, "output_index": index, "delta": fragment})

    def finish(self) -> bytes:
        if self._finished or self.failed:
            return b""
        self._finished = True
        events: list[bytes] = []
        # Flush tool calls that never got a name / never started.
        for index in sorted(self.calls):
            call = self.calls[index]
            if not call["started"]:
                if not call["name"]:
                    call["name"] = "unknown_tool"
                synthetic = {"choices": [{"delta": {"tool_calls": [{
                    "index": index, "id": call["id"],
                    "function": {"name": call["name"], "arguments": ""}}]}}]}
                # Reuse feed's start logic without double-counting arguments.
                saved = list(call["arguments"])
                call["arguments"] = []
                self._finished = False
                events.append(self.feed(synthetic))
                self._finished = True
                call["arguments"] = saved
        self._close_open(events)
        if not self._output:
            self._output = _output_items("", [], self._custom)
        incomplete = self.finish_reason == "length"
        envelope = _response_object(
            self.model, self._output, self.usage, self.finish_reason,
            self._echo, response_id=self._response_id)
        events.append(self._event(
            "response.incomplete" if incomplete else "response.completed",
            {"response": envelope}))
        return b"".join(events)

    def error(self, status: int, message: str) -> bytes:
        if self._finished or self.failed:
            return b""
        self.failed = True
        kind = _OPENAI_ERROR_TYPES.get(status, "api_error")
        return self._event("error", {"code": kind, "message": message,
                                     "param": None})
