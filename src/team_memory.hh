// Lazy, per-request shared coherence and DRAM service. All durations are target cycles.
#include "ddr_edges.hh"
// Per path, count line probes, not CPU instructions. Permission misses
// hit an L1 tag but still visit the directory. Writebacks are separate.
struct PathStats {
    uint64_t probes = 0, l1TagMiss = 0, permission = 0, l2Miss = 0, merged = 0, owner = 0,
             upgrades = 0, evictions = 0, writebacks = 0;
};

struct TeamMemory {
    std::array<PathStats, 3> paths{};
    void report(std::ostream &out) const {
        out << "path,probes,l1_tag_misses,permission_misses,l2_probes,l2_misses,merged_reads,"
               "remote,upgrades,l2_evictions,dirty_writebacks\n";
        const char *names[] = {"ifetch", "load", "store"};
        for (size_t i = 0; i < paths.size(); ++i) {
            const auto &v = paths[i];
            out << names[i] << ',' << v.probes << ',' << v.l1TagMiss << ',' << v.permission << ','
                << v.l1TagMiss + v.permission << ',' << v.l2Miss << ',' << v.merged << ','
                << v.owner << ',' << v.upgrades << ',' << v.evictions << ',' << v.writebacks
                << '\n';
        }
    }
    struct Line {
        uint64_t sharers = 0;
        int owner = -1;
        Clock ready = 0, readStart = -1;
        bool dirty = false;
    };
    const Config &c;
    SetTags l2;
    std::vector<SetTags> iTags, dTags;
    std::unordered_map<int, Line> state;
    DdrEdges dram;
    uint64_t requests = 0, invalidations = 0, remote = 0, misses = 0, mergedReads = 0;
    explicit TeamMemory(const Config &cfg)
        : c(cfg), l2(c["l2_bytes"], c["line"], c["l2_ways"]), dram(cfg) {
        for (int n = 0; n < c["cores"]; ++n) {
            iTags.emplace_back(c["l1i_bytes"], c["line"], c["l1_ways"]);
            dTags.emplace_back(c["l1d_bytes"], c["line"], c["l1_ways"]);
        }
    }
    Clock access(int core, int line, bool code, bool write, Clock t) {
        ++requests;
        const int path = code ? 0 : (write ? 2 : 1);
        auto &stats = paths[path];
        ++stats.probes;
        const uint64_t self = uint64_t(1) << core;
        auto &entry = state[line];
        auto &tags = code ? iTags[core] : dTags[core];
        const bool here = tags.touch(line), others = entry.sharers & ~self;
        if (here && (!write || (!others && entry.owner == core)))
            return std::max(t + c["local"], entry.ready) + 1;
        if (here)
            ++stats.permission;
        else
            ++stats.l1TagMiss;
        Clock start = std::max(t, entry.ready);
        // L2 collects GETS/GET_INSTR issued while its read is pending. Only requests
        // arriving between the original GETS and the directory reply may share it.
        const Clock atL2 = t + c["local"] + c["l1_request_latency"] + c["network_leg"];
        const Clock l2Data = entry.ready - c["to_l1_latency"] - c["network_leg"];
        const bool merged =
            !write && !here && entry.readStart >= 0 && atL2 >= entry.readStart && atL2 < l2Data;
        Clock end;
        if (merged) {
            if (!l2.touch(line))
                throw std::runtime_error("inflight read without allocated L2 line");
            ++stats.merged;
            ++mergedReads;
            end = entry.ready;
        } else if (!l2.touch(line)) {
            ++stats.l2Miss;
            ++misses;
            entry.readStart = write ? -1 : atL2;
            end = dram.request(line, false, t + c["dir_out"]) + c["dir_in"];
            int victim = l2.put(line);
            if (victim >= 0) {
                ++stats.evictions;
                if (state.at(victim).dirty) {
                    ++stats.writebacks;
                    dram.request(victim, true, t + c["dir_out"]);
                }
                for (size_t k = 0; k < dTags.size(); ++k) {
                    dTags[k].remove(victim);
                    iTags[k].remove(victim);
                }
                state.erase(victim);
            }
        } else if (entry.owner >= 0 && entry.owner != core) {
            ++stats.owner;
            ++remote;
            end = start + c["remote"];
        } else if (write && others) {
            ++stats.upgrades;
            end = start + c["upgrade"];
        } else
            end = start + c["l2"];
        if (write) {
            entry.readStart = -1;
            for (int k = 0; k < int(dTags.size()); ++k)
                if (k != core && (entry.sharers & (uint64_t(1) << k))) {
                    dTags[k].remove(line);
                    iTags[k].remove(line);
                    ++invalidations;
                }
            entry.owner = core;
            entry.sharers = self;
            entry.dirty = true;
        } else {
            if (others || (entry.owner >= 0 && entry.owner != core))
                entry.owner = -1;
            else if (!code)
                entry.owner = core;
            entry.sharers |= self;
        }
        int evicted = tags.put(line);
        if (evicted >= 0) {
            // A clean private victim may remain on the directory's conservative sharer list.
            if (state.at(evicted).owner == core)
                state.at(evicted).owner = -1;
        }
        entry.ready = end;
        return end + 1;
    }
};
struct TeamPort {
    TeamMemory &mem;
    int core, bytes;
    Clock visit(int line, bool insn, Clock t) { return mem.access(core, line, insn, false, t); }
    Clock request(uint64_t address, unsigned len, bool insn, Clock t, bool write = false) {
        Clock ready = t;
        for (uint64_t l = address / bytes; l <= (address + len - 1) / bytes; ++l)
            ready = std::max(ready, mem.access(core, int(l), insn, write, t));
        return ready;
    }
};
struct SharedCore {
    IssueTable issue;
    std::map<Clock, unsigned> committed;
    int width;
    explicit SharedCore(const Config &c) : width(c["commitWidth"]) {
        for (int n = 0; n < 10; ++n)
            issue.cap[n] = c["fu" + std::to_string(n)];
        issue.cap[10] = c["issueWidth"];
        issue.cap[11] = c["cacheLoadPorts"];
    }
    Clock retire(Clock t) {
        while (committed[t] >= unsigned(width))
            ++t;
        ++committed[t];
        return t;
    }
};
