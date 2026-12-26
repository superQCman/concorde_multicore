// Per bank, rank and channel command constraints. The unit of each edge is a gem5 tick.
// Online program-order issue uses prior requests only. An unobserved future row hit
// cannot influence the current command.
#pragma once
class DdrEdges {
    struct Bank {
        int row = -1, accesses = 0;
        Clock pre = 0, act = 0;
    };
    struct Rank {
        std::array<Clock, 4> acts{};
        unsigned issued = 0;
        Clock next = 0;
    };
    struct Channel {
        Clock nextColumn = 0;
        int rank = -1;
        bool write = false;
    };
    std::vector<Bank> banks;
    std::vector<Rank> ranks;
    std::vector<Channel> channels;
    const int nRanks, nBanks, interleave, burstsPerRow, period, limit, cl, cwl, rcd, rp, ras, rtp,
        wr, burst, rrd, faw, cs, wtr, rtw, front, back;

  public:
    explicit DdrEdges(const Config &p)
        : banks(p["dram_channels"] * p["ranks_per_channel"] * p["banks_per_rank"]),
          ranks(p["dram_channels"] * p["ranks_per_channel"]), channels(p["dram_channels"]),
          nRanks(p["ranks_per_channel"]), nBanks(p["banks_per_rank"]),
          interleave(p["dram_interleave_lines"]),
          burstsPerRow(p["devices_per_rank"] * p["device_rowbuffer_size"] / p["line"]),
          period(p["period"]), limit(p["max_accesses_per_row"]), cl(p["tCL"]), cwl(p["tCWL"]),
          rcd(p["tRCD"]), rp(p["tRP"]), ras(p["tRAS"]), rtp(p["tRTP"]), wr(p["tWR"]),
          burst(p["tBURST"]), rrd(p["tRRD"]), faw(p["tXAW"]), cs(p["tCS"]), wtr(p["tWTR"]),
          rtw(p["tRTW"]), front(p["static_frontend_latency"]), back(p["static_backend_latency"]) {}
    Clock request(int line, bool write, Clock arrival) {
        int ch = line / interleave % channels.size();
        int local = (line / interleave / channels.size()) * interleave + line % interleave;
        int stripe = local / burstsPerRow, bankId = stripe % nBanks,
            rankId = stripe / nBanks % nRanks, row = stripe / nBanks / nRanks;
        auto &rank = ranks[ch * nRanks + rankId];
        auto &bank = banks[(ch * nRanks + rankId) * nBanks + bankId];
        auto &bus = channels[ch];
        Clock t = arrival * period + front;
        if (bank.row != row) {
            if (bank.row >= 0)
                bank.act = std::max(bank.act, bank.pre + rp);
            Clock act = std::max({t, bank.act, rank.next});
            if (rank.issued >= rank.acts.size())
                act = std::max(act, rank.acts[rank.issued % rank.acts.size()] + faw);
            rank.acts[rank.issued++ % rank.acts.size()] = act;
            rank.next = act + rrd;
            bank.pre = act + ras;
            bank.row = row;
            bank.accesses = 0;
            t = act + rcd;
        }
        Clock turnaround = 0;
        if (bus.rank >= 0) {
            if (bus.rank != rankId)
                turnaround = cs;
            else if (write != bus.write)
                turnaround = write ? rtw : cwl + wtr;
        }
        Clock col = std::max(t, bus.nextColumn + turnaround);
        bus.nextColumn = col + burst;
        bus.rank = rankId;
        bus.write = write;
        bank.pre = std::max(bank.pre, col + (write ? cwl + burst + wr : rtp));
        if (++bank.accesses == limit) {
            bank.row = -1;
            bank.act = bank.pre + rp;
        }
        return (col + (write ? cwl : cl) + burst + back + period - 1) / period;
    }
};
