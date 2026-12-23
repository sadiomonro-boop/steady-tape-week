"""Sandbox entrypoint for the Steady Tape Week entry.

The make.fun sandbox runs this file offline, twice, and compares the two
outputs byte for byte.  Its whole job is to copy the bind receipt that
ships with the repository (``/bot/PREDICTED.json`` inside the sandbox)
to ``/output/PREDICTED.json`` without changing a single byte.

No network, no secrets, no clocks, no randomness: the same input file
must always produce the same output file.
"""

import json
import os
import sys

DEFAULT_SOURCE = "/bot/PREDICTED.json"
DEFAULT_TARGET = "/output/PREDICTED.json"


def source_path():
    """Where the bind receipt is read from (env override is for tests)."""
    return os.environ.get("PREDICTED_SRC", DEFAULT_SOURCE)


def target_path():
    """Where the bind receipt is written (env override is for tests)."""
    return os.environ.get("PREDICTED_DST", DEFAULT_TARGET)


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def write_bytes(path, payload):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    # Write to a sibling temp file first, then rename, so a reader can
    # never observe a half-written receipt.
    temp_path = path + ".tmp"
    with open(temp_path, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def validate_receipt(payload):
    """Sanity-check the receipt shape without altering its bytes."""
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError("bind receipt is not valid JSON: %s" % error)
    if not isinstance(document, dict):
        raise ValueError("bind receipt is not a JSON object")
    for field in ("handle", "order", "receipt"):
        if field not in document:
            raise ValueError("bind receipt is missing %r" % field)
    receipt = document.get("receipt") or {}
    if not receipt.get("signature"):
        raise ValueError("bind receipt has no signature")


def copy_receipt(source, target):
    if os.path.abspath(source) == os.path.abspath(target):
        raise ValueError("source and target are the same file")
    payload = read_bytes(source)
    if not payload.strip():
        raise ValueError("bind receipt is empty: %s" % source)
    validate_receipt(payload)
    write_bytes(target, payload)
    return len(payload)


def main(argv=None):
    source = source_path()
    target = target_path()
    try:
        size = copy_receipt(source, target)
    except (OSError, ValueError) as error:
        print("steady-tape-week: cannot copy bind receipt: %s" % error,
              file=sys.stderr)
        return 1
    print("steady-tape-week: copied %d bytes to %s" % (size, target))
    return 0


if __name__ == "__main__":
    sys.exit(main())
