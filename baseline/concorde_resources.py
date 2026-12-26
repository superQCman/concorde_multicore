"""Concorde's public per-resource analysis and distribution encoding for bounded x86 ROIs."""

from bisect import bisect_left
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import accumulate
import math


ROB_SIZES = tuple(1 << power for power in range(11))
THROUGHPUT_FEATURES = (
    "rob",
    "load_queue",
    "store_queue",
    "int_issue",
    "fp_issue",
    "mem_issue",
    "pipes_lower_ipc",
    "pipes_upper_ipc",
    "icache_fills",
    "fetch_buffers",
    "fetch_width",
)
PARAMETERS = (
    "rob",
    "commit_width",
    "load_queue",
    "store_queue",
    "int_issue",
    "fp_issue",
    "mem_issue",
    "loadstore_pipes",
    "load_pipes",
    "fetch_width",
    "decode_width",
    "rename_width",
    "fetch_buffers",
    "icache_fills",
    "l1d_kib",
    "l1i_kib",
    "l2_kib",
    "llc_kib",
)


class TreePLRU:
    """Power-of-two set associativity using binary-tree pseudo-LRU."""

    def __init__(self, capacity, line_size, ways):
        self.ways = ways
        self.set_count = capacity // (line_size * ways)
        if ways < 1 or ways & (ways - 1) or self.set_count < 1:
            raise ValueError("Invalid PLRU geometry")
        self.sets = {}

    def cache_set(self, line):
        index = line % self.set_count
        if index not in self.sets:
            self.sets[index] = (
                [None] * self.ways,
                [False] * self.ways,
                [0] * (self.ways - 1),
            )
        return self.sets[index]

    def touch(self, index, tree):
        node = self.ways - 1 + index
        while node:
            parent = (node - 1) // 2
            tree[parent] = 1 - ((node - 1) % 2)
            node = parent

    def lookup(self, line):
        tags, _, tree = self.cache_set(line)
        if line not in tags:
            return False
        self.touch(tags.index(line), tree)
        return True

    def insert(self, line, dirty=False):
        tags, known_dirty, tree = self.cache_set(line)
        if line in tags:
            index = tags.index(line)
            known_dirty[index] |= dirty
            self.touch(index, tree)
            return None
        if None in tags:
            index = tags.index(None)
        else:
            node = 0
            while node < len(tree):
                node = 2 * node + 1 + tree[node]
            index = node - len(tree)
        evicted = tags[index] if known_dirty[index] else None
        tags[index], known_dirty[index] = line, dirty
        self.touch(index, tree)
        return evicted


class CacheAnalysis:
    def __init__(self, arch, config):
        self.line_size = config["cache_line_bytes"]
        self.latency = config["latency_cycles"]
        self.caches = {
            name: TreePLRU(arch[name + "_kib"] * 1024, self.line_size, ways)
            for name, ways in config["cache_associativity"].items()
        }
        self.writebacks = Counter()

    def fill(self, line, path, dirty=False):
        for name in path:
            evicted = self.caches[name].insert(line, dirty)
            if evicted is None:
                return
            self.writebacks[name] += 1
            line, dirty = evicted, True

    def access(self, head, line, store=False):
        path = (head, "l2", "llc")
        level = next(
            (i for i, name in enumerate(path) if self.caches[name].lookup(line)),
            len(path),
        )
        for i in reversed(range(level)):
            self.fill(line, path[i:])
        if store:
            self.fill(line, path, dirty=True)
        via = path[level] if level < len(path) else "ram"
        return self.latency[via], via

    def lines(self, address, length):
        return range(
            address // self.line_size, (address + length - 1) // self.line_size + 1
        )

    def visit(self, event):
        fetch = tuple(
            (line, self.access("l1i", line)[0])
            for line in self.lines(event["pc"], event["size"])
        )
        mem = event["mem"]
        data_line, via = None, None
        execution = self.latency.get(event["operation"])
        if mem:
            lines = self.lines(mem["address"], mem["bytes"])
            if len(lines) != 1:
                raise ValueError(
                    "Split-line data instruction outside the reproduced x86 trace domain"
                )
            data_line = lines.start
            store = mem["access"] == "store"
            access_latency, via = self.access("l1d", data_line, store=store)
            execution = self.latency["store"] if store else access_latency
        if execution is None:
            raise ValueError(f"Missing latency for {event['operation']}")
        return execution, fetch, data_line, via


