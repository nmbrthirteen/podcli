import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services.non_speech import is_non_speech, split_non_speech


def _words(*texts):
    return [{"word": t, "start": float(i), "end": float(i) + 0.5} for i, t in enumerate(texts)]


class SplitNonSpeechTests(unittest.TestCase):
    def test_tag_spread_over_words_is_one_event(self):
        speech, events = split_non_speech(_words("great", "[", "Laughter", "]", "So"))
        self.assertEqual([w["word"] for w in speech], ["great", "So"])
        self.assertEqual(events, [{"label": "Laughter", "start": 1.0, "end": 3.5}])

    def test_parenthesized_tag_and_trailing_punctuation(self):
        speech, events = split_non_speech(_words("(laughs)", "[Applause].", "Right"))
        self.assertEqual([w["word"] for w in speech], ["Right"])
        self.assertEqual([e["label"] for e in events], ["laughs", "Applause"])

    def test_unclosed_bracket_stays_speech(self):
        speech, events = split_non_speech(_words("[well", "this", "is", "it", "now"))
        self.assertEqual(len(speech), 5)
        self.assertEqual(events, [])

    def test_ordinary_words_untouched(self):
        speech, events = split_non_speech(_words("price(s)", "rock'n'roll", "end."))
        self.assertEqual(len(speech), 3)
        self.assertEqual(events, [])

    def test_a_spoken_parenthetical_stays_speech(self):
        speech, events = split_non_speech(_words("It", "was", "(2019)."))
        self.assertEqual([w["word"] for w in speech], ["It", "was", "(2019)."])
        self.assertEqual(events, [])

    def test_a_spoken_phrase_in_parentheses_stays_speech(self):
        speech, events = split_non_speech(_words("and", "(so", "I", "said)", "no"))
        self.assertEqual(len(speech), 5)
        self.assertEqual(events, [])

    def test_a_spoken_phrase_with_a_sound_word_stays_speech(self):
        speech, events = split_non_speech(_words("(I", "love", "music)", "and", "(audience", "laughing)"))
        self.assertEqual([w["word"] for w in speech], ["(I", "love", "music)", "and"])
        self.assertEqual([e["label"] for e in events], ["audience laughing"])

    def test_a_spoken_aside_naming_a_sound_stays_speech(self):
        speech, events = split_non_speech(_words("It", "(the", "music)", "was", "loud"))
        self.assertEqual(len(speech), 5)
        self.assertEqual(events, [])

    def test_a_parenthesized_sound_label_is_a_tag(self):
        speech, events = split_non_speech(_words("(upbeat", "music)", "(Laughter)", "Hi"))
        self.assertEqual([w["word"] for w in speech], ["Hi"])
        self.assertEqual([e["label"] for e in events], ["upbeat music", "Laughter"])

    def test_is_non_speech(self):
        self.assertTrue(is_non_speech({"word": "[Laughter]"}))
        self.assertTrue(is_non_speech({"word": " (music) "}))
        self.assertFalse(is_non_speech({"word": "["}))
        self.assertFalse(is_non_speech({"word": "Laughter"}))
        self.assertFalse(is_non_speech({"word": "(2019)."}))


if __name__ == "__main__":
    unittest.main()
