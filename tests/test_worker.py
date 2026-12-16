import unittest

from app.verifier import Verdict
from app.worker import notification_body

from .fakes import START, FakePrintGuard, WorkerCase


class FirstPoll(WorkerCase):
    def test_alerts_from_before_the_start_are_ignored(self):
        self.pg.add_alert("m1", START - 300)
        self.worker.tick()
        self.clock.advance(60)
        self.worker.tick()
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.checks(), [])
        self.assertEqual(self.store.state["last_alert_ts"], START - 300)


class ZeroProgress(WorkerCase):
    def alert_at(self, progress):
        self.pg.printers_list[0]["device_state"]["progress"] = progress
        self.worker.tick()
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()

    def test_alerts_at_zero_percent_are_skipped(self):
        self.alert_at(0.0)
        self.assertEqual(self.ai.calls, [])
        self.assertIn("0%", self.checks("skipped")[0]["note"])

    def test_alerts_at_zero_percent_can_be_checked(self):
        self.settings.update({"skip_zero_progress": False})
        self.alert_at(0.0)
        self.assertEqual(len(self.ai.calls), 1)

    def test_alerts_once_printing_are_checked(self):
        self.alert_at(1.0)
        self.assertEqual(len(self.ai.calls), 1)


class Downtime(WorkerCase):
    def test_alerts_from_a_long_downtime_are_ignored(self):
        self.worker.tick()
        self.clock.advance(3 * 3600)  # the service was down for three hours
        self.pg.add_alert("m1", self.clock.t - 2 * 3600)
        self.pg.add_alert("m1", self.clock.t - 30)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.checks()[0]["alerts"], 1)


class Intervals(WorkerCase):
    def test_polls_every_minute_while_a_print_is_watched(self):
        self.assertEqual(self.worker.tick(), 60)
        self.assertEqual(self.worker.status()["mode"], "active")

    def test_polls_every_minute_while_the_printer_is_on_but_idle(self):
        self.pg.monitors_list[0]["watching"] = False
        self.pg.printers_list[0]["device_state"]["status"] = "idle"
        self.assertEqual(self.worker.tick(), 60)
        self.assertEqual(self.worker.status()["mode"], "active")
        self.assertTrue(self.worker.status()["monitors"][0]["printer_on"])

    def test_polls_every_ten_minutes_while_the_printer_is_off(self):
        self.pg.monitors_list[0]["watching"] = False
        self.pg.printers_list[0]["online"] = False
        self.pg.printers_list[0]["device_state"]["status"] = "offline"
        self.assertEqual(self.worker.tick(), 600)
        self.assertEqual(self.worker.status()["mode"], "idle")
        self.assertFalse(self.worker.status()["monitors"][0]["printer_on"])

    def test_a_disabled_monitor_does_not_keep_polling_fast(self):
        self.pg.monitors_list[0]["enabled"] = False
        self.assertEqual(self.worker.tick(), 600)

    def test_a_monitor_without_a_printer_counts_while_watched(self):
        self.pg.monitors_list[0]["printer_id"] = None
        self.assertEqual(self.worker.tick(), 60)
        self.pg.monitors_list[0]["watching"] = False
        self.assertEqual(self.worker.tick(), 600)

    def test_an_alert_found_after_the_printer_was_switched_on_is_checked(self):
        self.pg.monitors_list[0]["watching"] = False
        self.pg.printers_list[0]["online"] = False
        self.worker.tick()  # printer off: baseline, next poll in 10 min
        self.clock.advance(400)
        self.pg.printers_list[0]["online"] = True
        self.pg.monitors_list[0]["watching"] = True
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(200)
        self.assertEqual(self.worker.tick(), 60)
        self.assertEqual(len(self.ai.calls), 1)

    def test_printguard_down_is_shown_and_retried_soon(self):
        self.pg.fail = "cannot reach PrintGuard"
        self.assertEqual(self.worker.tick(), 60)
        status = self.worker.status()
        self.assertEqual(status["mode"], "error")
        self.assertIn("cannot reach", status["error"])

    def test_status_lists_monitors_with_printer_state(self):
        self.worker.tick()
        row = self.worker.status()["monitors"][0]
        self.assertEqual(row["printer"], "Printer One")
        self.assertEqual(row["printer_status"], "printing")
        self.assertEqual(row["progress"], 40.0)
        self.assertTrue(row["watching"])
        self.assertTrue(row["ai_check"])


