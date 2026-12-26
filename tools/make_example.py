"""Write a small two-core QIR1 package to a *new* directory.

The two context streams begin with the same instruction line. Their data
can occupy one shared line or two private lines. No compiler or trace
collector is involved. This example targets configs/dual_smt.cfg.
"""

import argparse
import shutil
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def encode(ops):
    """Each tuple contains the first eight TeamOp fields and a list of parents."""
    records, edges = bytearray(), []
    for index, (*fields, parents) in enumerate(ops):
        if any(not 0 <= parent < index for parent in parents):
            raise ValueError("expected earlier micro-op indices")
        records.extend(struct.pack("<10i", *fields, len(edges), len(parents)))
        edges.extend(parents)
    header = struct.pack("<4sII", b"QIR1", len(ops), len(edges))
    return header + records + struct.pack(f"<{len(edges)}i", *edges)


def generate(path, pattern):
    path.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(ROOT / "examples/mean2/frontend.cfg", path / "frontend.cfg")
    (path / "contexts.txt").write_text("0\n2\n")
    (path / "direct_targets.checked").touch()
    # PC, length, control kind, reserved, micro-op count
    (path / "instruction_layout.txt").write_text(
        "4096 4 0 1 1\n4100 4 0 1 1\n4104 4 0 1 1\n4108 4 0 1 1\n"
    )
    for rank, ctx in enumerate((0, 2)):
        stride = {"shared": 0, "private": 64, "false-sharing": 8}[pattern]
        address = 8192 + stride * rank
        # Each instruction here is one micro-op (bit 2). Mark read/write using bit 0/1.
        # In the last pattern the workers write disjoint words in the same line.
        last = (
            (4108, 8, 1, 1, 0, address, 8, 6, [2])
            if pattern == "false-sharing"
            else (4108, 0, 1, 1, -1, 0, 0, 4, [2])
        )
        ops = [
            (4096, 0, 1, 1, -1, 0, 0, 4, []),
            (4100, 8, 1, 1, 0, address, 8, 5, []),
            (4104, 0, 1, 1, -1, 0, 0, 4, [1]),
            last,
        ]
        (path / f"context_{ctx}.ir").write_bytes(encode(ops))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--pattern", choices=["shared", "private", "false-sharing"], default="shared"
    )
    args = parser.parse_args()
    generate(args.output, args.pattern)
