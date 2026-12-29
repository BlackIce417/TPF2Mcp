#include "pch.h"
#include "native_telemetry.h"
#include "engine_barrier.h"
#include "../ticketing/bplus_ledger.h"
#include <optional>
#include <atomic>
#include "../../shared/native_telemetry_bridge.h"
#include "../../shared/train_telemetry_protocol.h"
#include <algorithm>
#include <array>
#include <charconv>
#include <cmath>
#include <cstring>
#include <ctime>
#include <limits>
#include <string>
#include <unordered_map>
#include <vector>

namespace native_telemetry {
namespace {
using namespace tpf2::loader::telemetry;
constexpr float unknown = std::numeric_limits<float>::quiet_NaN();
struct Vector { uintptr_t begin, end, capacity; };
struct PathEdge { uint32_t entity; int32_t index; uint8_t direction, pad[3]; };
struct Bounds { Vec3f min, max; };
static_assert(sizeof(Vector) == 24 && sizeof(PathEdge) == 12 && sizeof(Bounds) == 24);
template<class T> T load(const void* p, size_t offset = 0) {
    T value{}; std::memcpy(&value, static_cast<const char*>(p) + offset, sizeof(T)); return value;
}
template<class T> void store(void* p, size_t offset, const T& value) {
    std::memcpy(static_cast<char*>(p) + offset, &value, sizeof(T));
}
inline int64_t qpc_now() noexcept { LARGE_INTEGER v{}; QueryPerformanceCounter(&v); return v.QuadPart; }
struct PerfBreakdown {
    int64_t memory_validation_ticks{};
    uint32_t virtual_query_count{};
    uint32_t memory_cache_hits{};
    uint32_t memory_cache_misses{};
    int64_t vehicle_collection_ticks{};
    int64_t cargo_capacity_ticks{};
    int64_t cargo_count_ticks{};
    int64_t geometry_ticks{};
    int64_t route_window_ticks{};
    int64_t binary_build_ticks{};
    int64_t json_serialization_ticks{};
    int64_t shared_memory_publish_ticks{};
};
// Per-callback region cache (strictly single-frame; never retained across updates).
struct Memory {
    struct Region { uintptr_t start, end; };
    std::vector<Region> regions;
    PerfBreakdown* perf{};
    bool time_checks{true};
    bool readable(const void* p, size_t size) {
        const int64_t t0 = perf && time_checks ? qpc_now() : 0;
        uintptr_t pos = reinterpret_cast<uintptr_t>(p), end = pos + size;
        if (!pos || !size || end < pos) { if (t0) perf->memory_validation_ticks += qpc_now() - t0; return false; }
        while (pos < end) {
            auto it = std::upper_bound(regions.begin(), regions.end(), pos,
                [](uintptr_t addr, const Region& r) { return addr < r.start; });
            if (it != regions.begin()) {
                auto prev = std::prev(it);
                if (prev->start <= pos && pos < prev->end) {
                    if (perf) ++perf->memory_cache_hits;
                    pos = prev->end;
                    continue;
                }
            }
            if (perf) { ++perf->memory_cache_misses; ++perf->virtual_query_count; }
            MEMORY_BASIC_INFORMATION m{};
            if (!VirtualQuery(reinterpret_cast<void*>(pos), &m, sizeof(m)) || m.State != MEM_COMMIT ||
                (m.Protect & (PAGE_GUARD | PAGE_NOACCESS))) {
                if (t0) perf->memory_validation_ticks += qpc_now() - t0;
                return false;
            }
            Region region{reinterpret_cast<uintptr_t>(m.BaseAddress), reinterpret_cast<uintptr_t>(m.BaseAddress) + m.RegionSize};
            if (region.end <= pos) { if (t0) perf->memory_validation_ticks += qpc_now() - t0; return false; }
            auto ins = regions.insert(it, region);
            if (ins != regions.begin() && std::prev(ins)->end >= ins->start) {
                auto prev = std::prev(ins);
                if (ins->end > prev->end) prev->end = ins->end;
                ins = regions.erase(ins);
                ins = std::prev(ins);
            }
            auto next = std::next(ins);
            if (next != regions.end() && ins->end >= next->start) {
                if (next->end > ins->end) ins->end = next->end;
                regions.erase(next);
            }
            pos = region.end;
        }
        if (t0) perf->memory_validation_ticks += qpc_now() - t0;
        return true;
    }
    size_t vector_size(Vector v, size_t stride, size_t maximum) {
        if (!stride || v.end < v.begin || v.capacity < v.end || (v.end - v.begin) % stride) throw "INVALID_VECTOR";
        size_t n = (v.end - v.begin) / stride;
        if (n > maximum || (n && !readable(reinterpret_cast<void*>(v.begin), n * stride))) throw "INVALID_VECTOR";
        return n;
    }
    void* component(void* engine, uint32_t entity, int type, size_t stride) {
        if (type < 0 || type > 4096 || !readable(engine, 184)) return nullptr;
        auto entities = load<uintptr_t>(engine, 160), entities_end = load<uintptr_t>(engine, 168);
        if (entities_end < entities || (entities_end - entities) % 24 || entity >= (entities_end - entities) / 24) return nullptr;
        void* entry = reinterpret_cast<void*>(entities + 24ULL * entity);
        if (!readable(entry, 24)) return nullptr;
        Vector list{load<uintptr_t>(entry), load<uintptr_t>(entry, 8), load<uintptr_t>(entry, 8)};
        size_t n = vector_size(list, 8, 8192);
        int index = -1;
        for (size_t i = 0; i < n; ++i) {
            auto p = reinterpret_cast<void*>(list.begin + i * 8);
            if (load<int>(p) == type) { index = load<int>(p, 4); break; }
        }
        if (index < 0) return nullptr;
        auto pools = load<uintptr_t>(engine, 136), end = load<uintptr_t>(engine, 144);
        if (end < pools || static_cast<size_t>(type) >= (end - pools) / 8 || !readable(reinterpret_cast<void*>(pools + 8ULL * type), 8)) return nullptr;
        void* pool = load<void*>(reinterpret_cast<void*>(pools + 8ULL * type));
        if (!readable(pool, 144)) return nullptr;
        uintptr_t address{};
        if (index < 0x40000000) {
            auto begin = load<uintptr_t>(pool, 104), finish = load<uintptr_t>(pool, 112);
            if (finish < begin || static_cast<size_t>(index) >= (finish - begin) / stride) return nullptr;
            address = begin + stride * index;
        } else {
            unsigned slot = index - 0x40000000;
            auto begin = load<uintptr_t>(pool, 128), finish = load<uintptr_t>(pool, 136);
            if (finish < begin || slot / 32 >= (finish - begin) / 16 || !readable(reinterpret_cast<void*>(begin + 16ULL * (slot / 32)), 8)) return nullptr;
            address = load<uintptr_t>(reinterpret_cast<void*>(begin + 16ULL * (slot / 32))) + stride * (slot % 32);
        }
        return readable(reinterpret_cast<void*>(address), stride) ? reinterpret_cast<void*>(address) : nullptr;
    }
};
struct Json {
    std::string text;
    Json& raw(const char* s) { text += s; return *this; }
    Json& integer(int64_t n) { char b[32]; auto r = std::to_chars(b, b + sizeof(b), n); text.append(b, r.ptr); return *this; }
    Json& sequence_number(uint64_t n) { char b[32]; auto r = std::to_chars(b, b + sizeof(b), n); text.append(b, r.ptr); return *this; }
    Json& number(double n) {
        if (!std::isfinite(n)) return raw("null");
        char b[64]; auto r = std::to_chars(b, b + sizeof(b), n); text.append(b, r.ptr); return *this;
    }
    Json& boolean(bool value) { return raw(value ? "true" : "false"); }
    Json& string(const char* value) {
        raw("\"");
        for (const unsigned char* p = reinterpret_cast<const unsigned char*>(value); *p; ++p) {
            if (*p == '"' || *p == '\\') { text += '\\'; text += char(*p); }
            else if (*p < 32) { char b[7]; sprintf_s(b, "\\u%04x", *p); text += b; }
            else text += char(*p);
        }
        return raw("\"");
    }
    Json& vec(Vec3f v) { return raw("{\"x\":").number(v.x).raw(",\"y\":").number(v.y).raw(",\"z\":").number(v.z).raw("}"); }
};
using ContextFn = int (*)(Tpf2NativeTelemetryContext*);
using SeedFn = size_t (*)(uint64_t, char*, size_t, uint64_t*);
using PublishFn = int (*)(uint64_t, const char*, const char*, size_t);
using RequestFn = void (*)(uint64_t);
using TrainPublishFn = decltype(&tpf2_loader_native_train_publish);
TrainPublishFn publish_train{};
ContextFn get_context{}; SeedFn get_seed{}; PublishFn publish{}; RequestFn request{};
uint64_t epoch{}, revision{}, sequence{};
std::vector<char> seed, scratch(16 * 1024 * 1024);
std::unordered_map<uint32_t, float> track_limits;
std::unordered_map<uint32_t, float> cargo_weights;
float passenger_unit_weight = unknown;
struct Motion { float speed; uint64_t time_us; };
std::unordered_map<uint32_t, Motion> motion;
struct Quality {
    uint32_t unverified_passenger_trains{}, missing_seat_entities{};
    uint32_t first_vehicle{}, first_expected{}, first_assigned{};
} quality;
PerfBreakdown last_perf;
bool faulted{};
SRWLOCK sample_lock = SRWLOCK_INIT;
std::atomic<TicketingSnapshotSink> g_ticketing_sink{nullptr};

tpf2::ticketing::TrainState classify_train_state(
    int raw_state, bool user_stopped, bool no_path,
    bool has_path, bool approaching_station,
    uint8_t doors_open_byte, float time_until_close_doors) noexcept
{
    if (user_stopped || no_path) return tpf2::ticketing::TrainState::Stopped;
    if (raw_state == 0 || raw_state == 3) return tpf2::ticketing::TrainState::Depot;
    if (raw_state == 1) {
        return (has_path && approaching_station)
            ? tpf2::ticketing::TrainState::Approaching
            : tpf2::ticketing::TrainState::EnRoute;
    }
    if (raw_state != 2) return tpf2::ticketing::TrainState::Unknown;
    if (doors_open_byte == 0) return tpf2::ticketing::TrainState::Closed;
    if (doors_open_byte == 1 && std::isfinite(time_until_close_doors) && time_until_close_doors >= 0.0f) {
        return tpf2::ticketing::TrainState::Boarding;
    }
    return tpf2::ticketing::TrainState::DoorsUnverified;
}

bool bind() {
    if (get_context) return true;
    auto module = GetModuleHandleW(L"tpf2_loader.dll");
    if (!module) return false;
    auto a = reinterpret_cast<ContextFn>(GetProcAddress(module, "tpf2_loader_native_telemetry_context"));
    auto b = reinterpret_cast<SeedFn>(GetProcAddress(module, "tpf2_loader_native_telemetry_seed"));
    auto c = reinterpret_cast<PublishFn>(GetProcAddress(module, "tpf2_loader_native_telemetry_publish"));
    auto d = reinterpret_cast<RequestFn>(GetProcAddress(module, "tpf2_loader_native_telemetry_request_metadata"));
    if (!a || !b || !c || !d) return false;
    publish_train = reinterpret_cast<TrainPublishFn>(GetProcAddress(module, "tpf2_loader_native_train_publish"));
    get_seed = b; publish = c; request = d; get_context = a; return true;
}
template<class T> void range(const TrainTelemetryFrameHeader& h, uint32_t offset, uint32_t count) {
    if (offset < sizeof(h) || uint64_t(offset) + uint64_t(count) * sizeof(T) > h.total_size) throw "INVALID_SEED_RANGE";
}
void validate_seed(const std::vector<char>& data) {
    if (data.size() < sizeof(TrainTelemetryFrameHeader)) throw "INVALID_SEED_HEADER";
    auto h = load<TrainTelemetryFrameHeader>(data.data());
    if (h.magic != kFrameMagic || h.protocol_version != 1 || h.header_size != sizeof(h) ||
        h.total_size > data.size() || h.train_count > 2048 || h.part_count > 2048 * 256) throw "INVALID_SEED_HEADER";
    if (h.trains_offset != sizeof(h) || h.parts_offset != uint64_t(h.trains_offset) + uint64_t(h.train_count)*sizeof(TrainWrapper) ||
        h.passenger_loads_offset != uint64_t(h.parts_offset) + uint64_t(h.part_count)*sizeof(VehiclePartWrapper) ||
        h.freight_loads_offset != uint64_t(h.passenger_loads_offset) + uint64_t(h.passenger_load_count)*sizeof(PassengerLoadEntry) ||
        h.total_size != uint64_t(h.freight_loads_offset) + uint64_t(h.freight_load_count)*sizeof(FreightLoadEntry)) throw "INVALID_SEED_LAYOUT";
    range<TrainWrapper>(h, h.trains_offset, h.train_count); range<VehiclePartWrapper>(h, h.parts_offset, h.part_count);
    range<PassengerLoadEntry>(h, h.passenger_loads_offset, h.passenger_load_count); range<FreightLoadEntry>(h, h.freight_loads_offset, h.freight_load_count);
    for (uint32_t i = 0; i < h.train_count; ++i) {
        auto t = load<TrainWrapper>(data.data(), h.trains_offset + i * sizeof(TrainWrapper));
        if (t.struct_version != 1 || t.struct_size != sizeof(t) || !t.parts_count || t.parts_count > 256 ||
            uint64_t(t.parts_offset) + t.parts_count > h.part_count) throw "INVALID_SEED_TRAIN";
    }
    for (uint32_t i = 0; i < h.part_count; ++i) {
        auto p = load<VehiclePartWrapper>(data.data(), h.parts_offset + i * sizeof(VehiclePartWrapper));
        if (p.struct_version != 1 || p.struct_size != sizeof(p) || uint64_t(p.passenger_load_offset) + p.passenger_load_count > h.passenger_load_count ||
            uint64_t(p.freight_load_offset) + p.freight_load_count > h.freight_load_count) throw "INVALID_SEED_PART";
    }
}
struct Types { int vehicle, train, path, bounds, person, game_time, game_speed; };
Types types(void* engine) {
    using Fn = int (*)(void*, const void*);
    auto image = reinterpret_cast<uintptr_t>(GetModuleHandleW(nullptr));
    auto fn = reinterpret_cast<Fn>(image + 0xD0A40);
    auto get = [&](uintptr_t rva) { const void* type = reinterpret_cast<void*>(image + rva); return fn(static_cast<char*>(engine) + 72, &type); };
    return {get(0x41D6D40), get(0x41D6E80), get(0x41D4860), get(0x41D48C8), -1 /* passenger instances are not sampled */, get(0x41D4A48), get(0x41D4BE0)};
}
std::unordered_map<uint32_t, void*> hash_values(Memory& m, void* base, size_t maximum) {
    std::unordered_map<uint32_t, void*> out;
    if (!m.readable(base, 24)) throw "INVALID_HASH_MAP";
    auto head = load<void*>(base, 8); auto count = load<size_t>(base, 16);
    if (count > maximum || !m.readable(head, 16)) throw "INVALID_HASH_MAP";
    auto node = load<void*>(head);
    for (size_t i = 0; i < count; ++i) {
        if (node == head || !m.readable(node, 48)) throw "INVALID_HASH_NODE";
        if (!out.emplace(load<uint32_t>(node, 16), static_cast<char*>(node) + 24).second) throw "DUPLICATE_HASH_NODE";
        node = load<void*>(node);
    }
    if (node != head) throw "INVALID_HASH_LENGTH";
    return out;
}
std::unordered_map<uint32_t, Vector> cargo_infos(Memory& m, void* system) {
    std::unordered_map<uint32_t, Vector> out;
    if (!m.readable(system, 696)) throw "INVALID_VEHICLE_SYSTEM";
    auto ctrl = load<const signed char*>(system, 664); auto slots = load<const char*>(system, 672);
    auto size = load<size_t>(system, 680), mask = load<size_t>(system, 688);
    if (!size) return out;
    if (mask > 1048575 || size > mask || !m.readable(ctrl, mask + 1) || !m.readable(slots, mask * 32)) throw "INVALID_CARGO_INFO_MAP";
    for (size_t i = 0; i < mask; ++i) if (ctrl[i] >= 0) {
        auto slot = slots + i * 32; out.emplace(load<uint32_t>(slot), load<Vector>(slot, 8));
    }
    if (out.size() != size) throw "INVALID_CARGO_INFO_SIZE";
    return out;
}
bool bounds(Memory& m, void* engine, uint32_t id, const Types& t, Bounds& out) {
    auto p = m.component(engine, id, t.bounds, 24);
    if (!p) return false;
    out = load<Bounds>(p);
    return std::isfinite(out.min.x) && std::isfinite(out.min.y) && std::isfinite(out.min.z) &&
        std::isfinite(out.max.x) && std::isfinite(out.max.y) && std::isfinite(out.max.z) &&
        out.min.x <= out.max.x && out.min.y <= out.max.y && out.min.z <= out.max.z;
}
Vec3f center(Bounds b) { return {(b.min.x+b.max.x)*.5f, (b.min.y+b.max.y)*.5f, (b.min.z+b.max.z)*.5f}; }
void prefix(Json& j, const Tpf2NativeTelemetryContext& c, const char* section, const char* kind, uint64_t sample_sequence = 0) {
    j.raw("{\"schema_version\":1,\"collector_revision\":\"native-v1\",\"source_status\":\"ENGINE_OBSERVED_DYNAMIC\",\"write_command_sent\":false,\"section\":").string(section)
        .raw(",\"probe_kind\":").string(kind).raw(",\"session_id\":").string(c.session).raw(",\"generated_at\":").integer(std::time(nullptr))
        .raw(",\"simulation_clock\":").raw(c.clock_json[0] ? c.clock_json : "{}");
    if (sample_sequence) {
        j.raw(",\"frame_binding_version\":2,\"sample_sequence\":").sequence_number(sample_sequence);
    }
    j
        .raw(",\"report_mode\":\"PERIODIC\",\"report_interval_updates\":1,\"report_interval_seconds\":0.2,\"report_interval_basis\":\"SIMULATION_UPDATES_NOT_WALL_TIME\",\"errors\":[],\"vehicles\":[");
}
struct Systems {
    void* vehicle{};
    void* terminal{};
    void* vehicle_join{};
    const char* reason{};
};

void* resolve_vehicle_join(Memory& m, void* engine, uintptr_t base) {
    if (!m.readable(engine, 0x180)) return nullptr;
    auto head = load<void*>(engine, 0x148);
    auto count = load<size_t>(engine, 0x150);
    if (!head || count == 0 || count > 4096 || !m.readable(head, 16)) return nullptr;
    const uintptr_t want_ti = base + 0x41D7220;
    const uintptr_t want_vt = base + 0x2F497D0;
    auto node = load<void*>(head);
    for (size_t i = 0; i < count && node && node != head; ++i) {
        if (!m.readable(node, 32)) return nullptr;
        if (load<uintptr_t>(node, 16) == want_ti) {
            auto fam = load<void*>(node, 24);
            if (!fam || reinterpret_cast<uintptr_t>(fam) % 8 || !m.readable(fam, 40)) return nullptr;
            if (load<uintptr_t>(fam) != want_vt) return nullptr;
            return static_cast<char*>(fam) + 16;
        }
        node = load<void*>(node);
    }
    return nullptr;
}

Systems resolve_systems(Memory& m, void* engine, uintptr_t base) {
    if (!m.readable(engine, 64)) throw "ENGINE_UNREADABLE";
    auto first = load<uintptr_t>(engine, 0x30), end = load<uintptr_t>(engine, 0x38);
    if (!first || first % 8 || end <= first || (end-first) % 8 || end-first > 4096*8 ||
        !m.readable(reinterpret_cast<void*>(first), end-first)) throw "INVALID_SYSTEM_ARRAY";
    Systems out{};
    unsigned vehicles = 0, terminals = 0;
    for (auto it = first; it < end; it += 8) {
        auto p = load<void*>(reinterpret_cast<void*>(it));
        if (reinterpret_cast<uintptr_t>(p) % 8 || !m.readable(p, 8)) throw "INVALID_SYSTEM_ENTRY";
        const auto vt = load<uintptr_t>(p);
        if (vt == base + 0x30EC8C8) { ++vehicles; out.vehicle = p; }
        if (vt == base + 0x30D4F10) { ++terminals; out.terminal = p; }
    }
    if (vehicles != 1) throw "VEHICLE_SYSTEM_NOT_UNIQUE";
    if (terminals != 1) { out.terminal = nullptr; out.reason = "TERMINAL_SYSTEM_NOT_UNIQUE"; }
    out.vehicle_join = resolve_vehicle_join(m, engine, base);
    return out;
}

namespace waiting {
using u64 = uint64_t;
using u32 = uint32_t;
using i32 = int32_t;
constexpr size_t max_chain = 32;
constexpr char key[] = "operational-telemetry-rail_waiting.json";
struct Node {
    u64 next, prev;
    i32 line, stop;
    u64 begin, end, limit;
};
struct Table {
    u64 policy, head, size, begin, end, limit, mask, bucket_count;
};
struct Bucket { u64 first, last; };
static_assert(sizeof(Node) == 48 && sizeof(Bucket) == 16 && sizeof(Table) == 64);


struct Reader {
    Memory& memory;
    bool contains(u64 p, size_t size, size_t alignment) const {
        return p && p % alignment == 0 && size && size <= UINTPTR_MAX - p &&
            memory.readable(reinterpret_cast<void*>(p), size);
    }
    template<class T> bool read(u64 address, T& out) const {
        if (!contains(address, sizeof(T), alignof(T))) return false;
        out = load<T>(reinterpret_cast<void*>(address));
        return true;
    }
};
constexpr u64 field_hash(u32 n) {
    u64 h = 0xcbf29ce484222325ULL;
    for (int i = 0; i < 4; ++i) {
        h = (h ^ (n & 255u)) * 0x100000001b3ULL;
        n >>= 8;
    }
    return h;
}
constexpr u64 bucket(i32 line, i32 stop, u64 mask) {
    const u64 a = field_hash(static_cast<u32>(line)) + 0x9e3779b9ULL;
    const u64 b = field_hash(static_cast<u32>(stop));
    return (a ^ (b + 0x9e3779b9ULL + (a << 6) + (a >> 2))) & mask;
}


struct Lookup {
    Reader image;
    i32 dimension{};
    Table t{};
    void init(void* system) {
        const auto address = reinterpret_cast<uintptr_t>(system);
        if (!image.contains(address, 0x88, 8) || !image.read(address + 0x30, dimension)
            || dimension <= 0 || dimension > 256) throw "INVALID_CARGO_DIMENSION";
        if (!image.read(address + 0x48, t) || !image.contains(t.head, sizeof(Node), 8)
            || t.size > 1048576 || !t.bucket_count || t.bucket_count > 4194304
            || (t.bucket_count & (t.bucket_count - 1)) || t.mask != t.bucket_count - 1
            || t.begin > t.end || t.end > t.limit || t.limit % 8
            || t.limit - t.begin > 4194304 * sizeof(Bucket)
            || t.end - t.begin != sizeof(Bucket) * t.bucket_count
            || !image.contains(t.begin, t.limit - t.begin, 8)) throw "INVALID_TERMINAL_TABLE";
    }
    std::optional<i32> passengers(i32 line, i32 stop) const {
        const auto slot = bucket(line, stop, t.mask);
        Bucket pair{};
        if (!image.read(t.begin + slot * sizeof(Bucket), pair)) return {};
        if (pair.first == t.head && pair.last == t.head) return 0;
        if (pair.first == t.head || pair.last == t.head || !t.size) return {};
        u64 pos = pair.first, prev = 0;
        std::array<u64, max_chain> visited; // Only the initialized prefix is compared.
        std::optional<i32> result;
        for (u64 step = 0; step < max_chain && step < t.size; ++step) {
            Node n{};
            for (u64 i = 0; i < step; ++i) if (visited[i] == pos) return {};
            visited[step] = pos;
            if (pos == t.head || !image.read(pos, n) || n.prev == pos || (step && n.prev != prev)
                || !image.contains(n.prev, sizeof(Node), 8) || !image.contains(n.next, sizeof(Node), 8)
                || n.line <= 0 || n.stop < 0 || bucket(n.line, n.stop, t.mask) != slot
                || n.begin > n.end || n.end > n.limit || n.limit % 4
                || n.limit - n.begin > 4096 || !image.contains(n.begin, n.limit - n.begin, 4)
                || n.end - n.begin != sizeof(i32) * static_cast<u64>(dimension)) return {};
            i32 count{};
            if (!image.read(n.begin, count) || count < 0) return {};
            if (n.line == line && n.stop == stop) {
                if (result) return {};
                result = count;
            }
            if (pos == pair.last) {
                for (u64 i = 0; i <= step; ++i) if (visited[i] == n.next) return {};
                return result.value_or(0);
            }
            prev = pos;
            pos = n.next;
        }
        return {};
    }
};

struct Stats {
    const char* status{"NOT_SAMPLED"};
    int64_t ticks{}, millis{-1};
    u32 lines{}, stops{};
    Tpf2TrainReceipt receipt{};
} stats;

void token(Json& out, Tpf2TrainReceipt receipt) {
    out.raw(",\"train_token\":[").integer(receipt.pid).raw(",").integer(receipt.generation)
        .raw(",").sequence_number(receipt.publish_count).raw("]");
}

// All pointers below belong to the current callback. Outputs are owned bytes.
// C++ objects requiring cleanup live outside the SEH boundary.
struct Candidate {
    Memory& m;
    void* engine;
    void* terminal;
    int line_type;
    const char* session;
    const std::vector<char>& frame;
    const TrainTelemetryFrameHeader& h;
    std::vector<u32> lines;
    Json out;
    std::vector<tpf2::ticketing::ControlledLineInput> ctrl_lines;
    std::vector<tpf2::ticketing::WaitingInput> waiting_rows;

