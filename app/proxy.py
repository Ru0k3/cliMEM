import asyncio
import codecs
import copy
import json
import logging
import math
import os
import random
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from .config import (
    API_KEY_FINGERPRINT,
    CLI_TOOL,
    MODEL_FALLBACK,
    MODEL_MAP,
    PROVIDER_API_KEY,
    PROVIDER_BASE_URL,
    PROVIDER_NAME,
)
from .filter import add_message
from .translate import (
    AnthropicStream,
    ResponsesStream,
    SseParser,
    TranslateError,
    anthropic_error,
    anthropic_to_chat,
    assemble_chat,
    chat_to_anthropic,
    chat_to_responses,
    extract_error_message,
    openai_error,
    responses_to_chat,
)
from .memory import inject_memory
from .session import (
    ensure_session,
    mark_activity,
    save_current_session,
    start_session,
)
from .utils import extract_text, get_cwd

router = APIRouter()
logger = logging.getLogger("climem")


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.getenv(name, ""))
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, lo), hi)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(name, ""))
    except ValueError:
        return default
    return min(max(value, lo), hi)


# Read timeout is idle time between upstream chunks, not total stream time,
# so a slow first token / reasoning pause does not kill a healthy stream.
PROVIDER_TIMEOUT_SECONDS = _env_float("CLIMEM_PROVIDER_TIMEOUT_SECONDS", 120.0, 1.0, 3600.0)
MEMORY_TIMEOUT_SECONDS = _env_float("CLIMEM_MEMORY_TIMEOUT_SECONDS", 10.0, 0.1, 300.0)
MAX_REQUEST_BYTES = _env_int("CLIMEM_MAX_REQUEST_BYTES", 32 * 1024 * 1024, 1024, 512 * 1024 * 1024)
MAX_RESPONSE_BYTES = _env_int("CLIMEM_MAX_RESPONSE_BYTES", 32 * 1024 * 1024, 1024, 512 * 1024 * 1024)
MAX_STREAM_BYTES = _env_int("CLIMEM_MAX_STREAM_BYTES", 64 * 1024 * 1024, 1024, 1024 * 1024 * 1024)
MAX_ERROR_BYTES = 64 * 1024
MAX_SSE_EVENT_CHARS = 1024 * 1024  # recording-parse cap only; bytes still forwarded
MAX_RECORDED_CHARS = 1024 * 1024
MAX_FALLBACK_MODELS = 8
MAX_RETRY_DELAY_SECONDS = 5.0

# Same-model retry is worthwhile only for genuinely transient failures.
_RETRYABLE = {404, 408, 425, 429, 500, 502, 503, 504}
# A different model might succeed for these; 401 (bad key) never will.
_FALLBACKABLE = _RETRYABLE | {400, 402, 403, 409, 422}

# Client headers safe to pass upstream. Everything else — above all the
# client's Authorization/Cookie and hop-by-hop headers — stays local, so a
# key meant for this proxy never leaks to the provider.
_FORWARD_REQUEST_HEADERS = ("openai-beta", "x-title", "http-referer")
_FORWARD_RESPONSE_HEADERS = ("retry-after", "x-request-id", "request-id", "www-authenticate")
_FORWARD_RESPONSE_PREFIXES = ("x-ratelimit-",)


def _error(status: int, message: str, kind: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": kind}},
    )


def _protocol_error(protocol: str, status: int, message: str) -> JSONResponse:
    """Error in the shape the calling client parses (chat keeps its shape)."""
    if protocol == "anthropic":
        return JSONResponse(status_code=status, content=anthropic_error(status, message))
    if protocol == "responses":
        return JSONResponse(status_code=status, content=openai_error(status, message))
    kind = {400: "invalid_request", 413: "request_too_large",
            499: "client_disconnected", 502: "upstream_error",
            503: "provider_not_configured", 504: "upstream_timeout"}.get(
                status, "upstream_error")
    return _error(status, message, kind)


def _clean_header_value(value: str) -> str | None:
    value = value.strip()
    if not value or len(value) > 1024 or "\r" in value or "\n" in value:
        return None
    return value


def _request_headers(request: Request, stream: bool) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    if PROVIDER_API_KEY:
        headers["Authorization"] = f"Bearer {PROVIDER_API_KEY}"
    for name in _FORWARD_REQUEST_HEADERS:
        value = request.headers.get(name)
        if value and (clean := _clean_header_value(value)):
            headers[name] = clean
    return headers


