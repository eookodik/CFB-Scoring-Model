import csv
import os
import subprocess
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import grade_cfb as grader


def event(event_id, home="Home", away="Away", home_score="20", away_score="30", final=True):
    return {
        "id": event_id, "date": "2026-12-19T17:00:00Z",
        "status": {"type": {"completed": final, "name": "STATUS_FINAL" if final else "STATUS_IN_PROGRESS"}},
        "competitions": [{"competitors": [
            {"homeAway": "home", "team": {"location": home}, "score": home_score},
            {"homeAway": "away", "team": {"location": away}, "score": away_score},
        ]}],
    }


def pick(side="OVER", total="50", tier="PLAY"):
    return {"date": "2026-12-19", "kickoff": "2026-12-19T17:00:00+00:00",
            "home_team": "Home", "away_team": "Away", "game_id": "", "tier": tier,
            "side": side, "total": total, "decision_at": "2026-12-19T15:00:00+00:00",
            "source": "test", "espn_id": "", "home_score": "", "away_score": "",
            "result": "PENDING"}


class GraderTests(unittest.TestCase):
    def test_final_scores_and_unfinished_games(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        for side, total, expected in [("OVER", "49.5", "WIN"), ("OVER", "50", "PUSH"),
                                      ("OVER", "50.5", "LOSS"), ("UNDER", "50.5", "WIN"),
                                      ("UNDER", "49.5", "LOSS")]:
            with self.subTest(side=side, total=total):
                row = pick(side, total)
                grader.grade_rows([row], now, lambda day: [event("1")])
                self.assertEqual(row["result"], expected)
                self.assertEqual((row["away_score"], row["home_score"]), ("30", "20"))
        row = pick()
        grader.grade_rows([row], now, lambda day: [event("1", final=False)])
        self.assertEqual(row["result"], "PENDING")
        cancelled = event("1")
        cancelled["status"]["type"]["name"] = "STATUS_CANCELED"
        row = pick()
        grader.grade_rows([row], now, lambda day: [cancelled])
        self.assertEqual(row["result"], "PENDING")

    def test_ambiguous_match_and_api_failure(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        row = pick()
        with self.assertLogs(level="WARNING"):
            grader.grade_rows([row], now, lambda day: [event("1"), event("2")])
        self.assertEqual(row["result"], "PENDING")
        with self.assertRaises(OSError):
            grader.grade_rows([pick()], now, lambda day: (_ for _ in ()).throw(OSError("offline")))

    def test_history_latest_published_decision_and_retrospective(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
            (root / "data").mkdir()
            path = root / "data" / "daily_market_log.csv"
            columns = ["kickoff", "away_team", "home_team", "tier", "current_total", "edge", "flags", "updated_at"]
            def commit(rows, stamp):
                with path.open("w", newline="") as file:
                    writer = csv.DictWriter(file, fieldnames=columns)
                    writer.writeheader()
                    writer.writerows(rows)
                env = dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
                subprocess.run(["git", "-C", str(root), "add", "."], check=True)
                subprocess.run(["git", "-C", str(root), "-c", "commit.gpgsign=false",
                                "commit", "-qm", stamp], env=env, check=True)
            base = {"kickoff": "2026-12-19T17:00:00Z", "away_team": "Away",
                    "home_team": "Home", "tier": "LEAN", "current_total": "50",
                    "edge": "2", "flags": "", "updated_at": "2026-12-19T12:00:00Z"}
            commit([base], "2026-12-19T12:00:00Z")
            latest = dict(base, current_total="51", tier="PLAY", updated_at="2026-12-19T15:00:00Z")
            cancelled = dict(base, away_team="Other", tier="LEAN", updated_at="2026-12-19T15:00:00Z")
            retrospective = dict(base, away_team="Retro", flags="RETROSPECTIVE")
            commit([latest, cancelled, retrospective], "2026-12-19T15:00:00Z")
            cancelled["tier"] = "PASS"
            cancelled["updated_at"] = "2026-12-19T16:00:00Z"
            commit([latest, cancelled, retrospective], "2026-12-19T16:00:00Z")
            post = dict(latest, tier="TOP PRIORITY", current_total="99")
            commit([post, cancelled, retrospective], "2026-12-19T18:00:00Z")
            with patch.object(grader, "ROOT", root):
                rows = grader.history()
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["tier"], rows[0]["total"]), ("PLAY", "51"))

    def test_stale_csv_row_does_not_override_newer_report(self):
        published = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)
        row = ("kickoff,away_team,home_team,tier,current_total,edge,flags,updated_at\n"
               "2026-12-19T17:00:00Z,Away,Home,LEAN,50,2,,2026-12-19T12:00:00Z\n")
        observed = grader.csv_rows(row, published, "csv")[0]
        self.assertEqual(observed["decision_at"], "2026-12-19T12:00:00+00:00")

    def test_continuous_csv_grades_selected_buydown_side(self):
        published = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
        row = ("kickoff,away_team,home_team,tier,current_total,buydown_total,side,win_pct,edge,updated_at\n"
               "2026-12-19T17:00:00Z,Away,Home,STRONG LEAN,47,53,UNDER,0.6,0.07,"
               "2026-12-19T15:00:00Z\n")
        observed = grader.csv_rows(row, published, "csv")[0]
        self.assertEqual((observed["side"], observed["total"]), ("UNDER", "53"))
        grader.grade_rows([observed], datetime(2026, 12, 20, tzinfo=timezone.utc),
                          lambda day: [event("1")])
        self.assertEqual(observed["result"], "WIN")

    def test_unpriced_composite_tier_is_not_a_published_play(self):
        published = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
        row = ("kickoff,away_team,home_team,tier,decision,current_total,buydown_total,side,win_pct,updated_at\n"
               "2026-12-19T17:00:00Z,Away,Home,TOP PRIORITY,PASS,50,47,OVER,0.7,"
               "2026-12-19T15:00:00Z\n")
        observed = grader.csv_rows(row, published, "csv")[0]
        self.assertEqual(observed["tier"], "PASS")

    def test_continuous_report_rows_are_read_from_csv_not_misparsed(self):
        text = """Updated: 2026-12-19 10:00 AM EST
| Sat Dec 19 12:00 PM EST | Away at Home | 24 | 26 | 50 | UNDER 53 / -110 | +7.0% | 60.0% | STRONG LEAN | PLAY | Reason |
| Dec 19 1:00 PM | Other at Home | — | — | — | — | — | — | PASS | PASS | No model | — |
"""
        self.assertEqual(grader.report_rows(text, datetime(2026, 12, 19, 15, 1, tzinfo=timezone.utc), "report"), [])

    def test_report_rows_new_year_and_pre_kickoff_filter(self):
        text = """Updated: 2026-12-31 10:00 AM EST
| Fri Jan 01 12:00 PM EST | Away at Home | 51 / 50.5 | 54 | 3.5 | 47.5 / 6.5 | yes | PLAY | none |
"""
        rows = grader.report_rows(text, datetime(2026, 12, 31, 15, 1, tzinfo=timezone.utc), "report")
        self.assertEqual(rows[0]["date"], "2027-01-01")
        self.assertEqual((rows[0]["side"], rows[0]["total"]), ("OVER", "50.5"))
        self.assertEqual(grader.report_rows(text, datetime(2027, 1, 1, 18, tzinfo=timezone.utc), "report"), [])

    def test_report_season_window_and_push_denominator(self):
        now = datetime(2026, 12, 20, 17, tzinfo=timezone.utc)
        rows = [dict(pick(tier="PLAY"), result=result, date=day) for day, result in [
            ("2026-12-19", "WIN"), ("2026-12-20", "PUSH"), ("2026-12-01", "LOSS"),
            ("2025-12-19", "WIN")]]
        report = grader.render(rows, now)
        self.assertIn("2026-12-14 to 2026-12-20", report)
        self.assertIn("| PLAY | 1-0-1 | 100.0% |", report)
        self.assertIn("| PLAY | 1-1-1 | 50.0% |", report)
        self.assertEqual(grader.season_start(datetime(2027, 1, 1, tzinfo=timezone.utc)), date(2026, 8, 1))


if __name__ == "__main__":
    unittest.main()
