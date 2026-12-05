"""Setting a show up again replaces its knowledge files; nothing a person wrote
into one may be lost on the way."""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from services.knowledge_base import TEMPLATES_DIR  # noqa: E402
from services.show_setup import write_knowledge  # noqa: E402

NAME = "01-brand-identity.md"
NEW = "# Brand identity\n\n" + "Written by setup from the show's links. " * 4


class WriteKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.kb = tempfile.mkdtemp()
        self.target = os.path.join(self.kb, NAME)
        with open(os.path.join(TEMPLATES_DIR, NAME), encoding="utf-8") as fh:
            self.template = fh.read()

    def tearDown(self):
        shutil.rmtree(self.kb, ignore_errors=True)

    def backups(self):
        root = os.path.join(self.kb, ".before-setup")
        return [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]

    def test_a_partly_filled_template_is_kept_aside(self):
        partly = self.template.replace("[Show name]", "The Long Game", 1)
        self.assertNotEqual(partly, self.template)
        with open(self.target, "w", encoding="utf-8") as fh:
            fh.write(partly)
        write_knowledge(self.kb, {NAME: NEW}, report=lambda _: None)
        kept = self.backups()
        self.assertEqual(len(kept), 1)
        with open(kept[0], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), partly)

    def test_the_untouched_template_is_replaced_without_a_backup(self):
        with open(self.target, "w", encoding="utf-8") as fh:
            fh.write(self.template)
        write_knowledge(self.kb, {NAME: NEW}, report=lambda _: None)
        self.assertEqual(self.backups(), [])
        with open(self.target, encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), NEW.strip())


if __name__ == "__main__":
    unittest.main()
