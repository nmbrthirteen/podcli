"""Template placeholders never ship in a clip's titles, description or tags."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from services import ai_provider as ap
from services import content_generator as cg

# The description a real run shipped, plus the other slots a model copies.
LEAKY = """TITLES (8 options, 40-60 chars, keyword-first, follow title spec):
1. Kids Starting School Now Will Retire in 2065
2. [Guest Name] on the 2065 Problem
TOP PICK: [number], [why]

DESCRIPTION:
We can't predict the world five years out, yet we're educating kids who retire in 2065.
[Guest name] from [Company] explains why schools are preparing children for a future nobody can see.
Watch the [full episode](https://example.com/ep44). Hosted by {{host}}.

TAGS:
future of education, [Topic1], schools

HASHTAGS:
#FutureOfEducation #[Topic2] #Learning"""

CLEAN = """TITLES (8 options, 40-60 chars, keyword-first, follow title spec):
1. Kids Starting School Now Will Retire in 2065
TOP PICK: 1, the hard number leads.

DESCRIPTION:
We can't predict the world five years out, yet we're educating kids who retire in 2065.

TAGS:
future of education, schools

HASHTAGS:
#FutureOfEducation #Learning"""


class FindPlaceholdersTests(unittest.TestCase):
    def test_finds_bracketed_and_template_tokens(self):
        self.assertEqual(
            cg.find_placeholders("[Guest name] from [Company] with {{host}} on {topic}"),
            ["[Guest name]", "[Company]", "{{host}}", "{topic}"],
        )

    def test_markdown_link_and_plain_text_are_not_placeholders(self):
        self.assertEqual(cg.find_placeholders("See the [full episode](https://x.y). It's 50% off."), [])

    def test_citations_and_bracketed_numbers_are_not_placeholders(self):
        self.assertEqual(cg.find_placeholders("The results improved [1]. Back in [2024], [3, 4]."), [])


class StripPlaceholdersTests(unittest.TestCase):
    def setUp(self):
        self.parsed = cg._parse_content(cg.strip_placeholders(LEAKY))

    def test_no_placeholder_survives(self):
        self.assertEqual(cg.find_placeholders(cg.strip_placeholders(LEAKY)), [])

    def test_only_the_sentence_with_the_slot_goes(self):
        self.assertEqual(
            self.parsed["description"],
            "We can't predict the world five years out, yet we're educating kids who retire in 2065.\n"
            "Watch the [full episode](https://example.com/ep44).",
        )

    def test_titles_tags_and_hashtags_keep_their_real_items(self):
        self.assertEqual(self.parsed["titles"], ["1. Kids Starting School Now Will Retire in 2065"])
        self.assertEqual(self.parsed["top_pick"], "")
        self.assertEqual(self.parsed["tags"], "future of education, schools")
        self.assertEqual(self.parsed["hashtags"], "#FutureOfEducation #Learning")

    def test_clean_text_is_unchanged(self):
        self.assertEqual(cg.strip_placeholders(CLEAN), CLEAN)

    def test_a_citation_or_bracketed_year_is_kept(self):
        text = "DESCRIPTION:\nThe results improved [1]. It started in [2024]."
        self.assertEqual(cg.strip_placeholders(text), text)

    def test_a_top_pick_for_a_removed_title_is_cleared(self):
        text = (
            "TITLES:\n1. Kids Starting School Now Will Retire in 2065\n"
            "2. [Guest Name] on the 2065 Problem\nTOP PICK: 2, strongest hook."
        )
        self.assertEqual(cg._parse_content(cg.strip_placeholders(text))["top_pick"], "")

    def test_a_top_pick_for_a_kept_title_stays(self):
        text = (
            "TITLES:\n1. Kids Starting School Now Will Retire in 2065\n"
            "2. [Guest Name] on the 2065 Problem\nTOP PICK: 1, the hard number leads."
        )
        self.assertEqual(
            cg._parse_content(cg.strip_placeholders(text))["top_pick"], "TOP PICK: 1, the hard number leads.",
        )


class GenerateClipContentPlaceholderTests(unittest.TestCase):
    clip = {"title": "Kids retire in 2065", "start_second": 136.6, "end_second": 157.6}
    segments = [{"start": 137.0, "text": "Children starting school this year will be retiring in 2065."}]

    def _run(self, *texts):
        replies = [ap.AIResult(ok=True, text=t, provider="claude") for t in texts]
        status = {"providers": [{"kind": "cli", "engine": "claude", "label": "Claude"}]}
        with mock.patch.object(cg.ai_provider, "status", return_value=status), \
             mock.patch.object(cg, "load_kb_context", return_value=""), \
             mock.patch.object(cg.ai_provider, "generate", side_effect=replies) as generate:
            result = cg.generate_clip_content(clip=self.clip, transcript_segments=self.segments)
        return result, generate

    def test_leaky_answer_is_regenerated_once(self):
        result, generate = self._run(LEAKY, CLEAN)
        self.assertEqual(generate.call_count, 2)
        retry_prompt = generate.call_args_list[1][0][0]
        self.assertTrue(retry_prompt.startswith("Your last answer kept template placeholders"))
        self.assertIn("[Guest name]", retry_prompt.split("\n")[0])
        self.assertEqual(result["raw_text"], CLEAN)

    def test_a_second_leak_is_stripped(self):
        result, generate = self._run(LEAKY, LEAKY)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(cg.find_placeholders(result["raw_text"]), [])
        self.assertNotIn("Guest", result["description"])

    def test_a_retry_left_empty_by_cleanup_keeps_the_cleaned_first_answer(self):
        only_slots = "TITLES:\n1. [title]\n\nDESCRIPTION:\n[hook]"
        result, generate = self._run(LEAKY, only_slots)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result["titles"], ["1. Kids Starting School Now Will Retire in 2065"])
        self.assertTrue(result["description"].startswith("We can't predict the world"))

    def test_nothing_usable_after_cleanup_returns_none(self):
        only_slots = "TITLES:\n1. [title]\n\nDESCRIPTION:\n[hook]"
        result, _ = self._run(only_slots, only_slots)
        self.assertIsNone(result)

    def test_clean_answer_is_not_regenerated(self):
        result, generate = self._run(CLEAN)
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(result["raw_text"], CLEAN)

    def test_prompt_asks_for_attribution_only_from_the_transcript(self):
        _, generate = self._run(CLEAN)
        prompt = generate.call_args_list[0][0][0]
        self.assertNotIn("[guest attribution line]", prompt)
        self.assertIn("only if the transcript names them", prompt)


if __name__ == "__main__":
    unittest.main()