@dataclass(frozen=True)
class TimedInstruction:
    latency: int
    load_line: int
    deps: tuple


class LoadResponses:
    """Visit each cache line in issue order, following Concorde Algorithm 1."""

    def __init__(self, instructions):
        self.remaining = defaultdict(deque)
        self.last_response = defaultdict(int)
        self.last_request = defaultdict(int)
        for instruction in instructions:
            if instruction.load_line is not None:
                self.remaining[instruction.load_line].append(instruction.latency)

    def response(self, issue, instruction):
        line = instruction.load_line
        if line is None:
            return issue + instruction.latency
        if issue < self.last_request[line]:
            raise ValueError("Load issue order is not monotonic")
        finish = max(issue + self.remaining[line].popleft(), self.last_response[line])
        self.last_request[line] = issue
        self.last_response[line] = finish
        return finish


@dataclass
class Schedule:
    allocate: list
    issue: list
    finish: list
    commit: list


def schedule_rob(instructions, slots):
    """Equations 1–4 with dynamic issue ordering for Algorithm 1."""
    size = len(instructions)
    if slots < 1:
        raise ValueError("Resource capacity must be positive")
    allocate, issue, finish, commit = ([None] * size for _ in range(4))
    ready_after, waiting_on = [0] * size, [len(instr.deps) for instr in instructions]
    dependents = [[] for _ in range(size)]
    for i, instr in enumerate(instructions):
        for dep in instr.deps:
            if not 0 <= dep < i:
                raise ValueError("A dependency must refer to an earlier instruction")
            dependents[dep].append(i)

    ready = []
    responses = LoadResponses(instructions)

    def admit(i, cycle):
        allocate[i] = cycle
        if waiting_on[i] == 0:
            heappush(ready, (max(cycle, ready_after[i]), i))

    for i in range(min(slots, size)):
        admit(i, 0)
    oldest, last_commit = 0, 0
    while ready:
        start, i = heappop(ready)
        issue[i] = start
        done = finish[i] = responses.response(start, instructions[i])
        for child in dependents[i]:
            waiting_on[child] -= 1
            ready_after[child] = max(ready_after[child], done)
            if waiting_on[child] == 0 and allocate[child] is not None:
                heappush(ready, (max(allocate[child], ready_after[child]), child))
        while oldest < size and finish[oldest] is not None:
            last_commit = commit[oldest] = max(last_commit, finish[oldest])
            incoming = oldest + slots
            if incoming < size:
                admit(incoming, last_commit)
            oldest += 1
    if oldest != size:
        raise RuntimeError("Resource schedule did not finish")
    return Schedule(allocate, issue, finish, commit)


def schedule_queue(instructions, indices, capacity):
    # Non-resource instructions are free and do not delay queue allocation.
    cohort = [
        TimedInstruction(instructions[i].latency, instructions[i].load_line, ())
        for i in indices
    ]
    committed = iter(schedule_rob(cohort, capacity).commit)
    selected = set(indices)
    completion, prev = [], 0
    for i in range(len(instructions)):
        if i in selected:
            prev = next(committed)
        completion.append(prev)
    return completion


def fetch_completions(instructions, capacity):
    """In-order requests, merge requests to the same in-flight I-cache line."""
    flights, replies = {}, []
    time, previous = 0, 0
    for lines in instructions:
        response = 0
        for line, latency in lines:
            if line not in flights:
                if len(flights) == capacity:
                    time = min(flights.values())
                    flights = {
                        address: done
                        for address, done in flights.items()
                        if done > time
                    }
                flights[line] = time + latency
            response = max(response, flights[line])
        previous = max(previous, response)
        replies.append(previous)
    return replies