    void encode() {
        for (u32 i = 0; i < h.train_count; ++i) {
            auto t = load<TrainWrapper>(frame.data(), h.trains_offset + i * sizeof(TrainWrapper));
            if (!(t.flags & TrainPassenger) || !t.line_entity_id) continue;
            if (t.line_entity_id > INT32_MAX) throw "INVALID_LINE_ID";
            lines.push_back(static_cast<u32>(t.line_entity_id));
        }
        if (lines.empty()) throw "NO_PASSENGER_LINES";
        std::sort(lines.begin(), lines.end());
        lines.erase(std::unique(lines.begin(), lines.end()), lines.end());
        if (line_type < 0) {
            using TypeFn = int (*)(void*, const void*);
            auto base = reinterpret_cast<uintptr_t>(GetModuleHandleW(nullptr));
            const void* type = reinterpret_cast<void*>(base + 0x41D1470);
            line_type = reinterpret_cast<TypeFn>(base + 0xD0A40)(static_cast<char*>(engine) + 72, &type);
        }
        Lookup lookup{{m}};
        lookup.init(terminal);
        out.text.reserve(4096);
        ctrl_lines.clear();
        ctrl_lines.reserve(lines.size());
        waiting_rows.clear();
        out.raw("{\"schema_version\":1,\"frame_binding_version\":2,\"session_id\":").string(session)
           .raw(",\"sample_sequence\":").sequence_number(h.sample_sequence)
           .raw(",\"game_time\":").integer(stats.millis);
        token(out, stats.receipt);
        out.raw(",\"cargo_id\":0,\"status\":\"COMPLETE\",\"truncated\":false,\"queues\":[");
        for (const u32 line : lines) {
            auto component = m.component(engine, line, line_type, 40);
            if (!component || reinterpret_cast<uintptr_t>(component) % 8) throw "LINE_COMPONENT_MISSING";
            auto stops = load<Vector>(component);
            if (stops.begin % 8 || stops.capacity < stops.begin || (stops.capacity-stops.begin) % 168)
                throw "INVALID_LINE_VECTOR";
            const auto n = m.vector_size(stops, 168, 65536);
            if (!n || stats.stops + n > 131072) throw "INVALID_STOP_COUNT";
            tpf2::ticketing::ControlledLineInput line_input{};
            line_input.line_id = line;
            line_input.stop_groups.reserve(n);
            for (i32 i = 0; i < static_cast<i32>(n); ++i) {
                if (auto reason = barrier::observer.blocked()) throw reason;
                const u32 station_group = load<u32>(reinterpret_cast<void*>(stops.begin + 168ULL * static_cast<size_t>(i)));
                line_input.stop_groups.push_back(station_group);
                const auto number = lookup.passengers(static_cast<i32>(line), i);
                if (!number) throw "INVALID_TERMINAL_BUCKET";
                waiting_rows.push_back(tpf2::ticketing::WaitingInput{line, i, *number});
                if (stats.stops++) out.raw(",");
                out.raw("[").integer(line).raw(",").integer(i).raw(",").integer(*number).raw("]");
            }
            ctrl_lines.push_back(std::move(line_input));
            ++stats.lines;
        }
        out.raw("]}");
    }
};

const char* guarded_encode(Candidate& c) {
    __try { c.encode(); return nullptr; }
    __except ((GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ||
               GetExceptionCode() == EXCEPTION_IN_PAGE_ERROR) ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) {
        return "TERMINAL_MEMORY_FAULT";
    }
}
void publish_frame(Candidate& c, uint64_t current_epoch) noexcept {
    const auto start = qpc_now();
    try {
        stats.status = barrier::observer.blocked();
        // Keep all range checks and hit/miss counts. The queue timer already
        // includes them, so avoid two additional QPC calls per pointer.
        struct TimingScope {
            Memory& m;
            bool previous;
            ~TimingScope() { m.time_checks = previous; }
        } restore{c.m, c.m.time_checks};
        c.m.time_checks = false;
        if (!stats.status) stats.status = guarded_encode(c);
        stats.ticks = qpc_now() - start;
        if (!stats.status) stats.status = barrier::observer.blocked();
        if (!stats.status) stats.status = publish(current_epoch, key, c.out.text.data(), c.out.text.size())
            ? "OK" : "QUEUE_PUBLICATION_REJECTED";
    } catch (const char* reason) { stats.status = reason; }
      catch (...) { stats.status = "QUEUE_EXCEPTION"; }
    if (!stats.ticks) stats.ticks = qpc_now() - start;
}

void performance(Json& out, double elapsed_ms, bool post) {
    const auto& obs = barrier::observer;
    const auto cross = obs.cross.load(), switches = obs.switches.load();
    out.raw(",\"collector_barrier\":").string(post ? "engine_step_post" : "after_vehicle_update_fallback")
       .raw(",\"thread_observer_status\":").string(post ? "ACTIVE" : "DISABLED")
       .raw(",\"sim_thread_id\":").integer(obs.owner.load())
       .raw(",\"terminal_write_observations\":").sequence_number(obs.events.load())
       .raw(",\"cross_thread_writes\":").sequence_number(cross)
       .raw(",\"engine_step_thread_switches\":").sequence_number(switches)
       .raw(",\"rail_waiting_status\":").string(cross || switches ? "THREAD_FUSE_TRIPPED" : stats.status)
       .raw(",\"rail_waiting_lines\":").integer(stats.lines)
       .raw(",\"rail_waiting_stops\":").integer(stats.stops)
       .raw(",\"rail_waiting_ms\":");
    if (stats.ticks) out.number(elapsed_ms); else out.raw("null");
    if (stats.millis >= 0) out.raw(",\"game_time\":").integer(stats.millis);
    if (stats.receipt.publish_count) token(out, stats.receipt);
}
}

// All game pointer reads and serialization happen while the owning update is
// current. Only owned byte buffers reach the Loader; no game pointers escape.
void collect(void* system, void* engine, const Types& ty, const Tpf2NativeTelemetryContext& c,
             const Systems* systems = nullptr, int line_type = -1) {
    waiting::stats = {};
    auto& queue = waiting::stats;
    if (!systems) queue.status = barrier::observer.fallback.load();
    LARGE_INTEGER started{}, finished{}, frequency{};
    QueryPerformanceCounter(&started); QueryPerformanceFrequency(&frequency);
    Memory m;
    last_perf = {};
    m.perf = &last_perf;
    quality = {};
    int64_t t_stage = qpc_now();
    auto game_time = m.component(engine, c.world_entity, ty.game_time, 56);
    auto game_speed = m.component(engine, c.world_entity, ty.game_speed, 8);
    if (!game_time || !game_speed) throw "SIMULATION_CLOCK_UNAVAILABLE";
    int64_t millis = load<int64_t>(game_time);
    if (millis < 0 || millis > INT64_MAX / 1000) throw "INVALID_GAME_TIME";
    queue.millis = millis;
    Json clock;
    clock.raw("{\"source_status\":\"ENGINE_COMPONENT\",\"game_time\":").integer(millis)
        .raw(",\"tick_count\":").integer(load<int>(game_time, 48)).raw(",\"update_count\":").integer(load<int>(game_time, 52))
        .raw(",\"speedup\":").integer(load<int>(game_speed, 4)).raw(",\"millis_per_day\":").integer(load<int>(game_speed))
        .raw(",\"game_time0\":");
    if (load<uint8_t>(game_time, 16)) clock.integer(load<int64_t>(game_time, 8)); else clock.raw("null");
    clock.raw("}");
    auto sampled = c;
    if (clock.text.size() >= sizeof(sampled.clock_json)) throw "CLOCK_JSON_TOO_LARGE";
    std::memcpy(sampled.clock_json, clock.text.c_str(), clock.text.size() + 1);
    if (!m.readable(system, 696)) throw "INVALID_SYSTEM";
    void* joined = (systems && systems->vehicle_join) ? systems->vehicle_join : load<void*>(system, 8);
    if (!m.readable(joined, 24)) throw "INVALID_VEHICLE_JOIN";
    Vector rows = load<Vector>(joined); size_t row_count = m.vector_size(rows, 8, 100000);
    std::vector<uint32_t> ids;
    for (size_t i = 0; i < row_count; ++i) ids.push_back(load<uint32_t>(reinterpret_cast<void*>(rows.begin + 8 * i)));
    std::sort(ids.begin(), ids.end());
    if (std::adjacent_find(ids.begin(), ids.end()) != ids.end()) throw "DUPLICATE_VEHICLE";
    auto info = cargo_infos(m, system);
    auto cargo_system = load<void*>(system, 184);
    if (!m.readable(cargo_system, 216)) throw "INVALID_CARGO_SYSTEM";
    auto counts = hash_values(m, static_cast<char*>(cargo_system) + 152, 100000);
    std::vector<char> frame(seed.begin(), seed.begin() + load<TrainTelemetryFrameHeader>(seed.data()).total_size);
    auto h = load<TrainTelemetryFrameHeader>(frame.data());
    frame.resize(h.passenger_loads_offset);
    std::vector<PassengerLoadEntry> passenger_entries;
    std::vector<FreightLoadEntry> freight_entries;
    h.sample_sequence = ++sequence;
    h.sample_time_us = static_cast<uint64_t>(millis) * 1000;
    std::unordered_map<uint32_t, uint32_t> train_rows;
    for (uint32_t i = 0; i < h.train_count; ++i) train_rows.emplace(static_cast<uint32_t>(load<TrainWrapper>(frame.data(), h.trains_offset + i * sizeof(TrainWrapper)).entity_id), i);
    Json positions, footprints;
    int64_t t_json_prefix = qpc_now();
    last_perf.vehicle_collection_ticks += t_json_prefix - t_stage;
    prefix(positions, sampled, "vehicle_positions", "OPERATIONAL_VEHICLE_POSITION_FRAME", h.sample_sequence);
    prefix(footprints, sampled, "train_footprints", "OPERATIONAL_TRAIN_FOOTPRINT_FRAME");
    last_perf.json_serialization_ticks += qpc_now() - t_json_prefix;
    size_t trains_seen = 0;
    std::vector<tpf2::ticketing::TrainInput> ticketing_trains;
    ticketing_trains.reserve(h.train_count);
    for (size_t vi = 0; vi < ids.size(); ++vi) {
        int64_t t_v0 = qpc_now();
        uint32_t id = ids[vi];
        void* tv = m.component(engine, id, ty.vehicle, 360);
        if (!tv) throw "VEHICLE_COMPONENT_MISSING";
        auto path = m.component(engine, id, ty.path, 136);
        Vector edges{}; size_t edge_count = 0; int index = -1; PathEdge edge{};
        float speed = unknown, accel = unknown, brake = unknown, pos01 = unknown;
        if (path) {
            edges = load<Vector>(path); edge_count = m.vector_size(edges, sizeof(PathEdge), 100000);
            index = load<int>(path, 52); pos01 = load<float>(path, 60);
            speed = load<float>(path, 64); brake = load<float>(path, 68); accel = load<float>(path, 72);
            if (index >= 0 && size_t(index) < edge_count) edge = load<PathEdge>(reinterpret_cast<void*>(edges.begin + sizeof(PathEdge) * index));
        }
        const bool valid_edge = edge.entity && index >= 0 && size_t(index) < edge_count && edge.direction <= 1;
        int64_t t_g0 = qpc_now();
        last_perf.vehicle_collection_ticks += t_g0 - t_v0;
        Bounds root_bounds{}; bool root_valid = bounds(m, engine, id, ty, root_bounds);
        int64_t t_p0 = qpc_now();
        last_perf.geometry_ticks += t_p0 - t_g0;
        if (vi < 2048) {
        if (vi) positions.raw(",");
        positions.raw("{\"entity_id\":").integer(id).raw(",\"line_id\":").integer(load<uint32_t>(tv, 160)).raw(",\"raw_state\":").integer(load<int>(tv, 144))
            .raw(",\"stop_index\":").integer(load<int>(tv, 164)).raw(",\"arrival_station_index\":").integer(load<int>(tv, 168))
            .raw(",\"arrival_terminal_index\":").integer(load<int>(tv, 172)).raw(",\"position\":");
        if (root_valid) positions.vec(center(root_bounds)); else positions.raw("null");
        positions.raw(",\"current_edge_id\":").integer(valid_edge ? edge.entity : 0).raw(",\"current_edge_index\":");
        if (path) positions.integer(index); else positions.raw("null");
        positions.raw(",\"current_edge_direction\":"); if (valid_edge) positions.boolean(edge.direction != 0); else positions.raw("null");
        positions.raw(",\"current_edge_param\":").number(valid_edge ? (edge.direction ? pos01 : 1 - pos01) : unknown)
            .raw(",\"speed_mps\":").number(speed).raw(",\"acceleration_mps2\":").number(accel).raw(",\"approaching_station\":");
        if (path) positions.boolean(load<uint8_t>(path, 88) != 0); else positions.raw("null");
        // Typed fields already inside the checked 360-byte TransportVehicle.
        // Remaining edges include the current edge. This is not a metric distance.
        const auto door = load<uint8_t>(tv, 340);
        positions.raw(",\"doors_open\":");
        if (door <= 1) positions.boolean(door != 0); else positions.raw("null");
        positions.raw(",\"time_until_close_doors\":").number(load<float>(tv, 268))
            .raw(",\"user_stopped\":").boolean(load<uint8_t>(tv, 148) != 0)
            .raw(",\"no_path\":").boolean(load<uint8_t>(tv, 328) != 0)
            .raw(",\"remaining_path_edges\":");
        if (valid_edge) positions.integer(static_cast<int64_t>(edge_count) - index);
        else positions.raw("null");
        positions.raw("}");
        }
        int64_t t_tr0 = qpc_now();
        last_perf.json_serialization_ticks += t_tr0 - t_p0;
        if (load<int>(tv) != 1) continue;
        auto train = m.component(engine, id, ty.train, 32);
        if (!train) { last_perf.vehicle_collection_ticks += qpc_now() - t_tr0; continue; } // Same as Lua: trains without a body are omitted.
        Vector parts = load<Vector>(train); size_t part_count = m.vector_size(parts, 4, 256);
        if (!part_count) { last_perf.vehicle_collection_ticks += qpc_now() - t_tr0; continue; }
        auto row_it = train_rows.find(id);
        if (row_it == train_rows.end()) { request(c.epoch); throw "CONSIST_METADATA_REQUIRED"; }
        auto offset = h.trains_offset + row_it->second * sizeof(TrainWrapper);
        auto t = load<TrainWrapper>(frame.data(), offset);
        if (t.parts_count != part_count) { request(c.epoch); throw "CONSIST_METADATA_REQUIRED"; }
        auto configs = load<Vector>(tv, 8);
        if (m.vector_size(configs, 128, 256) != part_count) throw "CONSIST_CONFIG_MISMATCH";
        auto info_it = info.find(id);
        if (info_it == info.end() || m.vector_size(info_it->second, 24, 256) != part_count) throw "CARGO_INFO_UNAVAILABLE";
        int64_t t_cc0 = qpc_now();
        last_perf.vehicle_collection_ticks += t_cc0 - t_tr0;
        Vector total_counts{};
        auto counts_it = counts.find(id);
        if (counts_it != counts.end()) total_counts = load<Vector>(counts_it->second);
        size_t count_types = m.vector_size(total_counts, 4, 256);
        auto count = [&](size_t cargo) { return cargo < count_types ? load<int>(reinterpret_cast<void*>(total_counts.begin + 4 * cargo)) : 0; };
        // Cargo system counts are authoritative for the whole train. Do not
        // traverse passenger entities or distribute cargo using visual offsets.
        for (size_t cargo = 0; cargo < count_types; ++cargo)
            if (count(cargo) < 0) throw "INVALID_CARGO_COUNT";
        int64_t t_rw0 = qpc_now();
        last_perf.cargo_count_ticks += t_rw0 - t_cc0;
        std::array<uint32_t, 256> capacities{};
        if (trains_seen++) footprints.raw(",");
        footprints.raw("{\"entity_id\":").integer(id).raw(",\"brake_decel_mps2\":").number(brake)
            .raw(",\"route_window\":{\"current_index\":");
        if (path) footprints.integer(index); else footprints.raw("null");
        int first = (std::max)(0, index - 96), last = (std::min)(static_cast<int>(edge_count) - 1, index + 96);
        footprints.raw(",\"start_index\":"); if (path && index >= 0) footprints.integer(first); else footprints.raw("null");
        auto array = [&](const char* name, int field) {
            footprints.raw(name).raw("[");
            if (path && index >= 0) for (int i = first; i <= last; ++i) {
                if (i != first) footprints.raw(","); auto e = load<PathEdge>(reinterpret_cast<void*>(edges.begin + sizeof(PathEdge) * i));
                if (e.direction > 1) throw "INVALID_PATH_DIRECTION";
                if (field == 0) footprints.integer(e.entity); else if (field == 1) footprints.integer(e.index); else footprints.boolean(e.direction != 0);
            }
            footprints.raw("]");
        };
        array(",\"edge_ids\":", 0); array(",\"transport_indices\":", 1); array(",\"directions\":", 2);
        footprints.raw("},\"train_envelope\":{\"source_status\":\"ENGINE_TRAIN_COMPONENT\",\"expected_parts\":").integer(part_count)
            .raw(",\"reservation_fields\":{\"value_type\":\"userdata\",\"reservedFrom\":{\"type\":\"number\",\"value\":").integer(load<int>(train, 24))
            .raw("},\"reservedTo\":{\"type\":\"number\",\"value\":").integer(load<int>(train, 28)).raw("}},\"parts\":[");
        int64_t t_bb0 = qpc_now();
        last_perf.route_window_ticks += t_bb0 - t_rw0;
        bool complete = true;
        t.line_entity_id = load<uint32_t>(tv, 160); t.state = load<uint32_t>(tv, 144);
        t.current_speed_mps = speed; t.acceleration_mps2 = accel; t.brake_deceleration_mps2 = brake;
        auto previous = motion.find(id);
        if (previous != motion.end() && h.sample_time_us > previous->second.time_us) {
            double elapsed = double(h.sample_time_us - previous->second.time_us) / 1000000;
            double measured = (speed - previous->second.speed) / elapsed;
            if (elapsed >= .02 && elapsed <= 5 && std::abs(measured) <= 20) t.acceleration_mps2 = static_cast<float>(measured);
        }
        t.center = root_valid ? center(root_bounds) : Vec3f{unknown, unknown, unknown};
        t.center_edge = {valid_edge ? uint64_t(edge.entity) : 0, pos01, int8_t(valid_edge ? (edge.direction ? 1 : -1) : 0), uint8_t(valid_edge && std::isfinite(pos01)), 0};
        t.path_edge_index = index < 0 ? 0 : index; t.path_edge_count = static_cast<uint32_t>(edge_count);
        t.sample_sequence = h.sample_sequence; t.sample_time_us = h.sample_time_us;
        t.flags &= ~(TrainCargoComplete | TrainPartsComplete | TrainReversible | TrainPassenger | TrainFreight | TrainMixedLoad);
        t.flags |= TrainLoadTotalsOnly;
        if (load<uint8_t>(tv, 136)) t.flags |= TrainReversible;
        t.passenger_count = count(0); t.freight_amount = 0; t.freight_weight_t = 0;
        t.passenger_capacity = t.freight_capacity = 0;
        t.freight_summary_offset = static_cast<uint32_t>(freight_entries.size());
        t.passenger_weight_t = t.passenger_count * passenger_unit_weight / 1000;
        auto limit = track_limits.find(edge.entity);
        t.track_speed_limit_mps = limit == track_limits.end() ? unknown : limit->second;
        t.commanded_speed_limit_mps = unknown; // Controller rules remain a separate authority.
        t.effective_speed_limit_mps = t.technical_max_speed_mps;
        if (std::isfinite(t.track_speed_limit_mps)) t.effective_speed_limit_mps = (std::min)(t.effective_speed_limit_mps, t.track_speed_limit_mps);
        last_perf.binary_build_ticks += qpc_now() - t_bb0;
        for (size_t pi = 0; pi < part_count; ++pi) {
            int64_t t_pb0 = qpc_now();
            uint32_t part_id = load<uint32_t>(reinterpret_cast<void*>(parts.begin + 4 * pi));
            auto po = h.parts_offset + (t.parts_offset + pi) * sizeof(VehiclePartWrapper);
            auto p = load<VehiclePartWrapper>(frame.data(), po);
            auto config = reinterpret_cast<void*>(configs.begin + 128 * pi);
            if (p.entity_id != part_id || p.model_id != load<uint32_t>(config)) { request(c.epoch); throw "CONSIST_METADATA_REQUIRED"; }
            p.flags &= ~(PartReversed | PartCargoVerified);
            if (load<uint8_t>(config, 4)) p.flags |= PartReversed;
            int64_t t_pg0 = qpc_now();
            last_perf.binary_build_ticks += t_pg0 - t_pb0;
            Bounds b{}; bool valid = bounds(m, engine, part_id, ty, b); complete = complete && valid;
            int64_t t_pg1 = qpc_now();
            last_perf.geometry_ticks += t_pg1 - t_pg0;
            p.center = valid ? center(b) : Vec3f{unknown, unknown, unknown};
            p.world_aabb = valid ? Aabb3f{b.min,b.max} : Aabb3f{{unknown,unknown,unknown},{unknown,unknown,unknown}};
            p.sample_sequence = h.sample_sequence; p.sample_time_us = h.sample_time_us;
            // ABI v1 retains the fields, but their counts are unknown in this mode.
            p.passenger_count = p.freight_amount = 0; p.freight_weight_t = unknown;
            p.passenger_capacity = p.freight_capacity = 0;
            p.passenger_load_offset = p.freight_load_offset = 0;
            p.passenger_load_count = p.passenger_compartment_count = 0;
            p.freight_load_count = p.freight_compartment_count = 0;
            int64_t t_cap0 = qpc_now();
            last_perf.binary_build_ticks += t_cap0 - t_pg1;
            auto compartments = load<Vector>(reinterpret_cast<void*>(info_it->second.begin + pi * 24));
            size_t compartment_count = m.vector_size(compartments, 24, 256);
            for (size_t ci = 0; ci < compartment_count; ++ci) {
                auto entries = load<Vector>(reinterpret_cast<void*>(compartments.begin + ci * 24));
                size_t types_count = m.vector_size(entries, 160, 256);
                for (size_t cargo = 0; cargo < types_count; ++cargo) {
                    auto entry = reinterpret_cast<void*>(entries.begin + cargo * 160);
                    int capacity = load<int>(entry);
                    if (capacity < 0) throw "INVALID_CARGO_CAPACITY";
                    if (!capacity) continue;
                    if (uint64_t(capacities[cargo]) + capacity > UINT32_MAX) throw "CARGO_CAPACITY_OVERFLOW";
                    capacities[cargo] += static_cast<uint32_t>(capacity);
                    auto& part_capacity = cargo == 0 ? p.passenger_capacity : p.freight_capacity;
                    if (uint64_t(part_capacity) + capacity > UINT32_MAX) throw "CARGO_CAPACITY_OVERFLOW";
                    part_capacity += static_cast<uint32_t>(capacity);
                }
            }
            int64_t t_pj0 = qpc_now();
            last_perf.cargo_capacity_ticks += t_pj0 - t_cap0;
            if (pi) footprints.raw(","); footprints.raw("{\"entity_id\":").integer(part_id).raw(",\"position\":");
            if (valid) footprints.vec(p.center).raw(",\"bounds\":{\"min\":").vec(b.min).raw(",\"max\":").vec(b.max).raw("}");
            else footprints.raw("null,\"bounds\":null");
            footprints.raw("}");
            int64_t t_pj1 = qpc_now();
            last_perf.json_serialization_ticks += t_pj1 - t_pj0;
            store(frame.data(), po, p);
            last_perf.binary_build_ticks += qpc_now() - t_pj1;
        }
        int64_t t_sum0 = qpc_now();
        if (complete) t.flags |= TrainPartsComplete;
        t.passenger_capacity = capacities[0];
        for (size_t cargo = 1; cargo < capacities.size(); ++cargo) {
            const auto amount = static_cast<uint32_t>(count(cargo));
            const auto capacity = capacities[cargo];
            if (!amount && !capacity) continue;
            if (uint64_t(t.freight_amount) + amount > UINT32_MAX ||
                uint64_t(t.freight_capacity) + capacity > UINT32_MAX) throw "CARGO_TOTAL_OVERFLOW";
            auto weight = cargo_weights.find(static_cast<uint32_t>(cargo));
            float unit = weight == cargo_weights.end() ? unknown : weight->second;
            if (weight == cargo_weights.end()) request(c.epoch);
            // One summary per cargo type, not a compartment assignment.
            freight_entries.push_back({static_cast<uint32_t>(cargo), UINT16_MAX, UINT16_MAX,
                amount, capacity, unit, amount ? amount * unit : 0.0f});
            t.freight_amount += amount; t.freight_capacity += capacity;
            if (amount) t.freight_weight_t += amount * unit / 1000;
        }
        t.flags |= TrainCargoComplete; // Whole-train quantities; part verification stays clear.
        if (t.passenger_capacity) t.flags |= TrainPassenger;
        if (t.freight_capacity) t.flags |= TrainFreight;
        if (t.passenger_capacity && t.freight_capacity) t.flags |= TrainMixedLoad;
        size_t freight_count = freight_entries.size() - t.freight_summary_offset;
        if (freight_count > UINT16_MAX) throw "TOO_MANY_LOAD_ROWS";
        t.freight_summary_count = static_cast<uint16_t>(freight_count);
        t.gross_weight_t = t.empty_weight_t + t.passenger_weight_t + t.freight_weight_t;
        store(frame.data(), offset, t);
        if (t.flags & TrainPassenger) {
            const int raw_state = load<int>(tv, 144);
            const uint8_t door_byte = load<uint8_t>(tv, 340);
            const float close_timer = load<float>(tv, 268);
            const bool u_stopped = load<uint8_t>(tv, 148) != 0;
            const bool no_p = load<uint8_t>(tv, 328) != 0;
            const bool approach = path && load<uint8_t>(path, 88) != 0;
            tpf2::ticketing::TrainInput ti{};
            ti.vehicle_id = id;
            ti.line_id = static_cast<uint32_t>(t.line_entity_id);
            ti.capacity = static_cast<int32_t>(t.passenger_capacity);
            ti.load = static_cast<int32_t>(t.passenger_count);
            ti.stop_index = load<int>(tv, 164);
            ti.state = classify_train_state(raw_state, u_stopped, no_p, path != nullptr, approach, door_byte, close_timer);
            ti.remaining_path_edges = valid_edge ? static_cast<int32_t>(static_cast<int64_t>(edge_count) - index) : -1;
            ti.current_edge_id = valid_edge ? edge.entity : 0;
            ti.current_edge_direction = valid_edge ? static_cast<int8_t>(edge.direction != 0 ? 1 : 0) : -1;
            ti.current_edge_param = valid_edge ? (edge.direction ? pos01 : (1.0f - pos01)) : -1.0f;
            ticketing_trains.push_back(ti);
        }
        int64_t t_sum1 = qpc_now();
        last_perf.cargo_count_ticks += t_sum1 - t_sum0;
        footprints.raw("],\"complete\":").boolean(complete).raw("}}");
        last_perf.json_serialization_ticks += qpc_now() - t_sum1;
    }
    if (trains_seen != h.train_count) { request(c.epoch); throw "TRAIN_SET_CHANGED"; }
    int64_t t_fin0 = qpc_now();
    auto append = [&](const auto& entries) {
        if (entries.empty()) return;
        auto begin = reinterpret_cast<const char*>(entries.data());
        frame.insert(frame.end(),begin,begin + entries.size()*sizeof(entries[0]));
    };
    h.passenger_loads_offset = static_cast<uint32_t>(frame.size());
    h.passenger_load_count = static_cast<uint32_t>(passenger_entries.size());
    append(passenger_entries);
    h.freight_loads_offset = static_cast<uint32_t>(frame.size());
    h.freight_load_count = static_cast<uint32_t>(freight_entries.size());
    append(freight_entries);
    if (frame.size() > 16*1024*1024) throw "FRAME_TOO_LARGE";
    h.total_size = static_cast<uint32_t>(frame.size());
    store(frame.data(), 0, h);
    int64_t t_fin1 = qpc_now();
    last_perf.binary_build_ticks += t_fin1 - t_fin0;
    QueryPerformanceCounter(&finished);
    double duration = double(finished.QuadPart - started.QuadPart) * 1000 / frequency.QuadPart;
    positions.raw("],\"counts\":{\"vehicles\":").integer((std::min)(ids.size(), size_t(2048))).raw(",\"maximum\":2048,\"truncated\":").boolean(ids.size() > 2048).raw("},\"duration_ms\":").number(duration).raw("}");
    footprints.raw("],\"counts\":{\"vehicles\":").integer(trains_seen).raw("},\"duration_ms\":").number(duration).raw("}");
    int64_t t_pub0 = qpc_now();
    last_perf.json_serialization_ticks += t_pub0 - t_fin1;
    const bool receipted = systems && publish_train;
    const bool binary_ok = receipted
        ? publish_train(c.epoch, frame.data(), frame.size(), &queue.receipt) != 0
        : publish(c.epoch, "train-wrappers-v1.bin", frame.data(), frame.size()) != 0;
    if (binary_ok && receipted && queue.receipt.pid && queue.receipt.generation && queue.receipt.publish_count) {
        positions.text.pop_back();
        waiting::token(positions, queue.receipt);
        positions.raw("}");
    }
    if (!binary_ok ||
        !publish(c.epoch, "operational-telemetry-vehicle_positions.json", positions.text.data(), positions.text.size()) ||
        !publish(c.epoch, "operational-telemetry-train_footprints.json", footprints.text.data(), footprints.text.size())) throw "PUBLICATION_REJECTED";
    last_perf.shared_memory_publish_ticks += qpc_now() - t_pub0;
    if (systems) {
        if (systems->reason) queue.status = systems->reason;
        else if (!queue.receipt.pid || !queue.receipt.generation || !queue.receipt.publish_count)
            queue.status = "LOADER_RECEIPT_UNAVAILABLE";
        else if (ids.size() > 2048) queue.status = "POSITIONS_TRUNCATED";
        else {
            waiting::Candidate candidate{m, engine, systems->terminal, line_type, c.session, frame, h, {}, {}, {}, {}};
            waiting::publish_frame(candidate, c.epoch);
            if (waiting::stats.status && std::strcmp(waiting::stats.status, "OK") == 0) {
                if (auto sink = g_ticketing_sink.load(std::memory_order_acquire)) {
                    const std::string tjson = sink(c.epoch, queue.millis, c.session, h.sample_sequence,
                                                   candidate.ctrl_lines, ticketing_trains, candidate.waiting_rows);
                    if (!tjson.empty()) {
                        publish(c.epoch, "operational-telemetry-ticketing_status.json", tjson.data(), tjson.size());
                    }
                }
            }
        }
    }
    motion.clear();
    for (uint32_t i = 0; i < h.train_count; ++i) {
        auto t = load<TrainWrapper>(frame.data(), h.trains_offset + i * sizeof(TrainWrapper));
        if (std::isfinite(t.current_speed_mps)) motion.emplace(static_cast<uint32_t>(t.entity_id), Motion{t.current_speed_mps, h.sample_time_us});
    }
}
void sample(void* system, void* engine, Types (*resolve_types)(void*) = types,
            uintptr_t module_base = reinterpret_cast<uintptr_t>(GetModuleHandleW(nullptr)), int line_type = -1) {
    if (!bind()) return;
    Tpf2NativeTelemetryContext c;
    if (!get_context(&c)) return;
    LARGE_INTEGER begin{}, end{}, frequency{}; QueryPerformanceCounter(&begin); QueryPerformanceFrequency(&frequency);
    const char* error = nullptr;
    const bool post = system == nullptr;
    waiting::stats = {};
    last_perf = {};
    quality = {};
    try {
        if (epoch != c.epoch) { epoch = c.epoch; revision = sequence = 0; seed.clear(); track_limits.clear(); cargo_weights.clear(); motion.clear(); passenger_unit_weight = unknown; }
        uint64_t next = revision;
        auto size = get_seed(c.epoch, scratch.data(), scratch.size(), &next);
        if (size > scratch.size()) throw "SEED_TOO_LARGE";
        if (size && next != revision) {
            std::vector<char> incoming(scratch.begin(), scratch.begin() + size); validate_seed(incoming);
            auto h = load<TrainTelemetryFrameHeader>(incoming.data());
            // Optional static-resource tail is private to the seed; never sent
            // to Python. Normal frame total_size and all public offsets stay v1.
            if (size < h.total_size + 8ULL) throw "STATIC_RESOURCES_REQUIRED";
            auto base = incoming.data() + h.total_size;
            uint32_t n = load<uint32_t>(base, 4);
            if (h.total_size + 8ULL + n * 8ULL != size || n > 1000000) throw "INVALID_STATIC_RESOURCES";
            passenger_unit_weight = load<float>(base);
            cargo_weights.clear();
            for (uint32_t i = 0; i < h.freight_load_count; ++i) {
                auto row = load<FreightLoadEntry>(incoming.data(), h.freight_loads_offset + i * sizeof(FreightLoadEntry));
                cargo_weights.emplace(row.cargo_type_id, row.cargo_unit_weight_kg);
            }
            track_limits.clear();
            for (uint32_t i = 0; i < n; ++i) track_limits.emplace(load<uint32_t>(base, 8 + i * 8), load<float>(base, 12 + i * 8));
            seed.swap(incoming); revision = next;
        }
        if (seed.empty()) { request(c.epoch); return; }
        if (post) {
            Memory checks;
            const auto systems = resolve_systems(checks, engine, module_base);
            collect(systems.vehicle, engine, resolve_types(engine), c, &systems, line_type);
        } else collect(system, engine, types(engine), c);
    } catch (const char* message) { error = message; } catch (...) { error = "NATIVE_TELEMETRY_EXCEPTION"; }
    QueryPerformanceCounter(&end);
    double total_ms = double(end.QuadPart - begin.QuadPart) * 1000 / frequency.QuadPart;
    auto to_ms = [&](int64_t ticks) { return double(ticks) * 1000 / frequency.QuadPart; };
    uint64_t total_lookups = uint64_t(last_perf.memory_cache_hits) + uint64_t(last_perf.memory_cache_misses);
    double hit_rate = total_lookups ? double(last_perf.memory_cache_hits) / double(total_lookups) : 1.0;
    Json status; status.raw("{\"schema_version\":1,\"source\":\"NATIVE_ENGINE_UPDATE\",\"session_id\":").string(c.session)
        .raw(",\"generated_at\":").integer(std::time(nullptr)).raw(",\"sample_sequence\":").integer(sequence)
        .raw(",\"duration_ms\":").number(total_ms);
    waiting::performance(status, to_ms(waiting::stats.ticks), post);
    status
        .raw(",\"breakdown\":{\"memory_validation_ms\":").number(to_ms(last_perf.memory_validation_ticks))
        .raw(",\"virtual_query_count\":").integer(last_perf.virtual_query_count)
        .raw(",\"memory_cache_hit_rate\":").number(hit_rate)
        .raw(",\"vehicle_collection_ms\":").number(to_ms(last_perf.vehicle_collection_ticks))
        .raw(",\"cargo_capacity_ms\":").number(to_ms(last_perf.cargo_capacity_ticks))
        .raw(",\"cargo_count_ms\":").number(to_ms(last_perf.cargo_count_ticks))
        .raw(",\"geometry_ms\":").number(to_ms(last_perf.geometry_ticks))
        .raw(",\"route_window_ms\":").number(to_ms(last_perf.route_window_ticks))
        .raw(",\"binary_build_ms\":").number(to_ms(last_perf.binary_build_ticks))
        .raw(",\"json_serialization_ms\":").number(to_ms(last_perf.json_serialization_ticks))
        .raw(",\"shared_memory_publish_ms\":").number(to_ms(last_perf.shared_memory_publish_ticks))
        .raw(",\"total_ms\":").number(total_ms).raw("}")
        .raw(",\"unverified_passenger_trains\":").integer(quality.unverified_passenger_trains)
        .raw(",\"missing_seat_entities\":").integer(quality.missing_seat_entities)
        .raw(",\"first_unverified_vehicle\":").integer(quality.first_vehicle)
        .raw(",\"first_expected_passengers\":").integer(quality.first_expected)
        .raw(",\"first_assigned_passengers\":").integer(quality.first_assigned)
        .raw(",\"load_scope\":\"TRAIN_TOTALS\",\"part_loads_sampled\":false")
        .raw(",\"collector_revision\":\"native-v2-train-load-totals\"")
        .raw(",\"status\":").string(error ? error : "OK").raw("}");
    publish(c.epoch, "native-telemetry-performance.json", status.text.data(), status.text.size());
}
// A layout mismatch must never unwind through a game hook. Stop this reader
// on an access violation; do not hide the error by publishing a stale frame.
void guarded_sample(void* system, void* engine) {
    __try { sample(system, engine); }
    __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) { faulted = true; }
}
}
static void run_sample(void* system, void* engine) noexcept {
    if (!TryAcquireSRWLockExclusive(&sample_lock)) return;
    if (!faulted) {
        try {
            guarded_sample(system, engine);
            if (faulted && get_context && publish) {
                Tpf2NativeTelemetryContext c;
                if (get_context(&c)) {
                    Json status; status.raw("{\"schema_version\":1,\"status\":\"NATIVE_MEMORY_READ_FAULT\",\"session_id\":").string(c.session)
                        .raw(",\"generated_at\":").integer(std::time(nullptr)).raw("}");
                    publish(c.epoch, "native-telemetry-performance.json", status.text.data(), status.text.size());
                }
            }
        } catch (...) { faulted = true; }
    }
    ReleaseSRWLockExclusive(&sample_lock);
}
void after_vehicle_update(void* system, void* engine, int, float) noexcept {
    if (!barrier::observer.enabled.load()) run_sample(system, engine);
}
void barrier::after_step(void* engine) noexcept {
    run_sample(nullptr, engine);
}
void set_ticketing_snapshot_sink(TicketingSnapshotSink sink) noexcept {
    g_ticketing_sink.store(sink, std::memory_order_release);
}
}
