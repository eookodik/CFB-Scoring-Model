import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dispatch_parlay.sh"


class DispatchTests(unittest.TestCase):
    def run_dispatch(self, pat="", token="", gh_status=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$@" > "$CAPTURE"\n'
                'exit "$GH_STATUS"\n'
            )
            gh.chmod(0o755)
            capture = root / "capture"
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", GH_PAT=pat,
                       GITHUB_TOKEN=token, GH_STATUS=str(gh_status), CAPTURE=str(capture))
            result = subprocess.run(["bash", str(SCRIPT)], env=env, text=True, capture_output=True)
            return result, capture.read_text().splitlines() if capture.exists() else None

    def test_prefers_cross_repo_pat_and_dispatches_expected_event(self):
        result, args = self.run_dispatch(pat="pat", token="default")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(args, ["pat", "api", "--method", "POST",
                                "repos/eookodik/Cross-Sport-Parlay-Builder/dispatches",
                                "-f", "event_type=model-updated"])

    def test_falls_back_to_github_token(self):
        result, args = self.run_dispatch(token="fallback")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(args[0], "fallback")

    def test_missing_or_inaccessible_default_token_warns(self):
        for token in ("", "default"):
            with self.subTest(token=token):
                result, _ = self.run_dispatch(token=token, gh_status=1)
                self.assertEqual(result.returncode, 0)
                self.assertIn("::warning::", result.stdout)

    def test_configured_pat_failure_fails_step(self):
        result, _ = self.run_dispatch(pat="pat", gh_status=1)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
