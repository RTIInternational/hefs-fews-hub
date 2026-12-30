# RFC configuration release administration

These manual utilities record validation, publish a version, and activate it as separate steps. They do not change staging ZIPs or manifests, FEWS files, or the TEEHR Hub dashboard. The Hub lists published releases newest first and does **not** use `latest.json`, so a release is visible to Hub users as soon as it is published.

## Local release dashboard

A browser dashboard for the same workflow, for use on your own computer. All release management code lives under `tools/`, outside the Python package, so neither the dashboard nor the command-line tools are included in the TEEHR Hub container. Keep it that way: do not move it into `src/` or copy `tools/` in the Dockerfile. From a fresh repository checkout, with Python 3.11 or newer and its `venv` support installed:

```bash
python3 -m venv .venv-release
.venv-release/bin/pip install "panel>=1.8,<1.9" "linkify-it-py<3"

# Practice with sample data; nothing is sent to AWS.
.venv-release/bin/python -m tools.release_dashboard --demo

# Live: uses your AWS CLI credentials and writes to the production bucket.
.venv-release/bin/python -m tools.release_dashboard
```

Each user creates their own virtual environment; do not copy it between machines or commit it. An existing environment from an older checkout may point to a Python executable on a different machine: create a new environment rather than reusing it.

It opens `http://127.0.0.1:5008` and accepts connections from this computer only. Use `--port` to change the port and `--no-browser` to skip opening a browser.

1. **Test.** Choose the RFC and staged candidate. **Start testing** records a note. To record results, set the dropdowns, type a short message and select **Commit results**; only changed results are saved, together.
2. **Promote.** Once all five results are `passed`, check the suggested version, enter a release message, and confirm. This records your approval, publishes and activates. If publishing fails, retry with a new version. If only activation fails, the release is already visible on the Hub; select **Activate newest release**.
3. **Roll back.** Enter a reason, select **Rollback**, then confirm in the "Are you sure?" window. See [Rollback](#rollback).

Keep the window open while publishing or rolling back: the package is downloaded to verify it, so large packages take a while and need free local disk space.

## Command line

Run from the repository root with Python and a recent AWS CLI that supports `s3api put-object --if-match/--if-none-match` and conditional `complete-multipart-upload`. AWS credentials must permit the relevant S3 operations and `sts get-caller-identity`. The utilities use bucket `ciroh-rti-hefs-data-use1` and the AWS CLI's normal credentials and region configuration. All commands support `--dry-run`: this performs reads, identity checks and checksum verification where applicable, but makes no S3 writes. A dry run of one step does not create state for the next.

Approval is **procedural**, not an authorization system. The utility records the authenticated STS caller ARN, but anyone with write access to `validation.json` can bypass the utility and forge its contents. This phase adds no IAM roles, policies, attestations, or enforcement. Limit access and configure audit logging as appropriate for your environment.

## Example workflow

The following are illustrative commands with fictional identifiers; do not use them to approve the current NWRFC candidate. Substitute a real staged candidate only after completing the actual tests. Initially add `--dry-run` to each command to preview it. Remove `--dry-run` only for an intentional operation; unlike a preview, the examples below write to S3.

```bash
export RFC=abrfc CANDIDATE=example-abrfc-20261229 VERSION=2026.12.29

# Staged -> Testing: the overall note does not pass any acceptance test.
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --result pending --notes "Testing started"

# Record each result only after the actual test has passed.
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category package_integrity --result passed --notes "Checksum verified"
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category dashboard_download_extraction --result passed --notes "Download and extraction verified"
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_startup --result passed --notes "Startup verified"
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_workflow_execution --result passed --notes "Workflow verified"
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category scientific_validation --result passed --notes "Scientific review complete"

# Testing -> Approved; this is a separate, explicit action.
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --approve --notes "Acceptance complete"

# Approved -> Published; does not activate.
python3 -m tools.release_admin.promote_candidate --rfc "$RFC" --candidate "$CANDIDATE" --version "$VERSION"

# Published -> Activated.
python3 -m tools.release_admin.activate_release --rfc "$RFC" --version "$VERSION"
```

Versions use real dates in `YYYY.MM.DD` format; append `.1`, `.2`, and so on for additional releases on that date. A new test result or overall pending note invalidates the existing approval. Every category's latest result must be `passed` before a new approval. Results and approvals are appended to `validation.json` history, and its summaries are checked against that history.

For a failed candidate, record for example:

```bash
python3 -m tools.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_startup --result failed --notes "Startup test failed"
```

It remains in staging and cannot be approved or promoted until the failure is corrected, the category is retested successfully, and approval is explicitly recorded. Promotion captures an approved snapshot at its start: a later test invalidates future promotions but does not cancel an in-progress promotion.

To make an earlier published, approved version active without removing anything:

```bash
python3 -m tools.release_admin.activate_release --rfc "$RFC" --version 2026.12.01
```

The release is rechecked, including its ZIP checksum, before the atomic update of `latest.json`. That object records the previous version, caller, timestamp, and activation history. Concurrent updates are rejected; inspect the current state before retrying. The history is embedded in the pointer, so it grows with each activation. This does **not** change what TEEHR Hub offers by default; use rollback for that.

## Rollback

Rollback withdraws the newest published release so that TEEHR Hub goes back to the previous one:

```bash
python3 -m tools.release_admin.rollback_release --rfc "$RFC" --version "$VERSION" --reason "Workflow output is wrong" --dry-run
```

It verifies the previous release and the candidate's staging package before changing anything, then:

1. resets all five test results to `pending` and clears the approval, recording the reason in the candidate's history;
2. points `latest.json` to the previous release and records the rollback;
3. deletes the release `manifest.json` (the Hub stops listing it), then `config.zip` and `validation.json`.

`reservation.json` is kept, so the version number is never reused, and a rolled-back version cannot be activated. Rolling back the only release is allowed and leaves the Hub with no releases for that RFC. If a rollback is interrupted, run it again (the dashboard shows **Finish rollback**).

Rollback needs `s3:DeleteObject`. Unless bucket versioning is enabled, deleted release files cannot be recovered; the package itself remains in staging. Hub users who already downloaded the release keep their copy.

## Publication safety and recovery

Promotion verifies the staging ZIP's SHA-256, conditionally reserves the version, writes the package and validation snapshot, and reads them back for verification. The dashboard-compatible release `manifest.json` is written **last** and is the publication commit. It references the candidate and the hash of the exact approved validation snapshot. The dashboard cannot discover an incomplete release written by these utilities.

An interrupted attempt can leave a reservation, ZIP, or validation snapshot without a manifest. Do not delete, overwrite, or reuse that version; inspect the objects and choose a new version. Incomplete multipart uploads may also require manual review and cleanup according to your S3 operations procedures; these utilities do not automatically delete them. If the final manifest write reports an error, the response might have been lost after S3 committed it: inspect the manifest and accompanying objects before choosing what to do, and never blindly retry the same version.

Conditional creates and compare-and-swap updates prevent cooperating utility invocations from overwriting one another. They do not prevent a principal using other tools from overwriting or deleting objects, creating delete markers, or rewriting JSON histories. Stronger immutability and audit retention require appropriate existing or future IAM/bucket policies, S3 versioning, or Object Lock. No such configuration is installed by these utilities.

## Tests

The tests use local in-memory S3 fixtures and mocked AWS CLI calls; they do not contact production S3:

```bash
PYTHONPATH=src python3 -m unittest -v tests.test_release_admin tests.test_release_dashboard tests.test_packages
```

The screen tests in `tests.test_release_dashboard` are skipped if Panel is not installed.
