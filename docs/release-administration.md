# RFC configuration release administration

These manual utilities record validation, publish a version, and activate it as separate steps. They do not change staging ZIPs or manifests, FEWS files, or dashboard behavior. The dashboard currently lists published releases but does **not** use `latest.json`.

Run from the repository root with Python and a recent AWS CLI that supports `s3api put-object --if-match/--if-none-match` and conditional `complete-multipart-upload`. AWS credentials must permit the relevant S3 operations and `sts get-caller-identity`. The utilities use bucket `ciroh-rti-hefs-data-use1` and the AWS CLI's normal credentials and region configuration. All commands support `--dry-run`: this performs reads, identity checks and checksum verification where applicable, but makes no S3 writes. A dry run of one step does not create state for the next.

Approval is **procedural**, not an authorization system. The utility records the authenticated STS caller ARN, but anyone with write access to `validation.json` can bypass the utility and forge its contents. This phase adds no IAM roles, policies, attestations, or enforcement. Limit access and configure audit logging as appropriate for your environment.

## Example workflow

The following are illustrative commands with fictional identifiers; do not use them to approve the current NWRFC candidate. Substitute a real staged candidate only after completing the actual tests. Initially add `--dry-run` to each command to preview it. Remove `--dry-run` only for an intentional operation; unlike a preview, the examples below write to S3.

```bash
export PYTHONPATH=src
export RFC=abrfc CANDIDATE=example-abrfc-20261229 VERSION=2026.12.29

# Staged -> Testing: the overall note does not pass any acceptance test.
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --result pending --notes "Testing started"

# Record each result only after the actual test has passed.
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category package_integrity --result passed --notes "Checksum verified"
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category dashboard_download_extraction --result passed --notes "Download and extraction verified"
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_startup --result passed --notes "Startup verified"
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_workflow_execution --result passed --notes "Workflow verified"
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category scientific_validation --result passed --notes "Scientific review complete"

# Testing -> Approved; this is a separate, explicit action.
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --approve --notes "Acceptance complete"

# Approved -> Published; does not activate.
python3 -m hefs_fews_hub.release_admin.promote_candidate --rfc "$RFC" --candidate "$CANDIDATE" --version "$VERSION"

# Published -> Activated.
python3 -m hefs_fews_hub.release_admin.activate_release --rfc "$RFC" --version "$VERSION"
```

Versions use real dates in `YYYY.MM.DD` format; append `.1`, `.2`, and so on for additional releases on that date. A new test result or overall pending note invalidates the existing approval. Every category's latest result must be `passed` before a new approval. Results and approvals are appended to `validation.json` history, and its summaries are checked against that history.

For a failed candidate, record for example:

```bash
python3 -m hefs_fews_hub.release_admin.validate_candidate --rfc "$RFC" --candidate "$CANDIDATE" --category fews_startup --result failed --notes "Startup test failed"
```

It remains in staging and cannot be approved or promoted until the failure is corrected, the category is retested successfully, and approval is explicitly recorded. Promotion captures an approved snapshot at its start: a later test invalidates future promotions but does not cancel an in-progress promotion.

To roll back, activate an earlier published, approved version:

```bash
python3 -m hefs_fews_hub.release_admin.activate_release --rfc "$RFC" --version 2026.12.01
```

The release is rechecked, including its ZIP checksum, before the atomic update of `latest.json`. That object records the previous version, caller, timestamp, and activation history. Concurrent updates are rejected; inspect the current state before retrying. The history is embedded in the pointer, so it grows with each activation.

## Publication safety and recovery

Promotion verifies the staging ZIP's SHA-256, conditionally reserves the version, writes the package and validation snapshot, and reads them back for verification. The dashboard-compatible release `manifest.json` is written **last** and is the publication commit. It references the candidate and the hash of the exact approved validation snapshot. The dashboard cannot discover an incomplete release written by these utilities.

An interrupted attempt can leave a reservation, ZIP, or validation snapshot without a manifest. Do not delete, overwrite, or reuse that version; inspect the objects and choose a new version. Incomplete multipart uploads may also require manual review and cleanup according to your S3 operations procedures; these utilities do not automatically delete them. If the final manifest write reports an error, the response might have been lost after S3 committed it: inspect the manifest and accompanying objects before choosing what to do, and never blindly retry the same version.

Conditional creates and compare-and-swap updates prevent cooperating utility invocations from overwriting one another. They do not prevent a principal using other tools from overwriting or deleting objects, creating delete markers, or rewriting JSON histories. Stronger immutability and audit retention require appropriate existing or future IAM/bucket policies, S3 versioning, or Object Lock. No such configuration is installed by these utilities.

## Tests

The tests use local in-memory S3 fixtures and mocked AWS CLI calls; they do not contact production S3:

```bash
PYTHONPATH=src python3 -m unittest -v tests.test_release_admin tests.test_packages
```
