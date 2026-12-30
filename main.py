"""Sandbox entrypoint for helios-stocks-mppm (predicted-stocks-week-01).

Offline program/v1 harness entrypoint (Python 3.13, stdlib only, env_secrets: false).
Copies the signed bind receipt PREDICTED.json from /bot (or MAKEFUN_BOT_DIR) to
/output/PREDICTED.json (or MAKEFUN_OUTPUT_DIR) and asserts the written copy is
non-empty, byte-identical, and within the 16,384-byte bind_file limit.

Live US equities trading runs externally via python/main.py.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

MAX_BIND_FILE_BYTES = 16_384


def copy_bind_receipt(bot_dir: Path, output_dir: Path) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    shutil.copyfile(src, dst)
    src_bytes = src.read_bytes()
    dst_bytes = dst.read_bytes()
    if len(dst_bytes) == 0:
        raise RuntimeError("Copied PREDICTED.json is empty")
    if len(dst_bytes) > MAX_BIND_FILE_BYTES:
        raise RuntimeError(
            f"Copied PREDICTED.json exceeds {MAX_BIND_FILE_BYTES} bytes ({len(dst_bytes)})"
        )
    if dst_bytes != src_bytes:
        raise RuntimeError("Copied PREDICTED.json is not byte-identical to source")
    return len(dst_bytes)


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        copied = copy_bind_receipt(bot_dir, output_dir)
    except (OSError, RuntimeError) as exc:
        print(f"helios-stocks-mppm: failed to export PREDICTED.json from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    print(f"helios-stocks-mppm: exported PREDICTED.json ({copied} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
