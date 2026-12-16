import json
import os
import shutil
import stat
import tempfile
import unittest

from app.config import Settings, apply_patch, defaults, monitor_settings

TOKEN = "sk-ant-oat01-" + "Ab3_-" * 20


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pgai-config-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "config.json")

    def test_first_start_writes_defaults_privately(self):
        settings = Settings(self.path, env={"PRINTGUARD_URL": "http://10.0.0.5:8010/"})
        self.assertEqual(settings.get()["printguard_url"], "http://10.0.0.5:8010")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        with open(self.path) as fh:
            self.assertEqual(json.load(fh)["min_check_interval_min"], 3)

    def test_saved_values_win_over_the_environment(self):
        Settings(self.path, env={}).update({"printguard_url": "http://saved:1"})
        self.assertEqual(Settings(self.path, env={"PRINTGUARD_URL": "http://env:2"}).get()["printguard_url"], "http://saved:1")

    def test_a_partial_file_is_filled_with_defaults(self):
        with open(self.path, "w") as fh:
            json.dump({"pushbullet_token": "o.abc"}, fh)
        cfg = Settings(self.path, env={}).get()
        self.assertEqual(cfg["pushbullet_token"], "o.abc")
        self.assertEqual(cfg["idle_interval_min"], 10)

    def test_public_view_hides_secrets(self):
        settings = Settings(self.path, env={})
        public = settings.update({"pushbullet_token": "o.secret", "claude_oauth_token": TOKEN})
        self.assertNotIn("o.secret", json.dumps(public))
        self.assertNotIn("sk-ant", json.dumps(public))
        self.assertEqual(public["secrets"], {"printguard_token": False, "claude_oauth_token": True, "pushbullet_token": True})
        self.assertEqual(public["limits"]["min_check_interval_min"], [0, 60])

    def test_tokens_lose_the_line_breaks_of_a_wrapped_copy(self):
        settings = Settings(self.path, env={})
        settings.update({"claude_oauth_token": TOKEN[:60] + "\n   " + TOKEN[60:] + " "})
        self.assertEqual(settings.get()["claude_oauth_token"], TOKEN)
        self.assertEqual(settings.public()["secret_problems"], {})

    def test_bad_tokens_are_refused(self):
        settings = Settings(self.path, env={})
        for patch, expected in (
            ({"claude_oauth_token": "\u2022\u2022\u2022\u2022" + TOKEN[-12:]}, "masked"),
            ({"claude_oauth_token": "o.pushbullet-token-not-claude"}, "sk-ant-oat01-"),
            ({"pushbullet_token": "o.ab\u2022cd"}, "masked"),
        ):
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, expected):
                settings.update(patch)
        self.assertFalse(settings.public()["secrets"]["claude_oauth_token"])

    def test_a_bad_stored_token_is_reported_without_showing_it(self):
        with open(self.path, "w") as fh:
            json.dump({"claude_oauth_token": "\u2022\u2022\u2022 secret-tail"}, fh)
        public = Settings(self.path, env={}).public()
        self.assertIn("masked", public["secret_problems"]["claude_oauth_token"])
        self.assertNotIn("secret-tail", json.dumps(public))

    def test_claude_token_from_the_environment_counts_as_set(self):
        public = Settings(self.path, env={"CLAUDE_CODE_OAUTH_TOKEN": "x"}).public()
        self.assertTrue(public["secrets"]["claude_oauth_token"])

    def test_empty_secret_keeps_and_null_clears(self):
        settings = Settings(self.path, env={})
        settings.update({"pushbullet_token": "o.1"})
        settings.update({"pushbullet_token": ""})
        self.assertEqual(settings.get()["pushbullet_token"], "o.1")
        settings.update({"pushbullet_token": None})
        self.assertEqual(settings.get()["pushbullet_token"], "")

    def test_numbers_are_clamped(self):
        cfg = apply_patch(defaults({}), {"active_interval_s": 1, "max_checks_per_hour": 1000, "idle_interval_min": 7.6})
        self.assertEqual((cfg["active_interval_s"], cfg["max_checks_per_hour"], cfg["idle_interval_min"]), (15, 120, 8))

    def test_bad_values_are_refused(self):
        for patch in (
            {"active_interval_s": "60"},
            {"active_interval_s": True},
            {"enabled": "yes"},
            {"effort": "max"},
            {"model": "opus; rm -rf /"},
            {"printguard_url": "ftp://x"},
            {"surprise": 1},
            {"monitors": {"../x": {"notes": ""}}},
            {"monitors": {"m1": {"colour": "red"}}},
            {"monitors": {"m1": {"notes": "x" * 2001}}},
            [],
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                apply_patch(defaults({}), patch)

    def test_monitor_settings_merge(self):
        cfg = apply_patch(defaults({}), {"monitors": {"m1": {"notes": " Logo on the plate. "}}})
        cfg = apply_patch(cfg, {"monitors": {"m1": {"ai_check": False}}})
        auto = {"camera": {"preset": "auto"}}
        self.assertEqual(monitor_settings(cfg, "m1"), {"ai_check": False, "notes": "Logo on the plate.", **auto})
        self.assertEqual(monitor_settings(cfg, "other"), {"ai_check": True, "notes": "", **auto})
        cfg = apply_patch(cfg, {"monitors": {"m1": {"camera": {"preset": "custom", "pitch": -120, "hfov": 80, "bed_drops": False}}}})
        self.assertEqual(cfg["monitors"]["m1"]["camera"], {"preset": "custom", "pitch": -89.0, "hfov": 80.0, "bed_drops": False})
        for bad in ({"preset": "nope"}, {"yaw": "left"}, {"bed_drops": 1}, {"zoom": 2}, "auto"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                apply_patch(cfg, {"monitors": {"m1": {"camera": bad}}})
        cfg = apply_patch(cfg, {"monitors": {"m1": None}})
        self.assertEqual(cfg["monitors"], {})

    def test_printer_access_codes_are_secret(self):
        settings = Settings(self.path, env={})
        public = settings.update({"printer_codes": {"p1": " 1234 abcd "}})
        self.assertEqual(settings.get()["printer_codes"], {"p1": "1234abcd"})
        self.assertEqual(public["printer_codes_set"], {"p1": True})
        self.assertNotIn("1234abcd", json.dumps(public))
        settings.update({"printer_codes": {"p1": ""}})
        self.assertEqual(settings.get()["printer_codes"], {"p1": "1234abcd"})
        settings.update({"printer_codes": {"p1": None}})
        self.assertEqual(settings.get()["printer_codes"], {})
        for bad in ({"p1": "12-34!"}, {"../p": "12345678"}, {"p1": 1234}, ["p1"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings.update({"printer_codes": bad})

    def test_old_notification_switches_carry_over(self):
        with open(self.path, "w") as fh:
            json.dump({"notify_unsure": False, "notify_ai_errors": True}, fh)
        cfg = Settings(self.path, env={}).get()
        self.assertEqual((cfg["on_unsure"], cfg["on_error"], cfg["on_limit"]), ("log", "send", "wait"))
        self.assertNotIn("notify_unsure", cfg)

    def test_choices(self):
        cfg = apply_patch(defaults({}), {"on_unsure": "send", "on_limit": "log", "on_error": "retry"})
        self.assertEqual((cfg["on_unsure"], cfg["on_limit"], cfg["on_error"]), ("send", "log", "retry"))
        for bad in ({"on_limit": "retry"}, {"on_error": "wait"}, {"on_unsure": True}, {"notify_unsure": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                apply_patch(defaults({}), bad)

    def test_failed_update_changes_nothing(self):
        settings = Settings(self.path, env={})
        with self.assertRaises(ValueError):
            settings.update({"model": "sonnet", "effort": "max"})
        self.assertEqual(settings.get()["model"], "opus")


if __name__ == "__main__":
    unittest.main()
