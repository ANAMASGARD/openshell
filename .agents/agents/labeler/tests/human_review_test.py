# SPDX-License-Identifier: Apache-2.0
"""Exercise the escalation job with the same GitHub fixtures as the labeler."""

import importlib.util
import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import human_review as review
import reconciliation
from evidence_test import REPO
from reconciliation_test import LiveAPI

spec = importlib.util.spec_from_file_location(
    "escalation", Path(__file__).resolve().parents[2] / "escalation/run.py"
)
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


class ReviewAPI(LiveAPI):
    def __init__(self, pull=False):
        super().__init__()
        self.definitions.append({"name": review.ATTENTION, "node_id": "ATT", "id": 555})
        if pull:
            self.item["pull_request"] = {"url": "pull"}
            self.pull["changed_files"] = 0
        self.removed = False

    def add_comment(self, login, body, kind="User"):
        comments = self.collections["comments"]
        comments.append(
            {
                "id": len(comments) + 1,
                "body": body,
                "created_at": "2026-11-01T00:00:00Z",
                "user": {"type": kind, "login": login},
            }
        )
        return comments[-1]

    def __call__(self, path, **kwargs):
        if path.endswith("/comments") and kwargs.get("method") == "POST":
            self.writes.append("comment")
            return self.add_comment(review.ACTOR, kwargs["data"]["body"], "Bot")
        if path.endswith("/labels") and kwargs.get("method") == "POST":
            self.writes.append("label")
            self.labels.extend(kwargs["data"]["labels"])
            return self.labels
        if path.endswith("/events?per_page=100"):
            return (
                [
                    {
                        "event": "unlabeled",
                        "label": {"name": review.ATTENTION},
                        "created_at": "2026-11-02T00:00:00Z",
                    }
                ]
                if self.removed
                else []
            )
        if "/issues?state=all" in path:
            return [self.item] if review.ATTENTION in self.labels else []
        return super().__call__(path, **kwargs)


def request(api):
    snapshot = job.process(api, REPO, 3)
    return {
        "repository": REPO,
        "number": 3,
        "status": "review_requested",
        "preserve": snapshot["existing_labels"],
        "review_id": review.fingerprint(snapshot),
        "request_human_review": {
            "reason": "Conflicting scope <!-- @someone -->",
            "recommendation": "Confirm scope",
            "evidence": ["body"],
        },
    }


def prepare(api):
    with tempfile.TemporaryDirectory() as root:
        return reconciliation.prepare(
            REPO, 3, Path(root), api=api, trusted_actors={"maintainer"}, force=True
        )