def _response_headers(response, stream: bool) -> dict:
    """Allowlist only: hop-by-hop (Connection, Transfer-Encoding, ...),
    Content-Length/Encoding (httpx already decoded), and Set-Cookie from
    upstream must never reach the client."""
    headers = {}
    for name, value in response.headers.items():
        lname = name.lower()
        if lname in _FORWARD_RESPONSE_HEADERS or lname.startswith(_FORWARD_RESPONSE_PREFIXES):
            if clean := _clean_header_value(str(value)):
                headers[lname] = clean
    if stream:
        headers["Cache-Control"] = "no-cache"
        headers["X-Accel-Buffering"] = "no"
    return headers


def _media_type(response, stream: bool) -> str:
    value = _clean_header_value(response.headers.get("content-type", ""))
    if value and "/" in value:
        return value
    return "text/event-stream" if stream else "application/json"


def _retry_delay(response, attempt: int) -> float:
    raw = response.headers.get("retry-after") if response is not None else None
    if raw:
        try:
            delay = float(raw)
        except ValueError:
            try:
                when = parsedate_to_datetime(raw)
                delay = when.timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                delay = -1.0
        if delay >= 0:
            return min(delay, MAX_RETRY_DELAY_SECONDS)
    return min(0.5 * (2 ** attempt), MAX_RETRY_DELAY_SECONDS) + random.uniform(0, 0.25)


async def _close_quietly(*objs) -> None:
    async def _close(obj):
        try:
            await obj.aclose()
        except Exception:
            logger.debug("close failed", exc_info=True)

    # Shielded so client-disconnect cancellation still releases upstream.
    await asyncio.shield(asyncio.gather(*(_close(o) for o in objs if o is not None)))


async def _aiter_chunks(response):
    """Yield upstream chunks as bytes when possible (exact passthrough,
    bounded chunk size = pull-based backpressure)."""
    aiter_bytes = getattr(response, "aiter_bytes", None)
    if aiter_bytes is not None:
        async for chunk in aiter_bytes():  # no size: httpx buffers small SSE chunks otherwise
            yield chunk
    else:  # minimal fakes / text-only responses
        async for chunk in response.aiter_text():
            yield chunk


async def _read_capped(response, cap: int) -> tuple[bytes, bool]:
    parts, total, truncated = [], 0, False
    async for chunk in _aiter_chunks(response):
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", "replace")
        total += len(chunk)
        if total > cap:
            parts.append(chunk[: cap - (total - len(chunk))])
            truncated = True
            break
        parts.append(chunk)
    return b"".join(parts), truncated


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in ("text", "output_text"):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


class _SseRecorder:
    """Assembles SSE events from arbitrarily split text and extracts the
    assistant text for the session log. Malformed events are skipped,
    never fatal; oversized events are dropped from recording only."""

    def __init__(self):
        self.text_parts: list[str] = []
        self.recorded_chars = 0
        self.done = False
        self._buffer = ""
        self._data: list[str] = []
        self._data_chars = 0
        self._overflow = False

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    def feed(self, text: str) -> None:
        self._buffer += text
        while True:
            line, sep, rest = self._split_line(self._buffer)
            if sep is None:
                break
            self._buffer = rest
            self._line(line)
        if len(self._buffer) > MAX_SSE_EVENT_CHARS:
            # A single line with no terminator: stop buffering it.
            self._buffer = ""
            self._overflow = True

    def finish(self) -> None:
        if self._buffer:
            line, self._buffer = self._buffer.rstrip("\r"), ""
            self._line(line)
        self._dispatch()

    @staticmethod
    def _split_line(buffer: str):
        for i, ch in enumerate(buffer):
            if ch == "\n":
                return buffer[:i].rstrip("\r"), "\n", buffer[i + 1:]
            if ch == "\r":
                if i + 1 == len(buffer):
                    return None, None, buffer  # may be a split \r\n; wait
                if buffer[i + 1] == "\n":
                    return buffer[:i], "\r\n", buffer[i + 2:]
                return buffer[:i], "\r", buffer[i + 1:]
        return None, None, buffer

    def _line(self, line: str) -> None:
        if line == "":
            self._dispatch()
        elif line.startswith("data:"):
            payload = line[5:]
            if payload.startswith(" "):
                payload = payload[1:]
            self._data_chars += len(payload) + 1
            if self._data_chars > MAX_SSE_EVENT_CHARS:
                self._overflow = True
                self._data = []
            elif not self._overflow:
                self._data.append(payload)
        # event:/id:/retry:/comments carry no assistant text.

    def _dispatch(self) -> None:
        data, self._data = self._data, []
        self._data_chars = 0
        overflow, self._overflow = self._overflow, False
        if overflow or not data:
            return
        payload = "\n".join(data).strip()
        if payload == "[DONE]":
            self.done = True
            return
        try:
            obj = json.loads(payload)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        choices = obj.get("choices")
        if not isinstance(choices, list):
            return  # e.g. usage-only chunk: forwarded, nothing to record
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for key in ("delta", "message"):
                part = choice.get(key)
                if isinstance(part, dict):
                    self._append(_content_text(part.get("content")))
                    break

    def _append(self, text: str) -> None:
        if not text or self.recorded_chars >= MAX_RECORDED_CHARS:
            return
        text = text[: MAX_RECORDED_CHARS - self.recorded_chars]
        self.text_parts.append(text)
        self.recorded_chars += len(text)


