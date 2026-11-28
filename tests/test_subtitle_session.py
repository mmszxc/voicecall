"""SUB1 session regressions; self-contained, no AstrBot or network."""
import asyncio
import unittest

from server.session.voice_session import VoiceSession


class _Detector:
    def __init__(self):
        self.events = []
        self.speaking = False

    def process_frame(self, _frame):
        events, self.events = self.events, []
        return events

    def set_assistant_speaking(self, value):
        self.speaking = value


class SubtitleSessionTest(unittest.TestCase):
    def run_pipeline(self, stream=None, synth=None):
        msgs, chunks = [], []
        detector = _Detector()

        async def send_json(msg):
            msgs.append(msg)

        async def send_bytes(chunk):
            chunks.append(chunk)

        async def transcribe(_audio):
            return 'hello'

        async def default_stream(_text, _ctx):
            yield '回复。'

        async def default_synth(_text):
            return bytes(9600)

        session = VoiceSession(send_json=send_json, send_bytes=send_bytes,
                               detector=detector, transcribe=transcribe,
                               reply_stream=stream or default_stream,
                               synthesize=synth or default_synth)

        async def run():
            await session.on_text({'type': 'start'})
            detector.events.append({'type': 'speech_end', 'audio': bytes(1024), 'duration_ms': 500})
            await session.on_audio(bytes(1024))
            if session._current_task is not None:
                await session._current_task

        asyncio.run(run())
        return msgs, chunks

    def test_pcm_aligned_timing(self):
        msgs, chunks = self.run_pipeline()
        subs = [m for m in msgs if m['type'] == 'subtitle']
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]['version'], 1)
        self.assertEqual(subs[0]['text'], '回复。')
        self.assertEqual(subs[0]['start_s'], 0)
        self.assertAlmostEqual(subs[0]['end_s'], sum(map(len, chunks)) / 48000)
        self.assertEqual(subs[0]['response_id'], next(m['response_id'] for m in msgs
                                                      if m['type'] == 'audio_start'))

    def test_failed_tts_has_no_subtitle_slot(self):
        async def stream(_text, _ctx):
            yield '第一句。第二句。第三句。'

        async def synth(text):
            if '第二句' in text:
                raise RuntimeError('artificial failure')
            return bytes(4800 if '第一句' in text else 9600)

        msgs, chunks = self.run_pipeline(stream, synth)
        subs = [m for m in msgs if m['type'] == 'subtitle']
        self.assertEqual(len(subs), 2)
        self.assertEqual([m['start_s'] for m in subs], [0, 0.1])
        self.assertAlmostEqual(subs[1]['end_s'], 0.3)
        self.assertEqual(sum(map(len, chunks)), 14400)
        self.assertNotIn('第二句', ''.join(m['text'] for m in subs))
        self.assertTrue(any(m.get('role') == 'assistant' and m.get('final')
                            for m in msgs if m['type'] == 'transcript'))
