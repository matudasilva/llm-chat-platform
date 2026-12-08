# ORQ-47 agent runtime activation

This is the operator procedure for the separately approved merge and P2 changes.
The branch can be tested and reviewed with agent mode off. Obtain the applicable
merge and P2 decisions before the steps that change repository or service state.

## Release and operator inputs

1. Pin the reviewed ORQ-47 head. Record tests, required CI results, the final
   paid smoke and the independent validation decision, or the operator's recorded
   decision to validate after acceptance testing on a service without end users.
   Confirm that Conversation
   History Enablement is stable on the deployed backend and that T10 and its
   validation evidence are intact.
2. Before an approved merge, confirm the expected head and base in the PR and
   check that the approved commits are still the head. After merge, wait for
   Docker Publish on the merge SHA and resolve the published image to the
   immutable digest of its `linux/amd64` manifest. Use that digest in both
   candidate revisions. The published digest is a multi-platform index: the
   service template would keep the index while the revision records the platform
   manifest, and the traffic preflight blocks on that difference.

   ```bash
   docker buildx imagetools inspect "ghcr.io/OWNER/REPOSITORY:sha-SHORT_SHA"
   ```
3. Record the target project ID, project number, region, service, current
   revision, candidate revision names, tags, and approved rollback revision in
   a private operator record. Use a named revision at 100% traffic. Select a
   rollback revision that can start with the current history and staging key.
   Keep its secrets usable throughout the change.
4. Use a 64-bit Linux terminal with a readable boot identifier, `CLOCK_BOOTTIME`,
   a readable `adjtimex` status, synchronization to a trusted NTP source, and an
   estimated maximum error of at most two seconds. Use the same terminal boot
   for final and confirmation. Keep the operator and the rollback command
   available through confirmation.
5. Verify Tavily's remaining free credits and that pay-as-you-go and overage
   are off before using search. Use basic searches and synthetic prompts. A
   search can send text derived from the message, history or earlier results.
   Apply the approved activation budget and price table. Provider budget alerts
   send notifications and do not limit spend.

## Managed Redis and inherited preflight

Record numeric Secret Manager versions for the Redis host and password. Keep
the same references, port, database and `REDIS_SSL=true` in both revisions. Scope
operator artifacts outside the repository and create a fresh record for each run.

```bash
umask 077
APP_SETTINGS_ENV_FILE= python -m scripts.agent_ops.redis_check \
  --host-ref "$REDIS_HOST_PROJECT_NUMBER" "$REDIS_HOST_SECRET" "$REDIS_HOST_VERSION" \
  --password-ref "$REDIS_PASSWORD_PROJECT_NUMBER" "$REDIS_PASSWORD_SECRET" "$REDIS_PASSWORD_VERSION" \
  --port "$REDIS_PORT" --db "$REDIS_DB" --record "$REDIS_RECORD"
```

Require exit zero and a PASS record before deployment. A record left by a run that did not exit
zero is not valid, even if it reads PASS (an interruption can arrive after it was written): discard
it and run the check again with a new record path. Retain the printed
`orq47:check:<uuid>:` prefix. After a failure or interruption, inspect only keys
under that exact prefix. If an interrupted partial script left a key without an
expiry, delete only the keys under the recorded prefix using the approved Redis
operator connection. Budget and response-cache keys are outside this prefix.
The Redis hostname is visible as a child-process argument to processes in the
same container.

Before every deployment or revision-template change, apply the inherited
preflight and retain its output. These examples scope its project through the
invocation's environment:

```bash
CLOUDSDK_CORE_PROJECT="$PROJECT" python scripts/chat_ops/cloud_preflight.py \
  --service "$SERVICE" --region "$REGION" --require-clean-template
```

It must exit zero. The only exception is a no-traffic retry or recovery that
passes the `redeploy` mode described below.

## Traffic preflight

`traffic_preflight` is read-only. It does not authorize, deploy or assign
anything. Run `assign` as the last step before a planned traffic assignment, and
run it again after any other service change.

Write one JSON manifest per run outside the repository, with mode 0600:

```json
{
  "project": "PROJECT_ID",
  "project_number": "PROJECT_NUMBER",
  "region": "REGION",
  "service": "SERVICE",
  "transition": "to-flag-on",
  "source": {"revision": "SOURCE_REVISION", "image": "REPOSITORY@sha256:DIGEST"},
  "target": {"revision": "TARGET_REVISION", "image": "REPOSITORY@sha256:DIGEST"},
  "last_candidate": "TARGET_REVISION",
  "differences": [
    {"field": "env.AGENT_MODE_ENABLED",
     "source": {"value": "false"}, "target": {"value": "true"}}
  ]
}
```

