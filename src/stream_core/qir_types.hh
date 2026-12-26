#pragma once
#include <cstdint>

namespace archive {
constexpr uint64_t initial = 14695981039346656037ull;
constexpr uint64_t prime = 1099511628211ull;

// QIR1 carries producer indices instead of architectural register numbers.
struct Form {
    uint64_t pc;
    int physical, unit, latency, occupancy, flags;
};

struct Packet {
    int type;
    uint64_t address, pc;
    uint32_t bytes;
};
} // namespace archive
