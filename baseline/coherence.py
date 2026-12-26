"""Stable-state data transactions of gem5's inclusive MESI_Two_Level hierarchy.

One entry per physical line in the shared cache. Stable transactions are atomic
in this analytical projection; Ruby provides the independent transient timing.
"""

from collections import Counter, OrderedDict
from dataclasses import dataclass, field


class SetCache:
    def __init__(self, size, ways, line_bytes):
        if min(size, ways, line_bytes) <= 0 or size % (ways * line_bytes):
            raise ValueError("Cache size must be an integral number of sets")
        self.ways = ways
        self.count = size // (ways * line_bytes)
        self.sets = {}

    def entries(self, line):
        return self.sets.setdefault(line % self.count, OrderedDict())

    def get(self, line, touch=False):
        entries = self.entries(line)
        value = entries.get(line)
        if touch and value is not None:
            entries.move_to_end(line)
        return value

    def put(self, line, value):
        entries = self.entries(line)
        entries[line] = value
        entries.move_to_end(line)
        if len(entries) > self.ways:
            return entries.popitem(last=False)
        return None

    def remove(self, line):
        return self.entries(line).pop(line, None)


@dataclass
class Entry:
    owner: int | None = None
    sharers: set = field(default_factory=set)
    dirty: bool = False


class MESI:
    """Return exactly one latency class per demand, in addition to protocol message counts."""

    def __init__(self, cores, arch):
        self.line_bytes = arch["line"]
        self.private = [
            SetCache(arch["l1d_bytes"], arch["l1_ways"], self.line_bytes)
            for _ in range(cores)
        ]
        self.shared = SetCache(arch["l2_bytes"], arch["l2_ways"], self.line_bytes)
        self.demands = [Counter() for _ in self.private]
        self.messages = Counter()

    def states(self, byte_address):
        line = byte_address // self.line_bytes
        return [cache.get(line) or "I" for cache in self.private]

    def _private_fill(self, core, line, state):
        evicted = self.private[core].put(line, state)
        if evicted:
            old, old_state = evicted
            directory = self.shared.get(old)
            if directory is None:
                raise RuntimeError("Inclusive L2 lost a resident L1 line")
            if old_state in ("E", "M"):
                self.messages["PUTX"] += 1
                directory.dirty |= old_state == "M"
                directory.owner = None
            # Ruby silently replaces S: its old directory sharer may later acknowledge an invalidation.

    def _invalidate(self, line, sharers):
        for core in sharers:
            old = self.private[core].remove(line)
            self.messages["Inv"] += 1
            self.messages["InvAck"] += 1
            if old is None:
                self.messages["absent_sharer_ack"] += 1
            if old == "M":
                self.messages["dirty_data_return"] += 1

    def _allocate_shared(self, line):
        entry = Entry()
        evicted = self.shared.put(line, entry)
        if evicted:
            old, old_entry = evicted
            holders = set(old_entry.sharers)
            if old_entry.owner is not None:
                holders.add(old_entry.owner)
            self._invalidate(old, holders)
            if old_entry.dirty:
                self.messages["memory_writeback"] += 1
        return entry

    def demand(self, core, line, write=False):
        if not 0 <= core < len(self.private) or line < 0:
            raise ValueError("Invalid physical core or line")
        cache = self.private[core]
        local = cache.get(line, touch=True)
        if local and (not write or local in ("E", "M")):
            if write:
                cache.put(line, "M")
                self.shared.get(line).dirty = True
            kind = "l1_hit"
        else:
            entry = self.shared.get(line, touch=True)
            cold = entry is None
            if cold:
                entry = self._allocate_shared(line)
                self.messages["memory_read"] += 1
            owner = entry.owner
            if write:
                self.messages["UPGRADE" if local == "S" else "GETX"] += 1
                kind = "upgrade" if local == "S" else "memory" if cold else "shared_l2"
                if owner is not None and owner != core:
                    self.messages["Fwd_GETX"] += 1
                    self.messages["owner_data"] += 1
                    self.private[owner].remove(line)
                    kind = "private_owner"
                self._invalidate(line, entry.sharers - {core})
                entry.owner = core
                entry.sharers.clear()
                entry.dirty = True
                self._private_fill(core, line, "M")
            else:
                self.messages["GETS"] += 1
                if owner is not None:
                    assert owner != core
                    self.private[owner].put(line, "S")
                    self.messages["Fwd_GETS"] += 1
                    self.messages["owner_data"] += 1
                    self.messages["owner_to_l2"] += 1
                    entry.sharers.update((owner, core))
                    entry.owner = None
                    kind, state = "private_owner", "S"
                elif entry.sharers:
                    entry.sharers.add(core)
                    kind, state = "shared_l2", "S"
                else:
                    entry.owner = core
                    kind, state = ("memory" if cold else "shared_l2"), "E"
                self._private_fill(core, line, state)
        self.demands[core][kind] += 1
        return kind
