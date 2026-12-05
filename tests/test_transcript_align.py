"""A speaker-turn transcript is timed against a transcription of the audio.
These pin the cases where trusting the text alone puts words in the wrong place."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from services.transcript_align import align_to_reference  # noqa: E402
from services.transcript_parser import detect_and_parse  # noqa: E402

TALK = "we talk about rockets and nuclear power and why hardware startups are hard to fund "


def spoken(text: str, start: float, step: float = 0.33) -> list[dict]:
    return [{"word": w, "start": start + i * step, "end": start + i * step + 0.3} for i, w in enumerate(text.split())]


def starts(result: dict, last: int) -> list[float]:
    return [round(w["start"], 1) for w in result["words"][-last:]]


class AlignTests(unittest.TestCase):
    def test_repeated_text_anchors_in_its_own_turn(self):
        txt = f"Host (00:00)\n{TALK * 3}thank you so much.\n\nGuest (00:20)\n{TALK * 3}\n\nHost (10:00)\nThank you so much.\n"
        audio = spoken(TALK * 3 + "thank you so much.", 0) + spoken(TALK * 3, 20) + spoken("Thank you so much.", 600, 0.4)
        result = align_to_reference(detect_and_parse(txt, total_duration=606), audio)
        self.assertEqual(starts(result, 4), [600.0, 600.4, 600.8, 601.2])

    def test_a_transcript_shifted_as_a_whole_still_aligns(self):
        txt = f"Host (00:00)\n{TALK * 4}\n\nGuest (01:00)\n{TALK * 4}\n"
        audio = spoken(TALK * 4, 45) + spoken(TALK * 4, 105)
        result = align_to_reference(detect_and_parse(txt, total_duration=200), audio)
        self.assertIsNotNone(result)
        self.assertEqual(round(result["words"][0]["start"], 1), 45.0)
        self.assertEqual(round(result["words"][-1]["start"], 1), round(audio[-1]["start"], 1))

    def test_a_long_turn_keeps_matches_its_guessed_times_put_minutes_away(self):
        txt = "Host (00:00)\nWelcome to our show.\n\nHost (05:00)\nThanks for joining us.\n"
        audio = spoken("Welcome to our show.", 0, 0.5) + spoken("Thanks for joining us.", 300, 0.5)
        result = align_to_reference(detect_and_parse(txt, total_duration=310), audio)
        self.assertEqual([round(w["start"], 1) for w in result["words"]], [0.0, 0.5, 1.0, 1.5, 300.0, 300.5, 301.0, 301.5])


    def test_a_short_turn_before_a_long_gap_does_not_skew_the_offset(self):
        txt = "Host (00:00)\nRockets reach orbit faster these days.\n\nHost (10:00)\nTruly remarkable.\n"
        audio = spoken("Rockets reach orbit faster these days.", 0, 0.58) + spoken("Truly remarkable.", 600, 0.5)
        result = align_to_reference(detect_and_parse(txt), audio)
        self.assertEqual(starts(result, 2), [600.0, 600.5])


    def test_a_single_turn_takes_the_occurrence_at_its_own_time(self):
        txt = "Host (10:00)\nThank you so much for coming on.\n"
        audio = spoken("Thank you so much for coming on.", 5, 0.4) + spoken("Thank you so much for coming on.", 600, 0.4)
        result = align_to_reference(detect_and_parse(txt), audio)
        self.assertEqual(starts(result, 7)[0], 600.0)


    def test_a_single_turn_said_once_follows_a_shifted_file(self):
        txt = "Host (00:00)\nRockets reach orbit faster than anyone planned.\n"
        audio = spoken("Rockets reach orbit faster than anyone planned.", 120, 0.45)
        result = align_to_reference(detect_and_parse(txt), audio)
        self.assertEqual(round(result["words"][0]["start"], 1), 120.0)


if __name__ == "__main__":
    unittest.main()
