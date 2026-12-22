#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-stocks-race-01 entry.

Copies PREDICTED.json (the signed bind proof for our predicted.gg agent)
into the output directory, byte for byte. No network, no secrets,
standard library only.
"""

import os
import sys


def find_source():
    """Return the first existing PREDICTED.json path, or None."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "PREDICTED.json"),
        "/bot/PREDICTED.json",
        os.path.join(os.getcwd(), "PREDICTED.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def pick_output_dir():
    """OUTPUT_DIR wins; otherwise /output, falling back to ./output."""
    env_dir = os.environ.get("OUTPUT_DIR")
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)
        return env_dir
    try:
        os.makedirs("/output", exist_ok=True)
        probe = os.path.join("/output", ".write-probe")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
        return "/output"
    except OSError:
        fallback = os.path.join(os.getcwd(), "output")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def main():
    source = find_source()
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    out_dir = pick_output_dir()
    dest = os.path.join(out_dir, "PREDICTED.json")
    with open(source, "rb") as fh:
        payload = fh.read()
    # Sanity note only: an unexpected size is worth a log line, but it
    # must never stop the byte-identical copy from landing.
    if not 0 < len(payload) < 16384:
        print("warning: PREDICTED.json is %d bytes" % len(payload),
              file=sys.stderr)
    # Write via a temp file in the same directory, then rename, so a
    # reader never sees a half-written PREDICTED.json.
    tmp = dest + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    os.chmod(dest, 0o644)
    print("copied %s -> %s (%d bytes)" % (source, dest, len(payload)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
