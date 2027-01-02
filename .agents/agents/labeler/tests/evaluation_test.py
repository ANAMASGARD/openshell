# SPDX-License-Identifier: Apache-2.0
"""Check preview-only scoring, controls, recovery signals and safe summaries."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import evaluate
from report import operation

CASES = {c["id"]: c for c in json.loads((evaluate.HERE / "cases.json").read_text())}
EXAMPLES = json.loads((evaluate.HERE / "examples.json").read_text())


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def run_case(self, name, proposal=None, **kwargs):
        return evaluate.evaluate(
            CASES[name],
            self.root / name,
            proposal if proposal is not None else EXAMPLES.get(name),
            **kwargs,
        )

    def test_baseline_runs_the_real_helper_and_skips_without_sessions(self):
        rows = {name: self.run_case(name) for name in CASES}
        self.assertEqual(len(rows), 11)
        for name in ("merged", "completed", "unaccepted"):
            self.assertEqual(rows[name]["category"], "skipped")
            self.assertEqual(rows[name]["rounds"], 0)
        self.assertTrue(rows["evaluation"]["ambiguity_useful"])
        self.assertTrue(rows["migration"]["migration"])
        self.assertTrue(rows["python"]["preserved"])
        self.assertEqual(rows["partial"]["category"], "held")
        self.assertEqual(rows["jaeger"]["category"], "semantic")
        summary = evaluate.summarize(list(rows.values()))
        self.assertEqual(summary["valid_previews"], 7)
        self.assertEqual(summary["correct"], 10)
        self.assertEqual(summary["topic_recall"], round(12 / 13, 6))
        self.assertIsNone(summary["total_cost_usd"])
        self.assertEqual(summary["unmeasured_cost_cases"], 8)

    def test_semantic_and_contract_errors_are_distinct(self):
        wrong = EXAMPLES["mxc"] | {
            "area": "area:runtime",
            "reasons": [
                EXAMPLES["mxc"]["reasons"][0]
                | {"labels": ["area:runtime", "topic:testing"]}
            ],
        }
        self.assertEqual(self.run_case("mxc", wrong)["category"], "semantic")
        self.assertEqual(
            self.run_case("python", {"area": False})["category"], "invalid_contract"
        )
        missing = EXAMPLES["evaluation"] | {"ambiguity": None}
        self.assertFalse(self.run_case("evaluation", missing)["correct"])
        removal = EXAMPLES["migration"]["removals"][0] | {"label": "human:assigned"}
        self.assertEqual(
            self.run_case("migration", EXAMPLES["migration"] | {"removals": [removal]})[
                "category"
            ],
            "held",
        )

    def test_multiple_alternatives_cannot_be_combined(self):
        case = CASES["gateway"] | {
            "outcomes": [
                ["area:build", "topic:operability"],
                ["area:platform", "topic:architecture"],
            ]
        }
        report = {
            "status": "preview",
            "preserve": case["labels"],
            "final_labels": case["labels"] + ["topic:operability"],
        }
        self.assertFalse(evaluate.score(case, report, EXAMPLES["gateway"])["correct"])

    def test_recordings_keep_raw_failures_and_check_snapshot_identity(self):
        root = self.root / "recordings"
        for name in ("dns", "python", "mxc"):
            (root / name).mkdir(parents=True)
        path = root / "dns/round-1.json"
        path.write_text("{invalid")
        self.assertEqual(
            self.run_case("dns", recordings=root)["category"], "invalid_output"
        )
        self.assertEqual(path.read_text(), "{invalid")
        for name in ("python", "mxc"):
            response = {
                "is_error": False,
                "subtype": "success",
                "duration_ms": 321,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "cache_read_input_tokens": 8,
                    "cache_creation_input_tokens": 0,
                },
                "total_cost_usd": 0.123,
                "structured_output": EXAMPLES[name]
                | {
                    "schema_version": 1,
                    "snapshot_id": "mxc",
                    "repository": "Owner/Repo",
                    "kind": "issue",
                    "number": 3,
                },
            }
            (root / name / "round-1.json").write_text(json.dumps(response))
        wrong = self.run_case("python", recordings=root)
        self.assertEqual(wrong["category"], "invalid_contract")
        right = self.run_case("mxc", recordings=root)
        self.assertTrue(right["correct"])
        summary = evaluate.summarize([wrong, right])
        self.assertEqual(summary["cost_per_correct"], 0.246)
        self.assertEqual(summary["input_tokens"], 200)
        self.assertEqual(summary["cache_read_input_tokens"], 16)
        self.assertEqual(summary["cache_creation_input_tokens"], 0)

    def test_operational_report_exposes_only_safe_recovery_fields(self):
        secret = "sensitive content"
        error = {
            "type": "GitHubError",
            "status": 429,
            "retry_at": 1234,
            "message": secret,
        }
        report = {
            "status": "error",
            "stage": "apply",
            "error": error,
            "diagnostics": [secret],
        }
        summary = operation(
            report,
            [{"status": "failed", "session_id": secret}],
            workflow="label.yml",
            run_id=42,
        )
        self.assertNotIn(secret, json.dumps(summary))
        self.assertEqual(summary["category"], "api")
        self.assertEqual(summary["failed_rounds"], [1])
        self.assertEqual(summary["run_id"], 42)
        self.assertEqual(summary["retry_at"], 1234)
        report["additional_errors"] = [{"uncertain_write": True}]
        partial = operation(report, [])
        self.assertTrue(partial["uncertain_write"])
        self.assertEqual(partial["category"], "partial")
        for status, expected in (
            ("unchanged", "unchanged"),
            ("error", "runtime"),
            ("prerequisite", "prerequisite"),
        ):
            self.assertEqual(operation({"status": status}, [])["category"], expected)

    def test_repeated_previews_use_the_same_packet(self):
        first = self.run_case("dns")
        again = evaluate.evaluate(CASES["dns"], self.root / "repeat", EXAMPLES["dns"])
        self.assertEqual(first["evidence_hashes"], again["evidence_hashes"])
        self.assertEqual(first["rounds"], 1)

    def test_usage_is_incomplete_when_one_round_has_no_measurements(self):
        summary = operation(
            {"status": "preview"}, [{"total_cost_usd": 0.01, "input_tokens": 50}, {}]
        )
        self.assertIsNone(summary["total_cost_usd"])
        self.assertIsNone(summary["input_tokens"])

    def test_default_path_never_calls_a_live_classifier(self):
        with patch.object(
            evaluate.runner, "classify", side_effect=AssertionError("live inference")
        ) as live:
            row = self.run_case("dns")
            self.assertTrue(row["correct"])
            live.assert_not_called()
