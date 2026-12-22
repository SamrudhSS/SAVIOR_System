"""Run honest, offline Python quality gates without importing application state.

Syntax scans all owned Python source. Ruff covers runtime/migrations/operator
utilities; strict mypy covers the explicitly listed typed safety boundaries.
"""
from __future__ import annotations

import ast
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRECTORIES = ('app', 'migrations', 'tools', 'tests')


def check_syntax() -> int:
    count = 0
    for directory in SOURCE_DIRECTORIES:
        for source in sorted((ROOT / directory).rglob('*.py')):
            try:
                ast.parse(source.read_text(encoding='utf-8-sig'), filename=str(source))
            except (SyntaxError, UnicodeError) as exc:
                print(f'Syntax failure in {source.relative_to(ROOT)}: {exc}', file=sys.stderr)
                return 1
            count += 1
    print(f'Syntax: {count} files parsed (not a type check)', flush=True)
    return 0


def main() -> int:
    if check_syntax():
        return 1
    commands = [
        [sys.executable, '-m', 'ruff', 'check', 'app', 'migrations', 'tools'],
        [sys.executable, '-m', 'mypy'],
    ]
    for command in commands:
        print('Running: ' + ' '.join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
