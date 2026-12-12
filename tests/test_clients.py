"""The Claude Code runner, the PrintGuard client and the Pushbullet notifier, with their I/O faked."""

import io
import json
import os
import subprocess
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from app.notifier import NotifyError, Pushbullet
from app.printguard import PrintGuard, PrintGuardError
from app.verifier import ClaudeVerifier, Photo, build_prompt, parse_output


def claude_json(**fields):
    base = {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.031,
            "modelUsage": {"claude-haiku-5-5": {"costUSD": 0.001}, "claude-opus-5-5": {"costUSD": 0.03}}}
    base.update(fields)
    return json.dumps(base)


class ParseOutput(unittest.TestCase):
    def test_structured_verdict(self):
        verdict = parse_output(claude_json(structured_output={"verdict": "ok", "confidence": 0.88, "reason": "Fine."}), "", 0, 7.2)
        self.assertEqual((verdict.verdict, verdict.confidence, verdict.reason, verdict.error), ("ok", 0.88, "Fine.", None))
        self.assertEqual(verdict.model, "claude-opus-5-5")
        self.assertEqual(verdict.cost_usd, 0.031)
        self.assertEqual(verdict.duration_s, 7.2)

    def test_percent_confidence_is_scaled(self):
        verdict = parse_output(claude_json(structured_output={"verdict": "failure", "confidence": 85, "reason": "x"}), "", 0, 1)
        self.assertEqual(verdict.confidence, 0.85)

    def test_verdict_in_the_result_text(self):
        verdict = parse_output(claude_json(result=json.dumps({"verdict": "unsure", "confidence": 0.3, "reason": "dark"})), "", 0, 1)
        self.assertEqual(verdict.verdict, "unsure")

    def test_errors(self):
        cases = {
            claude_json(is_error=True, result="Claude AI usage limit reached"): "usage limit reached",
            claude_json(subtype="error_max_turns"): "error_max_turns",
            claude_json(structured_output={"verdict": "maybe", "confidence": 1, "reason": ""}): "unknown verdict",
            claude_json(result="no json here"): "no verdict",
            "Invalid API key · Please run /login": "Invalid API key",
        }
        for stdout, expected in cases.items():
            with self.subTest(expected=expected):
                verdict = parse_output(stdout, "", 1, 1)
                self.assertIsNone(verdict.verdict)
                self.assertIn(expected, verdict.error)


