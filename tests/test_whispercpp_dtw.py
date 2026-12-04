"""Word timings from whisper.cpp's t_dtw, and non-speech tags split out of the
words. The fixture is a real whisper-cli -dtw run on 15 s of a talk."""

import json
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services.transcription_whispercpp import _align_pauses_to_voice, _assemble_words, _tokens_to_words

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "whispercpp_dtw_nativity.json")


def _load_fixture() -> list[dict]:
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)["transcription"]


def _offset_words(transcription: list[dict]) -> list[dict]:
    words = []
    for seg in transcription:
        words.extend(_tokens_to_words(seg["tokens"]))
    return words


def _short_share(words: list[dict]) -> float:
    return sum(1 for w in words if w["end"] - w["start"] <= 0.06) / len(words)


def _tok(text, t0, t1, dtw=None):
    tok = {"text": text, "offsets": {"from": t0, "to": t1}}
    if dtw is not None:
        tok["t_dtw"] = dtw
    return tok


class DtwWordAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.transcription = _load_fixture()
        self.words, self.non_speech = _assemble_words(self.transcription)

    def test_same_words_as_the_offset_path(self):
        self.assertEqual(
            [w["word"] for w in self.words],
            [w["word"] for w in _offset_words(self.transcription)],
        )

    def test_word_starts_come_from_t_dtw(self):
        by_text = {w["word"]: w for w in self.words}
        # " cr" + "ammed": the first token's t_dtw is 18 (10 ms units), less
        # the 0.1 s DTW lag.
        self.assertAlmostEqual(by_text["crammed"]["start"], 0.08, places=2)
        # Offsets put "now" at 7.04 s, inside a silence. Its t_dtw is 7.82 s,
        # and the audio picks up again at 7.71 s.
        self.assertAlmostEqual(by_text["now"]["start"], 7.72, places=2)

    def test_times_are_monotonic_without_overlap(self):
        for a, b in zip(self.words, self.words[1:]):
            self.assertLessEqual(a["start"], b["start"])
            self.assertLessEqual(a["end"], b["start"] + 1e-9, (a, b))
            self.assertGreater(a["end"], a["start"])

    def test_fewer_flash_words_than_offsets(self):
        self.assertEqual(_short_share(self.words), 0.0)
        self.assertGreater(_short_share(_offset_words(self.transcription)), 0.0)

    def test_no_word_with_real_width_runs_past_its_segment(self):
        segment_ends = []
        for seg in self.transcription:
            segment_ends.extend([seg["offsets"]["to"] / 1000.0] * len(_tokens_to_words(seg["tokens"])))
        crossing = [
            (w["word"], w["start"], w["end"], end)
            for w, end in zip(self.words, segment_ends)
            if w["start"] < end < w["end"]
        ]
        self.assertEqual(crossing, [])

    def test_word_before_a_pause_keeps_its_own_length(self):
        # "in" (dtw 6.82) is followed by a pause, then "now" at 7.82.
        word = next(w for w in self.words if w["word"] == "in" and w["start"] > 6.5)
        self.assertLess(word["end"], 7.0)

    def test_falls_back_to_offsets_without_t_dtw(self):
        transcription = [{"tokens": [_tok(" hello", 0, 400), _tok(" world", 400, 900)]}]
        words, _ = _assemble_words(transcription)
        self.assertEqual(
            [(w["word"], w["start"], w["end"]) for w in words],
            [("hello", 0.0, 0.4), ("world", 0.4, 0.9)],
        )

    def test_one_word_without_t_dtw_falls_back_for_all(self):
        transcription = [{"tokens": [
            _tok(" hello", 0, 400, 10),
            _tok(" world", 400, 900, -1),
        ]}]
        words, _ = _assemble_words(transcription)
        self.assertEqual(words[1]["start"], 0.4)


