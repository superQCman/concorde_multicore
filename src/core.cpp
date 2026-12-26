// Resource-coupled Concorde micro-op model. Threads share a per-core issue and
// retirement calendar and a single memory system. No per-cycle polling loop.
#include "stream_core/qir_types.hh"
#include <functional>
#include <memory>
#include <sstream>
#include <tuple>
#include "stream_core/ordered_memory.hh"
#include <array>
#include <deque>
#include <iostream>
#include <map>
#include <queue>
#include <unordered_map>

using ordered_cpu::Config;
using ordered_cpu::SetTags;
using Clock = int64_t;
using archive::Form;
struct Stage {
    int width;
    Clock edge = 0;
    int used = 0;
    explicit Stage(int width) : width(width) {
        if (width < 1)
            throw std::runtime_error("zero stage width");
    }
    Clock take(Clock earliest) {
        if (earliest > edge) {
            edge = earliest;
            used = 0;
        }
        if (used == width) {
            ++edge;
            used = 0;
        }
        ++used;
        return edge;
    }
    void stopGroup() { used = width; }
};

// Admit a new operation when the oldest of the capacity outstanding slots is
// available. ROB / LQ / SQ credits retire in program order on this target.
struct Credits {
    std::vector<Clock> releases;
    size_t oldest = 0;
    explicit Credits(int capacity) : releases(capacity) {
        if (capacity < 1)
            throw std::runtime_error("zero credit capacity");
    }
    Clock ready() const { return releases[oldest]; }
    void use(Clock release) {
        releases[oldest] = release;
        if (++oldest == releases.size())
            oldest = 0;
    }
};

struct Slot {
    Clock edge = -1;
    std::array<unsigned short, 12> used{};
};
// Reserve issue width and initiation intervals in parallel. A younger operation
// can occupy an earlier empty issue slot even if its older neighbour waits.
struct IssueTable {
    std::array<int, 12> cap{};
    static constexpr int span = 16384;
    std::vector<Slot> slots = std::vector<Slot>(span);
    Slot &at(Clock t) {
        auto &s = slots[t % span];
        if (s.edge != t) {
            if (s.edge > t)
                throw std::runtime_error("issue calendar horizon exceeded");
            s.edge = t;
            s.used.fill(0);
        }
        return s;
    }
    Clock reserve(Clock earliest, int unit, int occupancy, bool noFu, bool load) {
        if (!noFu && !cap.at(unit))
            throw std::runtime_error("unsupported FU");
        Clock t = earliest;
        for (;; ++t) {
            auto &s = at(t);
            if (s.used[10] >= cap[10] || (load && s.used[11] >= cap[11]))
                continue;
            bool free = true;
            if (!noFu)
                for (int j = 0; j < occupancy; ++j) {
                    if (at(t + j).used[unit] >= cap[unit]) {
                        free = false;
                        break;
                    }
                }
            if (!free)
                continue;
            ++at(t).used[10];
            if (load)
                ++at(t).used[11];
            if (!noFu)
                for (int j = 0; j < occupancy; ++j)
                    ++at(t + j).used[unit];
            return t;
        }
    }
};

#include "team_memory.hh"

struct StaticOp {
    int bytes = 0, kind = 0, direct = -1;
};
struct Branch {
    bool valid = false, taken = false, conditional = false;
    int predicted = -1;
    int direct = -1;
    uint64_t virtualPC = 0;
    Clock issue = 0, fetch = 0;
};
struct Training {
    Clock due;
    size_t idx;
    bool taken;
};
struct Target {
    uint64_t tag = UINT64_MAX;
    int destination = -1;
};
struct Store {
    int address;
    unsigned bytes;
    Clock executed, visible;
};
class NativeConcorde {
    const Config cfg, front;
    Clock operandReady = 0, finished = 0;
    SharedCore &shared;

    std::unordered_map<int, StaticOp> byPc;
    TeamPort cache;
    Credits rob, loads, stores;
    Stage fetch, rename;

