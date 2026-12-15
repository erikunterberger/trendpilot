"""The two failures found on 12/7/2026: Gemini's Google Search quota ran out
(every grounded call returned 429 for a week), and scheduled runs started
during a brief wake from standby before Wi-Fi was back."""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from google.genai import errors as genai_errors

from src import daily_runner as dr
from src.analysis import analyzer


def quota_error():
    return genai_errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                                    "message": "You exceeded your current quota"}})


class FakeModels:
    """Refuses any request that carries the Google Search tool."""

    def __init__(self, plain_errors=0):
        self.calls, self.plain_errors = [], plain_errors

    def generate_content(self, model, contents, config):
        searched = bool(config.tools)
        self.calls.append((searched, contents))
        if searched:
            raise quota_error()
        if self.plain_errors:
            self.plain_errors -= 1
            raise quota_error()
        return SimpleNamespace(candidates=[], text="OK")


class SearchFallback(unittest.TestCase):
    def setUp(self):
        analyzer.reset_search_state()
        self.addCleanup(analyzer.reset_search_state)
        for p in (mock.patch.object(analyzer.time, "sleep"),
                  mock.patch.object(analyzer.config, "GEMINI_SEARCH", True),
                  mock.patch.object(analyzer.config, "GEMINI_FALLBACK_MODELS", [])):
            p.start()
            self.addCleanup(p.stop)

    def test_grounding_429_switches_to_plain_and_stays_off(self):
        client = SimpleNamespace(models=FakeModels())
        self.assertEqual(analyzer._generate(client, "screen"), "OK")
        self.assertTrue(analyzer.search_blocked())
        (s1, _), (s2, c2) = client.models.calls
        self.assertEqual((s1, s2), (True, False))
        self.assertTrue(c2.endswith(analyzer.NO_SEARCH_NOTE))
        # Later stages go straight to plain: no wasted grounded call or backoff.
        analyzer._generate(client, "draft")
        self.assertEqual(client.models.calls[2], (False, "draft" + analyzer.NO_SEARCH_NOTE))
        self.assertEqual(len(client.models.calls), 3)

    def test_plain_429_still_uses_backoff_and_gives_up(self):
        client = SimpleNamespace(models=FakeModels(plain_errors=99))
        with self.assertRaises(genai_errors.APIError):
            analyzer._generate(client, "x", use_search=False)
        self.assertEqual(len(client.models.calls), analyzer.MAX_LLM_ATTEMPTS)

    def test_plain_429_recovers_on_retry(self):
        client = SimpleNamespace(models=FakeModels(plain_errors=1))
        self.assertEqual(analyzer._generate(client, "x", use_search=False), "OK")


    def test_search_off_in_config_never_tries_it(self):
        client = SimpleNamespace(models=FakeModels())
        with mock.patch.object(analyzer.config, "GEMINI_SEARCH", False):
            self.assertEqual(analyzer._generate(client, "screen"), "OK")
        self.assertEqual(client.models.calls, [(False, "screen" + analyzer.NO_SEARCH_NOTE)])
        self.assertFalse(analyzer.search_blocked())  # turned off, not refused


class ModelSubstitution(unittest.TestCase):
    def check(self, asked, got):
        analyzer.reset_search_state()
        self.addCleanup(analyzer.reset_search_state)
        answer = SimpleNamespace(candidates=[], text="OK", model_version=got)
        client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: answer))
        with mock.patch.object(analyzer.config, "ANALYSIS_MODEL", asked):
            analyzer._generate(client, "x", use_search=False)
        return analyzer.substituted_model()

    def test_a_different_model_is_reported(self):
        self.assertEqual(self.check("gemini-2.5-flash", "gemini-3.5-flash-lite"), "gemini-3.5-flash-lite")
        self.assertEqual(self.check("gemini-3.5-flash", "gemini-3.5-flash-lite"), "gemini-3.5-flash-lite")

    def test_the_same_model_is_not(self):
        for asked, got in (("gemini-4-hydrogen", "gemini-4-hydrogen"), ("gemini-4-hydrogen", "gemini-4-hydrogen-001"),
                           ("models/gemini-4-hydrogen", "gemini-4-hydrogen"), ("gemini-flash-latest", "gemini-3.8-flash"),
                           ("gemini-4-hydrogen", None)):
            with self.subTest(asked=asked, got=got):
                self.assertIsNone(self.check(asked, got))


class NetworkWait(unittest.TestCase):
    def test_waits_until_online(self):
        answers = iter([False, False, True])
        sleeps = []
        self.assertTrue(dr.wait_for_network(timedelta(minutes=5), 15, check=lambda: next(answers),
                                            sleep=sleeps.append))
        self.assertEqual(sleeps, [15, 15])

    def test_gives_up_after_the_deadline(self):
        self.assertFalse(dr.wait_for_network(timedelta(0), 15, check=lambda: False, sleep=lambda s: None))

    def test_online_false_when_a_host_is_unreachable(self):
        with mock.patch.object(dr.socket, "create_connection", side_effect=OSError("no route")):
            self.assertFalse(dr.online())


class NoNetworkDoesNotUseAnAttempt(unittest.TestCase):
    def test_state_and_log(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with mock.patch.object(dr, "STATE_FILE", d / "state.json"), \
                 mock.patch.object(dr, "LOG_FILE", d / "run_log.txt"), \
                 mock.patch.object(dr, "REPORTS_DIR", d), \
                 mock.patch.object(dr, "wait_for_network", return_value=False), \
                 mock.patch.object(dr, "run_pipeline") as run:
                dr.save_state({"date": dr.datetime.now().date().isoformat(), "status": "failed",
                               "attempts": 1}, d / "state.json")
                self.assertEqual(dr.main(["--force"]), 0)
                state = dr.load_state(d / "state.json")
            run.assert_not_called()
            self.assertEqual((state["status"], state["attempts"]), ("no_network", 1))
            self.assertIn("not counted as an attempt", (d / "run_log.txt").read_text(encoding="utf-8"))
            # ...so the next trigger is still allowed to try.
            now = dr.datetime.fromisoformat(state["started"]).replace(hour=10)
            if now.weekday() < 5:
                self.assertTrue(dr.decide(now, state, report_done=False)[0])


if __name__ == "__main__":
    unittest.main()
