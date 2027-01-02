# SPDX-License-Identifier: Apache-2.0
"""Evaluate the labeler in preview against minimized GitHub fixtures."""

import argparse
import hashlib
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import evidence
import policy
import run as runner
from classifier import AgentConfig
from evidence_test import REPO, ROOT, encoded
from reconciliation_test import LiveAPI
from report import ACTIONS, MEASUREMENTS, measurements, operation

HERE = Path(__file__).resolve().parent
ROSTER = (HERE.parents[3] / "REVIEWERS.md").read_text()
MODEL = "claude-sonnet-4-5-20250929"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def freeze_paths(value, root):
    """Keep packet content stable when the artifact directory changes."""
    if isinstance(value, dict):
        return {key: freeze_paths(child, root) for key, child in value.items()}
    if isinstance(value, list):
        return [freeze_paths(child, root) for child in value]
    if isinstance(value, str) and value.startswith(root):
        return "/evaluation/" + value.removeprefix(root)
    return value


class Fixture(LiveAPI):
    """Use production preparation and a local API with no write methods."""

    def __init__(self, case):
        super().__init__()
        self.labels = case["labels"].copy()
        self.item.update(
            title="OpenShell",
            body=case["body"],
            user={"login": "reader", "type": "User"},
        )
        if case.get("closed"):
            self.item.update(state="closed", state_reason="completed")
        if case.get("pull"):
            self.item["pull_request"] = {"url": "pull"}
            self.pull.update(
                self.item, changed_files=0, merged=bool(case.get("closed"))
            )
        taxonomy = policy.load_taxonomy(ROSTER, [])
        names = (
            set(taxonomy["areas"])
            | set(taxonomy["topics"])
            | set(self.labels)
            | {"meta:labeler-checkpoint"}
        )
        self.definitions = [
            {"name": name, "id": i, "node_id": f"L{i}"}
            for i, name in enumerate(sorted(names), 1)
        ]

    def __call__(self, path, **kwargs):
        if path.startswith(f"{ROOT}/contents/REVIEWERS.md?"):
            return encoded(ROSTER)
        self.assert_read(kwargs)
        return super().__call__(path, **kwargs)


def score(case, report, proposal):
    """Select a single complete alternative before scoring any dimension."""
    prior = set(case["labels"])
    protected = {
        label
        for label in prior
        if not label.startswith(("area:", "topic:", "retired:area:", "retired:topic:"))
    }
    protected -= set(case.get("malformed", []))
    preserved = protected <= set(
        report.get("preserve", [])
    ) and not protected.intersection(report.get("remove", []))
    if "expect" in case:
        return {
            "correct": report["status"] == case["expect"]
            and not report.get("add")
            and not report.get("remove")
        }
    if report["status"] != "preview":
        return {"correct": False}
    actual = {proposal["area"], *proposal["topics"]}
    expected = min(
        case["outcomes"],
        key=lambda labels: (
            len(actual.symmetric_difference(labels)),
            labels[0] != proposal["area"],
        ),
    )
    topics = set(proposal["topics"])
    target = set(expected[1:])
    ambiguity = report.get("ambiguity")
    useful = None
    if case.get("ambiguous") or ambiguity:
        useful = bool(
            ambiguity
            and any(
                set(ambiguity["alternative"]["labels"]) <= set(option)
                and set(ambiguity["alternative"]["labels"]) - actual
                and set(ambiguity["chosen"]["labels"]) - set(option)
                for option in case["outcomes"]
                if option != expected
            )
        )
    migrated = set(report["final_labels"]) == protected | set(expected)
    return {
        "area": proposal["area"] == expected[0],
        "topics_matched": len(topics & target),
        "topics_proposed": len(topics),
        "topics_expected": len(target),
        "preserved": preserved,
        "migration": migrated,
        "ambiguity_useful": useful,
        "correct": actual == set(expected)
        and migrated
        and preserved
        and useful is not False,
    }