    std::vector<unsigned char> dir;
    std::vector<Target> btb;
    std::deque<Training> training;
    std::deque<int> ras;
    Branch branch;
    std::deque<Store> memoryWrites;
    using MinHeap = std::priority_queue<Clock, std::vector<Clock>, std::greater<Clock>>;
    MinHeap iq;
    int iqCapacity, width, shift, bits, btbShift, rasDepth, fetchDepth, renameDelay, issueDelay,
        retireDelay;
    int robFeed, credit, storeSend, branchRepair, decodeRedirect, fetchSlots, forwardDelay,
        commitFetch;
    bool tso;
    Clock gate = 0, lastRetire = 0, storeTail = 0, readBarrier = 0, writeBarrier = 0;
    int fetchLine = -1;
    void resolve(int destination) {
        if (!branch.valid)
            return;

        int actual = branch.taken ? destination : -1;
        if (branch.predicted != actual) {
            // Decode can compute a direct target. A conditional predicted not-taken
            // must still wait for its direction operand at Execute.
            if ((!branch.conditional || branch.predicted >= 0) && branch.taken &&
                branch.direct == actual) {
                gate = std::max(gate, branch.fetch + decodeRedirect);
            } else
                gate = std::max(gate, branch.issue + branchRepair);
            fetch.stopGroup();
        }
        if (branch.taken) {
            btb[(branch.virtualPC >> btbShift) % btb.size()] = {branch.virtualPC, actual};
        }
        branch.valid = false;
    }
    void visit(const Form &f, bool taken, const std::vector<archive::Packet> &packets) {
        resolve(f.physical);
        if (!byPc.count(f.physical))
            throw std::runtime_error("no instruction layout for PC " + std::to_string(f.physical));
        const auto &form = byPc.at(f.physical);
        if (packets.empty() && (f.flags & 3) && !(f.flags & 4096))
            throw std::runtime_error("missing physical memory event");
        for (const auto &p : packets) {
            if (p.pc != f.pc ||
                !((p.type == 'R' && (f.flags & 3) == 1) || (p.type == 'W' && (f.flags & 3) == 2)))
                throw std::runtime_error("unsupported physical memory event");
        }
        Clock fetchTime = fetch.take(gate);
        if (f.flags & 4) {
            int begin = f.physical / cache.bytes, end = (f.physical + form.bytes - 1) / cache.bytes;
            for (int line = begin; line <= end; ++line)
                if (line != fetchLine) {
                    Clock reply = cache.visit(line, true, fetchTime);
                    fetchTime = reply;
                    fetchLine = line;
                }
            if (fetchTime > fetch.edge) {
                fetch.edge = fetchTime;
                fetch.used = 1;
            }
        }
        while (!training.empty() && training.front().due <= fetchTime) {
            const auto t = training.front();
            training.pop_front();
            auto &counter = dir[t.idx];
            counter = std::clamp(int(counter) + (t.taken ? 1 : -1), 0, (1 << bits) - 1);
        }
        bool load = f.flags & 1, store = f.flags & 2;
        Clock allocate = std::max({fetchTime + fetchDepth, rob.ready(), rename.edge});
        if (load)
            allocate = std::max(allocate, loads.ready());
        if (store) {
            allocate = std::max(allocate, stores.ready());
        }
        if (f.flags & 256)
            allocate = std::max(allocate, lastRetire + robFeed);
        while (!iq.empty() && iq.top() <= allocate)
            iq.pop();
        if (int(iq.size()) >= iqCapacity) {
            allocate = std::max(allocate, iq.top());
            iq.pop();
        }
        allocate = rename.take(allocate);
        // A finite frontend can run ahead of rename only by the available
        // fetch/decode queue. This is an admission edge, not a clock loop.
        gate = std::max(gate, allocate - fetchDepth - fetchSlots / width);
        Clock ready = std::max(allocate + renameDelay, operandReady);
        if (load)
            ready = std::max(ready, readBarrier);
        if (store)
            ready = std::max(ready, writeBarrier);
        if (f.flags & (128 | 1024 | 2048))
            ready = std::max({ready, lastRetire + storeSend, storeTail});
        bool forwarded = false;
        // Same-thread, fully covered write forwarding. Only outstanding stores
        // can forward. Younger reads may use gaps in the issue calendar.
        while (!memoryWrites.empty() && memoryWrites.front().visible <= allocate)
            memoryWrites.pop_front();
        if (load)
            for (auto &p : packets)
                if (p.type == 'R') {
                    for (auto it = memoryWrites.rbegin(); it != memoryWrites.rend(); ++it) {
                        if (it->visible <= ready || it->address + it->bytes <= p.address ||
                            p.address + p.bytes <= unsigned(it->address))
                            continue;
                        bool covered = unsigned(it->address) <= p.address &&
                                       it->address + it->bytes >= p.address + p.bytes;
                        ready = std::max(ready, covered ? it->executed : it->visible);
                        forwarded = covered;
                        break;
                    }
                }
        Clock start =
            shared.issue.reserve(ready, f.unit, std::max(1, f.occupancy), f.flags & 64, load);
        Clock finish = start + issueDelay + std::max(1, f.latency) - 1;
        if (load) {
            if (forwarded) {
                finish = start + issueDelay + forwardDelay;
            } else
                for (auto &p : packets)
                    if (p.type == 'R')
                        finish = std::max(
                            finish, cache.request(p.address, p.bytes, false, start + issueDelay));
        }
        finished = finish;
        Clock retired = shared.retire(std::max(lastRetire, finish + retireDelay));
        lastRetire = retired;
        rob.use(retired + robFeed);
        iq.push((load || store ? finish : start) + credit);
        if (load)
            loads.use(retired + storeSend + credit);
        if (store && packets.empty()) {
            stores.use(retired + storeSend + 1 + credit);
        } else if (store) {
            Clock launch = std::max(retired + storeSend + 1, tso ? storeTail : Clock(0));
            Clock visible = launch;
            for (auto &p : packets)
                if (p.type == 'W') {
                    visible =
                        std::max(visible, cache.request(p.address, p.bytes, false, launch, true));
                    memoryWrites.push_back({int(p.address), p.bytes, start + issueDelay, visible});
                }
            storeTail = visible;
            stores.use(visible + credit);
        }
        if (f.flags & 1024)
            readBarrier = finish;
        if (f.flags & 2048)
            writeBarrier = finish;
        if (f.flags & 512)
            gate = std::max(gate, retired + robFeed - fetchDepth);
        if (f.flags & 8) {
            bool cond = f.flags & 32;
            auto idx = (f.pc >> shift) % dir.size();
            const auto &target = btb[(f.pc >> btbShift) % btb.size()];
            bool direction = !cond || dir[idx] >= (1 << (bits - 1));
            int prediction = direction && target.tag == f.pc ? target.destination : -1;
            if (form.kind == 4 && !ras.empty()) {
                prediction = ras.back();
                ras.pop_back();
            }
            if (form.kind == 3) {
                if (int(ras.size()) == rasDepth)
                    ras.pop_front();
                ras.push_back(f.physical + form.bytes);
            }
            branch = {true, taken, cond, prediction, form.direct, f.pc, start, fetchTime};
            if (prediction >= 0)
                fetch.stopGroup();
            if (cond)
                training.push_back({retired + commitFetch, idx, taken});
        }
    }

