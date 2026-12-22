"""Offline high-confidence credential checks; never print a matched value."""
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
PATTERNS = (
    re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{32,}"),
    re.compile(r"Bearer [A-Za-z0-9_-]{32,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def suspicious(text: str) -> bool:
    for pattern in PATTERNS:
        for match in pattern.finditer(text):
            if not any(marker in match.group() for marker in ("YOUR_", "GENERATE_", "PLACEHOLDER", "TEST_")):
                return True
    return False


def main() -> int:
    listing = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=ROOT, text=True, capture_output=True, check=True)
    failures = []
    for name in set(listing.stdout.splitlines()):
        path = ROOT / name
        if not path.is_file() or path.stat().st_size > 1_000_000:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeError:
            continue
        if suspicious(content):
            failures.append(name)
    for name in sorted(failures):
        print(f"Potential credential in {name}; matched content withheld", file=sys.stderr)
    print(f"Credential pattern scan: {len(failures)} flagged files")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
