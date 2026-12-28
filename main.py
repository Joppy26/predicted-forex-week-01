#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-forex-week-01.

The make.fun sandbox is network-isolated and scores nothing this program
invents: it only needs a byte-identical copy of the committed bind receipt.
So this file does exactly one job, deterministically, with the standard
library only: copy PREDICTED.json next to this file (the sandbox mounts the
repository at /bot) into the output directory (/output in the sandbox).

For local runs the output directory can be overridden with OUTPUT_DIR, and
when /output does not exist or is not writable we fall back to ./output so a
developer can dry-run the entrypoint without root.  The copy is verbatim
bytes: no JSON re-serialisation, no newline games, because the grader runs
this twice and expects identical output.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

RECEIPT_NAME = "PREDICTED.json"


def find_receipt() -> Path:
    """Locate PREDICTED.json beside this file, else in the working dir."""
    here = Path(__file__).resolve().parent
    for candidate in (here / RECEIPT_NAME, Path.cwd() / RECEIPT_NAME):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "PREDICTED.json not found next to main.py or in the working directory; "
        "run bind.py first and commit the receipt it writes"
    )


def choose_output_dir() -> Path:
    """Return /output when usable, else $OUTPUT_DIR, else ./output."""
    override = os.environ.get("OUTPUT_DIR", "").strip()
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    sandbox_out = Path("/output")
    try:
        sandbox_out.mkdir(parents=True, exist_ok=True)
        probe = sandbox_out / ".write-probe"
        probe.write_bytes(b"")
        probe.unlink()
        return sandbox_out
    except OSError:
        fallback = Path.cwd() / "output"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def main() -> int:
    receipt = find_receipt()
    destination = choose_output_dir() / RECEIPT_NAME
    # copyfile moves raw bytes only: no metadata, no transformation.
    shutil.copyfile(receipt, destination)
    print(f"copied {receipt} -> {destination} ({destination.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
