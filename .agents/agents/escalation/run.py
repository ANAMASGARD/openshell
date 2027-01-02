#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Deliver verified Deimo requests from a trusted, single-writer factory job."""

import argparse
import html
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "labeler" / "bin"))
import human_review as review
import reconciliation
from github import GitHubClient, GitHubError

HERE = Path(__file__).resolve().parent


def summarize(request):
    """Keep the summarizer isolated from GitHub and Pub/Sub credentials."""
    prompt = (HERE / "skills/summarize-review/SKILL.md").read_text()
    env = {k: os.environ[k] for k in ("PATH", "ANTHROPIC_API_KEY") if k in os.environ}
    with tempfile.TemporaryDirectory() as home:
        result = subprocess.run(
            [
                "claude",
                "-p",
                "--tools",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--no-session-persistence",
                "--disable-slash-commands",
                "--setting-sources",
                "",
                "--max-budget-usd",
                "0.25",
                "--model",
                "claude-sonnet-4-5-20250929",
                "--system-prompt",
                prompt,
            ],
            input=json.dumps(request),
            cwd=home,
            env=env | {"HOME": home},
            timeout=60,
            check=True,
            capture_output=True,
            text=True,
        )
    text = " ".join(result.stdout.split())
    if not text:
        raise ValueError("Empty escalation summary")
    return text[:800]


def checked_request(snapshot, report):
    request = report["request_human_review"]
    if (
        not isinstance(request, dict)
        or set(request) != {"reason", "recommendation", "evidence"}
        or not isinstance(request["evidence"], list)
        or not 1 <= len(request["evidence"]) <= 16
        or not all(
            isinstance(s, str) and s.strip() and len(s) <= 1000
            for s in (
                request["reason"],
                request["recommendation"],
                *request["evidence"],
            )
        )
    ):
        raise ValueError("Invalid review details")
    for ref in request["evidence"]:
        if ref not in snapshot["evidence_index"]:
            raise ValueError("Review evidence is unavailable")
    return request


def comment(api, path, record, text):
    # JSON in the marker cannot terminate an HTML comment or create a mention.
    raw = (
        json.dumps(record, sort_keys=True, ensure_ascii=True)
        .replace("-", "\\u002d")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("@", "\\u0040")
    )
    body = (
        f"**Human review requested**\n\n<pre>{html.escape(text).replace('@', '&#64;')}</pre>\n\n"
        f"<details><summary>Deimo review {record['id']}</summary>\n\n"
        f"Record a decision with <code>/deimo accept {record['id']}</code> or "
        f"<code>/deimo decline {record['id']}</code>.\n\n"
        f"{review.MARKER}{raw} -->\n</details>"
    )
    result = api(path + "/comments", method="POST", data={"body": body})
    if (
        result["user"]["login"].lower() != review.ACTOR
        or result["user"]["type"] != "Bot"
    ):
        raise ValueError("Expected the dedicated Deimo installation")


def signal(api, snapshot, path, report):
    """Retry missing writes by reading the existing record and label history first."""
    key = review.fingerprint(snapshot)
    records = review.records(snapshot)
    current = next((r for r in reversed(records) if r["kind"] == "request"), None)
    if report.get("review_id", report.get("pending_review")) != key:
        raise ValueError("Stale review assignment")
    if current and current["id"] == key:
        if review.ATTENTION in snapshot["existing_labels"] or review.decision(
            snapshot, key
        ):
            return
        if any(r["id"] == key and r["kind"] == "follow_up" for r in records):
            return
        # A lost response after the first post is different from intentional removal.
        events = api(path + "/events?per_page=100", pages=True)
        if any(
            e["event"] == "unlabeled"
            and e.get("label", {}).get("name") == review.ATTENTION
            and e["created_at"] >= current["created"]
            for e in events
        ):
            comment(
                api,
                path,
                {"kind": "follow_up", "id": key, "item": snapshot["item_id"]},
                "The attention label was removed, but the concern remains unresolved. Classification is paused.",
            )
            return
    else:
        if (
            report.get("status") != "review_requested"
            or report.get("review_id") != key
            or review.pending(snapshot)
        ):
            raise ValueError("Stale or unverified review request")
        if sorted(report["preserve"]) != sorted(snapshot["existing_labels"]):
            raise ValueError("Labels changed since review")
        request = checked_request(snapshot, report)
        record = {
            "kind": "request",
            "id": key,
            "item": snapshot["item_id"],
            "request": request,
        }
        comment(
            api,
            path,
            record,
            request["reason"]
            + "\nEvidence: "
            + ", ".join(request["evidence"])
            + "\nRecommendation: "
            + request["recommendation"],
        )
    api(path + "/labels", method="POST", data={"labels": [review.ATTENTION]})


def process(api, repo, number, *, report=None, apply=False):
    path = f"repos/{repo}/issues/{number}"
    with (
        reconciliation._item_lock(repo, number),
        reconciliation._fresh({"repository": repo, "number": number}, api) as snapshot,
    ):
        if report is not None:
            if (
                report.get("repository") != repo
                or report.get("number") != number
                or report.get("status") not in {"held", "review_requested"}
                or not snapshot["eligibility"]["accepted"]
                or snapshot["eligibility"]["lifecycle"] != "eligible"
            ):
                raise ValueError("Not an eligible review assignment")
            if report["status"] == "held" and not report.get("pending_review"):
                raise ValueError("Missing prior review")
            if apply:
                if review.ATTENTION not in snapshot["taxonomy"]["definitions"]:
                    raise ValueError(
                        "Provision attention:triage before enabling escalation"
                    )
                signal(api, snapshot, path, report)
        return snapshot