class Runner(unittest.TestCase):
    def test_runs_claude_headless_in_a_folder_with_only_the_photos(self):
        seen = {}

        def fake_run(command, cwd, env, **kwargs):
            seen.update(command=command, files=sorted(os.listdir(cwd)), env=env, kwargs=kwargs, cwd=cwd)
            with open(os.path.join(cwd, "alert.jpg"), "rb") as fh:
                seen["alert"] = fh.read()
            out = claude_json(structured_output={"verdict": "ok", "confidence": 0.9, "reason": "fine"})
            return SimpleNamespace(stdout=out, stderr="", returncode=0)

        photos = [Photo("alert", b"A", "alert frame"), Photo("current", b"C", "latest frame")]
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-should-not-be-used", "CLAUDECODE": "1"}):
            verdict = ClaudeVerifier(binary="claude-test", runner=fake_run).check(
                photos, "prompt", model="opus", effort="low", timeout_s=99, oauth_token="sk-ant-oat01-a\n bc"
            )
        self.assertEqual(verdict.verdict, "ok")
        self.assertEqual(seen["files"], ["alert.jpg", "current.jpg"])
        self.assertEqual(seen["alert"], b"A")
        command = seen["command"]
        self.assertEqual(command[:3], ["claude-test", "-p", "prompt"])
        for flag, value in (("--model", "opus"), ("--effort", "low"), ("--tools", "Read"), ("--permission-mode", "dontAsk"), ("--output-format", "json")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertIn("--strict-mcp-config", command)
        self.assertIn("--no-session-persistence", command)
        self.assertEqual(seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-abc")
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
        self.assertNotIn("CLAUDECODE", seen["env"])
        self.assertEqual(seen["kwargs"]["timeout"], 99)
        self.assertFalse(os.path.exists(seen["cwd"]))

    def test_not_logged_in_gets_a_hint(self):
        def logged_out(command, cwd, env, **kwargs):
            out = claude_json(is_error=True, result="Not logged in \u00b7 Please run /login")
            return SimpleNamespace(stdout=out, stderr="", returncode=1)

        verdict = ClaudeVerifier(runner=logged_out).check([Photo("current", b"C", "x")], "p", model="opus", effort="low", timeout_s=5)
        self.assertIn("claude setup-token", verdict.error)

    def test_timeout_and_missing_binary(self):
        def slow(*args, **kwargs):
            raise subprocess.TimeoutExpired("claude", 5)

        def missing(*args, **kwargs):
            raise FileNotFoundError("claude")

        photo = [Photo("current", b"C", "latest")]
        self.assertIn("within 5 s", ClaudeVerifier(runner=slow).check(photo, "p", model="opus", effort="low", timeout_s=5).error)
        self.assertIn("not installed", ClaudeVerifier(runner=missing).check(photo, "p", model="opus", effort="low", timeout_s=5).error)

    def test_prompt_lists_the_photos(self):
        prompt = build_prompt(
            [Photo("alert", b"", "the alert frame"), Photo("current", b"", "the latest frame")],
            printer="Printer One, a Bambu Lab H2C 3D printer", job="Benchy", progress=27.4, notes="Snowflake logo on the plate.", alert_score=0.951,
        )
        for text in ("Printer One, a Bambu Lab H2C", "Job: Benchy.", "Progress: 27%.", "Snowflake logo", "score 0.95",
                     "./alert.jpg: the alert frame", "./current.jpg: the latest frame", "many false alarms"):
            self.assertIn(text, prompt)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class PrintGuardClient(unittest.TestCase):
    def test_reads_json_and_sends_the_token(self):
        requests = []

        def opener(request, timeout):
            requests.append(request)
            return FakeResponse(b'[{"id": "m1"}]')

        client = PrintGuard("http://pg:8010/", token="pg_x", opener=opener)
        self.assertEqual(client.monitors(), [{"id": "m1"}])
        self.assertEqual(requests[0].full_url, "http://pg:8010/api/v1/monitors")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer pg_x")

    def test_missing_photo_is_none_and_ids_are_escaped(self):
        urls = []

        def opener(request, timeout):
            urls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

        self.assertIsNone(PrintGuard("http://pg", opener=opener).snapshot("m/1", "../x"))
        self.assertEqual(urls[0], "http://pg/api/v1/monitors/m%2F1/snapshots/..%2Fx")

    def test_errors(self):
        def refused(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, "no", {}, None)

        def down(request, timeout):
            raise urllib.error.URLError("Connection refused")

        with self.assertRaisesRegex(PrintGuardError, "API token"):
            PrintGuard("http://pg", opener=refused).events()
        with self.assertRaisesRegex(PrintGuardError, "Connection refused"):
            PrintGuard("http://pg", opener=down).events()


class PushbulletClient(unittest.TestCase):
    def test_photo_push(self):
        requests = []

        def opener(request, timeout):
            requests.append(request)
            if request.full_url.endswith("/upload-request"):
                return FakeResponse(json.dumps({"upload_url": "https://upload.example/u", "file_url": "https://dl.example/f.jpg"}).encode())
            return FakeResponse(b"{}")

        Pushbullet("o.tok", opener=opener).photo("Print failure: M", "AI: spaghetti", b"JPEGDATA", file_name="p.jpg")
        upload_request, upload, push = requests
        self.assertEqual(upload_request.get_header("Access-token"), "o.tok")
        self.assertEqual(json.loads(upload_request.data), {"file_name": "p.jpg", "file_type": "image/jpeg"})
        self.assertEqual(upload.full_url, "https://upload.example/u")
        self.assertIsNone(upload.get_header("Access-token"))
        self.assertIn(b"JPEGDATA", upload.data)
        self.assertIn(b'name="file"; filename="p.jpg"', upload.data)
        body = json.loads(push.data)
        self.assertEqual((body["type"], body["file_url"], body["title"], body["body"]), ("file", "https://dl.example/f.jpg", "Print failure: M", "AI: spaghetti"))

    def test_bad_token(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, "no", {}, None)

        with self.assertRaisesRegex(NotifyError, "access token"):
            Pushbullet("o.bad", opener=opener).note("t", "b")


if __name__ == "__main__":
    unittest.main()
