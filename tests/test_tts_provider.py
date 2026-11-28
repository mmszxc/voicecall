"""Isolated voicecall-only TTS provider selection; no AstrBot/network dependency."""
import ast
import asyncio
import logging
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / 'h_bridge.py'
MAIN = ROOT / 'main.py'


def source_function(path, name, env):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    if name == 'synthesize':
        plugin = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VoiceCallPlugin')
        ws = next(n for n in plugin.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'websocket')
        node = next(n for n in ast.walk(ws) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    else:
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), env)
    return env[name]


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'tts_provider_id'
        _p = self.path
        self.env = {'VC_TTS_PROVIDER_ID': 'mimo_tts',
                    '_VC_TTS_PROVIDER_IDS': frozenset(('mimo_tts', 'mimo_tts_clone')),
                    'resolve_switch': lambda name: _p,
                    'os': os, 'stat': stat}
        self.resolve = source_function(BRIDGE, 'voicecall_tts_provider_id', self.env)

    def resolve_root(self):
        """Emulate the root-owned production file on non-root developer machines."""
        actual_lstat, actual_fstat = os.lstat, os.fstat
        def root_lstat(path):
            original = actual_lstat(path)
            return SimpleNamespace(st_mode=original.st_mode, st_uid=0,
                                   st_dev=original.st_dev, st_ino=original.st_ino)
        def root_fstat(fd):
            original = actual_fstat(fd)
            return SimpleNamespace(st_mode=original.st_mode, st_uid=0,
                                   st_dev=original.st_dev, st_ino=original.st_ino)
        with patch.object(os, 'lstat', side_effect=root_lstat), patch.object(os, 'fstat', side_effect=root_fstat):
            return self.resolve()

    def resolve_simulated(self, mode=0o600, uid=0):
        metadata = os.lstat(self.path)
        forged = SimpleNamespace(st_uid=uid, st_mode=stat.S_IFREG | mode,
                                 st_dev=metadata.st_dev, st_ino=metadata.st_ino)
        with patch.object(os, 'lstat', return_value=forged), patch.object(os, 'fstat', return_value=forged):
            return self.resolve()

    def put(self, contents: bytes, mode: int = 0o600):
        self.path.write_bytes(contents)
        self.path.chmod(mode)

    def test_missing_and_legal_values(self):
        self.assertEqual(self.resolve_root(), 'mimo_tts')
        for content, expected in ((b'mimo_tts', 'mimo_tts'), (b'mimo_tts\n', 'mimo_tts'),
                                  (b'mimo_tts_clone', 'mimo_tts_clone'),
                                  (b'mimo_tts_clone\n', 'mimo_tts_clone')):
            self.put(content)
            self.assertEqual(self.resolve_simulated(), expected)

    def test_whitespace_multiline_crlf_empty_nul_non_ascii(self):
        bad = (b' mimo_tts_clone', b'mimo_tts_clone ', b'\nmimo_tts_clone',
               b'mimo_tts_clone\n\n', b'mimo_tts_clone\nBAD',
               b'mimo_tts_clone\r\n', b'mimo tts_clone', b'MIMO_TTS_CLONE',
               b'', b'mimo_tts_clone\x00', b'mimo_tts_clone\xff')
        for content in bad:
            with self.subTest(content=repr(content)):
                self.put(content)
                self.assertEqual(self.resolve_simulated(), 'mimo_tts')

    def test_bounded_read_65_and_one_million_bytes(self):
        for size in (65, 1_000_000):
            with self.subTest(size=size):
                self.put(b'mimo_tts_clone' + b'x' * size)
                self.assertEqual(self.resolve_simulated(), 'mimo_tts')
                reads = []
                real_fdopen = os.fdopen
                def tracked_fdopen(*args, **kwargs):
                    stream = real_fdopen(*args, **kwargs)
                    class Monitor:
                        def __enter__(self):
                            stream.__enter__()
                            return self
                        def read(self, length):
                            reads.append(length)
                            return stream.read(length)
                        def __exit__(self, *args):
                            return stream.__exit__(*args)
                    return Monitor()
                with patch.object(os, 'fdopen', side_effect=tracked_fdopen):
                    self.assertEqual(self.resolve_simulated(), 'mimo_tts')
                self.assertEqual(reads, [65])

    def test_symlink_and_directory_are_rejected(self):
        target = Path(self.folder.name) / 'safe'
        target.write_bytes(b'mimo_tts_clone')
        target.chmod(0o600)
        try:
            self.path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('symlink creation unavailable')
        self.assertEqual(self.resolve_root(), 'mimo_tts')
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual(self.resolve_root(), 'mimo_tts')

    def test_owner_permissions_and_unreadable(self):
        self.put(b'mimo_tts_clone', 0o600)
        real_lstat = os.lstat
        real_fstat = os.fstat
        for uid, mode in ((1, 0o600), (0, 0o644), (0, 0o666)):
            with self.subTest(uid=uid, mode=oct(mode)):
                metadata = real_lstat(self.path)
                forged = SimpleNamespace(st_uid=uid,
                    st_mode=stat.S_IFREG | mode, st_dev=metadata.st_dev, st_ino=metadata.st_ino)
                with patch.object(os, 'lstat', return_value=forged), patch.object(os, 'fstat', return_value=forged):
                    self.assertEqual(self.resolve(), 'mimo_tts')
        metadata = real_lstat(self.path)
        forged = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600,
                                 st_dev=metadata.st_dev, st_ino=metadata.st_ino)
        with patch.object(os, 'lstat', return_value=forged), patch.object(os, 'fstat', return_value=forged):
            self.assertEqual(self.resolve(), 'mimo_tts_clone')
        with patch.object(os, 'lstat', side_effect=PermissionError):
            self.assertEqual(self.resolve(), 'mimo_tts')
        with patch.object(os, 'open', side_effect=PermissionError):
            self.assertEqual(self.resolve(), 'mimo_tts')
        with patch.object(os, 'fstat', side_effect=PermissionError):
            self.assertEqual(self.resolve(), 'mimo_tts')
        with patch.object(os, 'fstat', return_value=SimpleNamespace(st_uid=0,
              st_mode=stat.S_IFREG | 0o600, st_dev=metadata.st_dev, st_ino=metadata.st_ino+1)):
            self.assertEqual(self.resolve(), 'mimo_tts')

    def test_hot_read_speed(self):
        self.put(b'mimo_tts_clone')
        metadata = os.lstat(self.path)
        forged = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600,
                                 st_dev=metadata.st_dev, st_ino=metadata.st_ino)
        with patch.object(os, 'lstat', return_value=forged), patch.object(os, 'fstat', return_value=forged):
            start = time.perf_counter()
            for _ in range(500):
                self.assertEqual(self.resolve(), 'mimo_tts_clone')
            elapsed = (time.perf_counter() - start) * 1000 / 500
        self.assertLess(elapsed, 0.3, f'mean read latency {elapsed:.3f} ms')


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def implementation(self, provider_id='mimo_tts', missing=False, fail=False):
        selected=[]; attempts=[]; log=[]; sent=[]
        marker=object()
        def get_provider_by_id(name):
            selected.append(name)
            return None if missing else marker
        async def tts(provider,text,ffmpeg_exe=None):
            attempts.append((provider,text))
            if fail: raise RuntimeError('sensitive token in failure')
            return b'\x00\x00'
        async def send_json(message):sent.append(message)
        state={'turn':'test-id','sentence':0}
        env={'asyncio':asyncio,'time':time,'logger':logging.getLogger('tts-provider-test'),
             'self':SimpleNamespace(context=SimpleNamespace(get_provider_by_id=get_provider_by_id),
                                    settings=SimpleNamespace(tts_provider_id=provider_id),
                                    _ffmpeg_exe=None),
             'turn_var':SimpleNamespace(get=lambda:state),'tts_to_pcm24':tts,
             '_timing':lambda *args,**kwargs:log.append((args,kwargs)),
             'ws':SimpleNamespace(send_json=send_json),'tts_error_turns':set()}
        synth=source_function(MAIN,'synthesize',env)
        return synth,selected,attempts,log,sent

    async def test_fixed_base_provider_and_numeric_logs(self):
        synth,selected,attempts,log,sent=self.implementation()
        result=await synth('private words')
        self.assertEqual(result,b'\x00\x00')
        self.assertEqual(selected,['mimo_tts'])
        self.assertEqual(len(attempts),1)
        self.assertEqual([x[0][1] for x in log],['tts_start','tts_end'])
        self.assertTrue(all(x[1]['provider_id']=='mimo_tts' for x in log))
        self.assertNotIn('private words',str(log))
        self.assertEqual(sent,[])

    async def test_hot_clone_switch_only_when_explicit(self):
        synth,selected,attempts,log,_=self.implementation('mimo_tts_clone')
        await synth('sensitive')
        self.assertEqual(selected,['mimo_tts_clone'])
        self.assertTrue(all(x[1]['provider_id']=='mimo_tts_clone' for x in log))
        self.assertNotIn('sensitive',str(log))

    async def test_missing_provider_generic_error_and_one_notification(self):
        synth,selected,attempts,log,sent=self.implementation(missing=True)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError,'unavailable'):await synth('sensitive')
        self.assertEqual(selected,['mimo_tts','mimo_tts'])
        self.assertEqual(attempts,[])
        self.assertEqual(sent,[{'type':'error','code':'tts_failed','message':'语音合成暂时不可用'}])
        self.assertNotIn('sensitive',str(log)+str(sent))

    async def test_provider_failure_preserves_existing_generic_notification(self):
        synth,selected,attempts,log,sent=self.implementation(fail=True)
        with self.assertRaises(RuntimeError):await synth('sensitive')
        self.assertEqual(selected,['mimo_tts'])
        self.assertEqual(len(attempts),1)
        self.assertEqual(sent,[{'type':'error','code':'tts_failed','message':'语音合成暂时不可用'}])
        self.assertNotIn('sensitive',str(log)+str(sent))

    def test_other_umo_not_modified_global_selection(self):
        source=MAIN.read_text(encoding='utf-8')
        self.assertEqual(source.count('get_provider_by_id(provider_id)'),1)
        self.assertNotIn('set_using_tts_provider',source)
        self.assertIn('VOICECALL_UMO =',source)
        self.assertIn('set_tts_status_for_session(VOICECALL_UMO, False)',source)
        self.assertIn('async def synthesize(text: str)',source)
        self.assertEqual(source.count('get_provider_by_id(provider_id)'),1)

if __name__=='__main__':unittest.main()