def _record_assistant(text: str) -> None:
    if text:
        try:
            add_message("assistant", text)
        except Exception:
            logger.warning("failed to record assistant message", exc_info=True)


async def _prepare_session_and_memory(body: dict, resolved_model: str) -> dict:
    """Session bookkeeping + memory injection, fail-open: memory being
    down or slow must never block or break the chat itself."""
    try:
        rotation_reason = ensure_session(
            working_directory=str(get_cwd()),
            cli_tool=CLI_TOOL,
            provider_name=PROVIDER_NAME,
            model=resolved_model,
            api_key_fingerprint=API_KEY_FINGERPRINT,
        )
        if rotation_reason:
            try:
                await asyncio.wait_for(
                    save_current_session(rotation_reason),
                    timeout=max(30.0, MEMORY_TIMEOUT_SECONDS),
                )
            except Exception:
                logger.warning("session save failed; rotating anyway", exc_info=True)
            start_session(
                working_directory=str(get_cwd()),
                cli_tool=CLI_TOOL,
                provider_name=PROVIDER_NAME,
                model=resolved_model,
                api_key_fingerprint=API_KEY_FINGERPRINT,
            )
        messages = body.get("messages") or []
        if messages and messages[-1].get("role") == "user":
            text = extract_text(messages[-1].get("content", ""))
            if isinstance(text, str) and text:
                add_message("user", text)
        # Tool-result turns carry no new user text but are still activity;
        # without this a long tool loop looks idle and rotates mid-task.
        mark_activity()
    except Exception:
        logger.warning("session bookkeeping failed; continuing", exc_info=True)

    original = copy.deepcopy(body)
    try:
        injected = await asyncio.wait_for(
            inject_memory(body, str(get_cwd())), timeout=MEMORY_TIMEOUT_SECONDS
        )
        if isinstance(injected, dict) and isinstance(injected.get("messages", []), list):
            return injected
        logger.warning("inject_memory returned invalid body; using original")
    except Exception:
        logger.warning("memory injection failed; continuing without it", exc_info=True)
    return original


