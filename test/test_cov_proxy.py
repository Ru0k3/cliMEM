"""Proxy/streaming audit tests: mocked upstream + memory, no live calls."""

import asyncio
import contextlib
import json
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request

# app.memory/app.session may import cognee, absent in this venv. Stub only
# if the real import fails, so a lazy-import fix elsewhere is not masked.
for _name, _attrs in {
    "app.memory": {"inject_memory": None},
    "app.session": {
        "ensure_session": None,
        "mark_activity": None,
        "save_current_session": None,
        "start_session": None,
    },
}.items():
    if _name not in sys.modules:
        try:
            __import__(_name)
        except Exception:
            _stub = types.ModuleType(_name)
            for _attr in _attrs:
                setattr(_stub, _attr, lambda *a, **k: None)
            sys.modules[_name] = _stub

from app import proxy  # noqa: E402


class FakeResponse:
    def __init__(self, chunks=(), status=200, headers=None):
        self.chunks = list(chunks)
        self.status_code = status
        self.headers = headers or {"content-type": "text/event-stream"}
        self.closed = False
        self.pulls = 0

    async def aiter_bytes(self, chunk_size=None):
        for chunk in self.chunks:
            self.pulls += 1
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


class TextOnlyResponse:
    """Shape of the pre-existing chaos-test fake: aiter_text only."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.status_code = 200
        self.headers = {"content-type": "text/event-stream"}
        self.closed = False

    async def aiter_text(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class FakeClient:
    def __init__(self, sequence=()):
        self.sequence = list(sequence)
        self.requests = []
        self.closed = False

    def build_request(self, method, url, headers=None, json=None):
        request = httpx.Request(method, url, headers=headers, json=json)
        self.requests.append(request)
        return request

    async def send(self, request, stream=True):
        item = self.sequence.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.closed = True


def make_request(body=None, raw=None, headers=()):
    if raw is None:
        raw = json.dumps(body).encode()
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http", "method": "POST", "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions", "query_string": b"",
        "headers": [(b"content-type", b"application/json")]
        + [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("test", 1), "server": ("test", 80),
        "scheme": "http", "http_version": "1.1",
    }
    return Request(scope, receive=receive)


TITLE_BODY = {
    "model": "proxy", "stream": True,
    "messages": [{"role": "system", "content": "You are a title generator."}],
}
USER_BODY = {
    "model": "proxy", "stream": True,
    "messages": [{"role": "user", "content": "hello"}],
}
OK_SSE = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'


@contextlib.contextmanager
def patched(client, fast_sleep=False, **overrides):
    recorded, kwargs = [], {}
    defaults = {
        "PROVIDER_BASE_URL": "https://provider.example/v1/",
        "PROVIDER_API_KEY": "secret-key",
        "MODEL_MAP": {"proxy": "primary"},
        "MODEL_FALLBACK": [],
        "add_message": lambda role, content: recorded.append((role, content)),
        "inject_memory": AsyncMock(side_effect=lambda body, cwd: body),
        "ensure_session": lambda **kw: None,
        "mark_activity": lambda: None,
        "save_current_session": AsyncMock(),
        "start_session": lambda **kw: None,
    }
    defaults.update(overrides)

    def factory(**kw):
        kwargs.update(kw)
        return client

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.multiple(proxy, **defaults))
        stack.enter_context(patch.object(proxy.httpx, "AsyncClient", factory))
        if fast_sleep:
            stack.enter_context(patch.object(asyncio, "sleep", AsyncMock()))
        yield recorded, kwargs


async def consume(result):
    parts = []
    async for chunk in result.body_iterator:
        parts.append(chunk if isinstance(chunk, bytes) else chunk.encode())
    return b"".join(parts)


def assistant_text(recorded):
    return [c for role, c in recorded if role == "assistant"]


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_requests_are_400_without_upstream(self):
        cases = [
            {"raw": b"{nope"}, {"raw": b"[1,2]"}, {"raw": b""},
            {"body": {"messages": "x"}},
            {"body": {"messages": [42]}},
            {"body": {"model": ["x"], "messages": []}},
        ]
        for case in cases:
            with self.subTest(case=case):
                client = FakeClient()
                with patched(client):
                    result = await proxy.chat(make_request(**case))
                self.assertEqual(result.status_code, 400)
                self.assertEqual(client.requests, [])

    async def test_request_cap_413(self):
        client = FakeClient()
        with patched(client, MAX_REQUEST_BYTES=10):
            result = await proxy.chat(make_request(USER_BODY))
            self.assertEqual(result.status_code, 413)
            result = await proxy.chat(
                make_request(raw=b"{}", headers=[("content-length", "999999")])
            )
            self.assertEqual(result.status_code, 413)
        self.assertEqual(client.requests, [])

    async def test_unconfigured_provider_or_model_is_503(self):
        for overrides in ({"PROVIDER_BASE_URL": ""},
                          {"PROVIDER_BASE_URL": "ftp://x"},
                          {"MODEL_MAP": {"proxy": ""}}):
            client = FakeClient()
            with patched(client, **overrides):
                result = await proxy.chat(make_request(TITLE_BODY))
            self.assertEqual(result.status_code, 503)
            self.assertEqual(client.requests, [])

    async def test_memory_failure_and_mutation_fail_open(self):
        async def boom(body, cwd):
            body["messages"] = [{"role": "system", "content": "corrupt"}]
            raise RuntimeError("cognee down")

        client = FakeClient([FakeResponse([OK_SSE])])
        with patched(client, inject_memory=boom) as (recorded, _):
            result = await proxy.chat(make_request(USER_BODY))
            await consume(result)
        sent = json.loads(client.requests[0].content)
        self.assertEqual(sent["messages"], USER_BODY["messages"])
        self.assertEqual(assistant_text(recorded), ["hi"])

    async def test_memory_timeout_and_session_failure_fail_open(self):
        async def slow(body, cwd):
            await asyncio.sleep(5)
            return body

        def bad_session(**kw):
            raise RuntimeError("db down")

        client = FakeClient([FakeResponse([OK_SSE])])
        with patched(client, inject_memory=slow, ensure_session=bad_session,
                     MEMORY_TIMEOUT_SECONDS=0.05):
            result = await proxy.chat(make_request(USER_BODY))
            body = await consume(result)
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"hi", body)

    async def test_title_request_skips_memory_and_session(self):
        inject = AsyncMock(side_effect=lambda body, cwd: body)
        body = {"model": "proxy", "stream": True, "messages": [
            {"role": "system", "content": [{"type": "text", "text": "You are a title generator."}]},
        ]}
        client = FakeClient([FakeResponse([OK_SSE])])
        with patched(client, inject_memory=inject):
            await consume(await proxy.chat(make_request(body)))
        inject.assert_not_called()

    async def test_auth_and_hop_by_hop_headers_not_forwarded(self):
        response = FakeResponse([OK_SSE], headers={
            "content-type": "text/event-stream", "set-cookie": "evil=1",
            "connection": "keep-alive", "content-length": "999",
            "transfer-encoding": "chunked", "x-request-id": "req-1",
            "x-ratelimit-remaining": "9",
        })
        client = FakeClient([response])
        headers = [
            ("authorization", "Bearer client-key"), ("cookie", "session=1"),
            ("connection", "keep-alive"), ("x-title", "my app"),
            ("openai-beta", "assistants=v2"),
        ]
        with patched(client) as (_, kwargs):
            result = await proxy.chat(make_request(TITLE_BODY, headers=headers))
            await consume(result)
        sent = client.requests[0].headers
        self.assertEqual(sent["authorization"], "Bearer secret-key")
        self.assertNotIn("cookie", sent)
        self.assertNotIn("connection", sent)
        self.assertEqual(sent["x-title"], "my app")
        self.assertEqual(sent["openai-beta"], "assistants=v2")
        self.assertEqual(str(client.requests[0].url),
                         "https://provider.example/v1/chat/completions")
        self.assertFalse(kwargs["trust_env"])
        self.assertFalse(kwargs["follow_redirects"])
        self.assertNotIn("set-cookie", result.headers)
        self.assertNotIn("transfer-encoding", result.headers)
        self.assertEqual(result.headers["x-request-id"], "req-1")
        self.assertEqual(result.headers["x-ratelimit-remaining"], "9")
        self.assertEqual(result.headers["cache-control"], "no-cache")

    async def test_no_provider_key_sends_no_authorization(self):
        client = FakeClient([FakeResponse([OK_SSE])])
        with patched(client, PROVIDER_API_KEY=""):
            await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertNotIn("authorization", client.requests[0].headers)

    async def test_sse_split_utf8_multiline_and_usage_passthrough(self):
        payload = (
            'data:{"choices":[{"delta":{"content":"hé"}}]}\r\n\r\n'
            'data: {"choices":[{"delta":\n'
            'data: {"content":"llo"}}]}\n\n'
            'data: {"choices":[],"usage":{"total_tokens":3}}\n\n'
            "data: [DONE]\n\n"
        ).encode()
        cut = payload.index("é".encode()) + 1  # split inside the utf-8 char
        client = FakeClient([FakeResponse([payload[:cut], payload[cut:]])])
        with patched(client) as (recorded, _):
            result = await proxy.chat(make_request(TITLE_BODY))
            body = await consume(result)
        self.assertEqual(body, payload)
        self.assertEqual(assistant_text(recorded), ["héllo"])

    async def test_sse_final_event_without_newline_or_done_recorded(self):
        chunk = b'data: {"choices":[{"delta":{"content":"end"}}]}'
        client = FakeClient([FakeResponse([chunk])])
        with patched(client) as (recorded, _):
            await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertEqual(assistant_text(recorded), ["end"])

    async def test_malformed_sse_events_never_break_stream(self):
        payload = (
            b"data: not-json\n\n"
            b"data: [1,2]\n\n"
            b'data: {"choices":"nope"}\n\n'
            b'data: {"choices":[{"delta":{"content":[{"type":"text","text":"A"},'
            b'123,{"type":"image_url"}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"B"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        client = FakeClient([FakeResponse([payload])])
        with patched(client) as (recorded, _):
            body = await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertEqual(body, payload)
        self.assertEqual(assistant_text(recorded), ["AB"])

    async def test_text_only_response_shape_still_works(self):
        client = FakeClient([TextOnlyResponse([OK_SSE.decode()])])
        with patched(client) as (recorded, _):
            body = await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertEqual(body, OK_SSE)
        self.assertEqual(assistant_text(recorded), ["hi"])

    async def test_midstream_error_emits_error_and_skips_recording(self):
        response = FakeResponse([
            b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n',
            httpx.ReadTimeout("slow"),
        ])
        client = FakeClient([response])
        with patched(client) as (recorded, _):
            body = await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertIn(b"upstream_timeout", body)
        self.assertEqual(assistant_text(recorded), [])
        self.assertTrue(response.closed and client.closed)

    async def test_client_disconnect_closes_upstream_skips_recording(self):
        response = FakeResponse([OK_SSE, OK_SSE])
        client = FakeClient([response])
        with patched(client) as (recorded, _):
            result = await proxy.chat(make_request(TITLE_BODY))
            iterator = result.body_iterator
            await anext(iterator)
            await iterator.aclose()
        self.assertTrue(response.closed and client.closed)
        self.assertEqual(assistant_text(recorded), [])

    async def test_stream_is_pull_based_backpressure(self):
        response = FakeResponse([b"data: a\n\n", b"data: b\n\n", b"data: c\n\n"])
        client = FakeClient([response])
        with patched(client):
            result = await proxy.chat(make_request(TITLE_BODY))
            iterator = result.body_iterator
            await anext(iterator)
            self.assertEqual(response.pulls, 1)
            await iterator.aclose()

    async def test_stream_byte_cap(self):
        response = FakeResponse([b'data: {"choices":[]}\n\n', b"x" * 200])
        client = FakeClient([response])
        with patched(client, MAX_STREAM_BYTES=64) as (recorded, _):
            body = await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertIn(b"upstream stream too large", body)
        self.assertTrue(response.closed)
        self.assertEqual(assistant_text(recorded), [])

    async def test_oversized_sse_event_dropped_from_recording_only(self):
        big = b'data: {"choices":[{"delta":{"content":"' + b"y" * 200 + b'"}}]}\n\n'
        client = FakeClient([FakeResponse([big, OK_SSE])])
        with patched(client, MAX_SSE_EVENT_CHARS=80) as (recorded, _):
            body = await consume(await proxy.chat(make_request(TITLE_BODY)))
        self.assertIn(b"y" * 200, body)  # still forwarded
        self.assertEqual(assistant_text(recorded), ["hi"])

    async def test_non_stream_json_recorded_and_accept_header(self):
        payload = json.dumps(
            {"choices": [{"message": {"content": "answer"}}]}
        ).encode()
        response = FakeResponse([payload], headers={"content-type": "application/json"})
        client = FakeClient([response])
        body = dict(TITLE_BODY, stream=False)
        with patched(client) as (recorded, _):
            result = await proxy.chat(make_request(body))
        self.assertEqual(result.body, payload)
        self.assertEqual(assistant_text(recorded), ["answer"])
        self.assertEqual(client.requests[0].headers["accept"], "application/json")

    async def test_non_stream_oversize_is_502(self):
        response = FakeResponse([b"x" * 100], headers={"content-type": "application/json"})
        client = FakeClient([response])
        with patched(client, MAX_RESPONSE_BYTES=10):
            result = await proxy.chat(make_request(dict(TITLE_BODY, stream=False)))
        self.assertEqual(result.status_code, 502)
        self.assertTrue(response.closed and client.closed)

    async def test_error_body_capped_and_status_preserved(self):
        response = FakeResponse([b"e" * 100], status=400,
                                headers={"content-type": "application/json",
                                         "retry-after": "3"})
        client = FakeClient([response])
        with patched(client, MAX_ERROR_BYTES=10):
            result = await proxy.chat(make_request(TITLE_BODY))
        self.assertEqual(result.status_code, 400)
        self.assertEqual(len(result.body), 10)
        self.assertEqual(result.headers["retry-after"], "3")
        self.assertTrue(response.closed and client.closed)

    async def test_error_body_read_failure_is_502(self):
        response = FakeResponse([b"part", httpx.ReadError("boom")], status=400)
        client = FakeClient([response])
        with patched(client):
            result = await proxy.chat(make_request(TITLE_BODY))
        self.assertEqual(result.status_code, 502)
        self.assertTrue(client.closed)

    async def test_transient_retry_closes_old_response_honours_retry_after(self):
        first = FakeResponse([b"slow down"], status=429,
                             headers={"retry-after": "0"})
        client = FakeClient([first, FakeResponse([OK_SSE])])
        with patched(client, fast_sleep=True):
            result = await proxy.chat(make_request(TITLE_BODY))
            await consume(result)
            delays = [c.args[0] for c in asyncio.sleep.call_args_list]
        self.assertEqual(delays, [0.0])
        self.assertTrue(first.closed)
        self.assertEqual(len(client.requests), 2)

    async def test_401_never_falls_back(self):
        client = FakeClient([FakeResponse([b"bad key"], status=401)])
        with patched(client, MODEL_FALLBACK=["secondary"], fast_sleep=True):
            result = await proxy.chat(make_request(TITLE_BODY))
        self.assertEqual(result.status_code, 401)
        self.assertEqual(len(client.requests), 1)

    async def test_fallback_chain_deduped(self):
        client = FakeClient([
            FakeResponse([b"no"], status=404),
            FakeResponse([b"no"], status=404),
            FakeResponse([OK_SSE]),
        ])
        fallbacks = ["secondary", "secondary", "primary", "third"]
        with patched(client, MODEL_FALLBACK=fallbacks, fast_sleep=True):
            await consume(await proxy.chat(make_request(TITLE_BODY)))
        models = [json.loads(r.content)["model"] for r in client.requests]
        self.assertEqual(models, ["primary", "secondary", "third"])

    async def test_transport_errors_map_to_504_and_502(self):
        for exc, status in [(httpx.ReadTimeout("t"), 504),
                            (httpx.ConnectError("c"), 502)]:
            client = FakeClient([exc])
            with patched(client):
                result = await proxy.chat(make_request(TITLE_BODY))
            self.assertEqual(result.status_code, status)
            self.assertTrue(client.closed)

    async def test_redirect_is_502_not_followed(self):
        response = FakeResponse([b""], status=302,
                                headers={"location": "https://evil.example/"})
        client = FakeClient([response])
        with patched(client, MODEL_FALLBACK=["secondary"]):
            result = await proxy.chat(make_request(TITLE_BODY))
        self.assertEqual(result.status_code, 502)
        self.assertEqual(len(client.requests), 1)
        self.assertTrue(response.closed and client.closed)

    def test_env_parsing_never_crashes_and_clamps(self):
        with patch.dict("os.environ", {"X_T": "not-a-number"}):
            self.assertEqual(proxy._env_float("X_T", 3.0, 1.0, 10.0), 3.0)
        with patch.dict("os.environ", {"X_T": "inf"}):
            self.assertEqual(proxy._env_float("X_T", 3.0, 1.0, 10.0), 3.0)
        with patch.dict("os.environ", {"X_T": "999"}):
            self.assertEqual(proxy._env_float("X_T", 3.0, 1.0, 10.0), 10.0)