class EscalationTests(unittest.TestCase):
    def test_read_early_hold_from_runner_output(self):
        report = {"status": "held", "pending_review": "a" * 32}
        raw = json.dumps(report)
        self.assertEqual(job.read_report(raw), report)
        output = raw + '\nOPENSHELL_AGENT_RESULT {"status":"blocked","reason":"held"}\n'
        self.assertEqual(job.read_report(output), report)
        with self.assertRaises(ValueError):
            job.read_report(output.replace('"blocked"', '"complete"'))

    def test_only_trusted_apply_can_dispatch_a_validated_request(self):
        api = ReviewAPI()
        snapshot = prepare(api)["snapshot"]
        validated = request(api)
        del validated["review_id"]
        with patch.object(
            reconciliation, "_plan", side_effect=lambda *_: dict(validated)
        ):
            self.assertNotIn("review_id", reconciliation.preview(snapshot, {}, api=api))
            for actor in ("other", "maintainer"):
                report = reconciliation.apply(
                    snapshot, {}, api=api, executor=actor, trusted_actors={"maintainer"}
                )
                self.assertEqual("review_id" in report, actor == "maintainer")
        self.assertEqual(api.writes, [])
        job.process(api, REPO, 3, report=report, apply=True)
        held = reconciliation.apply(
            snapshot, {}, api=api, trusted_actors={"maintainer"}
        )
        self.assertEqual(held["pending_review"], report["review_id"])
        self.assertEqual(api.writes, ["comment", "label"])

    def test_removal_and_timed_reminder_share_one_notification(self):
        api = ReviewAPI()
        report = request(api)
        job.process(api, REPO, 3, report=report, apply=True)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        events = []
        now = datetime.now(UTC)

        def sweep(days):
            job.reconcile(
                api,
                REPO,
                db,
                events.append,
                infer=lambda _: "Conflict",
                now=now + timedelta(days=days),
            )

        sweep(0)
        api.labels.remove(review.ATTENTION)
        api.removed = True
        job.process(api, REPO, 3, report=prepare(api), apply=True)
        sweep(0)
        sweep(2)
        self.assertEqual(
            [e["issueHumanReview"]["stage"] for e in events], ["requested", "reminder"]
        )
        api.item["body"] = "Clarified scope"
        self.assertEqual(prepare(api)["status"], "ready")
        sweep(3)
        self.assertEqual(events[-1]["issueHumanReview"]["stage"], "resolved")

    def test_request_and_resolution(self):
        for pull in (False, True):
            with self.subTest(pull=pull):
                api = ReviewAPI(pull)
                report = request(api)
                job.process(api, REPO, 3, report=report)
                self.assertEqual(api.writes, [])
                for _ in range(2):
                    job.process(api, REPO, 3, report=report, apply=True)
                self.assertEqual(api.writes, ["comment", "label"])
                self.assertNotIn("@someone", api.collections["comments"][0]["body"])
                self.assertEqual(prepare(api)["status"], "held")
                api.labels.remove(review.ATTENTION)
                api.removed = True
                for _ in range(2):
                    held = prepare(api)
                    self.assertEqual(held["pending_review"], report["review_id"])
                    job.process(api, REPO, 3, report=held, apply=True)
                self.assertEqual(api.writes, ["comment", "label", "comment"])
                self.assertEqual(api.labels, ["state:accepted", "area:old"])
                decision = "/deimo accept " + report["review_id"]
                api.add_comment("reader", decision)
                self.assertEqual(prepare(api)["status"], "held")
                api.add_comment("maintainer", decision)
                api.labels.remove("state:accepted")
                api.labels.append("state:accepted")
                self.assertEqual(prepare(api)["status"], "ready")

    def test_recover_missed_notification_and_replay(self):
        api = ReviewAPI()
        report = request(api)
        job.process(api, REPO, 3, report=report, apply=True)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        infer = Mock(return_value="Please confirm scope")
        publish = Mock(side_effect=[TimeoutError(), None, None, None])
        now = datetime.now(UTC)

        def sweep(seconds):
            job.reconcile(
                api,
                REPO,
                db,
                publish,
                infer=infer,
                now=now + timedelta(seconds=seconds),
                delay=60,
            )

        with self.assertRaisesRegex(RuntimeError, "TimeoutError"):
            sweep(0)
        for delta in [1, 2, 60, 61, 62, 3600]:
            sweep(delta)
        api.item["state"] = "closed"
        sweep(3601)
        sweep(3602)
        infer.assert_called_once()
        events = [call.args[0] for call in publish.call_args_list]
        self.assertEqual(events[0]["id"], events[1]["id"])
        self.assertEqual(
            [e["issueHumanReview"]["stage"] for e in events],
            ["requested", "requested", "reminder", "resolved"],
        )

    def test_forgery_stale_and_partial(self):
        api = ReviewAPI()
        report = request(api)
        job.process(api, REPO, 3, report=report, apply=True)
        api.labels.remove(review.ATTENTION)
        job.process(api, REPO, 3, report=prepare(api), apply=True)
        self.assertEqual(api.writes, ["comment", "label", "label"])
        api.labels.remove(review.ATTENTION)
        api.collections["comments"][0]["user"] = {"login": "reader", "type": "User"}
        self.assertEqual(prepare(api)["status"], "ready")
        api.item["body"] = "different"
        with self.assertRaises(ValueError):
            job.process(api, REPO, 3, report=report, apply=True)
        api.labels.append(review.ATTENTION)
        self.assertEqual(prepare(api)["status"], "held")