async def _read_json_body(request: Request, protocol: str):
    """Request body under the byte cap, or a protocol-shaped error response."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                return _protocol_error(protocol, 413, "request body too large")
        except ValueError:
            return _protocol_error(protocol, 400, "invalid content-length")

    raw = bytearray()
    try:
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_REQUEST_BYTES:
                return _protocol_error(protocol, 413, "request body too large")
    except ClientDisconnect:
        return _protocol_error(protocol, 499, "client disconnected")

    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return _protocol_error(protocol, 400, "request body is not valid JSON")
    if not isinstance(body, dict):
        return _protocol_error(protocol, 400, "request body must be a JSON object")
    return body


@router.post("/v1/chat/completions")
async def chat(request: Request):
    body = await _read_json_body(request, "chat")
    if isinstance(body, JSONResponse):
        return body
    messages = body.get("messages", [])
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        return _error(400, "messages must be a list of objects", "invalid_request")
    requested_model = body.get("model") or "proxy"
    if not isinstance(requested_model, str):
        return _error(400, "model must be a string", "invalid_request")
    return await _serve(request, body, "chat", requested_model)


@router.post("/v1/messages")
async def anthropic_messages(request: Request):
    """Anthropic Messages (Claude Code), translated to/from chat completions.
    Supported subset and limits: see app/translate.py module docstring."""
    body = await _read_json_body(request, "anthropic")
    if isinstance(body, JSONResponse):
        return body
    try:
        chat_body, requested_model = anthropic_to_chat(body)
    except TranslateError as exc:
        return _protocol_error("anthropic", 400, str(exc))
    return await _serve(request, chat_body, "anthropic", requested_model)


@router.post("/v1/responses")
async def openai_responses(request: Request):
    """OpenAI Responses (Codex), translated to/from chat completions.
    Supported subset and limits: see app/translate.py module docstring."""
    body = await _read_json_body(request, "responses")
    if isinstance(body, JSONResponse):
        return body
    try:
        chat_body, requested_model, custom_tools = responses_to_chat(body)
    except TranslateError as exc:
        return _protocol_error("responses", 400, str(exc))
    echo = {key: body.get(key) for key in (
        "instructions", "max_output_tokens", "parallel_tool_calls",
        "temperature", "tool_choice", "tools", "top_p", "metadata")}
    return await _serve(request, chat_body, "responses", requested_model,
                        custom_tools=custom_tools, echo=echo)


def _convert_reply(protocol: str, obj: dict, requested_model: str,
                   custom_tools, echo) -> dict:
    if protocol == "anthropic":
        return chat_to_anthropic(obj, requested_model)
    return chat_to_responses(obj, requested_model, custom_tools, echo)


async def _serve(request: Request, body: dict, protocol: str,
                 requested_model: str, custom_tools=frozenset(), echo=None):
    """Shared pipeline for all three protocols: ``body`` is already in chat
    shape. Memory injection, session recording, caps, header allowlists,
    retry/fallback and fail-open behaviour are identical; only the reply
    (and error) shape differs."""
    start_time = time.perf_counter()
    messages = body.get("messages") or []
    stream = bool(body.get("stream", False))

    def err(status: int, message: str) -> JSONResponse:
        return _protocol_error(protocol, status, message)

    resolved_model = MODEL_MAP.get(requested_model, requested_model)
    if not isinstance(resolved_model, str) or not resolved_model.strip():
        return err(503, "no model configured for this alias")
    base_url = (PROVIDER_BASE_URL or "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username:
        return err(503, "provider base URL is not configured")

    body["model"] = resolved_model
    if stream and protocol != "chat":
        # Translated clients need usage in the terminal event; chat clients
        # keep exact passthrough (their own stream_options, if any).
        body.setdefault("stream_options", {"include_usage": True})
    logger.info("→ %s model=%s stream=%s", request.url.path, resolved_model, stream)

    # OpenCode's internal title-generation requests skip session/memory.
    is_title_request = bool(messages) and messages[0].get("role") == "system" and (
        "You are a title generator" in _content_text(messages[0].get("content", ""))
    )
    if not is_title_request:
        body = await _prepare_session_and_memory(body, resolved_model)
        body["model"] = resolved_model

    headers = _request_headers(request, stream)
    url = f"{base_url}/chat/completions"
    # trust_env=False: ambient HTTP(S)_PROXY must not receive the provider key.
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=min(10.0, PROVIDER_TIMEOUT_SECONDS),
            read=PROVIDER_TIMEOUT_SECONDS,
            write=PROVIDER_TIMEOUT_SECONDS,
            pool=10.0,
        ),
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        trust_env=False,
        follow_redirects=False,
    )

    chain = []
    for model in [resolved_model, *MODEL_FALLBACK]:
        if isinstance(model, str) and model.strip() and model not in chain:
            chain.append(model)
    chain = chain[:MAX_FALLBACK_MODELS]

    response = None
    for index, model in enumerate(chain):
        body["model"] = model
        last_model = index == len(chain) - 1
        same_model_retries = 1 if last_model else 0
        while True:
            try:
                provider_request = client.build_request("POST", url, headers=headers, json=body)
                response = await client.send(provider_request, stream=True)
            except httpx.TimeoutException as exc:
                # No same-model retry: the provider may already have
                # generated (and billed) the reply we timed out waiting for.
                logger.warning("provider timeout for %s: %s", model, exc)
                if not last_model:
                    await asyncio.sleep(_retry_delay(None, index))
                    break
                await _close_quietly(client)
                return err(504, "upstream provider timed out")
            except httpx.HTTPError as exc:
                logger.warning("provider transport failure for %s: %s", model, exc)
                if not last_model:
                    await asyncio.sleep(_retry_delay(None, index))
                    break
                await _close_quietly(client)
                return err(502, "upstream provider unavailable")

            if response.status_code == 200:
                break
            if 300 <= response.status_code < 400:
                # Never follow: a redirect could carry the Authorization
                # header to another host, and POST redirects are not
                # meaningful for chat clients anyway.
                await _close_quietly(response, client)
                return err(502, "upstream provider redirected the request")
            if response.status_code in _RETRYABLE and same_model_retries:
                same_model_retries -= 1
                delay = _retry_delay(response, index)
                await _close_quietly(response)  # was leaked before retry
                response = None
                await asyncio.sleep(delay)
                continue
            if response.status_code in _FALLBACKABLE and not last_model:
                delay = _retry_delay(response, index)
                logger.warning(
                    "model %s unavailable (%d) — falling back to %s",
                    model, response.status_code, chain[index + 1],
                )
                await _close_quietly(response)
                response = None
                await asyncio.sleep(delay)
                break
            break  # surface this response as-is
        if response is not None:
            break

    elapsed = (time.perf_counter() - start_time) * 1000
    logger.info("← %d (%.0f ms)", response.status_code, elapsed)

    if response.status_code != 200:
        try:
            text, _ = await _read_capped(response, MAX_ERROR_BYTES)
        except httpx.HTTPError:
            await _close_quietly(response, client)
            return err(502, "upstream provider error response unreadable")
        headers_out = _response_headers(response, stream=False)
        media_type = _media_type(response, stream=False)
        status = response.status_code
        await _close_quietly(response, client)
        if protocol == "chat":
            return Response(content=text, status_code=status,
                            media_type=media_type, headers=headers_out)
        message = extract_error_message(text) or f"upstream provider error ({status})"
        return JSONResponse(status_code=status, headers=headers_out,
                            content=(anthropic_error(status, message)
                                     if protocol == "anthropic"
                                     else openai_error(status, message)))

    if not stream:
        try:
            payload, truncated = await _read_capped(response, MAX_RESPONSE_BYTES)
        except httpx.TimeoutException:
            await _close_quietly(response, client)
            return err(504, "upstream provider timed out")
        except httpx.HTTPError:
            await _close_quietly(response, client)
            return err(502, "upstream provider unavailable")
        headers_out = _response_headers(response, stream=False)
        media_type = _media_type(response, stream=False)
        await _close_quietly(response, client)
        if truncated:
            return err(502, "upstream response too large")
        if protocol == "chat":
            if "text/event-stream" in media_type:
                recorder = _SseRecorder()
                recorder.feed(payload.decode("utf-8", "replace"))
                recorder.finish()
                _record_assistant(recorder.text)
            else:
                try:
                    obj = json.loads(payload)
                    choices = obj.get("choices") if isinstance(obj, dict) else None
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        message = choices[0].get("message")
                        if isinstance(message, dict):
                            _record_assistant(_content_text(message.get("content")))
                except (ValueError, RecursionError):
                    pass  # forwarded verbatim; recording is best-effort
            return Response(content=payload, status_code=200,
                            media_type=media_type, headers=headers_out)
        # Translated: upstream may still answer SSE; fold it either way.
        try:
            if "text/event-stream" in media_type:
                parser = SseParser(MAX_SSE_EVENT_CHARS)
                chunks = [c for c in parser.feed(payload.decode("utf-8", "replace"))
                          + parser.finish() if isinstance(c, dict)]
                obj = assemble_chat(chunks)
            else:
                obj = json.loads(payload)
                if not isinstance(obj, dict):
                    raise TranslateError("upstream response is not a JSON object")
                if isinstance(obj.get("error"), dict):
                    raise TranslateError(
                        extract_error_message(payload) or "upstream provider error")
            converted = _convert_reply(protocol, obj, requested_model,
                                       custom_tools, echo)
        except (ValueError, RecursionError) as exc:
            logger.warning("upstream reply not translatable: %s", exc)
            return err(502, "upstream provider returned an unreadable response")
        _record_assistant(_content_text(
            obj["choices"][0]["message"].get("content")))
        return JSONResponse(status_code=200, content=converted, headers=headers_out)

    if protocol == "chat":
        async def stream_generator():
            recorder = _SseRecorder()
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            total = 0
            completed = False
            try:
                async for chunk in _aiter_chunks(response):
                    chunk_bytes = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8", "replace")
                    total += len(chunk_bytes)
                    if total > MAX_STREAM_BYTES:
                        logger.warning("upstream stream exceeded %d bytes; closing", MAX_STREAM_BYTES)
                        yield b'data: {"error": {"message": "upstream stream too large", "type": "upstream_error"}}\n\n'
                        break
                    recorder.feed(decoder.decode(chunk_bytes))
                    yield chunk
                else:
                    recorder.feed(decoder.decode(b"", final=True))
                    recorder.finish()
                    completed = True
            except httpx.TimeoutException:
                logger.warning("upstream stream timed out mid-response")
                if not recorder.done:
                    yield b'data: {"error": {"message": "upstream provider timed out", "type": "upstream_timeout"}}\n\n'
            except httpx.HTTPError:
                logger.warning("upstream stream failed mid-response", exc_info=True)
                if not recorder.done:
                    yield b'data: {"error": {"message": "upstream stream interrupted", "type": "upstream_error"}}\n\n'
            finally:
                # Only a cleanly finished stream is recorded; partial text from
                # a disconnect/error would pollute memory as a full reply.
                if completed:
                    _record_assistant(recorder.text)
                await _close_quietly(response, client)

        return StreamingResponse(
            stream_generator(),
            status_code=200,
            media_type=_media_type(response, stream=True),
            headers=_response_headers(response, stream=True),
            # Covers the never-iterated case (disconnect before first chunk);
            # double-close after the generator's finally is a no-op for httpx.
            background=BackgroundTask(_close_quietly, response, client),
        )

    translator = (AnthropicStream(requested_model) if protocol == "anthropic"
                  else ResponsesStream(requested_model, custom_tools, echo))
    upstream_is_sse = "text/event-stream" in _media_type(response, stream=True)

    async def translated_stream():
        parser = SseParser(MAX_SSE_EVENT_CHARS)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        total = 0
        completed = False
        yield translator.start()
        try:
            if not upstream_is_sse:
                # Provider ignored stream:true and sent one JSON reply;
                # replay it as a synthetic event stream.
                payload, truncated = await _read_capped(response, MAX_RESPONSE_BYTES)
                if truncated:
                    yield translator.error(502, "upstream response too large")
                    return
                try:
                    obj = json.loads(payload)
                    message, finish = obj["choices"][0]["message"], \
                        obj["choices"][0].get("finish_reason")
                except (ValueError, RecursionError, KeyError, IndexError, TypeError):
                    yield translator.error(
                        502, "upstream provider returned an unreadable response")
                    return
                delta = {"content": message.get("content"),
                         "tool_calls": message.get("tool_calls")}
                events = translator.feed(
                    {"choices": [{"delta": delta, "finish_reason": finish}],
                     "usage": obj.get("usage")})
                if events:
                    yield events
                yield translator.finish()
                completed = True
                return
            async for chunk in _aiter_chunks(response):
                chunk_bytes = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8", "replace")
                total += len(chunk_bytes)
                if total > MAX_STREAM_BYTES:
                    logger.warning("upstream stream exceeded %d bytes; closing", MAX_STREAM_BYTES)
                    yield translator.error(502, "upstream stream too large")
                    break
                for item in parser.feed(decoder.decode(chunk_bytes)):
                    if item == "[DONE]":
                        yield translator.finish()
                        completed = True
                    elif isinstance(item.get("error"), dict):
                        yield translator.error(
                            502, extract_error_message(
                                json.dumps(item).encode()) or "upstream provider error")
                        return
                    else:
                        events = translator.feed(item)
                        if events:
                            yield events
            else:
                for item in parser.feed(decoder.decode(b"", final=True)) \
                        + parser.finish():
                    if isinstance(item, dict) and not completed:
                        events = translator.feed(item)
                        if events:
                            yield events
                if not completed and not translator.failed:
                    yield translator.finish()
                    completed = True
        except httpx.TimeoutException:
            logger.warning("upstream stream timed out mid-response")
            yield translator.error(504, "upstream provider timed out")
        except httpx.HTTPError:
            logger.warning("upstream stream failed mid-response", exc_info=True)
            yield translator.error(502, "upstream stream interrupted")
        finally:
            if completed and not translator.failed:
                _record_assistant(translator.text[:MAX_RECORDED_CHARS])
            await _close_quietly(response, client)

    return StreamingResponse(
        translated_stream(),
        status_code=200,
        media_type="text/event-stream",
        headers=_response_headers(response, stream=True),
        background=BackgroundTask(_close_quietly, response, client),
    )
