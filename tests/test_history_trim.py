"""Isolated voicecall history trimming tests; no AstrBot or live database access."""
import ast
import json
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
UMO = "voicecall:FriendMessage:voicecall-test"


def get_implementation():
    plugin = next(node for node in TREE.body if isinstance(node, ast.ClassDef) and node.name == "VoiceCallPlugin")
    hook = next(node for node in plugin.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "trim_voicecall_history")
    hook.decorator_list = []
    funcs = [node for node in TREE.body if isinstance(node, ast.FunctionDef)
             and node.name in ("_history_chars", "_voice_history_window", "_voice_history_trim_enabled", "_voice_history_limit")]
    _switch_files = {
        "history_trim_enabled": SimpleNamespace(read_text=lambda **k: "on"),
        "history_trim_limit": SimpleNamespace(read_text=lambda **k: "8"),
    }
    env = {"json": json, "logger": logging.getLogger("vc-history-test"),
           "VC_HISTORY_TRIM_ENABLED": True, "VOICECALL_HISTORY_LIMIT": 8,
           "resolve_switch": lambda name: _switch_files[name],
           "_switch_files": _switch_files,
           "VOICECALL_UMO": UMO, "AstrMessageEvent": object}
    exec(compile(ast.fix_missing_locations(ast.Module(body=funcs + [hook], type_ignores=[])), str(SOURCE), "exec"), env)
    return env


def turns(n):
    return [entry for i in range(n) for entry in
            ({"role": "user", "content": f"user-{i}"},
             {"role": "assistant", "content": f"assistant-{i}"})]


class HistoryTrimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = get_implementation()
        self.original = turns(12)
        self.request = SimpleNamespace(contexts=list(self.original), system_prompt="persona + LivingMemory")

    async def apply(self, umo=UMO):
        await self.env["trim_voicecall_history"](object(), SimpleNamespace(unified_msg_origin=umo), self.request)

    async def test_trims_8_complete_turns_and_logs_only_numbers(self):
        with self.assertLogs("vc-history-test", "INFO") as records:
            await self.apply()
        self.assertEqual(self.request.contexts, self.original[-16:])
        self.assertEqual(self.request.system_prompt, "persona + LivingMemory")
        self.assertIn("before=24 after=16", records.output[0])
        self.assertNotIn("user-", records.output[0])

    async def test_short_history_unchanged(self):
        self.request.contexts = turns(6)
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_tool_pair_preserved_inside_window(self):
        data = turns(9)
        data[14:16] = [
            {"role": "user", "content": "u"},
            {"role": "assistant", "tool_calls": [{"id": "call1"}]},
            {"role": "tool", "tool_call_id": "call1", "content": "result"},
            {"role": "assistant", "content": "answer"},
        ]
        self.request.contexts = data
        await self.apply()
        self.assertEqual(self.request.contexts[0]["role"], "user")
        pair = next(i for i, m in enumerate(self.request.contexts)
                    if m.get("tool_call_id") == "call1")
        self.assertEqual(self.request.contexts[pair - 1]["role"], "assistant")
        self.assertEqual(self.request.contexts[pair + 1]["role"], "assistant")
        self.assertTrue(any(x.get("tool_call_id") == "call1" for x in self.request.contexts))
        self.assertTrue(any(x.get("tool_calls") for x in self.request.contexts))

    async def test_non_voicecall_event_does_not_mutate(self):
        before = self.request.contexts
        await self.apply("qq:FriendMessage:somebody")
        self.assertIs(self.request.contexts, before)

    async def test_no_legal_user_boundary_is_refused(self):
        self.request.contexts = [{"role": "assistant", "content": "no user"}] * 20
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_system_or_developer_is_refused(self):
        for suspicious_role in ("system", "developer"):
            self.request.contexts = turns(12)
            self.request.contexts[2]["role"] = suspicious_role
            before = self.request.contexts
            await self.apply()
            self.assertIs(self.request.contexts, before)

    async def test_toggle_off_is_noop(self):
        self.env["_switch_files"]["history_trim_enabled"] = SimpleNamespace(read_text=lambda **k: "off")
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_switch_absent_uses_default_and_invalid_fails_closed(self):
        def missing(**kw):
            raise FileNotFoundError("absent")
        self.env["_switch_files"]["history_trim_enabled"] = SimpleNamespace(read_text=missing)
        self.env["VC_HISTORY_TRIM_ENABLED"] = False
        self.assertFalse(self.env["_voice_history_trim_enabled"]())
        self.env["VC_HISTORY_TRIM_ENABLED"] = True
        self.assertTrue(self.env["_voice_history_trim_enabled"]())
        self.env["_switch_files"]["history_trim_enabled"] = SimpleNamespace(read_text=lambda **k: "unknown")
        self.assertFalse(self.env["_voice_history_trim_enabled"]())

    async def test_configurable_limit_and_invalid_limit_fail_closed(self):
        self.env["_switch_files"]["history_trim_limit"] = SimpleNamespace(read_text=lambda **k: "6")
        await self.apply()
        self.assertEqual(self.request.contexts, self.original[-12:])
        self.request.contexts = list(self.original)
        self.env["_switch_files"]["history_trim_limit"] = SimpleNamespace(read_text=lambda **k: "999")
        with self.assertLogs("vc-history-test", "WARNING"):
            await self.apply()
        self.assertEqual(self.request.contexts, self.original)

    async def test_missing_limit_file_uses_default_and_bad_encoding_fails_closed(self):
        def missing(**kw):
            raise FileNotFoundError("absent")
        self.env["_switch_files"]["history_trim_limit"] = SimpleNamespace(read_text=missing)
        self.assertEqual(self.env["_voice_history_limit"](), 8)
        def unreadable(**kw):
            raise UnicodeError("bad encoding")
        self.env["_switch_files"]["history_trim_limit"] = SimpleNamespace(read_text=unreadable)
        with self.assertLogs("vc-history-test", "WARNING"):
            await self.apply()
        self.assertEqual(self.request.contexts, self.original)

    async def test_unpaired_tool_refused(self):
        self.request.contexts[-2:] = [
            {"role": "user", "content": "u"},
            {"role": "tool", "tool_call_id": "orphan", "content": "t"},
        ]
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_assistant_tool_call_without_result_refused(self):
        self.request.contexts = turns(12)
        self.request.contexts[-1] = {"role": "assistant", "tool_calls": [{"id": "pending"}]}
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_discarded_old_turn_orphan_tool_refused(self):
        self.request.contexts = turns(12)
        self.request.contexts[1] = {"role": "tool", "tool_call_id": "orphan-old", "content": "t"}
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_discarded_old_turn_unclosed_tool_calls_refused(self):
        self.request.contexts = turns(12)
        self.request.contexts[1] = {"role": "assistant", "tool_calls": [{"id": "pending-old"}]}
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_short_history_with_orphan_tool_refused(self):
        self.request.contexts = turns(4)
        self.request.contexts[1] = {"role": "tool", "tool_call_id": "orphan-short"}
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)
        result, status = self.env["_voice_history_window"](before, 8)
        self.assertEqual(status, "unpaired_tool")
        self.assertIs(result, before)

    async def test_tool_result_from_previous_turn_refused(self):
        self.request.contexts = turns(12)
        self.request.contexts[-2:] = [{"role": "user", "content": "u"},
                                     {"role": "tool", "tool_call_id": "old", "content": "t"}]
        before = self.request.contexts
        await self.apply()
        self.assertIs(self.request.contexts, before)

    async def test_simulated_runner_saves_window_plus_new_messages(self):
        # Simulate AstrBot v4.29.4 runner input/output contract (see deployment
        # review: astr_main_agent.py:1713-1715, tool_loop_agent_runner.py:314-329,
        # internal.py:457-467, 504-529 and 586-589). This is NOT an integration test.
        stored = list(self.original)
        await self.apply()
        runner_messages = [*self.request.contexts, {"role": "user", "content": "new"}]
        runner_messages.append({"role": "assistant", "content": "reply"})
        stored = json.loads(json.dumps(runner_messages, ensure_ascii=False))
        self.assertEqual(stored, [*self.original[-16:],
                                  {"role": "user", "content": "new"},
                                  {"role": "assistant", "content": "reply"}])
        self.assertEqual(len(self.original), 24)  # Original snapshot remains intact.


if __name__ == "__main__":
    unittest.main()
