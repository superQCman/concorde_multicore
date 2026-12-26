struct TeamOp {
    int pc, fu, lat, occ, region, addr, bytes, flags, begin, deps;
};
struct TeamThread {
    int ctx, core;
    NativeConcorde model;
    std::vector<TeamOp> ops;
    std::vector<int> producers;
    std::vector<Clock> finish;
    size_t at = 0;
    uint64_t macros = 0, h = archive::initial;
    Clock first = -1, last = -1;
    TeamThread(int id, int coreId, int active, const std::string &pkg, const std::string &cfg,
               TeamMemory &mem, SharedCore &shared)
        : ctx(id), core(coreId), model(pkg, cfg, active, mem, coreId, shared) {
        static_assert(sizeof(TeamOp) == 40);
        std::string path = pkg + "/context_" + std::to_string(ctx) + ".ir";
        std::ifstream f(path, std::ios::binary);
        char magic[4];
        uint32_t n = 0, d = 0;
        f.read(magic, 4);
        f.read(reinterpret_cast<char *>(&n), 4);
        f.read(reinterpret_cast<char *>(&d), 4);
        f.seekg(0, std::ios::end);
        if (!f || std::string(magic, 4) != "QIR1" || !n || n > INT32_MAX || d > INT32_MAX ||
            int64_t(f.tellg()) != 12 + 40 * int64_t(n) + 4 * int64_t(d))
            throw std::runtime_error("invalid QIR1 input");
        f.seekg(12);
        ops.resize(n);
        finish.resize(n);
        producers.resize(d);
        f.read(reinterpret_cast<char *>(ops.data()), 40LL * n);
        f.read(reinterpret_cast<char *>(producers.data()), 4LL * d);
        if (!f)
            throw std::runtime_error("truncated QIR");
        if (!(ops.front().flags & 4))
            throw std::runtime_error("first micro-op must start a macro");
    }
    void step() {
        const auto &op = ops.at(at);
        Clock ready = 0;
        if (op.pc < 0 || op.fu < 0 || op.fu >= 10 || op.lat < 0 || op.occ < 0 ||
            op.occ >= IssueTable::span || (at && !(op.flags & 4) && op.pc != ops[at - 1].pc))
            throw std::runtime_error("invalid micro-op");
        if (op.region == 0 && (op.addr < 0 || int64_t(op.addr) + op.bytes > INT32_MAX))
            throw std::runtime_error("invalid address range");
        if (op.begin < 0 || op.deps < 0 || int64_t(op.begin) + op.deps > int64_t(producers.size()))
            throw std::runtime_error("invalid edges");
        for (int i = 0; i < op.deps; ++i) {
            int parent = producers[op.begin + i];
            if (parent < 0 || size_t(parent) >= at)
                throw std::runtime_error("noncausal edge");
            ready = std::max(ready, finish[parent]);
        }
        Form f{};
        f.pc = f.physical = op.pc;
        f.unit = op.fu;
        f.latency = op.lat;
        f.occupancy = op.occ;
        // Bit 6 in QIR1 marks stack writes. It does not name the native No_FU operation.
        f.flags = op.flags & ~64;
        std::vector<archive::Packet> packets;
        if (op.region == 0 && op.bytes > 0)
            packets.push_back(
                {(op.flags & 2) ? 'W' : 'R', uint64_t(op.addr), f.pc, unsigned(op.bytes)});
        else if (op.region != -1 || (op.flags & 3))
            throw std::runtime_error("invalid QIR packet");
        if (f.flags & 4) {
            ++macros;
            h = (h ^ uint64_t(f.physical)) * archive::prime;
        }
        model.workerStep(f, op.flags & 16, packets, ready);
        finish[at] = model.resultEdge();
        if (at + 1 == ops.size() || (ops[at + 1].flags & 4)) {
            if (first < 0)
                first = model.retiredEdge();
            last = model.retiredEdge();
        }
        ++at;
    }
};
// Fail before constructing arrays or entering a reservation loop with no capacity.
void validate(const Config &c) {
    for (auto field :
         {"cores", "contexts", "issueWidth", "commitWidth", "fetchWidth", "renameWidth",
          "cacheLoadPorts", "line", "dram_channels", "ranks_per_channel", "banks_per_rank",
          "devices_per_rank", "device_rowbuffer_size", "dram_interleave_lines", "period",
          "localCtrBits", "max_accesses_per_row", "numROBEntries"})
        if (c[field] == 0)
            throw std::runtime_error(std::string("expected positive ") + field);
    if (c["cores"] > 64 || c["contexts"] > 2)
        throw std::runtime_error("expected at most 64 cores and 1 or 2 contexts per core");
    for (auto field : {"numIQEntries", "SQEntries", "LQEntries"})
        if (c[field] < c["contexts"])
            throw std::runtime_error(std::string("empty partition in ") + field);
    if (c["localCtrBits"] > 8 || c["localPredictorSize"] < c["localCtrBits"] ||
        c["instShiftAmt"] >= 64)
        throw std::runtime_error("invalid branch predictor geometry");
    if (c["dram_channels"] > INT32_MAX / c["ranks_per_channel"] / c["banks_per_rank"])
        throw std::runtime_error("invalid DRAM topology");
    int64_t row = int64_t(c["devices_per_rank"]) * c["device_rowbuffer_size"];
    if (row > INT32_MAX || row % c["line"] != 0)
        throw std::runtime_error("row size must be an integral number of lines");
    for (auto field : {"issueWidth", "cacheLoadPorts"})
        if (c[field] > UINT16_MAX)
            throw std::runtime_error("issue capacity out of range");
    for (int i = 0; i < 10; ++i)
        if (c["fu" + std::to_string(i)] > UINT16_MAX)
            throw std::runtime_error("FU capacity out of range");
}
int main(int argc, char **argv) {
    try {
        const bool stats = argc == 4 && std::string(argv[3]) == "--cache-stats";
        if (argc != 3 && !stats)
            throw std::runtime_error(
                "usage: concorde_team QIR-PACKAGE HARDWARE-CFG [--cache-stats]");
        const uint16_t one = 1;
        if (*reinterpret_cast<const unsigned char *>(&one) != 1)
            throw std::runtime_error("QIR1 requires little-endian host");
        std::string pkg = argv[1], hw = argv[2];
        Config cfg(hw);
        validate(cfg);
        TeamMemory mem(cfg);
        std::ifstream ct(pkg + "/contexts.txt");
        std::vector<int> ids, active(cfg["cores"], 0);
        int id;
        while (ct >> id) {
            if (id < 0 || id >= cfg["cores"] * cfg["contexts"] ||
                std::find(ids.begin(), ids.end(), id) != ids.end())
                throw std::runtime_error("invalid hardware context");
            ids.push_back(id);
            ++active[id / cfg["contexts"]];
        }
        if (!ct.eof() || ids.empty())
            throw std::runtime_error("missing workers");
        std::vector<SharedCore> cores;
        cores.reserve(active.size());
        for (size_t n = 0; n < active.size(); ++n)
            cores.emplace_back(cfg);
        std::vector<std::unique_ptr<TeamThread>> threads;
        using Ticket = std::tuple<Clock, uint64_t, int>;
        std::priority_queue<Ticket, std::vector<Ticket>, std::greater<Ticket>> pending;
        uint64_t serial = 0;
        for (int ctx : ids) {
            int core = ctx / cfg["contexts"];
            threads.emplace_back(
                std::make_unique<TeamThread>(ctx, core, active[core], pkg, hw, mem, cores[core]));
            pending.emplace(0, serial++, int(threads.size() - 1));
        }
        while (!pending.empty()) {
            auto [when, order, k] = pending.top();
            pending.pop();
            auto &worker = *threads[k];
            worker.step();
            if (worker.at < worker.ops.size())
                pending.emplace(worker.model.fetchEdge(), serial++, k);
        }
        std::cout << "ctx,first,last,uops,macros,physical_hash,memory_requests,invalidations,"
                     "remote,dram_misses,merged_reads\n";
        for (auto &p : threads)
            std::cout << p->ctx << ',' << p->first << ',' << p->last << ',' << p->ops.size() << ','
                      << p->macros << ',' << p->h << ',' << mem.requests << ',' << mem.invalidations
                      << ',' << mem.remote << ',' << mem.misses << ',' << mem.mergedReads << '\n';
        if (stats)
            mem.report(std::cerr);
        return 0;
    } catch (const std::exception &e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
