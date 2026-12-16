"""Exercise the picker without a terminal or a live team."""

import unittest
from unittest.mock import Mock, patch

from herdr_team import picker, template_popup, templates
from support import TempState


class TemplatePicker(unittest.TestCase):
    def setUp(self):
        self.ts = TempState(write_team=False)
        self.addCleanup(self.ts.cleanup)
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (32, 90)

    def choose(self, keys):
        with patch("herdr_team.console.draw_lines"), patch("herdr_team.console.read_key", side_effect=keys):
            return template_popup.choose(self.screen, self.ts.config_dir, "w3")

    def test_confirm_uses_native_create(self):
        index = sorted(templates.available(self.ts.config_dir)).index("feature-team")
        spec = self.choose(["DOWN"] * index + ["ENTER", *"release", "ENTER", *str(self.ts.home), "ENTER", "y"])
        with patch("herdr_team.console.run_cli", return_value=(0, {}, None)) as run:
            self.assertEqual(picker.execute_create(spec, {}), 0)
        self.assertEqual(
            run.call_args.args[0],
            [
                "create",
                "release",
                "--template",
                "feature-team",
                "--new",
                "--permissions",
                "native",
                "--project",
                str(self.ts.home.resolve()),
                "--workspace",
                "w3",
            ],
        )

    def test_cancel_and_paste_never_confirm(self):
        keys = ["ENTER", *"release", "ENTER", *str(self.ts.home), "ENTER"]
        self.assertIsNone(self.choose(keys + ["PASTE_START", "y", "PASTE_END", "CTRL_C"]))
        self.assertIsNone(self.choose(["ENTER", "ESC", "ESC"]))

    def test_invalid_folder_stays_in_dialog(self):
        self.assertIsNone(self.choose(["ENTER", *"release", "ENTER", *"relative", "ENTER", "y", "CTRL_C"]))
