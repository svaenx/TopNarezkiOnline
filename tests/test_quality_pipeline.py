import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai_rank
import config
import main
from audio_analyzer import transcribe_candidate_windows
from cutter import align_clips_to_paths
from site_publish import build_clip_entry


class StrictSelectionTests(unittest.TestCase):
    def setUp(self):
        self.moments = [{"t": 100.0, "score": 4.0}]
        self.wins = [{"t": 100.0, "score": 4.0, "transcript": "[90] обычный разговор"}]

    def test_all_providers_failed_never_publishes(self):
        def failed(*args, **kwargs):
            ai_rank.LAST_ENGINE = None
            return [], []
        with patch.object(ai_rank, "rank_moments", failed):
            got, ok = main.apply_ai(self.moments, self.wins, "channel", "title")
        self.assertFalse(ok)
        self.assertEqual(got, [])

    def test_unreviewed_candidate_rejected_despite_provider_success(self):
        verdict = {"t": 100.0, "keep": True, "score10": 10, "reviewed": False,
                   "engagement": 10, "standalone": True, "transcript": "текст"}
        with patch.object(ai_rank, "rank_moments", lambda *a, **k: ([verdict], [])), \
             patch.object(ai_rank, "LAST_ENGINE", "fake"), \
             patch.object(ai_rank, "rerank_finalists", lambda m, *a: m):
            got, ok = main.apply_ai(self.moments, self.wins, "channel", "title")
        self.assertTrue(ok)
        self.assertEqual(got, [])

    def test_weak_engagement_rejected(self):
        verdict = {"t": 100.0, "keep": True, "score10": 9, "reviewed": True,
                   "engagement": 3, "standalone": True, "transcript": "текст"}
        with patch.object(ai_rank, "rank_moments", lambda *a, **k: ([verdict], [])), \
             patch.object(ai_rank, "LAST_ENGINE", "fake"), \
             patch.object(ai_rank, "rerank_finalists", lambda m, *a: m):
            got, _ = main.apply_ai(self.moments, self.wins, "channel", "title")
        self.assertEqual(got, [])

    def test_reviewed_self_contained_candidate_passes(self):
        verdict = {"t": 100.0, "keep": True, "score10": 9, "reviewed": True,
                   "engagement": 9, "standalone": True, "transcript": "[90] завязка и развязка",
                   "reason": "Есть история", "quote": "завязка и развязка"}
        with patch.object(ai_rank, "rank_moments", lambda *a, **k: ([verdict], [])), \
             patch.object(ai_rank, "LAST_ENGINE", "fake"), \
             patch.object(ai_rank, "rerank_finalists", lambda m, *a: m):
            got, ok = main.apply_ai(self.moments, self.wins, "channel", "title")
        self.assertTrue(ok)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["ai_reason"], "Есть история")
        self.assertEqual(got[0]["ai_engine"], "fake")

    def test_rank_ignores_candidates_without_transcript(self):
        with patch.object(ai_rank, "_providers", side_effect=AssertionError("provider must not run")):
            ranked, extras = ai_rank.rank_moments([{"t": 1, "score": 99, "top": ["КЕК"]}])
        self.assertEqual(ranked, [])
        self.assertEqual(extras, [])
        self.assertIsNone(ai_rank.LAST_ENGINE)

    def test_boring_words_are_not_hype_triggers(self):
        for word in config.BORING_WORDS:
            self.assertNotIn(word, config.TRIGGER_WORDS)

    def test_rerank_failure_stops_publication_for_retry(self):
        verdicts = [
            {"t": 100.0, "keep": True, "score10": 9, "reviewed": True,
             "engagement": 9, "standalone": True, "transcript": "первая история"},
            {"t": 300.0, "keep": True, "score10": 8, "reviewed": True,
             "engagement": 8, "standalone": True, "transcript": "вторая история"},
        ]
        moments = [{"t": 100.0, "score": 4}, {"t": 300.0, "score": 5}]
        with patch.object(ai_rank, "rank_moments", lambda *a, **k: (verdicts, [])), \
             patch.object(ai_rank, "LAST_ENGINE", "fake"), \
             patch.object(ai_rank, "_providers", lambda: []):
            got, ok = main.apply_ai(moments, self.wins, "channel", "title")
        self.assertFalse(ok)
        self.assertEqual(got, [])

    def test_manual_tail_passes_stream_start_for_correct_offsets(self):
        import requests
        import time
        started = time.time() - 1000
        response = type("R", (), {"json": lambda self: {"data": {"user": {"stream": {
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "title": "test"}}}}})()
        seen = {}
        def fake_tail(login, title, start, edge, **kwargs):
            seen.update(kwargs)
            return 0
        with patch.object(requests, "post", return_value=response), \
             patch.object(main, "process_live_tail", fake_tail):
            main._tail_now("https://twitch.tv/channel")
        self.assertAlmostEqual(seen["stream_started_ts"], started, delta=1.0)