def windows(size, width):
    return [slice(start, min(start + width, size)) for start in range(0, size, width)]


def delta_cycles(commits, segments):
    return [
        commits[seg.stop - 1] - (commits[seg.start - 1] if seg.start else 0)
        for seg in segments
    ]


def ipc(cycles, segments):
    return [
        (seg.stop - seg.start) / time if time else None
        for time, seg in zip(cycles, segments)
    ]


def distribution(samples):
    """50 ordinary quantiles, 50 size-weighted quantiles, and the arithmetic mean."""
    ordered = sorted(float(value) for value in samples)
    if (
        not ordered
        or ordered[0] < 0
        or not all(math.isfinite(value) for value in ordered)
    ):
        raise ValueError("Distribution needs finite nonnegative samples")
    cumulative = list(accumulate(ordered))
    length, weight = len(ordered), cumulative[-1]
    ordinary, weighted = [], []
    positive = next((i for i, value in enumerate(ordered) if value > 0), 0)
    for i in range(50):
        fraction = i / 49
        q = fraction * (length - 1)
        lo, hi = int(q), min(int(q) + 1, length - 1)
        ordinary.append(ordered[lo] + (q - lo) * (ordered[hi] - ordered[lo]))
        weighted.append(
            ordered[max(positive, bisect_left(cumulative, fraction * weight))]
            if weight
            else 0.0
        )
    return ordinary + weighted + [weight / length]