| Mode | `source` | `target` | `last_candidate` |
|---|---|---|---|
| `assign` | Revision serving now | Revision to receive traffic | The target; the source for `drill` |
| `redeploy` | Revision serving now | The last candidate | Equal to the target |
| `verify` | Revision rolled back from | Rollback revision | The revision the template comes from; it may be a third one |

Only `assign` has a `transition` (`to-flag-off`, `to-flag-on` or `drill`).
Declare every field that differs between source and target, and nothing else.
Field names are `env.<NAME>`, `annotation:<key>`, `label:<key>`,
`container.<field>` and `spec.<field>`; use `null` for an absent side. The image
is declared only in `source` and `target`. A differing container name or an
annotation such as `client.knative.dev/user-image` must also be declared. Declare
a credential only as a secret reference, never as a plain value.

| Transition | Gate records to pass |
|---|---|
| `to-flag-off` | `--ready` of the target |
| `to-flag-on` | `--ready`, `--cache` and `--agent` of the target |
| `drill` | `--confirm` of the source and `--ready` of the target |

```bash
python -m scripts.agent_ops.traffic_preflight assign --manifest "$MANIFEST" \
  --redis-record "$REDIS_RECORD" --ready "$READY_EVIDENCE" \
  --cache "$CACHE_EVIDENCE" --agent "$AGENT_EVIDENCE"
```

Require PASS. Template equality after a deployment by image digest has not been
observed on this service: it stays unverified until the first `to-flag-off` PASS
of a candidate deployed by digest, and that PASS gates the first real traffic
assignment. If it blocks on the template, assign no traffic, do not work around
the check and return the decision to the operator.

### Retry or recovery with a different template

A no-traffic candidate, a rollback or the drill leaves the service template
different from the serving revision, and the inherited preflight then exits
non-zero. For a no-traffic retry or recovery only, keep its output and run:

```bash
python -m scripts.agent_ops.traffic_preflight redeploy --manifest "$MANIFEST"
```

It passes only when that difference is the single failing condition of the
inherited preflight, at most two revisions are reachable by traffic or tag, and
the template is the declared last candidate. No gate record of the failed
candidate is needed. If more than two revisions are reachable, first remove the
tag of a revision without traffic. Deploy only with `--no-traffic`; the check
cannot enforce that flag. Any other difference is unknown: stop.

## Candidate revisions and tagged probes

Once each preceding gate and authorization applies, deploy the flag-off
candidate first. Preserve history, database and staging-key references, IAM,
ingress and the one-instance revision cap. Use a tag and keep the existing
100% traffic target pinned by name. Repeat for the flag-on candidate after the
flag-off phase and its operator gates. The flags and model settings approved
for P2 must be present in the reviewed deployment inputs.

Example for each separately approved deployment, with variables set from the
private operator record:

```bash
gcloud run deploy "$SERVICE" --project="$PROJECT" --region="$REGION" \
  --image="$IMAGE_DIGEST_REF" --no-traffic --tag="$CANDIDATE_TAG" \
  --revision-suffix="$CANDIDATE_SUFFIX" --max-instances=1 \
  --update-env-vars="REDIS_SSL=true,REDIS_PORT=$REDIS_PORT,REDIS_DB=$REDIS_DB,AGENT_MODE_ENABLED=$AGENT_FLAG" \
  --update-secrets="REDIS_HOST=$HOST_SECRET_RESOURCE:$REDIS_HOST_VERSION,REDIS_PASSWORD=$PASSWORD_SECRET_RESOURCE:$REDIS_PASSWORD_VERSION"
```

Verify the actual deployed candidate's digest, tag, zero traffic, and preserved
history and secret settings. Use the tag URL for each probe in this section.
Generate and record a fresh lowercase canonical UUID for each `X-Request-ID`
before sending it. Keep request credentials in the approved operator terminal.

- **Ready.** On each revision send `GET /health` through the tag URL with
  `HEALTH_ID` and require 200. Wait at least 125 seconds from the request before
  running the `ready` gate. The gate requires the revision to bind to the Redis
  record and the startup logs for every observed instance to show Redis readiness.
  On the flag-off candidate, verify a plain request succeeds and agent mode
  returns 422 without a provider call.
- **Cache.** On the flag-on candidate (`to-flag-on` requires its record), send
  the same unique non-streaming plain message twice. Omit model
  selection and use a cache-eligible routing configuration without RAG
  augmentation or EBM25 memory and without Vertex primary or fallback. Record
  `MISS_ID` and `HIT_ID` in order. Wait at least 125 seconds after the second
  response. Run the `cache` gate and require a correlated miss followed by a hit.
  Include the first request in the approved spend.
