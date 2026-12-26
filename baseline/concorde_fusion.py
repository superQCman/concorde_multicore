"""Concorde window bounds with trace-driven SMT scheduling and MESI line-service replacement.

No core clock loop. A causal merge estimates demand order, then the public Concorde ROB and
queue recurrences propagate actual or analytical service times through the instruction graph.
"""

from collections import Counter, defaultdict
from heapq import heappop, heappush
from math import ceil
from .coherence import MESI, SetCache
from . import concorde_resources


class Services:
    def __init__(self, cfg):
        self.cfg = cfg
        self.directory = MESI(cfg["cores"], cfg)
        self.icache = [
            SetCache(cfg["l1i_bytes"], cfg["l1_ways"], cfg["line"])
            for _ in range(cfg["cores"])
        ]
        self.i_shared = SetCache(cfg["l2_bytes"], cfg["l2_ways"], cfg["line"])
        self.open_row = {}
        self.bus = defaultdict(int)
        self.ready = {}
        self.ifetch_ready = {}
        self.stats = Counter()

    def miss(self, line, at):
        c = self.cfg
        channels = c["dram_channels"]
        interleave = c["dram_interleave_lines"]
        ch = (line // interleave) % channels
        local = (line // (channels * interleave)) * interleave + line % interleave
        high = local * c["line"] // (c["device_rowbuffer_size"] * c["devices_per_rank"])
        banks = c["banks_per_rank"] * c["ranks_per_channel"]
        key = ch, high % banks
        row = high // banks
        old = self.open_row.get(key)
        self.open_row[key] = row

        def ticks(name):
            return ceil(c[name] / c["period"])

        activate = (
            0
            if old == row
            else ticks("tRCD") + (ticks("tRP") if old is not None else 0)
        )
        self.stats["dram_row_hit" if old == row else "dram_activate"] += 1
        start = max(
            self.bus[ch],
            at + c["dir_out"] + ticks("static_frontend_latency") + activate,
        )
        self.bus[ch] = start + ticks("tBURST")
        return (
            self.bus[ch]
            + ticks("tCL")
            + ticks("static_backend_latency")
            + c["dir_in"]
            - at
        )

    def fetch(self, core, pc, size, at):
        c = self.cfg
        width = c["line"]
        entries = []
        for line in range(pc // width, (pc + size - 1) // width + 1):
            if self.icache[core].get(line, touch=True):
                delay = c["local"]
            else:
                delay = (
                    c["l2"]
                    if self.i_shared.get(line, touch=True)
                    else self.miss(line, at)
                )
                self.icache[core].put(line, True)
                self.i_shared.put(line, True)
                self.ifetch_ready[core, line] = at + delay
            entries.append(
                (line, max(delay, self.ifetch_ready.get((core, line), 0) - at))
            )
        return entries

    def data(self, core, addr, write, at, replacement):
        cfg = self.cfg
        line = addr // cfg["line"]
        states = self.directory.states(addr)
        changes = (
            write
            and any(s != "I" for j, s in enumerate(states) if j != core)
            and states[core] not in ("M", "E")
        )
        kind = self.directory.demand(core, line, write)
        prev = self.ready.get(line, (0, None, False))
        eligible = at
        if changes or prev[1] != core and prev[2]:
            eligible = max(at, prev[0])
        if kind == "memory":
            length = self.miss(line, eligible)
        else:
            length = cfg[
                {
                    "l1_hit": "local",
                    "shared_l2": "l2",
                    "upgrade": "upgrade",
                    "private_owner": "remote",
                }[kind]
            ]
        if replacement is not None:
            length = replacement
        finish = (
            max(eligible + length, prev[0]) if kind == "l1_hit" else eligible + length
        )
        self.ready[line] = (max(prev[0], finish), core, write)
        self.stats[kind] += 1
        return finish - at, kind, changes


class Prepared:
    def __init__(self, values):
        self.values = iter(values)
        self.writebacks = Counter()
        self.store_services = {}
        for index, v in enumerate(values):
            if v[4]:
                self.store_services[index] = v[4]

    def visit(self, event):
        execution, fetch, line, kind, _ = next(self.values)
        return execution, fetch, line, kind


def physical_profile(cfg, active):
    # Fixed work-conserving share approximation while the registered workers on the core are active.
    s = cfg["contexts"]
    return dict(
        rob=max(1, cfg["numROBEntries"] // active),
        load_queue=max(1, cfg["LQEntries"] // s),
        store_queue=max(1, cfg["SQEntries"] // s),
        fetch_width=cfg["fetchWidth"] / active,
        decode_width=cfg["decodeWidth"] / active,
        rename_width=cfg["renameWidth"] / active,
        commit_width=cfg["commitWidth"] / active,
        int_issue=min(cfg["issueWidth"], cfg["fu0"] + cfg["fu1"]) / active,
        fp_issue=min(cfg["issueWidth"], cfg["fu2"] + cfg["fu3"] + cfg["fu5"]) / active,
        mem_issue=min(cfg["issueWidth"], cfg["load_ports"] + cfg["store_ports"])
        / active,
        loadstore_pipes=cfg["store_ports"] / active,
        load_pipes=cfg["load_ports"] / active,
        icache_fills=cfg["max_outstanding_requests"],
        fetch_buffers=cfg["fetchQueueSize"],
    )


def evaluate(streams, proofs, cfg, replacements=None, max_lines=2, max_requests=96):
    replacements = replacements or {}
    routing = Services(cfg)
    queues = []
    fin = {}
    values = {}
    next_dispatch = defaultdict(float)
    active = Counter(ctx // cfg["contexts"] for ctx in streams)
    for ctx, events in streams.items():
        fin[ctx] = []
        values[ctx] = []
        if events:
            heappush(queues, (0, ctx, 0))
    history = defaultdict(list)
    history_count = Counter()
    triggered = {}
    selected = []
    covered = set()
    used = set()
    event_count = 0
    while queues:
        arrival, ctx, i = heappop(queues)
        at = int(arrival)
        ev = streams[ctx][i]
        core = ctx // cfg["contexts"]
        ports = cfg["fetchWidth"] / active[core]
        fetch = routing.fetch(core, ev["pc"], ev["size"], at)
        load = store = 0
        line = None
        levels = []
        for part, (addr, size, write) in enumerate(ev["accesses"]):
            rest = size
            while rest:
                span = min(rest, cfg["line"] - addr % cfg["line"])
                tag = (ctx, i, part, addr)
                override = replacements.get(tag)
                delay, kind, change = routing.data(core, addr, write, at, override)
                if override is not None:
                    used.add(tag)
                ln = addr // cfg["line"]
                if write:
                    store = max(store, delay)
                else:
                    load = max(load, delay)
                    line = ln
                levels.append(kind)
                event_count += 1
                record = dict(
                    order=event_count,
                    key=tag,
                    ctx=ctx,
                    addr=addr,
                    size=span,
                    write=int(write),
                    pc=ev["pc"],
                    at=at,
                    kind=kind,
                    service=delay,
                )
                history_count[ln] += 1
                if history_count[ln] <= max_requests:
                    history[ln].append(record)
                if change and ln not in covered and len(triggered) < max_lines:
                    # Selection sees the past prefix of this line and the current transfer only.
                    if history_count[ln] <= max_requests - len(selected):
                        triggered[ln] = tag
                        selected.extend(history[ln])
                    covered.add(ln)
                addr += span
                rest -= span
        duration = ev["internal"] + max(0, load - 1)
        if ev["barrier"]:
            duration = max(
                duration,
                max(
                    (t for t, owner, _ in routing.ready.values() if owner == core),
                    default=at,
                )
                - at,
            )
        values[ctx].append(
            (duration, fetch, line, levels[0] if levels else None, store)
        )
        fin[ctx].append(at + duration)
        if i + 1 < len(streams[ctx]):
            nxt = streams[ctx][i + 1]
            next_dispatch[ctx] = arrival + 1 / ports
            earliest = max((fin[ctx][d] for d in nxt["dependencies"]), default=0)
            heappush(queues, (max(next_dispatch[ctx], earliest), ctx, i + 1))
    bounds = {}
    per = {}
    endpoints = []
    for ctx, events in streams.items():
        start, stop = proofs[ctx]["boundaries"]
        prof = physical_profile(cfg, active[ctx // cfg["contexts"]])
        res = concorde_resources.analyze(
            dict(instructions=events, setup=[]),
            prof,
            dict(stride_prefetch=False, branch_predictor="simple"),
            400,
            cache=Prepared(values[ctx]),
            boundaries=[start, stop],
            resources_only=True,
        )
        time_at = {0: 0}
        clock = 0
        for end, dt in zip(res["window_end"], res["window_cycles"]):
            clock += dt
            time_at[end] = clock
        endpoints.append((time_at[start], time_at[stop]))
        per[ctx] = [time_at[start], time_at[stop]]
        bounds[ctx] = {
            "window_end": res["window_end"],
            "cycles": res["window_cycles"],
            "resources": res["analytical_cycles_by_resource_and_window"],
            "partition": prof,
        }
    if set(replacements) != used:
        raise ValueError("missing selected service in target instruction stream")
    return dict(
        cycles=ceil(max(b for a, b in endpoints) - min(a for a, b in endpoints)),
        worker_boundaries=per,
        windows=bounds,
        requests=sorted(selected, key=lambda j: j["order"]),
        triggers=list(triggered.values()),
        services=dict(routing.stats),
        mesi_messages=dict(routing.directory.messages),
        applied_services=len(used),
        data_events=event_count,
        core_clock_ticks_iterated=0,
    )
