"""Erik's rule (12/15/2026): a backup model must NEVER answer unless the main
model (Gemini 4 Hydrogen) can't run at all."""
import unittest
from types import SimpleNamespace
from unittest import mock

from google.genai import errors as genai_errors

from src.analysis import analyzer

MAIN, B1, B2 = "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"


def err(code):
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, {"error": {"code": code, "message": f"HTTP {code}", "status": "X"}})


class BackupModel(unittest.TestCase):
    def setUp(self):
        analyzer.reset_search_state()
        self.addCleanup(analyzer.reset_search_state)
        self.sleeps = []
        for p in (mock.patch.object(analyzer.time, "sleep", side_effect=self.sleeps.append),
                  mock.patch.object(analyzer.config, "ANALYSIS_MODEL", MAIN),
                  mock.patch.object(analyzer.config, "GEMINI_SEARCH", False),
                  mock.patch.object(analyzer.config, "GEMINI_FALLBACK_MODELS", [B1, B2])):
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, plan):
        script = SimpleNamespace(calls=[], plan={k: list(v) for k, v in plan.items()})
        def gen(model, contents, config):
            script.calls.append(model)
            q = script.plan.get(model, [])
            o = q.pop(0) if q else "ok"
            if isinstance(o, int):
                raise err(o)
            return SimpleNamespace(candidates=[], text=f"answer from {model}", model_version=model)
        client = SimpleNamespace(models=SimpleNamespace(generate_content=gen))
        out = analyzer._generate(client, "x", use_search=False)
        return out, script.calls

    # --- the backup must NOT run ---
    def test_main_model_answering_means_no_backup(self):
        out, calls = self.run_with({})
        self.assertEqual((out, calls), (f"answer from {MAIN}", [MAIN]))
        self.assertEqual(analyzer.backup_answers(), [])

    def test_main_model_recovering_on_its_last_try_means_no_backup(self):
        n = analyzer.MAX_LLM_ATTEMPTS
        out, calls = self.run_with({MAIN: [503] * (n - 1)})
        self.assertEqual(calls, [MAIN] * n)
        self.assertEqual(out, f"answer from {MAIN}")
        self.assertEqual(analyzer.backup_answers(), [])

    def test_main_model_is_given_about_three_minutes(self):
        self.run_with({MAIN: [503] * analyzer.MAX_LLM_ATTEMPTS})
        self.assertEqual(self.sleeps[:analyzer.MAX_LLM_ATTEMPTS - 1], [20, 40, 60, 80])

    def test_errors_a_backup_cant_fix_are_raised(self):
        for code in (400, 401, 403):
            with self.subTest(code=code):
                with self.assertRaises(genai_errors.APIError):
                    self.run_with({MAIN: [code]})
        self.assertEqual(analyzer.backup_answers(), [])

    def test_next_request_goes_back_to_the_main_model(self):
        n = analyzer.MAX_LLM_ATTEMPTS
        self.run_with({MAIN: [503] * n})
        out, calls = self.run_with({})
        self.assertEqual((out, calls), (f"answer from {MAIN}", [MAIN]))

    def test_no_backup_configured_means_none(self):
        with mock.patch.object(analyzer.config, "GEMINI_FALLBACK_MODELS", []):
            with self.assertRaises(genai_errors.APIError):
                self.run_with({MAIN: [503] * analyzer.MAX_LLM_ATTEMPTS})

    # --- the backup MAY run ---
    def test_overloaded_through_every_try_uses_the_first_backup(self):
        n = analyzer.MAX_LLM_ATTEMPTS
        out, calls = self.run_with({MAIN: [503] * n})
        self.assertEqual(calls, [MAIN] * n + [B1])
        self.assertEqual(out, f"answer from {B1}")
        self.assertEqual(analyzer.backup_answers(),
                         [{"model": B1, "backup": True, "why": f"HTTP 503 on all {n} tries"}])
        self.assertIsNone(analyzer.substituted_model())  # a backup isn't a silent swap

    def test_out_of_daily_quota_uses_the_backup(self):
        out, _ = self.run_with({MAIN: [429] * analyzer.MAX_LLM_ATTEMPTS})
        self.assertEqual(out, f"answer from {B1}")

    def test_retired_model_goes_straight_to_the_backup(self):
        out, calls = self.run_with({MAIN: [404]})
        self.assertEqual((out, calls), (f"answer from {B1}", [MAIN, B1]))
        self.assertIn("model not found", analyzer.backup_answers()[0]["why"])

    def test_second_backup_only_when_the_first_fails_too(self):
        n = analyzer.MAX_LLM_ATTEMPTS
        out, calls = self.run_with({MAIN: [503] * n, B1: [503] * analyzer.BACKUP_ATTEMPTS})
        self.assertEqual(calls, [MAIN] * n + [B1] * analyzer.BACKUP_ATTEMPTS + [B2])
        self.assertEqual(out, f"answer from {B2}")

    def test_everything_down_raises(self):
        n, b = analyzer.MAX_LLM_ATTEMPTS, analyzer.BACKUP_ATTEMPTS
        with self.assertRaises(genai_errors.APIError):
            self.run_with({MAIN: [503] * n, B1: [503] * b, B2: [503] * b})


if __name__ == "__main__":
    unittest.main()