- **Agent.** On the flag-on candidate send the approved synthetic search question
  with `AGENT_ID`. Require a `done` event, a successful search call, and the
  expected persisted exchange. Wait at least 125 seconds after the result, then
  run the `agent` gate. This probe exercises the deployed quota scripts.

Use a fresh evidence path per invocation. The operator chooses a sufficiently
large finite query limit. A read that reaches the limit blocks.

```bash
COMMON=(--project "$PROJECT" --project-number "$PROJECT_NUMBER" --region "$REGION" \
        --service "$SERVICE" --revision "$CANDIDATE_REVISION" \
        --redis-record "$REDIS_RECORD" --limit "$QUERY_LIMIT")
python -m scripts.agent_ops.log_gate ready "${COMMON[@]}" \
  --request-id "$HEALTH_ID" --evidence "$READY_EVIDENCE"
python -m scripts.agent_ops.log_gate cache "${COMMON[@]}" \
  --request-id "$MISS_ID" --request-id "$HIT_ID" --evidence "$CACHE_EVIDENCE"
python -m scripts.agent_ops.log_gate agent "${COMMON[@]}" \
  --request-id "$AGENT_ID" --evidence "$AGENT_EVIDENCE"
```

Require PASS at every gate. For a failed gate before traffic assignment, keep
the serving revision and use a new candidate revision for a subsequent
authorized attempt.

## Provisional traffic and confirmation

After an `assign` PASS and the applicable authorization, use
`gcloud run services update-traffic` with explicit project, region and a
named revision at 100%. Verify the flag-off behavior on the designated
flag-off revision before moving on. After assigning the flag-on revision,
send a request through the untagged service URL and start `final` at least
125 seconds later.

```bash
python -m scripts.agent_ops.log_gate final "${COMMON[@]}" \
  --rollback-revision "$FLAG_OFF_REVISION" --evidence "$FINAL_EVIDENCE"
python -m scripts.agent_ops.log_gate confirm "${COMMON[@]}" \
  --rollback-revision "$FLAG_OFF_REVISION" --final-evidence "$FINAL_EVIDENCE" \
  --evidence "$CONFIRM_EVIDENCE"
```

The `final` PASS report marks the decision time. Schedule `confirm` 160 to
300 seconds after that report, measured on the same boot-time clock. Treat
flag-on as provisional until confirmation reports PASS. Roll back if a
traffic-phase gate blocks or expires, or if confirmation has not passed by
600 seconds after the decision. The operator owns the rollback; the gate
prints the command on failure.

## Emergency rollback

Every move of traffic back is an emergency rollback, except the planned drill
below: a missing ready event, an error line, a gate that blocks or expires, no
confirmation in time, or any observed fault, also during the drill. Run the
command at once. It does not wait for any check, file or read. Use the verified
flag-off revision, or the verified previous serving revision if flag-off is
unavailable.

```bash
gcloud run services update-traffic "$SERVICE" --project="$PROJECT" --region="$REGION" \
  --to-revisions="$ROLLBACK_REVISION=100"
```

Then record the reason and verify, as below.

## Planned rollback drill (AC10)

Only after a `confirm` PASS: run `assign` with the `drill` transition, move
traffic to the verified flag-off revision with the same command, and verify.
Record that the original flag-off behavior is restored.

## After any rollback

```bash
python -m scripts.agent_ops.traffic_preflight verify --manifest "$MANIFEST"
```

The difference between the template and the serving revision is expected here and
is declared through `last_candidate`. Verify that a plain request succeeds, agent
mode returns 422, and the serving revision has the intended history and secret
settings. If `verify` or one of these checks fails, make no further service
change other than an emergency rollback. Preserve the local reports and the
approved rollback target for the independent review.

## Evidence limits

The traffic preflight cannot prevent a change made between its read and the
operator's command; keep a controlled change window. Inherited secret references
that use `latest` are compared as written, so revisions or instances can resolve
different versions. Gate records are point-in-time evidence.

The two reads compare instance announcements and application logs by identifier.
An instance can be absent from both reads if both sources are missing or late.
An omitted error line is indistinguishable from an absent one. Any gate can miss
up to 424 seconds between its window end and report. Confirmation covers that
interval for the final decision and extends at least 34 seconds past the decision.
Its own trailing interval and later instances fall outside the checked window.

Clock status depends on the terminal's NTP source. The 600-second rollback
deadline depends on an available operator. An instance that cannot reach Redis
refuses agent spend and can miss cache or serve plain chat more slowly. Counter
loss, usage exceeding a reservation, absent or partial settlement, abandoned
calls and stale prices remain spend risks. No finite maximum is claimed for the
ratio of a call's excess to its reservation.
