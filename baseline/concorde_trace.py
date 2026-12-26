"""Decode a worker QIR1 archive into macro-operations and dependencies."""

import struct

FNV = 14695981039346656037


def fnv(h, value):
    return ((h ^ value) * 1099511628211) & ((1 << 64) - 1)


def layout(pkg):
    return {
        int(v[0]): int(v[1])
        for row in (pkg / "instruction_layout.txt").read_text().splitlines()
        if (v := row.split())
    }


class Macros:
    def __init__(self, sizes):
        self.sizes = sizes
        self.events = []
        self.op_macro = []
        self.local_finish = []
        self.physical_hash = FNV

    def op(self, pc, fu, lat, flags, parents, accesses):
        if flags & 4:
            self.physical_hash = fnv(self.physical_hash, pc)
            self.events.append(
                dict(
                    pc=pc,
                    size=self.sizes[pc],
                    dependencies=set(),
                    operation="cpu",
                    category="int",
                    barrier=False,
                    branch=None,
                    accesses=[],
                    internal=0,
                    uops=0,
                )
            )
        i = len(self.events) - 1
        if i < 0 or self.events[i]["pc"] != pc:
            raise ValueError("micro-op outside its macro")
        e = self.events[i]
        local = 0
        for dep in parents:
            if not 0 <= dep < len(self.op_macro):
                raise ValueError("non-causal dependency")
            d = self.op_macro[dep]
            if d == i:
                local = max(local, self.local_finish[dep])
            else:
                e["dependencies"].add(d)
        done = local + lat
        self.local_finish.append(done)
        self.op_macro.append(i)
        e["internal"] = max(e["internal"], done)
        e["uops"] += 1
        e["accesses"].extend(accesses)
        if accesses:
            e["category"] = (
                "load" if any(not w for _, _, w in e["accesses"]) else "store"
            )
        elif e["category"] not in ("load", "store") and fu in (2, 3, 5, 6):
            e["category"] = "fp"
        if flags & 8:
            e["branch"] = "conditional" if flags & 32 else "indirect"
            if not e["accesses"]:
                e["category"] = "branch"
        e["barrier"] |= bool(flags & ((1 << 10) | (1 << 11)))

    def finish(self):
        for e in self.events:
            e["dependencies"] = tuple(sorted(e["dependencies"]))
        return self.events


def worker(pkg, ctx):
    blob = (pkg / f"context_{ctx}.ir").read_bytes()
    magic, n, nd = struct.unpack_from("<4sII", blob)
    if not n or magic != b"QIR1" or len(blob) != 12 + 40 * n + 4 * nd:
        raise ValueError("malformed QIR1")
    deps = memoryview(blob)[12 + 40 * n :].cast("i")
    m = Macros(layout(pkg))
    for (
        pc,
        fu,
        lat,
        occ,
        region,
        addr,
        length,
        flags,
        begin,
        count,
    ) in struct.iter_unpack("<10i", memoryview(blob)[12 : 12 + 40 * n]):
        if region not in (-1, 0) or begin < 0 or count < 0 or begin + count > nd:
            raise ValueError("invalid QIR1 operands")
        if (region == 0 and (length <= 0 or addr < 0 or flags & 3 not in (1, 2))) or (
            region == -1 and flags & 3
        ):
            raise ValueError("invalid QIR1 memory access")
        accesses = [(addr, length, bool(flags & 2))] if region == 0 and length else []
        m.op(pc, fu, lat, flags, deps[begin : begin + count], accesses)
    return m.finish(), dict(
        boundaries=[1, len(m.events)],
        macros=len(m.events),
        uops=n,
        physical_hash=m.physical_hash,
    )