class DtwSegmentEdgeTests(unittest.TestCase):
    def test_a_start_past_the_segment_end_falls_back_to_offsets(self):
        transcription = [
            {"offsets": {"from": 0, "to": 1000}, "tokens": [
                _tok(" from", 0, 400, 10),
                _tok(" LA", 500, 800, 150),
            ]},
            {"offsets": {"from": 1000, "to": 3000}, "tokens": [_tok(" Actually", 1100, 1600, 170)]},
        ]
        words, _ = _assemble_words(transcription)
        self.assertEqual(words[1]["start"], 0.5)
        # Its late t_dtw does not stretch it either.
        self.assertEqual(words[1]["end"], 0.8)
        self.assertEqual(words[2]["start"], 1.6)

    def test_zero_width_offsets_keep_the_dtw_start(self):
        transcription = [
            {"offsets": {"from": 0, "to": 1000}, "tokens": [
                _tok(" the", 0, 400, 10),
                _tok(" teacher", 1000, 1000, 150),
            ]},
        ]
        words, _ = _assemble_words(transcription)
        self.assertEqual(words[1]["start"], 1.4)

    def test_a_word_end_stops_at_its_segment_end(self):
        transcription = [
            {"offsets": {"from": 0, "to": 1000}, "tokens": [
                _tok(" this", 0, 600, 10),
                _tok(" really", 600, 1000, 86),
            ]},
            {"offsets": {"from": 1000, "to": 3000}, "tokens": [_tok(" happened", 1000, 2000, 112)]},
        ]
        words, _ = _assemble_words(transcription)
        self.assertEqual(words[1]["start"], 0.76)
        self.assertEqual(words[1]["end"], 1.0)

    def test_widening_a_short_word_stops_at_its_segment_end(self):
        transcription = [
            {"offsets": {"from": 0, "to": 1000}, "tokens": [
                _tok(" this", 0, 900, 10),
                _tok(" a", 960, 980, 106),
            ]},
            {"offsets": {"from": 1000, "to": 3000}, "tokens": [_tok(" happened", 1000, 2000, 110)]},
        ]
        words, _ = _assemble_words(transcription)
        self.assertLessEqual(words[1]["end"], 1.0)
        self.assertGreater(words[1]["end"], words[1]["start"])

    def test_punctuation_t_dtw_does_not_stretch_the_word(self):
        transcription = [{"offsets": {"from": 0, "to": 5000}, "tokens": [
            _tok(" talent", 0, 300, 10),
            _tok(".", 300, 400, 200),
            _tok(" And", 2900, 3100, 300),
        ]}]
        words, _ = _assemble_words(transcription)
        self.assertAlmostEqual(words[0]["end"], 0.4, places=3)


class AlignPausesToVoiceTests(unittest.TestCase):
    def _w(self, text, start, end):
        return {"word": text, "start": start, "end": end, "speaker": None}

    def test_late_start_after_a_pause_moves_to_the_voice_onset(self):
        # "LA." then a pause; DTW starts "Actually" 0.35 s after the voice.
        words = [self._w("LA.", 406.04, 406.48), self._w("Actually,", 407.10, 407.22)]
        out = _align_pauses_to_voice(words, [[404.46, 406.48], [406.75, 408.45]])
        self.assertEqual(out[1]["start"], 406.75)

    def test_early_end_before_a_pause_moves_to_the_voice_stop(self):
        words = [self._w("talent.", 184.10, 184.25), self._w("And", 185.43, 185.6)]
        out = _align_pauses_to_voice(words, [[181.82, 184.44], [185.43, 188.54]])
        self.assertEqual(out[0]["end"], 184.44)

    def test_edges_inside_running_speech_stay(self):
        words = [self._w("we", 10.0, 10.2), self._w("went", 10.2, 10.5)]
        out = _align_pauses_to_voice(words, [[9.0, 12.0]])
        self.assertEqual(out, words)

    def test_a_far_onset_is_left_alone(self):
        words = [self._w("so", 1.0, 1.2), self._w("then", 3.0, 3.3)]
        out = _align_pauses_to_voice(words, [[0.9, 1.2], [2.4, 3.5]])
        self.assertEqual(out[1]["start"], 3.0)


class NonSpeechTagTests(unittest.TestCase):
    def test_tag_split_across_tokens_is_dropped_and_kept_as_event(self):
        transcription = [{"tokens": [
            _tok("[_BEG_]", 0, 0, -1),
            _tok(" funny", 0, 400, 5),
            _tok(" [", 500, 700, 60),
            _tok("La", 700, 900, 70),
            _tok("ughter", 900, 2900, 80),
            _tok("]", 2900, 3100, 90),
            _tok(" So", 3200, 3400, 320),
            _tok("[_TT_170]", 3400, 3400, -1),
        ]}]
        words, non_speech = _assemble_words(transcription)
        self.assertEqual([w["word"] for w in words], ["funny", "So"])
        self.assertEqual(non_speech, [{"label": "Laughter", "start": 0.5, "end": 3.1}])

    def test_single_token_tag_is_dropped(self):
        transcription = [{"tokens": [_tok(" [Applause]", 0, 2000, 10), _tok(" Thanks", 2000, 2400, 210)]}]
        words, non_speech = _assemble_words(transcription)
        self.assertEqual([w["word"] for w in words], ["Thanks"])
        self.assertEqual(non_speech[0]["label"], "Applause")

    def test_tag_does_not_bound_the_previous_word(self):
        transcription = [{"tokens": [
            _tok(" minute.", 0, 500, 0),
            _tok(" [", 500, 600, 60),
            _tok("Laughter", 600, 4000, 70),
            _tok("]", 4000, 4100, 80),
            _tok(" When", 4200, 4500, 420),
        ]}]
        words, _ = _assemble_words(transcription)
        self.assertEqual(words[0]["end"], 0.5)


if __name__ == "__main__":
    unittest.main()