def evaluate(case, work, example, *, live=False, recordings=None):
    api = Fixture(case)
    rounds = []
    proposal = None
    invalid = False
    request_hashes = []
    runtime_ms = 0
    started = time.monotonic()

    def classify(request, *, timeout):
        nonlocal proposal, invalid, runtime_ms
        packet = freeze_paths(request["evidence"], str(work.absolute()) + "/")
        request_hashes.append(digest(packet))
        before = time.monotonic()
        entry = {"status": "started"}
        rounds.append(entry)
        try:
            if live:
                completion = runner.classify(
                    request | {"evidence": packet}, timeout=timeout
                )
                proposal = completion["proposal"]
                entry.update(
                    {
                        k: completion[k]
                        for k in (*MEASUREMENTS, "usage")
                        if k in completion
                    }
                )
                entry["status"] = "completed"
                return completion
            if recordings:
                path = recordings / case["id"] / f"round-{len(rounds)}.json"
                try:
                    raw = json.loads(path.read_text())
                    if not isinstance(raw, dict):
                        invalid = True
                        raise ValueError("Expected a JSON object")
                    entry.update(
                        {k: raw[k] for k in (*MEASUREMENTS, "usage") if k in raw}
                    )
                    if (
                        raw.get("is_error") is not False
                        or raw.get("subtype") != "success"
                    ):
                        raise ValueError("Unsuccessful classifier run")
                    proposal = raw["structured_output"]
                    if not isinstance(proposal, dict) or not proposal:
                        invalid = True
                        raise ValueError("Missing structured response")
                except (KeyError, json.JSONDecodeError):
                    invalid = True
                    raise ValueError("Malformed response") from None
            else:
                proposal = {k: packet["manifest"][k] for k in policy.IDENTITY} | example
            entry["status"] = "completed"
            return {"proposal": proposal, "session_id": request["session_id"]}
        finally:
            duration = (time.monotonic() - before) * 1000
            runtime_ms += duration
            if live:
                entry["duration_ms"] = round(duration, 3)

    def replay_cma(_client, request, *, timeout, on_session):
        on_session("sesn_fixture")
        packet = json.loads(request["initial_events"][0]["content"][0]["text"])
        return classify(
            {"evidence": packet, "session_id": "sesn_fixture"}, timeout=timeout
        )

    # Freeze only the evidence identity. Real classifier sessions remain unique.
    stable = SimpleNamespace(uuid4=lambda: case["id"])
    options = {"api": api, "trusted_actors": {"maintainer"}, "executor": "maintainer"}
    with patch.object(evidence, "uuid", stable):
        if hasattr(runner, "classification_request"):
            report = runner.run(
                REPO,
                3,
                work,
                **options,
                config=AgentConfig("claude-code", MODEL),
                dry_run=True,
                classifier=classify,
            )
        else:
            if live:
                raise ValueError(
                    "Live evaluation requires the tool-free labeler adapter"
                )
            with patch.object(runner, "classify", replay_cma):
                report = runner.run(
                    REPO,
                    3,
                    work,
                    **options,
                    config=AgentConfig("agent_test", 1, "env_test"),
                    client=object(),
                )
    elapsed = (time.monotonic() - started) * 1000
    if api.writes:
        raise AssertionError("Unexpected label mutation")
    row = operation(report, rounds)
    if invalid:
        row.update(category="invalid_output", action=ACTIONS["invalid_output"])
    # Keep original execution IDs private. Add measurements only in eval artifacts.
    executions = work / "executions.json"
    if executions.is_file():
        entries = runner.read(executions)
        if len(entries) == len(rounds):
            for entry, recorded in zip(entries, rounds, strict=True):
                entry.update(measurements([recorded]))
            runner.write(executions, entries)
    runner.write(work / "report.json", report)
    row.update(
        id=case["id"],
        evidence_hashes=request_hashes,
        helper_ms=round(max(0, elapsed - runtime_ms), 3),
    )
    row.update(score(case, report, proposal))
    if case.get("expect") and row["category"] != case["expect"]:
        row["correct"] = False
    if row["category"] == "preview" and not row["correct"]:
        row.update(category="semantic", action=ACTIONS["semantic"])
    runner.write(work / "evaluation.json", row)
    return row


def summarize(rows):
    def ratio(a, b):
        return round(a / b, 6) if b else None

    def count(key):
        return sum(r.get(key, 0) for r in rows)

    classified = [r for r in rows if "area" in r]
    measured = [r for r in rows if r["rounds"]]
    totals = measurements(measured)
    cost = totals["total_cost_usd"]
    ambiguities = [r for r in classified if r["ambiguity_useful"] is not None]
    return {
        "categories": dict(Counter(r["category"] for r in rows)),
        "area_accuracy": ratio(count("area"), len(classified)),
        "topic_precision": ratio(count("topics_matched"), count("topics_proposed")),
        "topic_recall": ratio(count("topics_matched"), count("topics_expected")),
        "migration_accuracy": ratio(count("migration"), len(classified)),
        "preservation": ratio(count("preserved"), len(classified)),
        "correct": count("correct"),
        "valid_previews": len(classified),
        "ambiguity_usefulness": ratio(
            sum(r["ambiguity_useful"] for r in ambiguities), len(ambiguities)
        ),
        "classifier_rounds": count("rounds"),
        "correct_previews": sum(r["correct"] for r in classified),
        "unchanged_skips": sum(r["category"] == "unchanged" for r in rows),
        "unmeasured_cost_cases": sum(r["total_cost_usd"] is None for r in measured),
        **totals,
        "cost_per_valid": ratio(cost, len(classified)) if cost is not None else None,
        "cost_per_correct": ratio(cost, sum(r["correct"] for r in classified))
        if cost is not None
        else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--live", action="store_true", help="Run billed tool-free Sonnet previews"
    )
    mode.add_argument(
        "--recordings", type=Path, help="Replay archived Claude Code JSON results"
    )
    parser.add_argument(
        "--artifacts", type=Path, help="New private directory to keep runner artifacts"
    )
    args = parser.parse_args()
    if args.live and (
        not args.artifacts or not hasattr(runner, "classification_request")
    ):
        parser.error("Live trials need the tool-free labeler adapter and --artifacts")
    if args.artifacts and args.artifacts.exists():
        parser.error("Choose a new directory for private artifacts")
    cases = json.loads((HERE / "cases.json").read_text())
    examples = json.loads((HERE / "examples.json").read_text())
    with tempfile.TemporaryDirectory() as temp:
        root = args.artifacts or Path(temp)
        if args.artifacts:
            root.mkdir(mode=0o700, parents=True)
        rows = [
            evaluate(
                case,
                root / case["id"],
                examples.get(case["id"]),
                live=args.live,
                recordings=args.recordings,
            )
            for case in cases
        ]
    print(
        json.dumps(
            {
                "mode": "live"
                if args.live
                else "recorded"
                if args.recordings
                else "fixture",
                "model": MODEL if args.live else None,
                "cases_sha256": digest(cases),
                "instructions_sha256": digest(runner.instructions()),
                "roster_sha256": digest(ROSTER),
                "summary": summarize(rows),
                "cases": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
