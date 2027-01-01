#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

Falls back to paths relative to this file when run locally outside the
make.fun sandbox, so the copy can be verified by hand.
"""

import os
import shutil
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = ["/bot/PREDICTED.json", os.path.join(here, "PREDICTED.json")]
    source = next((p for p in candidates if os.path.exists(p)), None)
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    if os.path.isdir("/output") or os.access("/", os.W_OK) and os.path.exists("/bot"):
        destination = "/output/PREDICTED.json"
    else:
        destination = os.path.join(here, "output", "PREDICTED.json")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.copyfile(source, destination)
    return 0


if __name__ == "__main__":
    sys.exit(main())
