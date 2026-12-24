import json
import os
import hashlib
from datetime import datetime, timezone
from pathlib import Path

RFC = os.environ["RFC"]
CANDIDATE_ID = os.environ["CANDIDATE_ID"]
BUCKET = os.environ["BUCKET"]
SOURCE_PREFIX = os.environ["SOURCE_PREFIX"]

artifact = Path("config.zip")

sha256 = hashlib.sha256(
    artifact.read_bytes()
).hexdigest()

manifest = {
    "schema_version": 1,
    "rfc": RFC,
    "candidate_id": CANDIDATE_ID,
    "status": "staged",

    "source": {
        "type": "legacy_s3",
        "s3_uri": f"s3://{BUCKET}/{SOURCE_PREFIX}/",
        "upstream_repository": "https://github.com/CW3E/ciroh-rfc-chps",
        "upstream_commit": "54a0884efafe41d0b07ed992f4c20f1682d74afa",
        "upstream_commit_verified": False,
        "cloud_modifications_in_git": False
    },

    "build": {
        "method": "manual_migration",
        "created_at": datetime.now(
            timezone.utc
        ).isoformat()
    },

    "package": {
        "format": "zip",
        "root_layout": "fews_configuration",
        "required_entries": [
            "Config/",
            "Import/",
            "Models/",
            "clientConfig.xml",
            "sa_global.properties"
        ]
    },

    "artifact": {
        "filename": "config.zip",
        "sha256": sha256
    },

    "compatibility": {
        "fews_version": None,
        "shared_dependencies": []
    },

    "validation": {
        "previous_cloud_testing": True,
        "migration_package_verified": False,
        "migration_acceptance_passed": False
    }
}

Path("manifest.json").write_text(
    json.dumps(manifest, indent=2)
)

print(f"Created manifest for {CANDIDATE_ID}")
print(f"SHA256: {sha256}")