def analyze(
    trace, arch, config, width, *, cache=None, boundaries=(), resources_only=False
):
    """Concorde per-resource analysis. Optional hardware services and ROI boundaries preserve the original defaults.

    The resources-only path skips the historical neural-network feature encoding; cycle bounds use the
    same dependency, queue, instruction-fetch and throughput equations. Store queue occupancy can
    have a different service time from a store's acceptance into the queue.
    """
    if config["stride_prefetch"] or config["branch_predictor"] != "simple":
        raise ValueError(
            "This experiment supports disabled prefetch and the published Simple branch model"
        )
    events = trace["instructions"]
    segments = windows(len(events), width)
    if boundaries:
        cuts = sorted({0, len(events), *boundaries, *(s.stop for s in segments)})
        if cuts[0] != 0 or cuts[-1] != len(events):
            raise ValueError("ROI boundary out of range")
        segments = [slice(a, b) for a, b in zip(cuts, cuts[1:])]
    cache = CacheAnalysis(arch, config) if cache is None else cache
    for event in trace["setup"]:
        cache.visit(event)
    timed, fetch, load_levels = [], [], Counter()
    for event in events:
        latency, instruction_fetch, line, via = cache.visit(event)
        is_load = event["category"] == "load"
        if is_load:
            load_levels[via] += 1
        timed.append(
            TimedInstruction(
                latency, line if is_load else None, tuple(event["dependencies"])
            )
        )
        fetch.append(instruction_fetch)

    sizes = [arch["rob"]] if resources_only else sorted({arch["rob"], *ROB_SIZES})
    schedules = {slots: schedule_rob(timed, slots) for slots in sizes}
    store_timing = timed
    if hasattr(cache, "store_services"):
        store_timing = [
            TimedInstruction(
                cache.store_services.get(i, v.latency), v.load_line, v.deps
            )
            for i, v in enumerate(timed)
        ]
    loads = [i for i, event in enumerate(events) if event["category"] == "load"]
    stores = [i for i, event in enumerate(events) if event["category"] == "store"]
    costs = {
        "rob": delta_cycles(schedules[arch["rob"]].commit, segments),
        "load_queue": delta_cycles(
            schedule_queue(timed, loads, arch["load_queue"]), segments
        ),
        "store_queue": delta_cycles(
            schedule_queue(store_timing, stores, arch["store_queue"]), segments
        ),
        "icache_fills": delta_cycles(
            fetch_completions(fetch, arch["icache_fills"]), segments
        ),
        "fetch_buffers": delta_cycles(
            fetch_completions(fetch, arch["fetch_buffers"]), segments
        ),
    }
    per_window = [
        Counter(event["category"] for event in events[seg]) for seg in segments
    ]
    for field in ("fetch_width", "decode_width", "rename_width", "commit_width"):
        costs[field] = [(seg.stop - seg.start) / arch[field] for seg in segments]
    costs["int_issue"] = [
        (count["int"] + count["branch"]) / arch["int_issue"] for count in per_window
    ]
    costs["fp_issue"] = [count["fp"] / arch["fp_issue"] for count in per_window]
    costs["mem_issue"] = [
        (count["load"] + count["store"]) / arch["mem_issue"] for count in per_window
    ]
    shared, dedicated = arch["loadstore_pipes"], arch["load_pipes"]
    costs["pipes_lower_ipc"] = [
        c["load"] / (shared + dedicated) + c["store"] / shared for c in per_window
    ]
    costs["pipes_upper_ipc"] = [
        max(c["store"] / shared, (c["load"] + c["store"]) / (shared + dedicated))
        for c in per_window
    ]
    if resources_only:
        clocks = [
            max(resource[i] for resource in costs.values())
            for i in range(len(segments))
        ]
        return {
            "window_end": [seg.stop for seg in segments],
            "window_cycles": clocks,
            "analytical_cycles_by_resource_and_window": costs,
            "bound_cycles": sum(clocks),
            "rob_schedule": schedules[arch["rob"]],
            "load_cache_levels": dict(load_levels),
        }
    throughput = {name: ipc(cycles, segments) for name, cycles in costs.items()}

    features = []
    for name in THROUGHPUT_FEATURES:
        # An unconstrained window has no finite IPC bound. Cap its ML encoding
        # at all instructions in one cycle and keep the raw bound null.
        features.extend(
            distribution(
                [
                    value if value is not None else seg.stop - seg.start
                    for value, seg in zip(throughput[name], segments)
                ]
            )
        )
    for kind in ("barrier", "conditional", "direct_unconditional", "indirect"):
        features.extend(
            distribution(
                [
                    sum(
                        (
                            event["barrier"]
                            if kind == "barrier"
                            else event["branch"] == kind
                        )
                        for event in events[seg]
                    )
                    for seg in segments
                ]
            )
        )
    features.append(config["simple_misprediction_rate"])
    features.extend(len(events) / schedules[slots].commit[-1] for slots in ROB_SIZES)
    features.extend(
        distribution([f - s for f, s in zip(schedules[1].finish, schedules[1].issue)])
    )
    for slots in ROB_SIZES:
        schedule = schedules[slots]
        features.extend(
            distribution([s - a for s, a in zip(schedule.issue, schedule.allocate)])
        )
        features.extend(
            distribution([c - f for c, f in zip(schedule.commit, schedule.finish)])
        )
    features.extend(arch[key] for key in PARAMETERS)
    features.extend((config["simple_misprediction_rate"], 1, 0, 1, 0))
    if len(features) != 3873:
        raise RuntimeError("Unexpected Table 3 feature length")
    analytic_cycles = sum(
        max(per_feature[i] for per_feature in costs.values())
        for i in range(len(segments))
    )
    return {
        "instructions": len(events),
        "windows": [seg.stop - seg.start for seg in segments],
        "analytical_cycles_by_resource_and_window": costs,
        "analytical_ipc_by_resource_and_window": throughput,
        "analytical_max_resource_cpi": analytic_cycles / len(events),
        "load_cache_levels": dict(load_levels),
        "cache_writeback_counts": dict(cache.writebacks),
        "fused_input": features,
    }
