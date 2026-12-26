"""Evaluate the analytical window baseline on a QIR1 worker package."""

import argparse
import json
import math
import struct
from pathlib import Path

from .concorde_fusion import evaluate
from .concorde_trace import worker


def simulate(package, hardware, replacements=()):
    cfg = {}
    for line in hardware.read_text().splitlines():
        if not line.strip():
            continue
        key, value = line.split()
        if key in cfg or int(value) < 0:
            raise ValueError(f"bad configuration field: {key}")
        cfg[key] = int(value)
    ids = [int(v) for v in (package / "contexts.txt").read_text().split()]
    if (
        not ids
        or len(set(ids)) != len(ids)
        or min(ids) < 0
        or max(ids) >= cfg["cores"] * cfg["contexts"]
    ):
        raise ValueError("missing, duplicate or out-of-range context")
    events, proofs = {}, {}
    for ctx in ids:
        events[ctx], proofs[ctx] = worker(package, ctx)
    overrides = {}
    for req in replacements:
        tag = tuple(req["key"])
        delay = float(req["service"])
        if len(tag) != 4 or tag in overrides or not math.isfinite(delay) or delay <= 0:
            raise ValueError("invalid or duplicate service replacement")
        overrides[tag] = delay
    answer = evaluate(events, proofs, cfg, overrides)
    answer["fingerprints"] = proofs
    return answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("hardware", type=Path)
    parser.add_argument(
        "--replacements", type=Path, help="JSON list of {key, service} records"
    )
    parser.add_argument(
        "--full", action="store_true", help="include per-resource window costs"
    )
    args = parser.parse_args()
    try:
        overrides = (
            json.loads(args.replacements.read_text()) if args.replacements else ()
        )
        result = simulate(args.package, args.hardware, overrides)
        if not args.full:
            del result["windows"]
        print(json.dumps(result, indent=2, allow_nan=False))
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ZeroDivisionError,
        struct.error,
    ) as err:
        parser.error(str(err))


if __name__ == "__main__":
    main()