class Verdicts(WorkerCase):
    def setUp(self):
        super().setUp()
        self.worker.tick()  # baseline
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t, score=0.96)
        self.clock.advance(30)

    def test_false_alarm_is_logged_without_a_notification(self):
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 1)
        photos, prompt, kwargs = self.ai.calls[0]
        self.assertEqual([p.name for p in photos], ["alert", "current"])
        self.assertEqual(photos[0].jpeg, f"alert-m1-{int(START + 30)}".encode())
        self.assertIn("30 s after the alert", photos[1].caption)
        self.assertIn("Printer One, a Bambu Lab H2C 3D printer", prompt)
        self.assertIn("score 0.96", prompt)
        self.assertEqual(kwargs["model"], "opus")
        self.assertEqual(kwargs["effort"], "low")
        self.assertEqual(self.push.sent, [])
        [check] = self.checks()
        self.assertEqual((check["kind"], check["verdict"], check["action"]), ("ai", "ok", "suppressed"))
        self.assertEqual(check["images"], ["alert", "current"])
        self.assertEqual(self.worker.status()["ai_runs_last_hour"], 1)

    def test_failure_is_sent_with_the_latest_photo(self):
        self.ai.verdicts.append(Verdict(verdict="failure", confidence=0.93, reason="Spaghetti around the nozzle."))
        self.worker.tick()
        [(kind, title, body, jpeg)] = self.push.sent
        self.assertEqual(kind, "photo")
        self.assertEqual(title, "Print failure: Printer One")
        self.assertIn("AI: Spaghetti around the nozzle. (93% sure)", body)
        self.assertIn("Detector: 1 alert since", body)
        self.assertIn("Job: Benchy (40% done)", body)
        self.assertEqual(jpeg, b"current-c1")
        self.assertEqual(self.checks()[0]["action"], "notified")

    def test_unsure_can_be_sent_at_once(self):
        self.settings.update({"on_unsure": "send"})
        self.ai.verdicts.append(Verdict(verdict="unsure", confidence=0.4, reason="Too dark."))
        self.worker.tick()
        self.assertEqual(self.push.sent[0][1], "Possible print problem: Printer One")

    def test_unsure_is_checked_again_and_then_sent(self):
        self.ai.verdicts += [Verdict(verdict="unsure", confidence=0.4, reason="Too dark."), Verdict(verdict="unsure", confidence=0.5, reason="Still dark.")]
        self.worker.tick()
        self.assertEqual(self.push.sent, [])
        self.assertEqual(self.checks()[0]["action"], "recheck_later")
        row = self.worker.status()["monitors"][0]
        self.assertEqual((row["pending"], row["waiting"]), (1, "recheck"))
        self.clock.advance(120)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 1)  # not before three minutes
        self.clock.advance(61)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 2)
        self.assertEqual(self.push.sent[0][1], "Possible print problem: Printer One")
        self.assertEqual(self.checks()[-1]["note"], "second look after an unsure verdict")
        self.assertEqual(self.worker.status()["monitors"][0]["pending"], 0)

    def test_an_unsure_verdict_that_clears_up_stays_quiet(self):
        self.ai.verdicts += [Verdict(verdict="unsure", confidence=0.4, reason="Too dark."), Verdict(verdict="ok", confidence=0.9, reason="Fine now.")]
        self.worker.tick()
        self.clock.advance(181)
        self.worker.tick()
        self.assertEqual(self.push.sent, [])
        self.assertEqual([c["action"] for c in self.checks()], ["recheck_later", "suppressed"])

    def test_failed_checks_can_be_retried(self):
        self.settings.update({"on_error": "retry"})
        self.ai.verdicts += [Verdict(error="Claude Code error: overloaded")] * 4
        for _ in range(4):
            self.worker.tick()
            self.clock.advance(181)
        self.assertEqual(len(self.ai.calls), 4)
        self.assertEqual([c["action"] for c in self.checks()], ["retry_later"] * 3 + ["notified"])
        self.assertEqual(self.push.sent[0][1], "PrintGuard alert (AI check failed 4 times): Printer One")

    def test_a_retry_that_works_stays_quiet(self):
        self.settings.update({"on_error": "retry"})
        self.ai.verdicts += [Verdict(error="Claude Code error: overloaded"), Verdict(verdict="ok", confidence=0.9, reason="Fine.")]
        self.worker.tick()
        self.clock.advance(181)
        self.worker.tick()
        self.assertEqual(self.push.sent, [])

    def test_unsure_can_be_kept_quiet(self):
        self.settings.update({"on_unsure": "log"})
        self.ai.verdicts.append(Verdict(verdict="unsure", confidence=0.4, reason="Too dark."))
        self.worker.tick()
        self.assertEqual(self.push.sent, [])
        self.assertEqual(self.checks()[0]["action"], "suppressed")

    def test_a_failed_ai_check_forwards_the_alert(self):
        self.ai.verdicts.append(Verdict(error="Claude Code error: usage limit reached"))
        self.worker.tick()
        [(_, title, body, _)] = self.push.sent
        self.assertEqual(title, "PrintGuard alert (AI check failed): Printer One")
        self.assertIn("AI check failed: Claude Code error: usage limit reached", body)

    def test_a_failed_ai_check_can_be_kept_quiet(self):
        self.settings.update({"on_error": "log"})
        self.ai.verdicts.append(Verdict(error="timeout"))
        self.worker.tick()
        self.assertEqual(self.push.sent, [])

    def test_text_is_sent_when_the_photo_upload_fails(self):
        self.push.fail_photo = True
        self.ai.verdicts.append(Verdict(verdict="failure", confidence=0.9, reason="Part knocked over."))
        self.worker.tick()
        self.assertEqual(self.push.sent[0][0], "note")
        self.assertEqual(self.checks()[0]["action"], "notified")

    def test_notification_errors_are_logged(self):
        self.push.fail_all = True
        self.ai.verdicts.append(Verdict(verdict="failure", confidence=0.9, reason="Part knocked over."))
        self.worker.tick()
        check = self.checks()[0]
        self.assertEqual(check["action"], "notify_failed")
        self.assertIn("HTTP 500", check["notify_error"])

    def test_missing_token_is_logged(self):
        self.settings.update({"pushbullet_token": None})
        self.ai.verdicts.append(Verdict(verdict="failure", confidence=0.9, reason="Part knocked over."))
        self.worker.tick()
        self.assertEqual(self.checks()[0]["action"], "not_configured")

    def test_a_missing_alert_photo_leaves_the_current_frame(self):
        self.pg.snap_images.clear()
        self.worker.tick()
        photos, prompt, _ = self.ai.calls[0]
        self.assertEqual([p.name for p in photos], ["current"])
        self.assertNotIn("after the alert", photos[0].caption)
        self.assertNotIn("./alert.jpg", prompt)

    def test_no_photo_at_all_counts_as_a_failed_check(self):
        self.pg.snap_images.clear()
        self.pg.frames.clear()
        self.worker.tick()
        self.assertEqual(self.ai.calls, [])
        self.assertIn("no photo", self.checks()[0]["error"])
        self.assertEqual(self.push.sent[0][0], "note")


