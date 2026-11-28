"""Local isolation tests: no AstrBot dependency, no network or production deployment."""
import ast
import asyncio
import logging
import json
import re
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

MAIN = Path(__file__).resolve().parents[1] / "main.py"
SOURCE = MAIN.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class Plain:
    def __init__(self, text):
        self.text = text


def chain(text, kind=None):
    return SimpleNamespace(type=kind, chain=[Plain(text)])


class FakeSplitter:
    def __init__(self):
        self.buffer = ""

    def feed(self, text):
        self.buffer += text
        return [text] if text.endswith("。") else []


class FakeEventBase:
    def __init__(self, *args):
        self.extra = {}
        self.unified_msg_origin = "voicecall:FriendMessage:voicecall-test"

    def set_extra(self, name, value):
        self.extra[name] = value

    def get_platform_name(self):
        return "voicecall"

    def get_platform_id(self):
        return "voicecall"

    def get_session_id(self):
        return "voicecall-test"

    def get_sender_id(self):
        return "voicecall-test"

    def stop_event(self):
        self.stopped = True


def load_event():
    nodes = []
    names = {"_voice_error_type", "_voice_error_prefix_pending", "_voice_json_error_type", "_voice_json_object_incomplete", "_voice_error_suffix_len", "_voice_plain_text"}
    for node in TREE.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(isinstance(target, ast.Name) and target.id.startswith("_VC_") for target in (node.targets if isinstance(node, ast.Assign) else [node.target])):
            nodes.append(node)
        if isinstance(node, ast.FunctionDef) and node.name in names:
            nodes.append(node)
        if isinstance(node, ast.ClassDef) and node.name == "VoiceCallEvent":
            node = ast.fix_missing_locations(ast.ClassDef(name=node.name, bases=[ast.Name(id="FakeEventBase", ctx=ast.Load())], keywords=[], body=node.body, decorator_list=[]))
            nodes.append(node)
    env = {
        "asyncio": asyncio, "uuid": uuid, "re": re, "json": json, "Plain": Plain, "SentenceSplitter": FakeSplitter,
        "FakeEventBase": FakeEventBase, "VC_STREAMING": True,
        "AstrBotMessage": SimpleNamespace, "MessageMember": SimpleNamespace,
        "MessageChain": lambda: SimpleNamespace(chain=[]),
        "MessageType": SimpleNamespace(FRIEND_MESSAGE="friend"), "VOICECALL_UMO": "voicecall:FriendMessage:voicecall-test",
        "PlatformMetadata": SimpleNamespace,
        "_VC_ERROR_REPLY": "抱歉，我这边出了点问题，请再说一次。",
        "logger": logging.getLogger("voice-test"), "_timing": lambda *a, **k: None,
        "_turn_context": SimpleNamespace(get=lambda: None),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(MAIN), "exec"), env)
    return env["VoiceCallEvent"], env


class StreamingEventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.Event, self.env = load_event()
        self.event = self.Event("hello", asyncio.Event(), "turn-1")

    async def drain(self):
        out = []
        while not self.event.text_queue.empty():
            value = self.event.text_queue.get_nowait()
            if value is not None:
                out.append(value)
        return out

    async def test_incremental_before_generator_finishes(self):
        gate = asyncio.Event()

        async def stream():
            yield chain("你好。")
            await gate.wait()
            yield chain("再见。")

        task = asyncio.create_task(self.event.send_streaming(stream()))
        self.assertEqual(await asyncio.wait_for(self.event.text_queue.get(), 1), "你好。")
        self.assertFalse(task.done())
        gate.set()
        await task
        self.assertEqual(await self.drain(), ["再见。"])

    async def test_generator_finalization_precedes_stream_completion(self):
        # Mirrors an agent runner persisting history at async-generator exit.
        history_saved = asyncio.Event()
        async def stream():
            try:
                yield chain("你好。")
            finally:
                history_saved.set()
        await self.event.send_streaming(stream())
        self.assertTrue(history_saved.is_set())
        self.assertTrue(self.event.done.is_set())

    async def test_special_chains_are_never_speech(self):
        async def stream():
            for kind in ("reasoning", "tool_call", "tool_result", "break", "aborted"):
                yield chain("secret", kind)
            yield chain("正常。")
        await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), ["正常。"])

    async def test_empty_and_exception(self):
        async def empty():
            if False:
                yield chain("never")
        await self.event.send_streaming(empty())
        self.assertEqual(await self.drain(), [])
        event = self.Event("hello", asyncio.Event(), "turn-2")
        async def failing():
            yield chain("你好。")
            raise ValueError("not for speech")
        await event.send_streaming(failing())
        self.assertIsInstance(event.stream_error, ValueError)
        queued = []
        while not event.text_queue.empty():
            queued.append(event.text_queue.get_nowait())
        self.assertEqual(queued, ["你好。", self.env["_VC_ERROR_REPLY"], None])

    async def test_error_chain_replaced_and_logged_without_message(self):
        async def stream():
            yield chain("Error occurred during AI execution.\nError Type: ValueError\nError Message: secret")
        with self.assertLogs("voice-test", "WARNING") as logs:
            await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), [self.env["_VC_ERROR_REPLY"]])
        self.assertIn("error_type=ValueError", logs.output[0])
        self.assertNotIn("secret", logs.output[0])

    async def test_new_error_log_and_voicecall_queue_do_not_contain_body(self):
        secret = "No available channel secret-mark"
        async def stream():
            yield chain("LLM response error: InternalServerError 503 - " + secret)
        with self.assertLogs("voice-test", "WARNING") as logs:
            await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), [self.env["_VC_ERROR_REPLY"]])
        self.assertNotIn(secret, "".join(logs.output))
        self.assertIn("error_type=LLMResponseError", "".join(logs.output))

    async def test_diagnostic_rule_table_and_normal_explanations(self):
        _, env = load_event()
        classify = env["_voice_error_type"]
        diagnostics = [
            "Error occurred during AI execution. Error Type: ValueError Error Message: secret",
            "LLM response error: InternalServerError 503 - No available channel",
            "LLM 响应错误: InternalServerError 503 - No available channel",
            "InternalServerError 503 - No available provider",
            "AuthenticationError: Error code: 401 - bad token",
            "PermissionDeniedError: Error code: 403 - denied",
            "APITimeoutError: upstream timed out",
            "APIConnectionError: network down",
            "Error code: 503 - {'error': 'No available channel'}",
            "Error code: 401 - Unauthorized",
            "LLM request timeout: waiting",
            '{"error": {"message": "Error code 503 No available channel"}}',
        ]
        for text in diagnostics:
            with self.subTest(text=text):
                self.assertIsNotNone(classify(text))
        for text in ["错误码 503 是什么意思？", "Error code: 503 means the service may be unavailable.",
                     "InternalServerError is a Python exception class.",
                     "The phrase LLM response error: means a failed request.",
                     "I received Error code: 503 - No available earlier, please explain."]:
            with self.subTest(normal=text):
                self.assertIsNone(classify(text))

    async def test_split_new_diagnostic_headers_never_enter_queue(self):
        diagnostics = [
            "LLM response error: InternalServerError 503 - No available channel",
            "LLM 响应错误: InternalServerError 503 - No available channel",
            "AuthenticationError: Error code: 401 - bad token",
            "APITimeoutError: upstream timed out",
            "Error code: 503 - No available channel",
            '{"error": {"message": "Error code 503 No available channel"}}',
        ]
        for text in diagnostics:
            for index in range(1, len(text)):
                with self.subTest(text=text[:24], index=index):
                    Event, env = load_event()
                    event = Event("ask", asyncio.Event(), "test")
                    async def stream():
                        yield chain(text[:index])
                        yield chain(text[index:])
                    await event.send_streaming(stream())
                    chunks = []
                    while not event.text_queue.empty():
                        chunks.append(event.text_queue.get_nowait())
                    self.assertEqual(chunks, [env["_VC_ERROR_REPLY"], None])
                    self.assertNotIn("No available", "".join(part or "" for part in chunks))

    async def test_all_rule_families_single_double_and_character_splits(self):
        _, env = load_event()
        cases = [
            "Error occurred during AI execution. Error Type: ValueError Error Message: private",
            "LLM response error: InternalServerError 503 - private",
            "LLM 响应错误: InternalServerError 503 - private",
            "LLM 响应错误：InternalServerError 503 - private",
            "API response error: upstream unavailable",
            "upstream request failed: upstream unavailable",
            "APIError: upstream unavailable",
            "InternalServerError 503 - upstream unavailable",
            "AuthenticationError: Error code: 401 - private",
            "PermissionDeniedError: Error code: 403 - private",
            "APITimeoutError: upstream timed out",
            "openai.APIConnectionError: network down",
            "LLM timeout: waiting",
            "API request connection error: network down",
            "upstream request timeout: waiting",
            "Error code: 401 - Unauthorized",
            "Error code: 403 - Forbidden",
            "Error code: 503 - No available channel",
            '{"error":{"message":"unavailable"}}',
            '{"detail":"network down"}',
        ]
        for text in cases:
            variants = [(text,)] + [(text[:index], text[index:])
                                    for index in range(1, len(text))]
            variants.append(tuple(text))
            for fragments in variants:
                with self.subTest(family=text[:35], split=tuple(len(part) for part in fragments)):
                    Event, env = load_event()
                    event = Event("ask", asyncio.Event(), "test")
                    async def stream():
                        for fragment in fragments:
                            yield chain(fragment)
                    await event.send_streaming(stream())
                    chunks = []
                    while not event.text_queue.empty():
                        chunks.append(event.text_queue.get_nowait())
                    self.assertEqual(chunks, [env["_VC_ERROR_REPLY"], None])
                    self.assertNotIn("private", "".join(str(chunk) for chunk in chunks))

    async def test_normal_answers_include_prefix_and_json_counterexamples(self):
        normals = [
            "抱歉，我可以解释这个词。", "错误代码 503 是什么？", "错误是程序中的一个状态。",
            "timeout 是指等待超时。", "upstream 在网络里是上游。", "API 可以通过身份认证。",
            "API error 的定义如下。", "LLM 是大语言模型。", "LLM response 可以包含纯文本。",
            "InternalServerError is an exception class.", "AuthenticationError 这个术语代表什么？",
            "Error code: 503 means the service is temporarily unavailable.",
            "I received Error code: 503 - No available earlier.", "This is normal text.",
            "Today we explain HTTP 401 and 403.", "ConnectionError is a Python class.",
            "HTTPError is a name, not an event.", "TimeoutError can be caught with try/except.",
            "请求超时是一种常见现象。", "上游服务错误可能是短暂的。",
            '{"error":null,"result":"ok"}', '{"error":false,"result":"ok"}',
            '{"error":"","result":"ok"}', '{"detail":null,"status":"ok"}',
        ]
        _, env = load_event()
        self.assertEqual(env["_VC_ERROR_PENDING_MAX"], 256)
        for text in normals:
            with self.subTest(normal=text):
                Event, env = load_event()
                self.assertIsNone(env["_voice_error_type"](text))
                event = Event("ask", asyncio.Event(), "test")
                async def stream():
                    for letter in text:
                        yield chain(letter)
                await event.send_streaming(stream())
                chunks = []
                while not event.text_queue.empty():
                    chunks.append(event.text_queue.get_nowait())
                self.assertEqual("".join(chunk for chunk in chunks if chunk), text)
                self.assertNotIn(env["_VC_ERROR_REPLY"], chunks)

    async def test_split_error_prefix_does_not_leak(self):
        async def stream():
            for text in ("Error", " occurred during AI", " execution.\nError Type: RuntimeError\nError Message: secret"):
                yield chain(text)
        await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), [self.env["_VC_ERROR_REPLY"]])

    async def test_incomplete_error_header_is_not_replaced(self):
        message = "Error occurred during AI execution. 这段讨论是例句。"
        async def stream():
            yield chain("Error occurred during AI execution.")
            yield chain(" 这段讨论是例句。")
        await self.event.send_streaming(stream())
        self.assertEqual("".join(await self.drain()), message)

    async def test_normal_mentions_error_fields_are_preserved(self):
        message = "排查时看 Error Type: ValueError 和 Error Message: 内容，正常说明。"
        async def stream():
            yield chain(message)
        await self.event.send_streaming(stream())
        self.assertEqual("".join(await self.drain()), message)
        self.env["VC_STREAMING"] = False
        other = self.Event("hello", asyncio.Event(), "turn-2")
        await other.send(chain(message))
        self.assertEqual(other.responses, [message])

    async def test_normal_error_like_prefix_is_not_dropped(self):
        async def stream():
            yield chain("Error")
            yield chain(" correction: all good。")
        await self.event.send_streaming(stream())
        self.assertEqual("".join(await self.drain()), "Error correction: all good。")

    async def test_non_text_send_does_not_end_stream(self):
        await self.event.send(SimpleNamespace(type="tool_call", chain=[]))
        self.assertFalse(self.event.text_queue.qsize())
        self.assertFalse(self.event.done.is_set())
        async def stream():
            yield chain("最终回复。")
        await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), ["最终回复。"])

    async def test_whole_send_error_and_normal(self):
        self.env["VC_STREAMING"] = False
        event = self.Event("hello", asyncio.Event(), "turn-3")
        await event.send(chain("Error occurred during AI execution.\nError Type: ValueError\nError Message: secret"))
        await event.send(chain("hello。"))
        self.assertEqual(event.responses, [self.env["_VC_ERROR_REPLY"], "hello。"])
        self.assertEqual(await self.drain(), [])

    async def test_whole_send_new_error(self):
        self.env["VC_STREAMING"] = False
        event = self.Event("hello", asyncio.Event(), "turn-4")
        await event.send(chain("LLM response error: InternalServerError 503 - No available"))
        await event.send(chain("Error code: 403 - Forbidden"))
        self.assertEqual(event.responses, [self.env["_VC_ERROR_REPLY"]] * 2)
        self.assertEqual(await self.drain(), [])

    async def test_first_fragment_error_type_split_at_arbitrary_boundary(self):
        async def stream():
            for text in ("Err", "or occurred during AI execution.\nError Ty",
                         "pe: ValueError\nError Message: secret"):
                yield chain(text)
        await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), [self.env["_VC_ERROR_REPLY"]])

    async def test_tool_component_mixed_with_plain_is_not_speech(self):
        message = SimpleNamespace(type=None, chain=[Plain("private"), object()])
        async def stream():
            yield message
        await self.event.send_streaming(stream())
        self.assertEqual(await self.drain(), [])

    async def test_closed_consumer_does_not_block_full_queue(self):
        self.event._consumer_closed = True
        self.event.discard_output = True
        for _ in range(self.event.text_queue.maxsize):
            self.event.text_queue.put_nowait("old")
        async def stream():
            yield chain("new。")
        await asyncio.wait_for(self.event.send_streaming(stream()), 1)
        self.assertTrue(self.event.done.is_set())

    async def test_streaming_task_is_owned_until_send_finally(self):
        gate = asyncio.Event()
        async def stream():
            yield chain("你好。")
            await gate.wait()
        task = asyncio.create_task(self.event.send_streaming(stream()))
        self.assertEqual(await self.event.text_queue.get(), "你好。")
        self.assertIs(self.event.streaming_task, task)
        gate.set()
        await task
        self.assertTrue(self.event.done.is_set())

    async def test_cancellation_unblocks_and_keeps_error_state(self):
        async def stream():
            yield chain("你好。")
            await asyncio.Event().wait()
        task = asyncio.create_task(self.event.send_streaming(stream()))
        self.assertEqual(await self.event.text_queue.get(), "你好。")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.event.done.is_set())