class MappingAndSpeechTests(unittest.TestCase):
    def test_failed_first_download_does_not_shift_metadata(self):
        first = {"start": 0, "end": 30}
        second = {"start": 100, "end": 130, "_path": "clips/second.mp4"}
        aligned = align_clips_to_paths(["clips/second.mp4"], [first, second])
        self.assertEqual(aligned, [second])
        self.assertEqual(aligned[0]["start"], 100)

    def test_whisper_loads_once_and_adds_absolute_transcript_times(self):
        calls = []

        class Segment:
            def __init__(self):
                self.start = 2.0
                self.text = "настоящая реплика"

        class FakeModel:
            def __init__(self, *args, **kwargs):
                calls.append("load")

            def transcribe(self, audio, **kwargs):
                calls.append(len(audio))
                return [Segment()], None

        with tempfile.TemporaryDirectory() as td:
            pcm = Path(td) / "audio.pcm"
            np.zeros(16000 * 100, dtype=np.int16).tofile(pcm)
            windows = [{"t": 10.0, "score": 5}, {"t": 80.0, "score": 4}]
            fake = types.SimpleNamespace(WhisperModel=FakeModel)
            with patch.dict(sys.modules, {"faster_whisper": fake}), \
                 patch("audio_analyzer.ensure_model", return_value="fake-model"):
                transcribe_candidate_windows(str(pcm), windows, limit=2)
        self.assertEqual(calls.count("load"), 1)
        self.assertEqual(len(calls), 3)
        self.assertIn("[2] настоящая реплика", windows[0]["transcript"])
        self.assertIn("[50] настоящая реплика", windows[1]["transcript"])


    def test_record_edge_returns_requested_metadata(self):
        import live
        with tempfile.TemporaryDirectory() as td, \
             patch.object(live, "stream_url", return_value="playlist"), \
             patch.object(live, "WORK", td), \
             patch.object(live.subprocess, "run") as run:
            path = Path(td) / "live_tail.mp4"
            path.write_bytes(b"x" * 1_000_001)
            got = live.record_edge("channel", 60, return_meta=True)
        self.assertEqual(got[0], str(path))
        self.assertIsInstance(got[1], float)

    def test_live_uses_actual_record_start_and_full_overlap_window(self):
        import live
        calls = []
        def record(login, seconds, return_meta=False):
            calls.append(seconds)
            return "fake.mp4", 2000.0
        with patch.object(live, "record_edge", record), \
             patch("vertical._probe", return_value=(1080, 1920, 970.0)), \
             patch("subprocess.run", side_effect=RuntimeError("stop after timing")):
            n, state = main.process_live_tail(
                "channel", "title", 0, -1, stream_started_ts=1000.0,
                return_state=True)
        self.assertEqual(n, 0)
        self.assertEqual(calls, [960.0])
        self.assertEqual(state["end"], 1970.0)
        self.assertEqual(state["wall"], 2970.0)

    def test_site_entry_exposes_ai_score_and_reason(self):
        clip = {"start": 10, "end": 40, "score": 4.2, "ai_score10": 8.5,
                "ai_engagement": 9, "ai_reason": "Полная история",
                "ai_reviewed": True, "ai_engine": "fake"}
        entry = build_clip_entry("missing.mp4", clip, [], "channel",
                                 "twitch.tv/channel", "title", None, created=1)
        self.assertEqual(entry["score"], 85.0)
        self.assertEqual(entry["raw_score"], 4.2)
        self.assertEqual(entry["ai"]["reason"], "Полная история")
        self.assertTrue(entry["ai"]["reviewed"])



class RerankTests(unittest.TestCase):
    def test_rerank_requires_all_indices_and_orders_finalists(self):
        moments = []
        for i in range(3):
            moments.append({"t": i * 100, "ai_reviewed": True, "ai_keep": True,
                            "ai_score10": 8, "ai_engagement": 8,
                            "ai_transcript": f"момент {i}"})
        provider = {"name": "fake", "kind": "openai", "url": "", "model": "m",
                    "key": "", "vision": False, "aliases": ["m"]}
        with patch.object(ai_rank, "_providers", lambda: [provider]), \
             patch.object(ai_rank, "_ask_openai_style", return_value='{"order":[2,0,1]}'):
            got = ai_rank.rerank_finalists(moments, "channel")
        self.assertEqual([m["t"] for m in got[:3]], [200, 0, 100])
        self.assertEqual(ai_rank.LAST_RERANK_ENGINE, "fake")


if __name__ == "__main__":
    unittest.main()