class Guard(WorkerCase):
    def setUp(self):
        super().setUp()
        self.worker.tick()

    def alert_and_tick(self, after: float = 30) -> None:
        self.clock.advance(after)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()

    def test_alerts_within_three_minutes_wait_for_one_check(self):
        self.alert_and_tick()
        self.assertEqual(len(self.ai.calls), 1)
        self.alert_and_tick()  # 1 min after the check
        self.alert_and_tick()  # 2 min after the check
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.worker.status()["monitors"][0]["pending"], 2)
        self.clock.advance(60)  # 3 min after the check
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 2)
        self.assertEqual(self.checks()[-1]["alerts"], 2)
        photos = self.ai.calls[1][0]
        self.assertEqual(photos[0].jpeg, f"alert-m1-{int(self.pg.events_list[-1]['ts'])}".encode())

    def test_the_guard_can_be_switched_off(self):
        self.settings.update({"min_check_interval_min": 0})
        self.alert_and_tick()
        self.alert_and_tick()
        self.assertEqual(len(self.ai.calls), 2)

    def test_hourly_limit_waits_for_a_free_check(self):
        self.settings.update({"max_checks_per_hour": 1, "min_check_interval_min": 0})
        self.alert_and_tick()
        first_run = self.store.state["ai_runs"][0]
        self.alert_and_tick()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.push.sent, [])
        row = self.worker.status()["monitors"][0]
        self.assertEqual((row["pending"], row["waiting"]), (1, "limit"))
        self.assertAlmostEqual(row["next_check_at"], first_run + 3601, places=3)
        self.clock.t = first_run + 3602
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 2)
        self.assertEqual(self.push.sent, [])

    def test_hourly_limit_can_only_log(self):
        self.settings.update({"max_checks_per_hour": 1, "min_check_interval_min": 0, "on_limit": "log"})
        self.alert_and_tick()
        self.alert_and_tick()
        self.assertEqual(self.push.sent, [])
        self.assertIn("limit of 1 AI checks", self.checks("skipped")[0]["note"])
        self.assertEqual(self.worker.status()["monitors"][0]["pending"], 0)

    def test_hourly_limit_forwards_alerts_unchecked(self):
        self.settings.update({"max_checks_per_hour": 1, "min_check_interval_min": 0, "on_limit": "send"})
        self.alert_and_tick()
        self.alert_and_tick()
        self.assertEqual(len(self.ai.calls), 1)
        forwarded = self.checks("forwarded")[0]
        self.assertIn("limit of 1 AI checks per hour", forwarded["note"])
        [(_, title, body, _)] = self.push.sent
        self.assertEqual(title, "PrintGuard alert: Printer One")
        self.assertIn("Not checked by AI: the limit of 1 AI checks per hour was reached", body)

    def test_hourly_limit_frees_up_after_an_hour(self):
        self.settings.update({"max_checks_per_hour": 1, "min_check_interval_min": 0})
        self.alert_and_tick()
        self.clock.advance(3600)
        self.alert_and_tick()
        self.assertEqual(len(self.ai.calls), 2)


