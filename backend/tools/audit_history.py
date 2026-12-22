"""Produce a read-only, identifier-only repair manifest; never guess ownership."""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine

from app.core.integrity import integrity_findings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("DATABASE_URL must be supplied explicitly")
    engine = create_engine(url)
    with engine.connect() as connection:
        findings = integrity_findings(connection)
    engine.dispose()
    canonical = json.dumps(findings, sort_keys=True, default=str)
    report = {"created_at": datetime.now(timezone.utc).isoformat(),
              "snapshot_hash": hashlib.sha256(canonical.encode()).hexdigest(),
              "mode": "read_only", "findings": findings,
              "repair_policy": "Preserve originals; require evidence and reviewed reversible changes; never infer ACK or merge by phone/transcript"}
    arguments.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Manifest created: {len(findings)} finding categories; no data changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