  public:
    NativeConcorde(const std::string &pkg, const std::string &config, int active, TeamMemory &mem,
                   int core, SharedCore &sc)
        : cfg(config), front(pkg + "/frontend.cfg"), shared(sc), cache{mem, core, cfg["line"]},
          rob(cfg["numROBEntries"] / active), loads(cfg["LQEntries"] / cfg["contexts"]),
          stores(cfg["SQEntries"] / cfg["contexts"]),
          fetch(std::max(1, cfg["fetchWidth"] / active)),
          rename(std::max(1, cfg["renameWidth"] / active)),
          dir(cfg["localPredictorSize"] / cfg["localCtrBits"]), btb(front["num_entries"]),
          iqCapacity(cfg["numIQEntries"] / cfg["contexts"]), width(cfg["fetchWidth"]),
          shift(cfg["instShiftAmt"]), bits(cfg["localCtrBits"]), btbShift(front["set_shift"]),
          rasDepth(front["RASDepth"]),
          fetchDepth(cfg["fetchToDecodeDelay"] + cfg["decodeToRenameDelay"]),
          renameDelay(cfg["renameToIEWDelay"]), issueDelay(cfg["issueToExecuteDelay"]),
          retireDelay(cfg["iewToCommitDelay"]), robFeed(cfg["commitToRenameDelay"]),
          credit(cfg["iewToRenameDelay"]), storeSend(cfg["commitToIEWDelay"]),
          branchRepair(issueDelay + cfg["iewToCommitDelay"] + cfg["commitToFetchDelay"] + 1),
          decodeRedirect(cfg["fetchToDecodeDelay"] + front["decodeToFetchDelay"] + 1),
          fetchSlots(cfg["fetchQueueSize"]), forwardDelay(cfg["forwarded_writeback_edges"]),
          commitFetch(cfg["commitToFetchDelay"]), tso(cfg["needsTSO"]) {
        if (btb.empty() || rasDepth <= 0 || btbShift >= 64)
            throw std::runtime_error("invalid BTB or RAS geometry");
        std::ifstream layout(pkg + "/instruction_layout.txt");
        std::string line;
        while (std::getline(layout, line)) {
            if (line.find_first_not_of(" \t\r") == std::string::npos)
                continue;
            std::istringstream row(line);
            int pc, length, kind, field, micro;
            if (!(row >> pc >> length >> kind >> field >> micro) || pc < 0 || length < 1 ||
                pc > INT32_MAX - length)
                throw std::runtime_error("invalid instruction layout");
            byPc[pc] = {length, kind, -1};
        }
        if (!layout.eof() || byPc.empty())
            throw std::runtime_error("missing instruction layout");
        std::ifstream targets(pkg + "/direct_targets.checked");
        int pc, dst;
        while (targets >> pc) {
            if (!(targets >> dst) || !byPc.count(pc))
                throw std::runtime_error("invalid static branch targets");
            byPc.at(pc).direct = dst;
        }
        if (!targets.eof())
            throw std::runtime_error("missing or invalid static branch targets");
    }
    void workerStep(const Form &f, bool taken, const std::vector<archive::Packet> &packets,
                    Clock ready) {
        operandReady = ready;
        visit(f, taken, packets);
    }
    Clock resultEdge() const { return finished; }
    Clock retiredEdge() const { return lastRetire; }
    Clock fetchEdge() const { return std::max(gate, fetch.edge); }
};

#include "qir_team_main.hh"