class Printers(WorkerCase):
    def setUp(self):
        super().setUp()
        self.pg.monitors_list.append(FakePrintGuard.monitor("m2", "c2", "p2"))
        self.pg.printers_list.append(FakePrintGuard.printer("p2", "Printer Two"))
        self.worker.tick()

    def test_each_printer_is_checked_on_its_own(self):
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.pg.add_alert("m2", self.clock.t + 1)
        self.clock.advance(30)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 2)
        self.assertEqual({c["printer"] for c in self.checks()}, {"Printer One", "Printer Two"})
        self.clock.advance(30)
        self.pg.add_alert("m2", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 2)  # m2 waits for its own guard
        self.assertEqual([r["pending"] for r in self.worker.status()["monitors"]], [0, 1])

    def test_alerts_of_a_printer_that_stopped_are_skipped(self):
        self.pg.monitors_list[1]["watching"] = False
        self.clock.advance(30)
        self.pg.add_alert("m2", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.checks("skipped")[0]["printer"], "Printer Two")

    def test_pending_alerts_are_dropped_when_the_print_ends(self):
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()  # checked, guard starts
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()  # pending
        self.pg.monitors_list[0]["watching"] = False
        self.clock.advance(60)
        self.worker.tick()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertIn("ended", self.checks("skipped")[0]["note"])

    def test_ai_check_can_be_turned_off_per_printer(self):
        self.settings.update({"monitors": {"m2": {"ai_check": False}}})
        self.clock.advance(30)
        self.pg.add_alert("m2", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.push.sent[0][1], "PrintGuard alert: Printer Two")

    def test_monitor_notes_reach_the_prompt(self):
        self.settings.update({"monitors": {"m1": {"notes": "The plate has a snowflake logo."}}})
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()
        self.assertIn("The plate has a snowflake logo.", self.ai.calls[0][1])


class Paused(WorkerCase):
    def test_paused_service_does_not_call_printguard_and_restarts_fresh(self):
        self.worker.tick()
        self.settings.update({"enabled": False})
        self.pg.calls.clear()
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.worker.tick()
        self.assertEqual(self.pg.calls, [])
        self.assertEqual(self.worker.status()["mode"], "paused")
        self.settings.update({"enabled": True})
        self.worker.tick()  # new baseline: the alert from the pause is not replayed
        self.clock.advance(60)
        self.worker.tick()
        self.assertEqual(self.ai.calls, [])


class ManualActions(WorkerCase):
    def test_test_ai_logs_a_test_check(self):
        check = self.worker.test_ai("m1")
        self.assertEqual((check["kind"], check["verdict"], check["action"]), ("test", "ok", "none"))
        self.assertIn("test run", self.ai.calls[0][1])
        self.assertEqual(check["images"], ["current"])

    def test_test_ai_rejects_an_unknown_monitor(self):
        with self.assertRaises(ValueError):
            self.worker.test_ai("nope")

    def test_test_notify(self):
        self.worker.test_notify()
        self.assertEqual(self.push.sent[0][0], "note")

    def test_test_notify_needs_a_token(self):
        self.settings.update({"pushbullet_token": None})
        with self.assertRaises(ValueError):
            self.worker.test_notify()


class Body(unittest.TestCase):
    def test_forwarded_body(self):
        body = notification_body({"note": "AI check is off", "alerts": 3, "first_alert_ts": START, "top_score": 0.97})
        self.assertIn("Not checked by AI: AI check is off", body)
        self.assertIn("Detector: 3 alerts since", body)
        self.assertIn("top score 0.97", body)


if __name__ == "__main__":
    unittest.main()
