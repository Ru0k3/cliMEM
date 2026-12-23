"""Protocol translation tests: Anthropic Messages + OpenAI Responses.

Mocked upstream + memory (fakes shared with test_cov_proxy), no live calls.
Covers request/response translation both ways, streaming event sequences,
tool calls (incl. Responses custom tools), error shapes, malformed input,
and that memory/session/auth/cap behaviour matches the chat path.
"""

import json
import os
import sys
import unittest

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cov_proxy import FakeClient, FakeResponse, consume, make_request, patched  # noqa: E402

from app import proxy, translate  # noqa: E402
from app.translate import TranslateError  # noqa: E402

JSON_HEADERS = {"content-type": "application/json"}


def chat_reply(content="hello", tool_calls=None, finish="stop", usage=None):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return json.dumps({
        "id": "chatcmpl-1", "choices": [{"message": message,
                                         "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7,
                           "prompt_tokens_details": {"cached_tokens": 3}},
    }).encode()


def tool_call(call_id="call_1", name="get_weather", arguments='{"city": "Paris"}'):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def sse_events(raw: bytes):
    events = []
    for block in raw.decode().split("\n\n"):
        if not block.strip():
            continue
        name, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        events.append((name, json.loads("\n".join(data))))
    return events


ANTHROPIC_BODY = {
    "model": "claude-x", "max_tokens": 1024, "temperature": 0.5,
    "system": [{"type": "text", "text": "You are helpful.",
                "cache_control": {"type": "ephemeral"}}],
    "messages": [{"role": "user", "content": "weather?"}],
    "tools": [{"name": "get_weather", "description": "weather",
               "input_schema": {"type": "object",
                                "properties": {"city": {"type": "string"}}}}],
}
RESPONSES_BODY = {
    "model": "gpt-x", "instructions": "You are helpful.",
    "input": "weather?",
    "tools": [{"type": "function", "name": "get_weather",
               "description": "weather",
               "parameters": {"type": "object",
                              "properties": {"city": {"type": "string"}}}}],
}
MODEL_MAP = {"claude-x": "primary", "gpt-x": "primary"}


class AnthropicRequestTests(unittest.TestCase):
    def test_full_request_translation(self):
        body = {
            "model": "claude-x", "max_tokens": 99, "temperature": 0.2,
            "top_p": 0.9, "stop_sequences": ["STOP"], "stream": True,
            "system": "sys prompt",
            "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image", "source": {"type": "base64",
                     "media_type": "image/png", "data": "aGk="}},
                    {"type": "thinking", "thinking": "secret"},
                ]},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
                     "input": {"city": "Paris"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1",
                     "content": [{"type": "text", "text": "sunny"}]},
                    {"type": "text", "text": "thanks"},
                ]},
            ],
            "tools": [
                {"name": "get_weather", "description": "w",
                 "input_schema": {"type": "object", "properties": {}}},
                {"type": "web_search_20250305", "name": "web_search"},
            ],
            "tool_choice": {"type": "tool", "name": "get_weather",
                            "disable_parallel_tool_use": True},
        }
        chat, model = translate.anthropic_to_chat(body)
        self.assertEqual(model, "claude-x")
        self.assertEqual(chat["max_tokens"], 99)
        self.assertEqual(chat["stop"], ["STOP"])
        self.assertTrue(chat["stream"])
        self.assertEqual(chat["parallel_tool_calls"], False)
        self.assertEqual(chat["tool_choice"],
                         {"type": "function", "function": {"name": "get_weather"}})
        self.assertEqual([t["function"]["name"] for t in chat["tools"]],
                         ["get_weather"])  # server tool dropped
        msgs = chat["messages"]
        self.assertEqual(msgs[0], {"role": "system", "content": "sys prompt"})
        self.assertEqual(msgs[1]["content"][1]["image_url"]["url"],
                         "data:image/png;base64,aGk=")
        self.assertNotIn("secret", json.dumps(msgs))  # thinking dropped
        self.assertEqual(msgs[2]["tool_calls"][0]["id"], "toolu_1")
        self.assertEqual(json.loads(
            msgs[2]["tool_calls"][0]["function"]["arguments"]), {"city": "Paris"})
        self.assertEqual(msgs[3], {"role": "tool", "tool_call_id": "toolu_1",
                                   "content": "sunny"})
        self.assertEqual(msgs[4], {"role": "user", "content": "thanks"})

    def test_tool_choice_variants_and_error_result(self):
        for choice, expected in [({"type": "auto"}, "auto"),
                                 ({"type": "any"}, "required"),
                                 ({"type": "none"}, "none")]:
            chat, _ = translate.anthropic_to_chat({
                "model": "m", "tool_choice": choice,
                "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(chat["tool_choice"], expected)
        chat, _ = translate.anthropic_to_chat({
            "model": "m", "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "boom"}]}]})
        self.assertEqual(chat["messages"][0]["content"], "Error: boom")

    def test_malformed_requests_raise(self):
        for body in ({"messages": []}, {"messages": "x"},
                     {"messages": [{"role": "root", "content": "hi"}]},
                     {"messages": [{"role": "user", "content": 42}]},
                     {"model": ["x"], "messages": [{"role": "user",
                                                     "content": "hi"}]},
                     {"messages": [{"role": "user", "content": "hi"}],
                      "tools": [{"description": "no name"}]}):
            with self.subTest(body=body):
                with self.assertRaises(TranslateError):
                    translate.anthropic_to_chat(body)

    def test_response_translation(self):
        obj = json.loads(chat_reply("sunny", [tool_call()], finish="tool_calls"))
        reply = translate.chat_to_anthropic(obj, "claude-x")
        self.assertTrue(reply["id"].startswith("msg_"))
        self.assertEqual(reply["type"], "message")
        self.assertEqual(reply["model"], "claude-x")
        self.assertEqual(reply["stop_reason"], "tool_use")
        self.assertEqual(reply["content"][0], {"type": "text", "text": "sunny"})
        self.assertEqual(reply["content"][1]["input"], {"city": "Paris"})
        self.assertEqual(reply["usage"]["input_tokens"], 11)
        self.assertEqual(reply["usage"]["cache_read_input_tokens"], 3)

    def test_stop_reason_mapping_and_bad_arguments(self):
        for finish, expected in [("stop", "end_turn"), ("length", "max_tokens"),
                                 ("content_filter", "refusal")]:
            obj = json.loads(chat_reply("x", finish=finish))
            self.assertEqual(
                translate.chat_to_anthropic(obj, "m")["stop_reason"], expected)
        obj = json.loads(chat_reply("", [tool_call(arguments="not json")],
                                    finish="stop"))
        reply = translate.chat_to_anthropic(obj, "m")
        self.assertEqual(reply["stop_reason"], "tool_use")  # tools present
        self.assertEqual(reply["content"][0]["input"],
                         {"_unparsed_arguments": "not json"})
        with self.assertRaises(TranslateError):
            translate.chat_to_anthropic({"choices": []}, "m")


class ResponsesRequestTests(unittest.TestCase):
    def test_full_request_translation(self):
        body = {
            "model": "gpt-x", "instructions": "be brief",
            "max_output_tokens": 55, "temperature": 0.1,
            "parallel_tool_calls": False,
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "dev rules"}]},
                {"type": "message", "role": "user", "content": "weather?"},
                {"type": "reasoning", "id": "rs_1", "summary": []},
                {"type": "function_call", "call_id": "call_1",
                 "name": "get_weather", "arguments": '{"city": "Paris"}'},
                {"type": "function_call", "call_id": "call_2",
                 "name": "get_time", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call_1",
                 "output": "sunny"},
                {"type": "function_call_output", "call_id": "call_2",
                 "output": [{"type": "input_text", "text": "noon"}]},
                {"type": "custom_tool_call", "call_id": "call_3",
                 "name": "apply_patch", "input": "*** Begin Patch"},
                {"type": "custom_tool_call_output", "call_id": "call_3",
                 "output": "ok"},
            ],
            "tools": [
                {"type": "function", "name": "get_weather",
                 "parameters": {"type": "object", "properties": {}}},
                {"type": "custom", "name": "apply_patch",
                 "description": "patch files"},
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "function", "name": "get_weather"},
        }
        chat, model, custom = translate.responses_to_chat(body)
        self.assertEqual((model, custom), ("gpt-x", {"apply_patch"}))
        self.assertEqual(chat["max_tokens"], 55)
        self.assertEqual(chat["parallel_tool_calls"], False)
        self.assertEqual([t["function"]["name"] for t in chat["tools"]],
                         ["get_weather", "apply_patch"])  # built-in dropped
        msgs = chat["messages"]
        self.assertEqual(msgs[0], {"role": "system", "content": "be brief"})
        self.assertEqual(msgs[1]["role"], "system")  # developer -> system
        # Consecutive function calls merge into one assistant message.
        self.assertEqual([c["id"] for c in msgs[3]["tool_calls"]],
                         ["call_1", "call_2"])
        self.assertEqual(msgs[4], {"role": "tool", "tool_call_id": "call_1",
                                   "content": "sunny"})
        self.assertEqual(msgs[5]["content"], "noon")
        self.assertEqual(json.loads(
            msgs[6]["tool_calls"][0]["function"]["arguments"]),
            {"input": "*** Begin Patch"})
        self.assertEqual(msgs[7]["content"], "ok")

    def test_string_input_and_json_schema(self):
        chat, _, _ = translate.responses_to_chat({
            "model": "m", "input": "hi",
            "text": {"format": {"type": "json_schema", "name": "r",
                                "schema": {"type": "object"}, "strict": True}}})
        self.assertEqual(chat["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(chat["response_format"]["json_schema"]["name"], "r")

    def test_malformed_and_previous_response_id_raise(self):
        for body in ({"input": 42}, {"input": []}, {},
                     {"input": "hi", "previous_response_id": "resp_1"},
                     {"input": [{"type": "message", "role": "root",
                                 "content": "hi"}]},
                     {"input": "hi", "tools": [{"type": "function"}]}):
            with self.subTest(body=body):
                with self.assertRaises(TranslateError):
                    translate.responses_to_chat(body)

    def test_response_translation(self):
        obj = json.loads(chat_reply("sunny", [
            tool_call(),
            tool_call("call_2", "apply_patch", '{"input": "*** Begin Patch"}'),
        ], finish="tool_calls"))
        reply = translate.chat_to_responses(obj, "gpt-x", {"apply_patch"})
        self.assertTrue(reply["id"].startswith("resp_"))
        self.assertEqual(reply["object"], "response")
        self.assertEqual(reply["status"], "completed")
        self.assertEqual([i["type"] for i in reply["output"]],
                         ["message", "function_call", "custom_tool_call"])
        self.assertEqual(reply["output"][0]["content"][0]["text"], "sunny")
        self.assertEqual(reply["output"][1]["call_id"], "call_1")
        self.assertEqual(reply["output"][2]["input"], "*** Begin Patch")
        self.assertEqual(reply["usage"]["total_tokens"], 18)

    def test_incomplete_on_length(self):
        obj = json.loads(chat_reply("partial", finish="length"))
        reply = translate.chat_to_responses(obj, "m", set())
        self.assertEqual(reply["status"], "incomplete")
        self.assertEqual(reply["incomplete_details"],
                         {"reason": "max_output_tokens"})


class ErrorAndParserTests(unittest.TestCase):
    def test_error_shapes(self):
        self.assertEqual(translate.anthropic_error(429, "slow"), {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "slow"}})
        self.assertEqual(translate.anthropic_error(502, "x")["error"]["type"],
                         "api_error")
        err = translate.openai_error(400, "bad")["error"]
        self.assertEqual(err, {"message": "bad",
                               "type": "invalid_request_error",
                               "param": None, "code": None})
        self.assertEqual(translate.extract_error_message(
            b'{"error": {"message": "nope"}}'), "nope")
        self.assertIsNone(translate.extract_error_message(b"not json"))

    def test_sse_parser_split_malformed_done(self):
        parser = translate.SseParser()
        self.assertEqual(parser.feed('data: {"a":'), [])
        self.assertEqual(parser.feed(' 1}\n\ndata: nope\n\n'), [{"a": 1}])
        self.assertEqual(parser.feed("data: [DONE]\n\n"), ["[DONE]"])
        self.assertEqual(parser.finish(), [])

    def test_assemble_chat(self):
        chunks = [
            {"choices": [{"delta": {"content": "he"}}]},
            {"choices": [{"delta": {"content": "llo", "tool_calls": [
                {"index": 0, "id": "c1", "function": {
                    "name": "f", "arguments": '{"x"'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": ": 1}"}}]},
                "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 2}},
        ]
        obj = translate.assemble_chat(chunks)
        message = obj["choices"][0]["message"]
        self.assertEqual(message["content"], "hello")
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"],
                         '{"x": 1}')
        self.assertEqual(obj["usage"]["prompt_tokens"], 1)


class AnthropicProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_stream_memory_session_and_auth(self):
        async def inject(body, cwd):
            body = dict(body)
            body["messages"] = [{"role": "system", "content": "MEMORY"}] \
                + body["messages"]
            return body

        client = FakeClient([FakeResponse(
            [chat_reply("sunny", [tool_call()], finish="tool_calls")],
            headers=JSON_HEADERS)])
        headers = [("authorization", "Bearer client-key"),
                   ("x-api-key", "client-anthropic-key"),
                   ("anthropic-version", "2023-06-01")]
        with patched(client, MODEL_MAP=MODEL_MAP,
                     inject_memory=inject) as (recorded, _):
            result = await proxy.anthropic_messages(
                make_request(ANTHROPIC_BODY, headers=headers))
        self.assertEqual(result.status_code, 200)
        reply = json.loads(result.body)
        self.assertEqual(reply["content"][1]["type"], "tool_use")
        self.assertEqual(reply["model"], "claude-x")  # requested, not upstream
        sent = json.loads(client.requests[0].content)
        self.assertEqual(sent["model"], "primary")  # alias resolved
        self.assertEqual(sent["messages"][0]["content"], "MEMORY")
        self.assertEqual(sent["messages"][1]["content"], "You are helpful.")
        self.assertEqual(sent["tools"][0]["function"]["name"], "get_weather")
        sent_headers = client.requests[0].headers
        self.assertEqual(sent_headers["authorization"], "Bearer secret-key")
        self.assertNotIn("x-api-key", sent_headers)  # client auth stays local
        self.assertIn(("user", "weather?"), recorded)
        self.assertIn(("assistant", "sunny"), recorded)

    async def test_stream_text_and_tool_call(self):
        chunks = [
            b'data: {"choices":[{"delta":{"content":"check"}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"id":"call_9","function":{"name":"get_weather",'
            b'"arguments":"{\\"city\\":"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"arguments":" \\"Paris\\"}"}}]},'
            b'"finish_reason":"tool_calls"}]}\n\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":11,'
            b'"completion_tokens":7}}\n\n',
            b"data: [DONE]\n\n",
        ]
        client = FakeClient([FakeResponse(chunks)])
        body = dict(ANTHROPIC_BODY, stream=True)
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.anthropic_messages(make_request(body))
            raw = await consume(result)
        events = sse_events(raw)
        self.assertEqual([name for name, _ in events], [
            "message_start", "content_block_start", "content_block_delta",
            "content_block_stop", "content_block_start",
            "content_block_delta", "content_block_delta",
            "content_block_stop", "message_delta", "message_stop"])
        self.assertEqual(events[0][1]["message"]["content"], [])
        self.assertEqual(events[4][1]["content_block"]["name"], "get_weather")
        partial = "".join(e[1]["delta"]["partial_json"] for e in events
                          if e[0] == "content_block_delta"
                          and e[1]["delta"]["type"] == "input_json_delta")
        self.assertEqual(json.loads(partial), {"city": "Paris"})
        self.assertEqual(events[-2][1]["delta"]["stop_reason"], "tool_use")
        self.assertEqual(events[-2][1]["usage"]["output_tokens"], 7)
        self.assertIn(("assistant", "check"), recorded)
        sent = json.loads(client.requests[0].content)
        self.assertEqual(sent["stream_options"], {"include_usage": True})

    async def test_stream_json_upstream_replayed_as_events(self):
        client = FakeClient([FakeResponse([chat_reply("hi there")],
                                          headers=JSON_HEADERS)])
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.anthropic_messages(
                make_request(dict(ANTHROPIC_BODY, stream=True)))
            events = sse_events(await consume(result))
        self.assertEqual(events[0][0], "message_start")
        self.assertEqual(events[-1][0], "message_stop")
        self.assertIn(("assistant", "hi there"), recorded)

    async def test_errors_anthropic_shape(self):
        # Malformed client request: 400, no upstream call.
        client = FakeClient()
        with patched(client, MODEL_MAP=MODEL_MAP):
            result = await proxy.anthropic_messages(
                make_request({"model": "claude-x", "messages": []}))
            result2 = await proxy.anthropic_messages(
                make_request(raw=b"{nope"))
        for res in (result, result2):
            self.assertEqual(res.status_code, 400)
            self.assertEqual(json.loads(res.body)["type"], "error")
        self.assertEqual(client.requests, [])

        # Upstream error: status + retry-after preserved, shape converted.
        # 429 is retryable once on the last model: queue both attempts.
        rate_limited = lambda: FakeResponse(  # noqa: E731
            [b'{"error": {"message": "slow down", "type": "rate_limit"}}'],
            status=429, headers={**JSON_HEADERS, "retry-after": "0"})
        client = FakeClient([rate_limited(), rate_limited()])
        with patched(client, MODEL_MAP=MODEL_MAP, fast_sleep=True):
            result = await proxy.anthropic_messages(make_request(ANTHROPIC_BODY))
        self.assertEqual(result.status_code, 429)
        self.assertEqual(json.loads(result.body), {
            "type": "error", "error": {"type": "rate_limit_error",
                                       "message": "slow down"}})
        self.assertEqual(result.headers["retry-after"], "0")

        # Malformed upstream success body: honest 502, not a fake reply.
        client = FakeClient([FakeResponse([b"<html>oops</html>"],
                                          headers=JSON_HEADERS)])
        with patched(client, MODEL_MAP=MODEL_MAP):
            result = await proxy.anthropic_messages(make_request(ANTHROPIC_BODY))
        self.assertEqual(result.status_code, 502)
        self.assertEqual(json.loads(result.body)["error"]["type"], "api_error")

    async def test_midstream_error_event_and_no_recording(self):
        response = FakeResponse([
            b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n',
            httpx.ReadTimeout("slow"),
        ])
        client = FakeClient([response])
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.anthropic_messages(
                make_request(dict(ANTHROPIC_BODY, stream=True)))
            events = sse_events(await consume(result))
        self.assertEqual(events[-1][0], "error")
        self.assertEqual(events[-1][1]["error"]["type"], "api_error")
        self.assertNotIn(("assistant", "part"), recorded)

    async def test_memory_failure_fails_open_and_cap(self):
        async def boom(body, cwd):
            raise RuntimeError("cognee down")

        client = FakeClient([FakeResponse([chat_reply("ok")],
                                          headers=JSON_HEADERS)])
        with patched(client, MODEL_MAP=MODEL_MAP, inject_memory=boom):
            result = await proxy.anthropic_messages(make_request(ANTHROPIC_BODY))
        self.assertEqual(result.status_code, 200)

        client = FakeClient()
        with patched(client, MODEL_MAP=MODEL_MAP, MAX_REQUEST_BYTES=10):
            result = await proxy.anthropic_messages(make_request(ANTHROPIC_BODY))
        self.assertEqual(result.status_code, 413)
        self.assertEqual(json.loads(result.body)["error"]["type"],
                         "request_too_large")
        self.assertEqual(client.requests, [])


class ResponsesProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_stream_function_and_custom_tool(self):
        body = dict(RESPONSES_BODY, tools=RESPONSES_BODY["tools"] + [
            {"type": "custom", "name": "apply_patch",
             "description": "patch"}])
        client = FakeClient([FakeResponse([chat_reply("", [
            tool_call(),
            tool_call("call_2", "apply_patch", '{"input": "*** Begin Patch"}'),
        ], finish="tool_calls")], headers=JSON_HEADERS)])
        headers = [("authorization", "Bearer client-key")]
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.openai_responses(
                make_request(body, headers=headers))
        self.assertEqual(result.status_code, 200)
        reply = json.loads(result.body)
        self.assertEqual([i["type"] for i in reply["output"]],
                         ["function_call", "custom_tool_call"])
        self.assertEqual(reply["model"], "gpt-x")
        sent = json.loads(client.requests[0].content)
        self.assertEqual(sent["model"], "primary")
        self.assertEqual(sent["messages"][0],
                         {"role": "system", "content": "You are helpful."})
        self.assertEqual(client.requests[0].headers["authorization"],
                         "Bearer secret-key")
        self.assertIn(("user", "weather?"), recorded)

    async def test_stream_text_and_function_call(self):
        chunks = [
            b'data: {"choices":[{"delta":{"content":"sun"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"ny"}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"id":"call_9","function":{"name":"get_weather",'
            b'"arguments":"{\\"city\\":"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"arguments":" \\"Paris\\"}"}}]},'
            b'"finish_reason":"tool_calls"}]}\n\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":11,'
            b'"completion_tokens":7}}\n\n',
            b"data: [DONE]\n\n",
        ]
        client = FakeClient([FakeResponse(chunks)])
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.openai_responses(
                make_request(dict(RESPONSES_BODY, stream=True)))
            events = sse_events(await consume(result))
        names = [name for name, _ in events]
        self.assertEqual(names, [
            "response.created", "response.in_progress",
            "response.output_item.added", "response.content_part.added",
            "response.output_text.delta", "response.output_text.delta",
            "response.output_text.done", "response.content_part.done",
            "response.output_item.done", "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done", "response.completed"])
        self.assertEqual([e[1]["sequence_number"] for e in events],
                         list(range(len(events))))
        self.assertTrue(all(name == data["type"] for name, data in events))
        deltas = "".join(e[1]["delta"] for e in events
                         if e[0] == "response.output_text.delta")
        self.assertEqual(deltas, "sunny")
        completed = events[-1][1]["response"]
        self.assertEqual(completed["status"], "completed")
        self.assertEqual([i["type"] for i in completed["output"]],
                         ["message", "function_call"])
        self.assertEqual(completed["output"][1]["arguments"],
                         '{"city": "Paris"}')
        self.assertEqual(completed["usage"]["output_tokens"], 7)
        self.assertIn(("assistant", "sunny"), recorded)

    async def test_non_stream_sse_upstream_folded(self):
        payload = (b'data: {"choices":[{"delta":{"content":"hi"},'
                   b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        client = FakeClient([FakeResponse([payload])])  # SSE headers
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.openai_responses(make_request(RESPONSES_BODY))
        reply = json.loads(result.body)
        self.assertEqual(reply["output"][0]["content"][0]["text"], "hi")
        self.assertIn(("assistant", "hi"), recorded)

    async def test_errors_openai_shape_and_fallback(self):
        client = FakeClient()
        with patched(client, MODEL_MAP=MODEL_MAP):
            result = await proxy.openai_responses(make_request(
                {"model": "gpt-x", "input": "hi",
                 "previous_response_id": "resp_1"}))
        self.assertEqual(result.status_code, 400)
        self.assertIn("previous_response_id",
                      json.loads(result.body)["error"]["message"])
        self.assertEqual(client.requests, [])

        client = FakeClient([FakeResponse(
            [b'{"error": {"message": "bad model"}}'], status=400,
            headers=JSON_HEADERS)])
        with patched(client, MODEL_MAP=MODEL_MAP):
            result = await proxy.openai_responses(make_request(RESPONSES_BODY))
        self.assertEqual(result.status_code, 400)
        self.assertEqual(json.loads(result.body)["error"]["message"],
                         "bad model")

        # Fallback chain applies to translated routes too.
        client = FakeClient([
            FakeResponse([b"no"], status=404, headers=JSON_HEADERS),
            FakeResponse([chat_reply("ok")], headers=JSON_HEADERS),
        ])
        with patched(client, MODEL_MAP=MODEL_MAP,
                     MODEL_FALLBACK=["secondary"], fast_sleep=True):
            result = await proxy.openai_responses(make_request(RESPONSES_BODY))
        self.assertEqual(result.status_code, 200)
        models = [json.loads(r.content)["model"] for r in client.requests]
        self.assertEqual(models, ["primary", "secondary"])

    async def test_midstream_error_event(self):
        response = FakeResponse([
            b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n',
            httpx.ReadError("boom"),
        ])
        client = FakeClient([response])
        with patched(client, MODEL_MAP=MODEL_MAP) as (recorded, _):
            result = await proxy.openai_responses(
                make_request(dict(RESPONSES_BODY, stream=True)))
            events = sse_events(await consume(result))
        self.assertEqual(events[-1][0], "error")
        self.assertNotIn(("assistant", "part"), recorded)


class StreamUnitTests(unittest.TestCase):
    def test_anthropic_empty_and_unnamed_tool_flush(self):
        stream = translate.AnthropicStream("m")
        events = sse_events(stream.start() + stream.finish())
        self.assertEqual([n for n, _ in events], [
            "message_start", "content_block_start", "content_block_stop",
            "message_delta", "message_stop"])
        self.assertEqual(events[-2][1]["delta"]["stop_reason"], "end_turn")

        stream = translate.AnthropicStream("m")
        raw = stream.start() + stream.feed({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]},
            "finish_reason": "tool_calls"}]}) + stream.finish()
        events = sse_events(raw)
        block = [e for e in events if e[0] == "content_block_start"][0]
        self.assertEqual(block[1]["content_block"]["name"], "unknown_tool")

    def test_responses_custom_tool_stream_and_empty(self):
        stream = translate.ResponsesStream("m", {"apply_patch"})
        raw = stream.start() + stream.feed({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "id": "call_1", "function": {
                "name": "apply_patch",
                "arguments": '{"input": "*** Begin Patch"}'}}]},
            "finish_reason": "tool_calls"}]}) + stream.finish()
        events = sse_events(raw)
        names = [n for n, _ in events]
        self.assertIn("response.custom_tool_call_input.delta", names)
        self.assertIn("response.custom_tool_call_input.done", names)
        completed = events[-1][1]["response"]
        self.assertEqual(completed["output"][0]["type"], "custom_tool_call")
        self.assertEqual(completed["output"][0]["input"], "*** Begin Patch")

        stream = translate.ResponsesStream("m", set())
        events = sse_events(stream.start() + stream.finish())
        self.assertEqual(events[-1][0], "response.completed")
        self.assertEqual(events[-1][1]["response"]["output"][0]["type"],
                         "message")


class RouteTests(unittest.TestCase):
    def test_routes_registered(self):
        paths = {route.path for route in proxy.router.routes}
        self.assertTrue({"/v1/chat/completions", "/v1/messages",
                         "/v1/responses"} <= paths)


if __name__ == "__main__":
    unittest.main()
