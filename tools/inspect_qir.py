"""Print a QIR1 worker's workload counts and selected micro-ops as JSON."""

import argparse
import json
from pathlib import Path
import struct

HEADER = struct.Struct("<4sII")
OP = struct.Struct("<10i")
FIELDS = "pc fu lat occ region addr bytes flags begin deps".split()


def inspect(path, start=0, limit=5):
    data = path.read_bytes()
    if len(data) < HEADER.size:
        raise ValueError("truncated header")
    magic, n, count = HEADER.unpack_from(data)
    edge_start = HEADER.size + n * OP.size
    if magic != b"QIR1" or n == 0 or len(data) != edge_start + 4 * count:
        raise ValueError("invalid QIR1 header or file length")
    if not 0 <= start < n or limit < 0:
        raise ValueError("start must select a micro-op and limit must be nonnegative")
    macros = reads = writes = 0
    pc_hash = 14695981039346656037
    records = []
    for index, row in enumerate(
        OP.iter_unpack(memoryview(data)[HEADER.size : edge_start])
    ):
        pc, fu, lat, occ, region, address, size, flags, begin, deps = row
        if begin < 0 or deps < 0 or begin + deps > count:
            raise ValueError(f"invalid dependency span at {index}")
        parents = struct.unpack_from(f"<{deps}i", data, edge_start + 4 * begin)
        if any(v < 0 or v >= index for v in parents):
            raise ValueError(f"noncausal dependency at {index}")
        if flags & 4:
            macros += 1
            pc_hash = ((pc_hash ^ pc) * 1099511628211) & ((1 << 64) - 1)
        reads += bool(flags & 1)
        writes += bool(flags & 2)
        if start <= index < start + limit:
            records.append(dict(zip(FIELDS, row), index=index, parents=parents))
    return dict(
        file=path.name,
        bytes=len(data),
        uops=n,
        macros=macros,
        edges=count,
        reads=reads,
        writes=writes,
        physical_hash=pc_hash,
        records=records,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    try:
        print(json.dumps(inspect(args.file, args.start, args.limit), indent=2))
    except (OSError, ValueError) as err:
        parser.error(str(err))
