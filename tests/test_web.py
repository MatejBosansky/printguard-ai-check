import json
import threading
import unittest
import urllib.error
import urllib.request

from app.web import App, make_server

from .fakes import WorkerCase


class WebTest(WorkerCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(App(self.settings, self.store, self.worker), "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, path, method="GET", body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        if body is not None and not (headers and "Content-Type" in headers):
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_page_and_assets(self):
        status, headers, body = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn(b"PrintGuard AI Check", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        for name in ("app.js", "style.css", "icon.svg"):
            self.assertEqual(self.call(f"/static/{name}")[0], 200)
        self.assertEqual(self.call("/static/../config.py")[0], 404)
        self.assertEqual(self.call("/static/%2e%2e%2fconfig.py")[0], 404)

    def test_status_and_settings(self):
        self.worker.tick()
        status = json.loads(self.call("/api/status")[2])
        self.assertEqual(status["mode"], "active")
        self.assertEqual(status["monitors"][0]["printer"], "Printer One")
        settings = json.loads(self.call("/api/settings")[2])
        self.assertTrue(settings["secrets"]["pushbullet_token"])
        self.assertNotIn("o.test", json.dumps(settings))

    def test_saving_settings(self):
        status, _, body = self.call("/api/settings", "PUT", {"max_checks_per_hour": 5, "monitors": {"m1": {"notes": "Logo."}}})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["max_checks_per_hour"], 5)
        self.assertEqual(self.settings.get()["monitors"]["m1"]["notes"], "Logo.")
        status, _, body = self.call("/api/settings", "PUT", {"effort": "extreme"})
        self.assertEqual(status, 400)
        self.assertIn("effort", json.loads(body)["error"])

    def test_cross_site_and_non_json_requests_are_refused(self):
        evil = {"Origin": "http://evil.example", "Content-Type": "application/json"}
        self.assertEqual(self.call("/api/settings", "PUT", {"enabled": False}, headers=evil)[0], 403)
        form = {"Content-Type": "text/plain"}
        self.assertEqual(self.call("/api/settings", "PUT", {"enabled": False}, headers=form)[0], 415)
        self.assertTrue(self.settings.get()["enabled"])
        same = {"Origin": self.base, "Content-Type": "application/json"}
        self.assertEqual(self.call("/api/settings", "PUT", {"enabled": False}, headers=same)[0], 200)

    def test_checks_and_photos(self):
        check = json.loads(self.call("/api/test/ai", "POST", {"monitor_id": "m1"})[2])
        self.assertEqual(check["kind"], "test")
        checks = json.loads(self.call("/api/checks")[2])
        self.assertEqual(checks[0]["id"], check["id"])
        status, headers, body = self.call(f"/api/checks/{check['id']}/current.jpg")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/jpeg", b"current-c1"))
        self.assertEqual(self.call(f"/api/checks/{check['id']}/secret.jpg")[0], 404)
        self.assertEqual(self.call("/api/checks/..%2f..%2fconfig/current.jpg")[0], 404)

    def test_manual_actions(self):
        self.assertEqual(self.call("/api/poll", "POST", {})[0], 200)
        self.assertEqual(self.call("/api/test/notify", "POST", {})[0], 200)
        self.assertEqual(self.push.sent[0][0], "note")
        status, _, body = self.call("/api/test/ai", "POST", {})
        self.assertEqual(status, 400)
        self.assertIn("monitor_id", json.loads(body)["error"])


if __name__ == "__main__":
    unittest.main()
