# SPDX-License-Identifier: Apache-2.0
"""Shared, read-only interpretation of Deimo's GitHub review records."""

import hashlib
import json
import re

ACTOR = "openshell-deimobot[bot]"
ATTENTION = "attention:triage"
MARKER = "<!-- openshell-review-v1 "
ID = re.compile(r"[0-9a-f]{32}")


def fingerprint(snapshot):
    """Ignore label changes, automation, reactions and unrelated conversation."""
    inputs = [
        snapshot["repository"].lower(),
        snapshot["item_id"],
        snapshot["head"],
        snapshot["evidence_index"]["body"]["semantic_digest"],
    ]
    for key, entry in sorted(snapshot["evidence_index"].items()):
        if entry["kind"] not in {"comment", "review", "review_comment"}:
            continue
        user = entry.get("source_user") or {}
        authority = entry.get("actor_authority") or {}
        if (
            user.get("type") == "User"
            and authority.get("verified")
            and authority.get("role") in {"author", "maintainer"}
        ):
            inputs.append([key, entry["semantic_digest"]])
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()[:32]


def records(snapshot):
    """Only the dedicated app can introduce an escalation. Ignore copied markers."""
    comments = []
    for entry in snapshot["evidence_index"].values():
        if entry["kind"] != "comment":
            continue
        user = entry["source_user"]
        if user.get("login", "").lower() != ACTOR or user.get("type") != "Bot":
            continue
        if not isinstance(entry["content"], dict):
            raise ValueError("Cannot verify truncated Deimo comment")
        body = entry["content"].get("body") or ""
        line = body.removesuffix("\n</details>").splitlines()[-1] if body else ""
        if not line.startswith(MARKER):
            continue
        record = json.loads(line.removeprefix(MARKER).removesuffix(" -->"))
        if (
            not isinstance(record, dict)
            or record.get("item") != snapshot["item_id"]
            or not ID.fullmatch(str(record.get("id")))
            or record.get("kind") not in {"request", "follow_up"}
        ):
            raise ValueError("Invalid Deimo review record")
        if record["kind"] == "request":
            record["created"] = entry["content"]["created_at"]
        comments.append((entry["content"]["id"], record))
    return [r for _, r in sorted(comments)]


def decision(snapshot, identity):
    """A maintainer must document the decision on this item."""
    created = next(
        r["created"]
        for r in records(snapshot)
        if r["id"] == identity and r["kind"] == "request"
    )
    for entry in snapshot["evidence_index"].values():
        if entry["kind"] != "comment":
            continue
        user = entry["source_user"]
        if (
            user.get("type") != "User"
            or user.get("login", "").lower() not in snapshot["trusted_maintainers"]
        ):
            continue
        if (
            not isinstance(entry["content"], dict)
            or entry["content"]["created_at"] < created
        ):
            continue
        for action in ("accept", "decline"):
            if (entry["content"].get("body") or "").splitlines()[:1] == [
                f"/deimo {action} {identity}"
            ]:
                return action
    return None


def pending(snapshot):
    history = records(snapshot)
    signal = ATTENTION in snapshot["existing_labels"]
    current = next((r for r in reversed(history) if r["kind"] == "request"), None)
    if not current:
        return "unverified" if signal else None
    key = current["id"]
    if signal:
        return key
    action = decision(snapshot, key)
    if action:
        if action == "accept" and "state:accepted" in snapshot["existing_labels"]:
            return None
        return key
    return key if key == fingerprint(snapshot) else None