class TurnGateTests(unittest.IsolatedAsyncioTestCase):
    def make_plugin_methods(self, queue):
        plugin = next(node for node in TREE.body if isinstance(node, ast.ClassDef) and node.name == "VoiceCallPlugin")
        methods = [node for node in plugin.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name in ("_enqueue_synthetic_event", "_schedule_voice_reap")]
        Event, _ = load_event()
        logger = logging.getLogger("gate-test")
        env = {"asyncio": asyncio, "VoiceCallEvent": Event,
               "VOICECALL_UMO": "voicecall:FriendMessage:voicecall-test",
               "_VC_PREVIOUS_WAIT_SECONDS": 0.02, "_VC_ABANDON_SECONDS": 0.03,
               "logger": logger, "_timing": lambda *a, **k: None}
        exec(compile(ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[])), str(MAIN), "exec"), env)
        holder = SimpleNamespace(_voice_submit_lock=asyncio.Lock(), _last_voice_event=None,
                                 _stopping=False, _reap_tasks=set(),
                                 context=SimpleNamespace(get_event_queue=lambda: queue))
        holder._schedule_voice_reap = lambda event: env["_schedule_voice_reap"](holder, event)
        async def enqueue(text, turn):
            return await env["_enqueue_synthetic_event"](holder, text, turn)
        return holder, enqueue

    async def test_gate_waits_for_previous_event_done(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        first = await enqueue("first", "a")
        pending = asyncio.create_task(enqueue("second", "b"))
        await asyncio.sleep(0)
        self.assertEqual(queue.qsize(), 1)
        first.done.set()
        second = await pending
        self.assertEqual(queue.qsize(), 2)
        self.assertIs(holder._last_voice_event, second)

    async def test_gate_expiry_logs_overlap_and_forced_reap(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        first = await enqueue("first", "a")
        waiter = asyncio.Event()
        producer = asyncio.create_task(waiter.wait())
        await asyncio.sleep(0)
        first.streaming_task = producer
        with self.assertLogs("gate-test", "WARNING") as log:
            second = await asyncio.wait_for(enqueue("second", "b"), 0.25)
            self.assertIs(holder._last_voice_event, second)
            try:
                await asyncio.wait_for(producer, 0.3)
            except asyncio.CancelledError:
                pass
        self.assertTrue(producer.cancelled())
        self.assertTrue(first.done.is_set() is False)
        self.assertTrue(any("forced_reap=1" in line for line in log.output))
        self.assertTrue(any("count=1" in line for line in log.output))

    async def test_finished_streaming_task_without_done_is_defensively_released(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        first = await enqueue("finished", "a")
        async def finished():
            return None
        first.streaming_task = asyncio.create_task(finished())
        await first.streaming_task
        self.assertFalse(first.done.is_set())
        with self.assertLogs("gate-test", "WARNING") as log:
            holder._schedule_voice_reap(first)
            await asyncio.wait_for(first.done.wait(), 0.3)
        self.assertTrue(any("forced_reap=1" in line for line in log.output))
        self.assertFalse(any("runner_task_unavailable=1" in line for line in log.output))
        second = await asyncio.wait_for(enqueue("next", "b"), 0.25)
        second.done.set()

    async def test_streaming_reap_waits_for_streaming_finally_cleanup(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        first = await enqueue("first", "a")
        entered = asyncio.Event()
        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()
        async def stream():
            entered.set()
            try:
                await asyncio.Event().wait()
                yield chain("not reached")
            finally:
                cleanup_started.set()
                await allow_cleanup.wait()
        producer = asyncio.create_task(first.send_streaming(stream()))
        await asyncio.wait_for(entered.wait(), 0.2)
        holder._schedule_voice_reap(first)
        with self.assertLogs("gate-test", "WARNING") as log:
            await asyncio.wait_for(cleanup_started.wait(), 0.3)
        # The reaper cancels the streaming task, but must not release done
        # until send_streaming's own finally completes (including cleanup).
        self.assertTrue(cleanup_started.is_set())
        self.assertFalse(producer.done())
        self.assertFalse(first.done.is_set())
        allow_cleanup.set()
        with self.assertRaises(asyncio.CancelledError):
            await producer
        self.assertTrue(first.done.is_set())
        self.assertTrue(any("forced_reap=1" in line for line in log.output))
        with self.assertNoLogs("gate-test", "WARNING"):
            second = await asyncio.wait_for(enqueue("after cleanup", "b"), 0.25)
        second.done.set()

    async def test_unstarted_overlap_disconnect_reconnect_releases_predecessor(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        first = await enqueue("overlap", "a")
        # The browser disconnects before AstrBot starts send_streaming.
        # In this case stop_event prevents the only usual done.set path.
        holder._schedule_voice_reap(first)
        with self.assertLogs("gate-test", "WARNING") as log:
            await asyncio.wait_for(first.done.wait(), 0.3)
        self.assertTrue(any("runner_task_unavailable=1" in line for line in log.output))
        self.assertTrue(any("forced_reap=1" in line for line in log.output))
        self.assertIsNone(first.streaming_task)
        # A newly connected session must not hit the old event's 8s gate.
        with self.assertNoLogs("gate-test", "WARNING"):
            second = await asyncio.wait_for(enqueue("new session", "b"), 0.25)
        self.assertIs(holder._last_voice_event, second)
        second.done.set()
        with self.assertNoLogs("gate-test", "WARNING"):
            third = await asyncio.wait_for(enqueue("next turn", "c"), 0.25)
        self.assertIs(holder._last_voice_event, third)
        third.done.set()

    async def test_normal_completion_and_interruption_never_force_reap(self):
        queue = asyncio.Queue()
        holder, enqueue = self.make_plugin_methods(queue)
        completed = await enqueue("normal", "a")
        completed.done.set()  # normal send_streaming finally
        holder._schedule_voice_reap(completed)
        interrupted = await enqueue("interrupted", "b")
        interrupted.done.set()  # interrupted streaming_task finally
        holder._schedule_voice_reap(interrupted)
        with self.assertNoLogs("gate-test", "WARNING"):
            resumed = await asyncio.wait_for(enqueue("resumed", "c"), 0.25)
        self.assertFalse(holder._reap_tasks)
        resumed.done.set()


class ReplyStreamTests(unittest.IsolatedAsyncioTestCase):
    def make_reply(self, event):
        plugin = next(node for node in TREE.body if isinstance(node, ast.ClassDef) and node.name == "VoiceCallPlugin")
        websocket = next(node for node in plugin.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "websocket")
        reply = next(node for node in ast.walk(websocket) if isinstance(node, ast.AsyncFunctionDef) and node.name == "reply_stream")
        async def enqueue(text, turn):
            return event
        _, error_env = load_event()
        env = {"asyncio": asyncio, "VC_STREAMING": True, "_timing": lambda *a, **kw: None,
               "_voice_error_type": error_env["_voice_error_type"],
               "_VC_ERROR_REPLY": error_env["_VC_ERROR_REPLY"], "logger": logging.getLogger("reply-test"),
               "turn_var": SimpleNamespace(get=lambda: {"turn": "test"}),
               "ws": SimpleNamespace(send_json=lambda message: asyncio.sleep(0)),
               "self": SimpleNamespace(_enqueue_synthetic_event=enqueue, _stopping=False,
                                       settings=SimpleNamespace(llm_first_text_timeout_s=0.05,
                                                                llm_total_timeout_s=0.1),
                                       _schedule_voice_reap=lambda event: None)}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[reply], type_ignores=[])), str(MAIN), "exec"), env)
        return env["reply_stream"]

    async def test_empty_and_fallback_error_use_fixed_notice(self):
        Event, env = load_event()
        for response in [[], ["LLM response error: InternalServerError 503 - No available"]]:
            with self.subTest(response=response):
                event = Event("hello", asyncio.Event(), "test")
                event.responses = response
                await event.text_queue.put(None)
                reply = self.make_reply(event)
                self.assertEqual([part async for part in reply("ask", None)], [env["_VC_ERROR_REPLY"]])

    async def test_python_exception_fixed_voice_notice_then_next_turn_works(self):
        Event, env = load_event()
        broken = Event("first", asyncio.Event(), "first-turn")
        async def fail():
            raise ValueError("unrepeatable upstream error secret-mark")
            yield chain("not delivered")
        first = self.make_reply(broken)("first", None)
        with self.assertLogs("voice-test", "WARNING") as logs:
            producer = asyncio.create_task(broken.send_streaming(fail()))
            self.assertEqual([part async for part in first], [env["_VC_ERROR_REPLY"]])
            await producer
        self.assertNotIn("secret-mark", "".join(logs.output))
        self.assertNotIn("secret-mark", "".join(part for part in broken.responses))
        normal = Event("second", asyncio.Event(), "second-turn")
        async def succeed():
            yield chain("第二轮正常。")
        producer = asyncio.create_task(normal.send_streaming(succeed()))
        self.assertEqual([part async for part in self.make_reply(normal)("second", None)], ["第二轮正常。"])
        await producer

    async def test_first_chunk_precedes_completion_and_close_does_not_cancel_runner(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        reply = self.make_reply(event)("ask", None)
        first = asyncio.create_task(anext(reply))
        await asyncio.sleep(0)
        self.assertFalse(first.done())
        await event.text_queue.put("partial")
        self.assertEqual(await first, "partial")
        await reply.aclose()
        self.assertTrue(event.discard_output)
        self.assertTrue(event._consumer_closed)
        self.assertFalse(event.done.is_set())  # No scheduler task or generator cancellation.
        async def background():
            yield chain("completion。")
        await asyncio.wait_for(event.send_streaming(background()), 1)
        self.assertTrue(event.done.is_set())

    async def test_switch_off_uses_whole_reply(self):
        Event, env = load_event()
        event = Event("hello", asyncio.Event(), "test")
        reply = self.make_reply(event)
        reply.__globals__["VC_STREAMING"] = False
        reply.__globals__["self"]._submit_synthetic_event = lambda text, turn: asyncio.sleep(0, result=("whole reply", None))
        self.assertEqual([part async for part in reply("ask", None)], ["whole reply"])
        self.assertFalse(event.discard_output)

    async def test_first_text_deadline_notifies_and_reaps(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        reply_fn = self.make_reply(event)
        notices = []
        reaped = []
        async def send(message):
            notices.append(message)
        reply_fn.__globals__["ws"].send_json = send
        reply_fn.__globals__["self"]._schedule_voice_reap = reaped.append
        self.assertEqual([chunk async for chunk in reply_fn("ask", None)], [])
        self.assertEqual([notice["code"] for notice in notices], ["llm_timeout"])
        self.assertEqual(reaped, [event])
        self.assertTrue(event.discard_output)

    async def test_timeout_still_reaps_when_ws_notice_fails(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        reply_fn = self.make_reply(event)
        reaped = []
        async def fail(message):
            raise ConnectionError("closed")
        reply_fn.__globals__["ws"].send_json = fail
        reply_fn.__globals__["logger"] = logging.getLogger("voice-test")
        reply_fn.__globals__["self"]._schedule_voice_reap = reaped.append
        self.assertEqual([chunk async for chunk in reply_fn("ask", None)], [])
        self.assertEqual(reaped, [event])

    async def test_total_deadline_not_reset_by_new_chunks(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        reply_fn = self.make_reply(event)
        notices = []
        async def send(message):
            notices.append(message)
        reply_fn.__globals__["ws"].send_json = send
        async def producer():
            while not event.discard_output:
                await event.text_queue.put("x")
                await asyncio.sleep(0.004)
        task = asyncio.create_task(producer())
        try:
            got = [chunk async for chunk in reply_fn("ask", None)]
        finally:
            task.cancel()
        self.assertGreater(len(got), 1)
        self.assertEqual([notice["code"] for notice in notices], ["llm_timeout"])

    async def test_streamed_reply_chars_is_only_numeric_and_counts_chunks(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        metrics = []
        reply = self.make_reply(event)
        reply.__globals__["_timing"] = lambda turn, stage, **numbers: metrics.append((stage, numbers))
        await event.text_queue.put("你好。")
        await event.text_queue.put("再见。")
        await event.text_queue.put(None)
        self.assertEqual([chunk async for chunk in reply("ask", None)], ["你好。", "再见。"])
        self.assertEqual([m["reply_chars"] for stage, m in metrics if stage == "llm_done"], [6])
        self.assertTrue(all(isinstance(m["reply_chars"], int) for stage, m in metrics if stage == "llm_done"))

    async def test_normal_reply_consumes_to_event_sentinel(self):
        Event, _ = load_event()
        event = Event("hello", asyncio.Event(), "test")
        async def stream():
            yield chain("first。")
            yield chain("second。")
        producer = asyncio.create_task(event.send_streaming(stream()))
        reply = self.make_reply(event)("ask", None)
        self.assertEqual([chunk async for chunk in reply], ["first。", "second。"])
        await producer
        self.assertTrue(event.done.is_set())


if __name__ == "__main__":
    unittest.main()
