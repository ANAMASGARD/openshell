# Escalation

A trusted factory operator runs this job separately from the labeler. Only
enable delivery with a labeler that emits validated `review_requested` reports
and a TriageBot subscription that understands `issue.human_review`. Provision
`attention:triage` and the Triage Engineer group first. Keep a single writer per
item and a single reconciler with a persistent database.

## Record a conflict

From a trusted checkout, pass the assigned item number and the JSON report of
an authorized labeler apply run. The operator must control both inputs. Never
read a report from a pull request checkout, a model proposal or a preview.
A blocked run can return a review request or a hold with `pending_review`.
Only an application by a trusted executor supplies a new review ID.
Capture the runner's stdout for exit code 2 and pass it to `--report` when
preparation stops before writing `applied.json`. The job checks the final
`OPENSHELL_AGENT_RESULT` line against the preceding report. Ignore other
holds without a pending review.

```shell
uv run --no-project python .agents/agents/escalation/run.py --item 123 --report applied.json --apply
```

Set `GH_TOKEN` to the dedicated `openshell-deimobot[bot]` installation token
with read access to repository contents and permission to comment and add
labels on issues and PRs. Keep it out of classifier sandboxes. Omit `--apply`
for read-only checks. The job compares fresh evidence, lifecycle and acceptance
before writing a comment and adding only the attention label. After an uncertain
write, inspect GitHub and rerun the assignment. A recorded request with no label
event can finish labeling. After an intentional removal the next assignment
adds one explanation and leaves the label off. Removal alone never starts a run.

## Deliver and reconcile

Schedule this command with read-only GitHub access, a tool-free Claude Code
installation, inference credentials, and permission to publish to the ordered
Pub/Sub topic. Keep the database private. It contains summaries and delivery
state. Choose a reminder delay in seconds, defaulting to one day.

```shell
uv run --no-project python .agents/agents/escalation/run.py --reconcile reviews.sqlite --topic "$TOPIC" --delay-seconds 86400 --apply
```

Each sweep checks labeled items and previously delivered reviews. Failed
publishes retry with the same event ID. TriageBot deduplicates by review ID
and stage. A follow-up and the timed reminder share one thread reply. A ✅
hands the card to a person and leaves the reminder active. Preview sends
nothing. Never enable the publisher before deploying the consumer.

## Resolve on GitHub

A listed maintainer writes `/deimo accept <review-id>` on the first line of
a comment, removes `state:accepted` and `attention:triage`, then restores
`state:accepted` to request classification. To decline, write
`/deimo decline <review-id>`, close the item and clear both labels. A Slack
decision uses the same sequence. A changed body, PR head or verified human
evidence allows reassessment after attention is removed. A forced run alone
cannot clear a hold.
