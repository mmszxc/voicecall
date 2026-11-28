"""Panel settings, strict one-time migration and reload lifecycle contract."""
import ast
import asyncio
from dataclasses import FrozenInstanceError
import importlib.util
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_config():
    import sys
    package = 'voicecall_config_test'
    server = package + '.server'
    for name in (package, server):
        if name not in sys.modules:
            module = types.ModuleType(name)
            module.__path__ = [str(ROOT if name == package else ROOT / 'server')]
            sys.modules[name] = module
    for name, filename in (('paths', 'server/paths.py'), ('plugin_config', 'server/plugin_config.py')):
        fullname = server + '.' + name
        spec = importlib.util.spec_from_file_location(fullname, ROOT / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[fullname] = module
        spec.loader.exec_module(module)
    return sys.modules[server + '.plugin_config']


class FakeConfig(dict):
    def __init__(self, data=None, *, save_raises=False, on_save=None):
        super().__init__(data or {})
        self.saves = 0
        self.save_raises = save_raises
        self.on_save = on_save

    def save_config(self):
        self.saves += 1
        if self.on_save:
            self.on_save()
        if self.save_raises:
            raise OSError('no permission')


class PluginConfigTests(unittest.TestCase):
    def setUp(self):
        self.module = load_config()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.switch_patch = patch.object(self.module, 'resolve_switch', side_effect=lambda name: self.data / name)
        self.switch_patch.start()
        self.addCleanup(self.switch_patch.stop)
        # Windows tests cannot create root-owned POSIX files; exercise the
        # migration parser independently, preserving real strict Linux checks.
        self.bytes_patch = patch.object(self.module, '_legacy_bytes',
                                        side_effect=lambda name: (self.data / name).read_bytes()
                                        if (self.data / name).is_file() else None)
        self.bytes_patch.start()
        self.addCleanup(self.bytes_patch.stop)

    def legacy(self, name, body):
        path = self.data / name
        path.write_bytes(body)
        path.chmod(0o600)
        return path

    def test_schema_defaults_match_immutable_settings_and_runtime(self):
        schema = json.loads((ROOT / '_conf_schema.json').read_text(encoding='utf8'))
        settings = self.module.load_settings(FakeConfig())
        for key, value in vars(settings).items():
            self.assertEqual(schema[key]['default'], value, key)
        with self.assertRaises(FrozenInstanceError):
            settings.http_port = 1234
        self.assertEqual((settings.history_trim_enabled, settings.history_trim_limit,
                          settings.tts_provider_id, settings.max_sessions), (True, 8, 'mimo_tts', 2))

    def test_invalid_type_range_nan_and_provider_fall_back_without_values_in_logs(self):
        bad = FakeConfig({'http_port': True, 'https_port': 70000, 'history_trim_limit': False,
                          'tts_provider_id': 'SECRET_BAD_PROVIDER',
                          'llm_total_timeout_s': float('inf'), 'max_sessions': 0})
        with self.assertLogs(self.module.__name__, 'WARNING') as log:
            settings = self.module.load_settings(bad)
        self.assertEqual(settings, self.module.VoiceCallSettings())
        joined = ' '.join(log.output)
        self.assertIn('VC_CONFIG field=tts_provider_id', joined)
        self.assertNotIn('SECRET_BAD_PROVIDER', joined)

    def test_migration_exact_values_only_once_and_reload_safe(self):
        self.legacy('history_trim_enabled', b'off\n')
        self.legacy('history_trim_limit', b'12\n')
        self.legacy('tts_provider_id', b'mimo_tts_clone\n')
        config = FakeConfig(on_save=lambda: self.assertFalse((self.data / '.config_migrated').exists()))
        self.assertTrue(self.module.migrate_legacy_switches(config))
        self.assertTrue((self.data / '.config_migrated').exists())
        self.assertEqual((config['history_trim_enabled'], config['history_trim_limit'],
                          config['tts_provider_id']), (False, 12, 'mimo_tts_clone'))
        self.assertEqual(config.saves, 1)
        self.assertFalse(self.module.migrate_legacy_switches(config))
        self.assertEqual(config.saves, 1)
        self.legacy('history_trim_limit', b'21')
        self.assertEqual(self.module.load_settings(config).history_trim_limit, 12)

    def test_panel_non_default_priority_and_absent_switches(self):
        self.legacy('history_trim_enabled', b'off')
        config = FakeConfig({'history_trim_enabled': False, 'tts_provider_id': 'mimo_tts_clone'})
        self.assertTrue(self.module.migrate_legacy_switches(config))
        self.assertEqual(config.saves, 0)
        self.assertEqual(config['tts_provider_id'], 'mimo_tts_clone')
        self.assertFalse(self.module.migrate_legacy_switches(config))

    def test_missing_legacy_files_marks_without_config_save(self):
        config = FakeConfig()
        self.assertTrue(self.module.migrate_legacy_switches(config))
        self.assertEqual(config.saves, 0)
        self.assertTrue((self.data / '.config_migrated').exists())
        self.assertFalse(self.module.migrate_legacy_switches(config))

    def test_invalid_files_ignored_and_failure_does_not_prevent_loading(self):
        self.legacy('history_trim_limit', b'999')
        self.legacy('tts_provider_id', b' mimo_tts_clone')
        config = FakeConfig()
        with self.assertLogs(self.module.__name__, 'WARNING'):
            self.assertTrue(self.module.migrate_legacy_switches(config))
        self.assertEqual(config.saves, 0)
        self.assertEqual(self.module.load_settings(config).history_trim_limit, 8)
        (self.data / '.config_migrated').unlink()
        self.legacy('history_trim_enabled', b'off')
        broken = FakeConfig(save_raises=True)
        with self.assertLogs(self.module.__name__, 'WARNING'):
            self.assertFalse(self.module.migrate_legacy_switches(broken))
        self.assertEqual(self.module.load_settings(broken).history_trim_enabled, True)
        self.assertFalse((self.data / '.config_migrated').exists())

    def test_marker_failure_after_save_preserves_import_and_retries(self):
        from unittest.mock import patch
        self.legacy('history_trim_limit', b'6')
        config = FakeConfig()
        original_open = self.module.os.open
        def fail_marker(path, *args, **kwargs):
            if str(path).endswith('.config_migrated'):
                raise OSError('marker unavailable')
            return original_open(path, *args, **kwargs)
        with patch.object(self.module.os, 'open', side_effect=fail_marker):
            with self.assertLogs(self.module.__name__, 'WARNING'):
                self.assertFalse(self.module.migrate_legacy_switches(config))
        self.assertEqual(config['history_trim_limit'], 6)
        self.assertEqual(config.saves, 1)
        self.assertFalse((self.data / '.config_migrated').exists())
        self.assertTrue(self.module.migrate_legacy_switches(config))
        self.assertEqual(config.saves, 1)
        self.assertTrue((self.data / '.config_migrated').exists())

    def test_max_sessions_bridge_counter_honors_settings(self):
        tree = ast.parse((ROOT / 'h_bridge.py').read_text(encoding='utf8'))
        bridge = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'VoiceCallBridge')
        methods = [node for node in bridge.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name in ('__init__', 'acquire', 'release')]
        node = ast.Module(body=[ast.ClassDef(name='Bridge', bases=[], keywords=[],
                                              body=methods, decorator_list=[])], type_ignores=[])
        class_code = compile(ast.fix_missing_locations(node), '<bridge>', 'exec')
        scope = {'asyncio': asyncio, 'MAX_SESSIONS': 2}
        exec(class_code, scope)
        async def exercise():
            bridge = scope['Bridge'](max_sessions=1)
            assert await bridge.acquire()
            assert not await bridge.acquire()
            await bridge.release()
            assert await bridge.acquire()
        asyncio.run(exercise())

    def test_first_deploy_fake_context_and_panel_overrides(self):
        class Context:
            pass
        plugin = next(node for node in ast.parse((ROOT / 'main.py').read_text(encoding='utf8')).body
                      if isinstance(node, ast.ClassDef) and node.name == 'VoiceCallPlugin')
        init = next(node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name == '__init__')
        class_def = ast.ClassDef(name='Concrete', bases=[ast.Name(id='Star', ctx=ast.Load())],
                                 keywords=[], body=[init], decorator_list=[])
        import shutil as _shutil
        from astrbot_plugin_voicecall.server.ffmpeg_path import resolve_ffmpeg as _resolve_ffmpeg
        scope = {'Star': type('Star', (), {'__init__': lambda self, context: setattr(self, 'context', context)}),
                 'Context': Context, 'AstrBotConfig': FakeConfig,
                 'VoiceCallSettings': self.module.VoiceCallSettings,
                 'load_settings': self.module.load_settings,
                 'migrate_legacy_switches': self.module.migrate_legacy_switches,
                 'VoiceCallBridge': lambda **kwargs: types.SimpleNamespace(max_sessions=kwargs['max_sessions']),
                 'web': types.SimpleNamespace(WebSocketResponse=object), 'asyncio': asyncio,
                 'shutil': _shutil, 'logger': __import__('logging').getLogger('test-plugin-init'),
                 'resolve_ffmpeg': _resolve_ffmpeg,
                 'PLUGIN_DIR': ROOT}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[class_def], type_ignores=[])),
                     '<main>', 'exec'), scope)
        config = FakeConfig({'http_port': 19080, 'https_enabled': False,
                             'history_trim_limit': 9, 'tts_provider_id': 'mimo_tts_clone',
                             'max_sessions': 3, 'llm_total_timeout_s': 42})
        instance = scope['Concrete'](Context(), config)
        self.assertEqual((instance.settings.http_port, instance.settings.https_enabled,
                          instance.settings.history_trim_limit, instance.settings.tts_provider_id,
                          instance.settings.max_sessions, instance.settings.llm_total_timeout_s),
                         (19080, False, 9, 'mimo_tts_clone', 3, 42))
        self.assertEqual(instance._bridge.max_sessions, 3)
        self.assertTrue((self.data / '.config_migrated').exists())

    def test_https_port_default_is_18443_not_443(self):
        settings = self.module.load_settings(FakeConfig())
        self.assertEqual(settings.https_port, 18443)

    def test_existing_443_https_port_config_is_preserved(self):
        # Saved config with explicit https_port=443 must not be overwritten by default change
        config = FakeConfig({'https_port': 443})
        settings = self.module.load_settings(config)
        self.assertEqual(settings.https_port, 443)

    def test_extra_san_default_is_empty_string(self):
        settings = self.module.load_settings(FakeConfig())
        self.assertEqual(settings.extra_san, "")

    def test_extra_san_accepts_any_string(self):
        config = FakeConfig({'extra_san': '203.0.113.10,voice.example.com'})
        settings = self.module.load_settings(config)
        self.assertEqual(settings.extra_san, '203.0.113.10,voice.example.com')

    def test_extra_san_invalid_type_falls_back_to_empty(self):
        config = FakeConfig({'extra_san': 12345})
        with self.assertLogs(self.module.__name__, 'WARNING') as log:
            settings = self.module.load_settings(config)
        self.assertEqual(settings.extra_san, "")
        self.assertIn('VC_CONFIG field=extra_san', ' '.join(log.output))

    def test_runtime_paths_do_not_read_switch_files(self):
        source = (ROOT / 'main.py').read_text(encoding='utf8')
        main = ast.parse(source)
        self.assertFalse(any(isinstance(node, ast.Name) and node.id == 'resolve_switch'
                             for node in ast.walk(main)))
        self.assertIn('self.settings.history_trim_enabled', source)
        self.assertIn('self.settings.tts_provider_id', source)
        self.assertIn('self.settings.max_sessions', source)


class ReloadTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def terminate_method():
        tree = ast.parse((ROOT / 'main.py').read_text(encoding='utf8'))
        plugin = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VoiceCallPlugin')
        terminate = next(n for n in plugin.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'terminate')
        scope = {'asyncio': asyncio, 'logger': __import__('logging').getLogger('k4-test')}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[terminate], type_ignores=[])),
                     'main.py', 'exec'), scope)
        return scope['terminate']

    async def test_two_real_aiohttp_port_rebinds(self):
        from aiohttp import web
        async def start():
            app = web.Application()
            app.router.add_get('/', lambda _: web.Response(text='up'))
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            port = next(iter(site._server.sockets)).getsockname()[1]
            return runner, port
        first, port = await start()
        await first.cleanup()
        for _ in range(2):
            app = web.Application()
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', port)
            await site.start()
            with self.assertRaises(OSError):
                duplicate_runner = web.AppRunner(web.Application())
                await duplicate_runner.setup()
                try:
                    await web.TCPSite(duplicate_runner, '127.0.0.1', port).start()
                finally:
                    await duplicate_runner.cleanup()
            await runner.cleanup()

    async def test_two_terminations_release_connections_runner_and_tasks(self):
        terminate = self.terminate_method()
        class Session:
            closed = False
            async def close(self):
                self.closed = True
        class WS:
            closed = False
            async def close(self, **kwargs):
                self.closed = True
        class Runner:
            cleaned = False
            async def cleanup(self):
                self.cleaned = True
        async def parked():
            await asyncio.Event().wait()
        for _ in range(2):
            obj = types.SimpleNamespace(_stopping=False, _ws_sessions={Session()},
                                        _websockets={WS()}, runner=Runner(), site=object(),
                                        https_site=object(), _server_task=None,
                                        _reap_tasks={asyncio.create_task(parked())},
                                        _last_voice_event=None)
            old_session = next(iter(obj._ws_sessions))
            old_ws = next(iter(obj._websockets))
            old_runner = obj.runner
            await terminate(obj)
            self.assertTrue(old_session.closed and old_ws.closed and old_runner.cleaned)
            self.assertTrue(obj._stopping)
            self.assertIsNone(obj.runner)
            self.assertFalse(obj._reap_tasks)
            await terminate(obj)

    async def test_event_without_runner_task_cleans_up_and_rebinds_twice(self):
        from aiohttp import web
        terminate = self.terminate_method()
        async def parked():
            await asyncio.Event().wait()
        for _ in range(2):
            runner = web.AppRunner(web.Application())
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            from test_streaming_event import load_event
            Event, _ = load_event()
            event = Event('test', asyncio.Event(), 'k4')
            self.assertFalse(hasattr(event, 'runner_task'))  # The live K3 failure.
            reap = asyncio.create_task(parked())
            obj = types.SimpleNamespace(_stopping=False, _ws_sessions=set(), _websockets=set(),
                                        runner=runner, site=site, https_site=None,
                                        _server_task=None, _reap_tasks={reap},
                                        _last_voice_event=event)
            await terminate(obj)
            self.assertTrue(obj._stopping)
            self.assertIsNone(obj.runner)
            self.assertIsNone(obj._last_voice_event)
            self.assertFalse(obj._reap_tasks)
            self.assertTrue(reap.done())
            await terminate(obj)
            replacement = web.AppRunner(web.Application())
            await replacement.setup()
            try:
                rebound = web.TCPSite(replacement, '127.0.0.1', port)
                await rebound.start()  # Fails if old listener was leaked.
            finally:
                await replacement.cleanup()

    async def test_active_streaming_cleanup_completes_before_listener_release(self):
        terminate = self.terminate_method()
        started = asyncio.Event()
        cleaning = asyncio.Event()
        unblock = asyncio.Event()
        events = []
        async def streaming():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await unblock.wait()
                events.append('stream_cleanup')
        class Runner:
            async def cleanup(self):
                events.append('runner_cleanup')
        task = asyncio.create_task(streaming())
        await started.wait()
        event = types.SimpleNamespace(streaming_task=task, done=asyncio.Event(),
                                      stop_event=lambda: events.append('event_stop'))
        obj = types.SimpleNamespace(_stopping=False, _ws_sessions=set(), _websockets=set(),
                                    runner=Runner(), site=object(), https_site=object(),
                                    _server_task=None, _reap_tasks=set(),
                                    _last_voice_event=event)
        shutdown = asyncio.create_task(terminate(obj))
        try:
            await asyncio.wait_for(cleaning.wait(), 0.3)
            self.assertFalse(shutdown.done())
            self.assertNotIn('runner_cleanup', events)
        finally:
            unblock.set()
            await asyncio.wait_for(shutdown, 0.3)
        self.assertTrue(task.done())
        self.assertEqual(events, ['event_stop', 'stream_cleanup', 'runner_cleanup'])

    async def test_server_task_is_cancelled_and_awaited_before_runner_cleanup(self):
        terminate = self.terminate_method()
        entered = asyncio.Event()
        cleaned = asyncio.Event()
        release = asyncio.Event()
        calls = []
        async def server():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
                await release.wait()
                calls.append('server_done')
        class Runner:
            async def cleanup(self):
                calls.append('runner_done')
        server_task = asyncio.create_task(server())
        await entered.wait()
        obj = types.SimpleNamespace(_stopping=False, _ws_sessions=set(), _websockets=set(),
                                    runner=Runner(), site=object(), https_site=object(),
                                    _server_task=server_task, _reap_tasks=set(),
                                    _last_voice_event=None)
        shutdown = asyncio.create_task(terminate(obj))
        try:
            await asyncio.wait_for(cleaned.wait(), 0.3)
            self.assertNotIn('runner_done', calls)
        finally:
            release.set()
            await asyncio.wait_for(shutdown, 0.3)
        self.assertTrue(server_task.done())
        self.assertEqual(calls, ['server_done', 'runner_done'])

    async def test_cleanup_failure_does_not_skip_remaining_stages(self):
        terminate = self.terminate_method()
        stages = []
        class BrokenSession:
            async def close(self):
                stages.append('session')
                raise OSError('do not log this message')
        class BrokenWS:
            async def close(self, **kwargs):
                stages.append('ws')
                raise ValueError('do not log this message')
        class BrokenEvent:
            streaming_task = None
            def stop_event(self):
                stages.append('event')
                raise RuntimeError('do not log this message')
        class BrokenRunner:
            async def cleanup(self):
                stages.append('runner')
                raise OSError('do not log this message')
        obj = types.SimpleNamespace(_stopping=False, _ws_sessions={BrokenSession()},
                                    _websockets={BrokenWS()}, runner=BrokenRunner(),
                                    site=object(), https_site=object(), _server_task=None,
                                    _reap_tasks=set(), _last_voice_event=BrokenEvent())
        with self.assertLogs('k4-test', 'WARNING') as logs:
            await terminate(obj)
        self.assertEqual(stages, ['session', 'ws', 'event', 'runner'])
        self.assertTrue(all('VC_ERROR' in line and 'error_type=' in line and
                            'do not log' not in line for line in logs.output))
        self.assertIsNone(obj.runner)
        self.assertFalse(obj._ws_sessions or obj._websockets)
        await terminate(obj)