def envelope(snapshot, key, stage, summary, now):
    repo = snapshot["repository"].split("/")[1]
    return {
        "schemaVersion": 1,
        "orderingKey": f"review:{key}",
        "id": f"review:{key}:{stage}",
        "sentAt": now.isoformat(),
        "issueHumanReview": {
            "issue": {"repo": repo, "number": snapshot["number"]},
            "reviewId": key,
            "stage": stage,
            "summary": summary,
            "pullRequest": snapshot["kind"] == "pull_request",
        },
    }


def reconcile(api, repo, db, publish, *, infer=summarize, now=None, delay=86400):
    now = now or datetime.now(UTC)
    db.execute(
        "CREATE TABLE IF NOT EXISTS reviews (id TEXT PRIMARY KEY, number INTEGER, summary TEXT, sent TEXT, stage TEXT)"
    )
    items = api(
        f"repos/{repo}/issues?state=all&labels=attention%3Atriage&per_page=100",
        pages=True,
    )
    numbers = {item["number"] for item in items}
    numbers.update(
        row[0]
        for row in db.execute("SELECT number FROM reviews WHERE stage != 'resolved'")
    )
    errors = []
    for number in sorted(numbers):
        try:
            deliver(api, repo, number, db, publish, infer, now, delay)
        except (ValueError, GitHubError, OSError, subprocess.SubprocessError) as exc:
            errors.append((number, type(exc).__name__))
    if errors:
        # Do not print command lines containing the event or provider responses.
        raise RuntimeError(f"Review delivery failed for {errors}")


def deliver(api, repo, number, db, publish, infer, now, delay):
    snap = process(api, repo, number)
    history = review.records(snap)
    current = next((r for r in reversed(history) if r["kind"] == "request"), None)
    if current is None:
        return
    key = current["id"]
    unresolved = review.pending(snap) and snap["item_material"]["state"] == "open"
    if unresolved:
        row = db.execute("SELECT id FROM reviews WHERE id=?", (key,)).fetchone()
        if not row:
            summary = infer(current["request"])
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO reviews VALUES (?,?,?,NULL,'new')",
                    (key, number, summary),
                )
    for identity, summary, sent, stage in db.execute(
        "SELECT id,summary,sent,stage FROM reviews WHERE number=? AND stage!='resolved'",
        (number,),
    ).fetchall():
        if not unresolved or identity != key:
            event = "resolved"
        elif stage == "new":
            event = "requested"
        elif stage == "requested" and (
            any(r["kind"] == "follow_up" and r["id"] == key for r in history)
            or (now - datetime.fromisoformat(sent)).total_seconds() >= delay
        ):
            event = "reminder"
        else:
            continue
        publish(envelope(snap, identity, event, summary, now))
        with db:
            db.execute(
                "UPDATE reviews SET stage=?, sent=? WHERE id=?",
                (event, now.isoformat(), identity),
            )


def read_report(text):
    """An early hold is printed by the runner without creating applied.json."""
    lines = text.rstrip().splitlines()
    marker = "OPENSHELL_AGENT_RESULT "
    if len(lines) >= 2 and lines[-1].startswith(marker):
        outcome = json.loads(lines[-1].removeprefix(marker))
        report = json.loads(lines[-2])
        if outcome.get("status") != "blocked" or outcome.get("reason") != report.get(
            "status"
        ):
            raise ValueError("Runner outcome does not match a blocked review")
        return report
    return json.loads(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", default="ai-openshell/openshell", choices=["ai-openshell/openshell"]
    )
    parser.add_argument("--apply", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--report", type=Path)
    mode.add_argument("--reconcile", type=Path, metavar="DATABASE")
    parser.add_argument("--item", type=int)
    parser.add_argument("--topic")
    parser.add_argument("--delay-seconds", type=int, default=86400)
    args = parser.parse_args()
    api = GitHubClient()
    if args.report:
        if args.apply and not os.environ.get("GH_TOKEN"):
            parser.error("Set GH_TOKEN to the dedicated Deimo installation token")
        if not args.item or args.item < 1:
            parser.error("Provide the assigned --item")
        process(
            api,
            args.repo,
            args.item,
            report=read_report(args.report.read_text()),
            apply=args.apply,
        )
    elif args.apply:
        if not args.topic or args.topic.startswith("-") or args.delay_seconds < 1:
            parser.error("Provide a Pub/Sub topic and a positive reminder interval")

        def send(event):
            subprocess.run(
                [
                    "gcloud",
                    "pubsub",
                    "topics",
                    "publish",
                    args.topic,
                    "--ordering-key=" + event["orderingKey"],
                    "--message=" + json.dumps(event),
                ],
                capture_output=True,
                check=True,
                timeout=45,
            )

        with sqlite3.connect(args.reconcile) as db:
            reconcile(api, args.repo, db, send, delay=args.delay_seconds)
    else:
        print("Preview only. No writes, inference or notifications.")


if __name__ == "__main__":
    main()
