// Shared configuration and set-associative LRU tags.
#pragma once
#include <algorithm>
#include <cstdint>
#include <fstream>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace ordered_cpu {
struct Config {
    std::map<std::string, int> p;
    explicit Config(const std::string &file) {
        std::ifstream in(file);
        std::string key;
        int value;
        if (!in)
            throw std::runtime_error("cannot read " + file);
        while (in >> key) {
            if (!(in >> value) || value < 0 || !p.emplace(key, value).second)
                throw std::runtime_error("invalid or duplicate field " + key + " in " + file);
        }
        if (p.empty())
            throw std::runtime_error("empty target configuration");
    }
    int operator[](const std::string &key) const {
        auto it = p.find(key);
        if (it == p.end())
            throw std::runtime_error("missing configuration field " + key);
        return it->second;
    }
};

struct SetTags {
    struct Tag {
        int line = -1;
        uint64_t order = 0;
    };
    int sets, ways;
    std::vector<Tag> data;
    uint64_t stamp = 0;
    SetTags(int bytes, int line, int ways_) : sets(0), ways(ways_) {
        const int64_t set_bytes = int64_t(line) * ways;
        if (line <= 0 || ways <= 0 || bytes <= 0 || bytes % set_bytes)
            throw std::runtime_error("invalid cache geometry");
        sets = bytes / set_bytes;
        data.resize(sets * ways);
    }
    bool touch(int line) {
        auto *set = &data[(line % sets) * ways];
        for (int i = 0; i < ways; i++)
            if (set[i].line == line) {
                set[i].order = ++stamp;
                return true;
            }
        return false;
    }
    int put(int line) {
        if (touch(line))
            return -1;
        auto *set = &data[(line % sets) * ways];
        int old = 0;
        for (int i = 1; i < ways; i++)
            if (set[i].order < set[old].order)
                old = i;
        int evicted = set[old].line;
        set[old] = {line, ++stamp};
        return evicted;
    }
    void remove(int line) {
        auto *set = &data[(line % sets) * ways];
        for (int i = 0; i < ways; i++)
            if (set[i].line == line) {
                set[i] = {};
                return;
            }
    }
};
} // namespace ordered_cpu
