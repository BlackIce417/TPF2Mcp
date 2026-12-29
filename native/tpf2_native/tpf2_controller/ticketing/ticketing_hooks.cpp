#include "pch.h"
#include "ticketing_hooks.h"
#include "../hooks/detour.h"
#include "../telemetry/engine_barrier.h"
#include "../telemetry/native_telemetry.h"
#include <Windows.h>
#include <atomic>
#include <charconv>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <limits>

namespace tpf2::ticketing {
namespace {

// Verified RVAs for TransportFever2.exe SHA-256 782b904a...2585175c (ImageBase 0x140000000).
constexpr uintptr_t kPfLoopRva        = 0x90DC70; // 14 B prologue
constexpr uintptr_t kPushSegmentRva   = 0x96F5A0; // 16 B prologue
constexpr uintptr_t kFindPathLinesRva = 0x971BA0; // 19 B prologue
constexpr uintptr_t kPfCtorRva        = 0x90E210;
constexpr uintptr_t kPfDtorRva        = 0x90E5E0;
constexpr uintptr_t kPfMoveAssignRva  = 0x90D620;
constexpr uintptr_t kVecDtorRva       = 0xD7AE0;
constexpr uintptr_t kCacheDtorRva     = 0x555540;
constexpr uintptr_t kHasComponentRva  = 0x23DF7D0;
constexpr uintptr_t kGetSeatCompRva   = 0xC6040;
constexpr uintptr_t kEmptyGroupRva    = 0x2F18670;
constexpr uintptr_t kSimCargoTypeRva  = 0x41D13D8;

constexpr unsigned char kPfLoopBytes[14] = {
    0x48,0x8b,0xc4,0x56,0x57,0x41,0x56,0x48,0x81,0xec,0xa0,0x00,0x00,0x00
};
constexpr unsigned char kPushSegBytes[16] = {
    0x48,0x89,0x5c,0x24,0x18,0x55,0x56,0x57,0x41,0x56,0x41,0x57,0x48,0x83,0xec,0x40
};
constexpr unsigned char kFindPathLinesBytes[19] = {
    0x48,0x8b,0xc4,0x55,0x41,0x54,0x41,0x55,0x41,0x56,0x41,0x57,0x48,0x8d,0xa8,0x28,0xfd,0xff,0xff
};
constexpr unsigned char kPfCtorBytes[13] = {
    0x48,0x89,0x4c,0x24,0x08,0x56,0x57,0x41,0x54,0x41,0x56,0x41,0x57
};
constexpr unsigned char kPfDtorBytes[10] = {
    0x48,0x89,0x5c,0x24,0x08,0x57,0x48,0x83,0xec,0x20
};
constexpr unsigned char kPfMoveBytes[15] = {
    0x48,0x89,0x5c,0x24,0x08,0x48,0x89,0x74,0x24,0x10,0x48,0x89,0x7c,0x24,0x18
};
constexpr unsigned char kVecDtorBytes[12] = {
    0x40,0x53,0x48,0x83,0xec,0x20,0x48,0x8b,0xd9,0x48,0x8b,0x09
};
constexpr unsigned char kCacheDtorBytes[10] = {
    0x40,0x53,0x48,0x83,0xec,0x20,0x48,0x8b,0x41,0x18
};
constexpr unsigned char kHasCompBytes[10] = {
    0x48,0x89,0x5c,0x24,0x10,0x48,0x89,0x74,0x24,0x18
};
constexpr unsigned char kGetSeatBytes[10] = {
    0x48,0x89,0x5c,0x24,0x08,0x57,0x48,0x83,0xec,0x20
};

using PfLoopFn = int64_t (*)(void*, void*, int32_t, int32_t, void*, uint64_t);
using PushSegmentFn = int64_t (*)(uint32_t*, void*, void*, void*, int32_t, float);
using FindPathLinesFn = void (*)(
    void*, int32_t, float, void*,
    const void*, uint64_t, uint64_t, uint64_t,
    uint64_t, uint64_t, uint64_t, uint64_t,
    uint64_t, uint64_t, int32_t, const void*,
    const void*, void*, void*);
using PfCtorFn = void* (*)(void*, void*, int64_t);
using PfDtorFn = void (*)(void*);
using PfMoveAssignFn = void* (*)(void*, void*);
using VecDtorFn = void (*)(void*);
using CacheDtorFn = void (*)(void*);
using HasCompFn = unsigned char (*)(const void*, const uint32_t*, void*);
using GetSeatCompFn = void* (*)(const void*, const uint32_t*, int32_t);

struct EngineBindings {
    uintptr_t base{};
    PfLoopFn original_pf_loop{};
    PushSegmentFn original_push_segment{};
    FindPathLinesFn find_path_lines{};
    PfCtorFn pf_ctor{};
    PfDtorFn pf_dtor{};
    PfMoveAssignFn pf_move_assign{};
    VecDtorFn vec_dtor{};
    CacheDtorFn cache_dtor{};
    HasCompFn has_comp{};
    GetSeatCompFn get_seat{};
    uintptr_t empty_group{};
    uintptr_t sim_cargo_type{};
};

EngineBindings g_api{};
SRWLOCK g_ledger_lock = SRWLOCK_INIT;
BPlusLedger g_ledger;
std::atomic_bool g_installed{false};
std::atomic_bool g_faulted{false};
std::atomic<const char*> g_status{"NOT_INSTALLED"};

struct ActiveDivertFilter {
    const BPlusLedger* ledger{};
    uint32_t source_line{};
};
thread_local const ActiveDivertFilter* g_tls_filter = nullptr;

struct FilterScope {
    const ActiveDivertFilter* prev;
    explicit FilterScope(const ActiveDivertFilter* f) noexcept : prev(g_tls_filter) { g_tls_filter = f; }
    ~FilterScope() { g_tls_filter = prev; }
    FilterScope(const FilterScope&) = delete;
};

struct alignas(8) NativeMt19937 {
    uint32_t x[624];
    uint64_t index;
    void seed(uint32_t s) noexcept {
        x[0] = s ? s : 5489u;
        for (uint32_t i = 1; i < 624; ++i) {
            x[i] = i + 1812433253u * (x[i - 1] ^ (x[i - 1] >> 30));
        }
        index = 624;
    }
};
static_assert(sizeof(NativeMt19937) == 2504 && offsetof(NativeMt19937, index) == 0x9C0);

struct alignas(16) PrivateExpanderCache {
    uint64_t fields[8]{};
    void init(uintptr_t empty_group) noexcept {
        std::memset(fields, 0, sizeof(fields));
        fields[0] = static_cast<uint64_t>(empty_group);
    }
};

struct LoopContext {
    uint64_t* pf;
    void*     engine;
    uint64_t* inputs;
    uint32_t  year;
    uint32_t  pad;
    uint64_t* v49;
};

struct SlotView {
    int32_t  from_line;
    int32_t  from_stop0;
    int32_t  from_stop1;
    uint32_t line_id;
    int32_t  stop0;
    int32_t  stop1;
    uint64_t path_begin;
    uint64_t path_end;
    uint64_t path_cap;
    float    cost;
    int32_t  move_mode;
    uint8_t  valid;
    uint8_t  pad[7];
};
static_assert(sizeof(SlotView) == 64);

constexpr float kFltMax = 3.402823466e+38f;
constexpr float kFltMaxThreshold = 3.4e38f;

bool matches_bytes(const unsigned char* p, const unsigned char* expected, size_t n) noexcept {
    __try {
        return std::memcmp(p, expected, n) == 0;
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return false;
    }
}

bool readable_ptr(const void* p, size_t n) noexcept {
    if (!p || !n) return false;
    MEMORY_BASIC_INFORMATION m{};
    if (!VirtualQuery(p, &m, sizeof(m)) || m.State != MEM_COMMIT ||
        (m.Protect & (PAGE_NOACCESS | PAGE_GUARD))) {
        return false;
    }
    const uintptr_t begin = reinterpret_cast<uintptr_t>(p);
    const uintptr_t base = reinterpret_cast<uintptr_t>(m.BaseAddress);
    return begin >= base && (begin - base) <= m.RegionSize && n <= m.RegionSize - (begin - base);
}

int64_t qpc_now() noexcept {
    LARGE_INTEGER v{};
    QueryPerformanceCounter(&v);
    return v.QuadPart;
}

double qpc_to_ms(int64_t ticks) noexcept {
    LARGE_INTEGER freq{};
    QueryPerformanceFrequency(&freq);
    return freq.QuadPart ? (static_cast<double>(ticks) * 1000.0 / static_cast<double>(freq.QuadPart)) : 0.0;
}

int64_t push_segment_hook(uint32_t* expander, void* path_finder, void* line_section_data,
                          void* visited_stations, int32_t prev_idx, float base_cost)
{
    auto guard = DetourManager::Instance().adopt_hook_call();
    const ActiveDivertFilter* filter = g_tls_filter;
    if (!filter) {
        return g_api.original_push_segment(expander, path_finder, line_section_data,
                                           visited_stations, prev_idx, base_cost);
    }
    // Only runs on the single simulation thread inside our isolated secondary FindPathLines call.
    if (expander && line_section_data) {
        const uint32_t cargo_type = expander[14]; // offset +56 == CargoTypeId
        if (cargo_type == 0) {
            const uint32_t line_id = *reinterpret_cast<const uint32_t*>(line_section_data);
            const int16_t stop0 = *reinterpret_cast<const int16_t*>(
                static_cast<const unsigned char*>(line_section_data) + 4);
            const int16_t stop1 = *reinterpret_cast<const int16_t*>(
                static_cast<const unsigned char*>(line_section_data) + 6);
            if (filter->ledger->should_block_in_secondary_search(filter->source_line, line_id, stop0, stop1)) {
                return 0;
            }
        }
    }
    return g_api.original_push_segment(expander, path_finder, line_section_data,
                                       visited_stations, prev_idx, base_cost);
}

struct PrivateSearchResources {
    alignas(16) unsigned char path_finder[256]{};
    PrivateExpanderCache cache{};
    NativeMt19937 rng{};
    bool initialized{false};

    void ensure_init(uint32_t seed_val) {
        if (initialized) return;
        std::memset(path_finder, 0, sizeof(path_finder));
        uint64_t heuristic_dummy = 0;
        g_api.pf_ctor(path_finder, &heuristic_dummy, 256);
        cache.init(g_api.empty_group);
        rng.seed(seed_val);
        initialized = true;
    }
    ~PrivateSearchResources() {
        if (initialized) {
            g_api.cache_dtor(&cache);
            g_api.pf_dtor(path_finder);
        }
    }
};

void run_secondary_find_path_lines(
    PrivateSearchResources& res,
    const LoopContext* lc,
    const unsigned char* input_row,
    uint32_t entity_id,
    uint32_t source_line,
    SlotView& alt_out)
{
    std::memset(&alt_out, 0, sizeof(alt_out));
    alt_out.from_line = -1;
    alt_out.from_stop0 = -1;
    alt_out.from_stop1 = -1;
    alt_out.line_id = UINT32_MAX;
    alt_out.stop0 = -1;
    alt_out.stop1 = -1;
    alt_out.cost = kFltMax;
    alt_out.move_mode = 2;

    const uint64_t* pf = lc->pf;
    const uint64_t tp_net_data = *reinterpret_cast<const uint64_t*>(pf[1] + 32);
    const uint64_t edge_info = pf[7] + 16;
    const uint64_t edge2st = pf[2] + 72;
    const uint64_t node2stops = pf[3] + 96;
    const uint64_t stop2stops = pf[4] + 432;
    const uint64_t line_cargo = pf[5] + 640;
    const uint64_t edge2st_cost = pf[8] + 200;
    const uint64_t st2st_dist = pf[8] + 248;
    const uint64_t st2group = pf[9] + 160;
    const int32_t cargo_type = *reinterpret_cast<const int32_t*>(input_row + 144);
    const void* from_loe = input_row + 48;
    const void* to_edges = input_row + 96;

    // Match vanilla maxCost (6000.0 for cargo/type, 1200.0 for passenger).
    void* type_ptr = reinterpret_cast<void*>(g_api.sim_cargo_type);
    const float max_cost = g_api.has_comp(lc->engine, &entity_id, &type_ptr) ? 6000.0f : 1200.0f;
    const int32_t seed_hash = static_cast<int32_t>(entity_id * 2654435761u);

    ActiveDivertFilter filter{&g_ledger, source_line};
    FilterScope scope(&filter);
    g_api.find_path_lines(
        &alt_out,
        seed_hash,
        max_cost,
        res.path_finder,
        lc->engine,
        tp_net_data,
        edge_info,
        edge2st,
        node2stops,
        stop2stops,
        line_cargo,
        edge2st_cost,
        st2st_dist,
        st2group,
        cargo_type,
        from_loe,
        to_edges,
        &res.cache,
        &res.rng);

    if (alt_out.path_begin == alt_out.path_end) {
        alt_out.cost = kFltMax;
    }
}

void evaluate_batch_unlocked(const LoopContext* lc, int32_t total_tasks) {
    if (!lc || total_tasks <= 0 || (total_tasks % 3) != 0) return;
    if (!lc->pf || !lc->engine || !lc->inputs || !lc->v49) return;
    const int32_t num_rows = total_tasks / 3;
    const unsigned char* inputs_begin = reinterpret_cast<const unsigned char*>(lc->inputs[0]);
    const unsigned char* inputs_end = reinterpret_cast<const unsigned char*>(lc->inputs[1]);
    unsigned char* rows_begin = reinterpret_cast<unsigned char*>(lc->v49[0]);
    if (!inputs_begin || !rows_begin || inputs_end < inputs_begin) return;
    if (static_cast<int64_t>((inputs_end - inputs_begin) / 160) < num_rows) return;

    const int64_t t0 = qpc_now();
    g_ledger.begin_batch();
    PrivateSearchResources search_res;

    for (int32_t i = 0; i < num_rows; ++i) {
        const unsigned char* input_row = inputs_begin + static_cast<size_t>(i) * 160;
        const int32_t cargo_type = *reinterpret_cast<const int32_t*>(input_row + 144);
        if (cargo_type != 0) continue; // PASSENGERS only.

        const uint32_t entity_id = *reinterpret_cast<const uint32_t*>(input_row + 152);
        ++g_ledger.mutable_stats().evaluated_passengers;

        // First-leg only: fromLineOrEdges.line == -1 and non-empty walk origin/dest edges.
        const int32_t from_line = *reinterpret_cast<const int32_t*>(input_row + 48);
        if (from_line != -1) {
            g_ledger.on_entity_repath(entity_id);
            continue;
        }
        const uint64_t from_e_begin = *reinterpret_cast<const uint64_t*>(input_row + 48 + 24);
        const uint64_t from_e_end = *reinterpret_cast<const uint64_t*>(input_row + 48 + 32);
        const uint64_t to_e_begin = *reinterpret_cast<const uint64_t*>(input_row + 96);
        const uint64_t to_e_end = *reinterpret_cast<const uint64_t*>(input_row + 104);
        if (from_e_begin == from_e_end || to_e_begin == to_e_end) {
            g_ledger.on_entity_repath(entity_id);
            continue;
        }

        unsigned char* row = rows_begin + static_cast<size_t>(i) * 192;
        auto* slot_walk = reinterpret_cast<SlotView*>(row + 0);
        auto* slot_car  = reinterpret_cast<SlotView*>(row + 64);
        auto* slot_line = reinterpret_cast<SlotView*>(row + 128);

        // Verify LINE slot is valid and finite.
        if (!slot_line->valid || slot_line->move_mode != 2 ||
            slot_line->path_begin == slot_line->path_end ||
            !std::isfinite(slot_line->cost) || slot_line->cost < 0.0f || slot_line->cost >= kFltMaxThreshold) {
            g_ledger.on_entity_repath(entity_id);
            continue;
        }

        // Compute best competing non-LINE mode (WALK / CAR).
        bool has_other = false;
        float c_other = kFltMax;
        if (slot_walk->valid && std::isfinite(slot_walk->cost) &&
            slot_walk->cost >= 0.0f && slot_walk->cost < kFltMaxThreshold) {
            has_other = true;
            c_other = slot_walk->cost;
        }
        if (slot_car->valid && std::isfinite(slot_car->cost) &&
            slot_car->cost >= 0.0f && slot_car->cost < kFltMaxThreshold) {
            if (!has_other || slot_car->cost < c_other) {
                has_other = true;
                c_other = slot_car->cost;
            }
        }

        // Native merge rule: LINE wins strictly only if no earlier slot (WALK/CAR) has cost <= C_line.
        if (has_other && c_other <= slot_line->cost) {
            g_ledger.on_entity_repath(entity_id);
            continue;
        }

        const uint32_t source_line = slot_line->line_id;
        const int32_t source_stop0 = slot_line->stop0;
        const int32_t source_stop1 = slot_line->stop1;

        const SourceCheck check = g_ledger.evaluate_source(entity_id, source_line, source_stop0, source_stop1);
        if (!check.is_controlled_rail || !check.allowlist_permitted || !check.source_quota_known) {
            continue;
        }
        if (check.source_quota > 0) {
            // Source still has seats -> in Active mode, reserve 1 seat on source so herd waves see exhaustion.
            g_ledger.reserve_source_seat(entity_id, source_line, source_stop0, source_stop1);
            continue;
        }
        if (!check.has_parallel_with_seats) {
            // Source is full and no parallel rail line has seats -> keep native L1 fallback cleanly.
            continue;
        }

        // Isolated secondary search on sim thread using private PathFinder + Cache + MT19937.
        ++g_ledger.mutable_stats().secondary_searches;
        search_res.ensure_init(entity_id ^ static_cast<uint32_t>(g_ledger.game_time_ms()));

        SlotView alt_out{};
        run_secondary_find_path_lines(search_res, lc, input_row, entity_id, source_line, alt_out);

        bool commit = false;
        if (alt_out.move_mode == 2 && alt_out.path_begin != alt_out.path_end &&
            std::isfinite(alt_out.cost) && alt_out.cost >= 0.0f && alt_out.cost < kFltMaxThreshold) {
            commit = g_ledger.evaluate_and_commit_diversion(
                entity_id,
                source_line, source_stop0, source_stop1,
                alt_out.line_id, alt_out.stop0, alt_out.stop1,
                slot_line->cost, alt_out.cost, has_other, c_other);
        }

        if (commit) {
            // Move-assign alt_out into slot_line using the engine's exact move routine (frees old path, zeroes alt_out).
            g_api.pf_move_assign(slot_line, &alt_out);
        }
        // Always release any remaining path vector owned by alt_out via engine's exact allocator.
        g_api.vec_dtor(&alt_out.path_begin);
    }

    g_ledger.end_batch(qpc_to_ms(qpc_now() - t0));
}

bool guarded_evaluate_batch(const LoopContext* lc, int32_t total_tasks) noexcept {
    __try {
        evaluate_batch_unlocked(lc, total_tasks);
        return true;
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return false;
    }
}

int64_t pf_loop_hook(void* pool, void* ctx, int32_t total_tasks, int32_t chunk, void* a5, uint64_t a6)
{
    auto guard = DetourManager::Instance().adopt_hook_call();
    // 1. Always execute 100% unmodified vanilla pathfinding first.
    const int64_t result = g_api.original_pf_loop(pool, ctx, total_tasks, chunk, a5, a6);

    // 2. Check safety gates before touching anything.
    if (!g_installed.load(std::memory_order_acquire) || g_faulted.load(std::memory_order_acquire)) {
        return result;
    }
    if (native_telemetry::barrier::observer.blocked() != nullptr) {
        return result;
    }
    if (GetCurrentThreadId() != native_telemetry::barrier::observer.owner.load(std::memory_order_acquire)) {
        return result;
    }

    AcquireSRWLockExclusive(&g_ledger_lock);
    const Mode mode = g_ledger.config().mode;
    if (mode != Mode::Off && g_ledger.snapshot_ready()) {
        if (!guarded_evaluate_batch(reinterpret_cast<const LoopContext*>(ctx), total_tasks)) {
            g_faulted.store(true, std::memory_order_release);
            g_status.store("RUNTIME_MEMORY_FAULT", std::memory_order_release);
            Config off = g_ledger.config();
            off.mode = Mode::Off;
            g_ledger.set_config(off, false);
        }
    }
    ReleaseSRWLockExclusive(&g_ledger_lock);
    return result;
}

bool guarded_read_seat(void* system, void* engine, uint32_t entity_id,
                       uint32_t& line_id, int32_t& stop_index) noexcept
{
    __try {
        if (!system || !engine || !g_api.get_seat) return false;
        const int32_t seat_cti = *reinterpret_cast<const int32_t*>(
            static_cast<const unsigned char*>(system) + 136);
        if (seat_cti < 0) return false;
        void* seat = g_api.get_seat(engine, &entity_id, seat_cti);
        if (!seat) return false;
        line_id = *reinterpret_cast<const uint32_t*>(seat);
        stop_index = *reinterpret_cast<const int32_t*>(static_cast<const unsigned char*>(seat) + 4);
        return true;
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return false;
    }
}

bool guarded_read_entity(void* entity_ptr, uint32_t& entity_id) noexcept {
    __try {
        if (!entity_ptr) return false;
        entity_id = *reinterpret_cast<const uint32_t*>(entity_ptr);
        return true;
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return false;
    }
}

const char* mode_name(Mode m) noexcept {
    switch (m) {
        case Mode::Off: return "OFF";
        case Mode::Shadow: return "SHADOW";
        case Mode::Active: return "ACTIVE";
        default: return "UNKNOWN";
    }
}

struct JsonBuilder {
    std::string s;
    JsonBuilder& raw(const char* v) { s += v; return *this; }
    JsonBuilder& i64(int64_t v) { char b[32]; auto r = std::to_chars(b, b + sizeof(b), v); s.append(b, r.ptr); return *this; }
    JsonBuilder& u64(uint64_t v) { char b[32]; auto r = std::to_chars(b, b + sizeof(b), v); s.append(b, r.ptr); return *this; }
    JsonBuilder& f64(double v) {
        if (!std::isfinite(v)) return raw("null");
        char b[64]; auto r = std::to_chars(b, b + sizeof(b), v); s.append(b, r.ptr); return *this;
    }
    JsonBuilder& b(bool v) { return raw(v ? "true" : "false"); }
    JsonBuilder& str(const char* v) {
        raw("\"");
        if (v) {
            for (const unsigned char* p = reinterpret_cast<const unsigned char*>(v); *p; ++p) {
                if (*p == '"' || *p == '\\') { s += '\\'; s += static_cast<char>(*p); }
                else if (*p >= 32) s += static_cast<char>(*p);
            }
        }
        return raw("\"");
    }
};

} // namespace

void install_hooks() noexcept {
    if (g_installed.load(std::memory_order_acquire)) return;
    if (!native_telemetry::barrier::exe_verified()) {
        g_status.store("EXE_SHA256_MISMATCH", std::memory_order_release);
        return;
    }
    auto* base = reinterpret_cast<unsigned char*>(GetModuleHandleW(nullptr));
    if (!base) {
        g_status.store("NO_MODULE_BASE", std::memory_order_release);
        return;
    }

    // Verify ALL hooked and called engine functions before touching any code byte.
    if (!matches_bytes(base + kPfLoopRva, kPfLoopBytes, sizeof(kPfLoopBytes)) ||
        !matches_bytes(base + kPushSegmentRva, kPushSegBytes, sizeof(kPushSegBytes)) ||
        !matches_bytes(base + kFindPathLinesRva, kFindPathLinesBytes, sizeof(kFindPathLinesBytes)) ||
        !matches_bytes(base + kPfCtorRva, kPfCtorBytes, sizeof(kPfCtorBytes)) ||
        !matches_bytes(base + kPfDtorRva, kPfDtorBytes, sizeof(kPfDtorBytes)) ||
        !matches_bytes(base + kPfMoveAssignRva, kPfMoveBytes, sizeof(kPfMoveBytes)) ||
        !matches_bytes(base + kVecDtorRva, kVecDtorBytes, sizeof(kVecDtorBytes)) ||
        !matches_bytes(base + kCacheDtorRva, kCacheDtorBytes, sizeof(kCacheDtorBytes)) ||
        !matches_bytes(base + kHasComponentRva, kHasCompBytes, sizeof(kHasCompBytes)) ||
        !matches_bytes(base + kGetSeatCompRva, kGetSeatBytes, sizeof(kGetSeatBytes))) {
        g_status.store("SIGNATURE_MISMATCH", std::memory_order_release);
        return;
    }

    g_api.base = reinterpret_cast<uintptr_t>(base);
    g_api.find_path_lines = reinterpret_cast<FindPathLinesFn>(base + kFindPathLinesRva);
    g_api.pf_ctor         = reinterpret_cast<PfCtorFn>(base + kPfCtorRva);
    g_api.pf_dtor         = reinterpret_cast<PfDtorFn>(base + kPfDtorRva);
    g_api.pf_move_assign  = reinterpret_cast<PfMoveAssignFn>(base + kPfMoveAssignRva);
    g_api.vec_dtor        = reinterpret_cast<VecDtorFn>(base + kVecDtorRva);
    g_api.cache_dtor      = reinterpret_cast<CacheDtorFn>(base + kCacheDtorRva);
    g_api.has_comp        = reinterpret_cast<HasCompFn>(base + kHasComponentRva);
    g_api.get_seat        = reinterpret_cast<GetSeatCompFn>(base + kGetSeatCompRva);
    g_api.empty_group     = reinterpret_cast<uintptr_t>(base + kEmptyGroupRva);
    g_api.sim_cargo_type  = reinterpret_cast<uintptr_t>(base + kSimCargoTypeRva);

    // Irreversibly pin process-lifetime residency BEFORE making any ticketing hook reachable.
    auto& mgr = DetourManager::Instance();
    mgr.mark_sticky_resident();

    try {
        // Install PushSegment first (completely passive while g_tls_filter == nullptr),
        // then PathFactory::Compute loop barrier.
        const int ok_push = mgr.install_detour(
            base + kPushSegmentRva, kPushSegBytes, sizeof(kPushSegBytes),
            reinterpret_cast<void*>(&push_segment_hook),
            reinterpret_cast<void**>(&g_api.original_push_segment),
            "TICKETING_PUSH_SEGMENT_MISMATCH");
        if (!ok_push) {
            g_status.store("PUSH_SEGMENT_INSTALL_FAILED", std::memory_order_release);
            return;
        }
        const int ok_loop = mgr.install_detour(
            base + kPfLoopRva, kPfLoopBytes, sizeof(kPfLoopBytes),
            reinterpret_cast<void*>(&pf_loop_hook),
            reinterpret_cast<void**>(&g_api.original_pf_loop),
            "TICKETING_PF_LOOP_MISMATCH");
        if (!ok_loop) {
            g_status.store("PF_LOOP_INSTALL_FAILED", std::memory_order_release);
            return;
        }
        g_installed.store(true, std::memory_order_release);
        g_status.store("INSTALLED_SHADOW_DEFAULT", std::memory_order_release);
        native_telemetry::barrier::terminal_added_cb.store(&on_terminal_added, std::memory_order_release);
        native_telemetry::barrier::terminal_removed_cb.store(&on_terminal_removed, std::memory_order_release);
        native_telemetry::set_ticketing_snapshot_sink(
            [](uint64_t epoch, int64_t game_time_ms, const char* session_id, uint64_t sample_sequence,
               const std::vector<ControlledLineInput>& lines,
               const std::vector<TrainInput>& trains,
               const std::vector<WaitingInput>& waiting_queues) noexcept -> std::string {
                on_step_snapshot(epoch, game_time_ms, lines, trains, waiting_queues);
                try {
                    return build_status_json(session_id, sample_sequence, game_time_ms);
                } catch (...) {
                    return {};
                }
            });
    } catch (...) {
        g_status.store("INSTALL_EXCEPTION", std::memory_order_release);
    }
}

void disable_logically() noexcept {
    AcquireSRWLockExclusive(&g_ledger_lock);
    Config cfg = g_ledger.config();
    cfg.mode = Mode::Off;
    g_ledger.set_config(cfg, false);
    ReleaseSRWLockExclusive(&g_ledger_lock);
}

bool hooks_installed() noexcept { return g_installed.load(std::memory_order_acquire); }
bool is_faulted() noexcept { return g_faulted.load(std::memory_order_acquire); }
const char* install_status() noexcept { return g_status.load(std::memory_order_acquire); }

void on_step_snapshot(
    uint64_t epoch,
    int64_t game_time_ms,
    const std::vector<ControlledLineInput>& lines,
    const std::vector<TrainInput>& trains,
    const std::vector<WaitingInput>& waiting_queues) noexcept
{
    if (g_faulted.load(std::memory_order_acquire)) return;
    AcquireSRWLockExclusive(&g_ledger_lock);
    try {
        g_ledger.refresh_snapshot(epoch, game_time_ms, lines, trains, waiting_queues);
    } catch (...) {
        g_faulted.store(true, std::memory_order_release);
        g_status.store("SNAPSHOT_REFRESH_EXCEPTION", std::memory_order_release);
    }
    ReleaseSRWLockExclusive(&g_ledger_lock);
}

void on_terminal_added(void* system, void* engine, void* entity_ptr) noexcept {
    if (!g_installed.load(std::memory_order_acquire) || g_faulted.load(std::memory_order_acquire)) return;
    uint32_t entity_id = 0;
    if (!guarded_read_entity(entity_ptr, entity_id)) return;
    bool has_pending = false;
    AcquireSRWLockShared(&g_ledger_lock);
    has_pending = g_ledger.has_pending_reservation(entity_id);
    ReleaseSRWLockShared(&g_ledger_lock);
    if (!has_pending) return;

    uint32_t line_id = 0;
    int32_t stop_index = -1;
    if (!guarded_read_seat(system, engine, entity_id, line_id, stop_index)) return;
    AcquireSRWLockExclusive(&g_ledger_lock);
    try {
        g_ledger.on_terminal_entity_added(entity_id, line_id, stop_index);
    } catch (...) {}
    ReleaseSRWLockExclusive(&g_ledger_lock);
}

void on_terminal_removed(void* entity_ptr) noexcept {
    if (!g_installed.load(std::memory_order_acquire) || g_faulted.load(std::memory_order_acquire)) return;
    uint32_t entity_id = 0;
    if (!guarded_read_entity(entity_ptr, entity_id)) return;
    bool has_res = false;
    AcquireSRWLockShared(&g_ledger_lock);
    has_res = g_ledger.has_reservation(entity_id);
    ReleaseSRWLockShared(&g_ledger_lock);
    if (!has_res) return;

    AcquireSRWLockExclusive(&g_ledger_lock);
    try {
        g_ledger.on_terminal_entity_removed(entity_id);
    } catch (...) {}
    ReleaseSRWLockExclusive(&g_ledger_lock);
}

std::string build_status_json(const char* session_id, uint64_t sample_sequence, int64_t game_time_ms) {
    JsonBuilder j;
    j.s.reserve(2048);
    AcquireSRWLockShared(&g_ledger_lock);
    const Config cfg = g_ledger.config();
    const Stats st = g_ledger.stats();
    uint32_t pending = 0, waiting = 0, leaving = 0;
    g_ledger.count_reservation_states(pending, waiting, leaving);
    const size_t ctrl_lines = g_ledger.controlled_line_count();
    const size_t par_ods = g_ledger.parallel_od_pair_count();
    const bool ready = g_ledger.snapshot_ready();
    const auto decisions = g_ledger.recent_decisions();
    ReleaseSRWLockShared(&g_ledger_lock);

    const char* barrier_blk = native_telemetry::barrier::observer.blocked();
    j.raw("{\"schema_version\":1,\"session_id\":").str(session_id)
     .raw(",\"generated_at\":").i64(std::time(nullptr))
     .raw(",\"sample_sequence\":").u64(sample_sequence)
     .raw(",\"game_time\":").i64(game_time_ms)
     .raw(",\"mode\":").str(mode_name(cfg.mode))
     .raw(",\"hooks_installed\":").b(hooks_installed())
     .raw(",\"sticky_resident\":").b(DetourManager::Instance().is_sticky_resident())
     .raw(",\"faulted\":").b(is_faulted())
     .raw(",\"install_status\":").str(install_status())
     .raw(",\"snapshot_ready\":").b(ready)
     .raw(",\"thread_fuse_ok\":").b(barrier_blk == nullptr)
     .raw(",\"thread_fuse_reason\":").str(barrier_blk ? barrier_blk : "OK")
     .raw(",\"config\":{\"max_cost_ratio\":").f64(cfg.max_cost_ratio)
     .raw(",\"max_cost_delta\":").f64(cfg.max_cost_delta)
     .raw(",\"mode_margin\":").f64(cfg.mode_margin)
     .raw(",\"safety_margin\":").i64(cfg.safety_margin)
     .raw(",\"pending_ttl_ms\":").i64(cfg.pending_ttl_ms)
     .raw(",\"od_allowlist_count\":").u64(cfg.od_allowlist.size())
     .raw(",\"line_allowlist_count\":").u64(cfg.line_allowlist.size())
     .raw("},\"ledger\":{\"controlled_lines\":").u64(ctrl_lines)
     .raw(",\"parallel_od_pairs\":").u64(par_ods)
     .raw(",\"reservations_pending\":").u64(pending)
     .raw(",\"reservations_waiting\":").u64(waiting)
     .raw(",\"reservations_leaving\":").u64(leaving)
     .raw("},\"stats\":{\"snapshot_refreshes\":").u64(st.snapshot_refreshes)
     .raw(",\"batches\":").u64(st.batches)
     .raw(",\"evaluated_passengers\":").u64(st.evaluated_passengers)
     .raw(",\"native_rail_winners\":").u64(st.native_rail_winners)
     .raw(",\"source_had_seats\":").u64(st.source_had_seats)
     .raw(",\"source_quota_unknown\":").u64(st.source_quota_unknown)
     .raw(",\"source_overflows\":").u64(st.source_overflows)
     .raw(",\"no_parallel_rail\":").u64(st.no_parallel_rail)
     .raw(",\"secondary_searches\":").u64(st.secondary_searches)
     .raw(",\"shadow_would_divert\":").u64(st.shadow_would_divert)
     .raw(",\"active_diverted\":").u64(st.active_diverted)
     .raw(",\"blocked_no_parallel_seats\":").u64(st.blocked_no_parallel_seats)
     .raw(",\"blocked_by_mode_gate\":").u64(st.blocked_by_mode_gate)
     .raw(",\"blocked_by_allowlist\":").u64(st.blocked_by_allowlist)
     .raw(",\"blocked_corridor_mismatch\":").u64(st.blocked_corridor_mismatch)
     .raw(",\"blocked_non_rail\":").u64(st.blocked_non_rail)
     .raw(",\"reservations_created_source\":").u64(st.reservations_created_source)
     .raw(",\"reservations_created_divert\":").u64(st.reservations_created_divert)
     .raw(",\"reservations_matched_waiting\":").u64(st.reservations_matched_waiting)
     .raw(",\"reservations_released\":").u64(st.reservations_released)
     .raw(",\"reservations_cancelled\":").u64(st.reservations_cancelled)
     .raw(",\"reservations_expired\":").u64(st.reservations_expired)
     .raw(",\"invalid_capacity_or_load\":").u64(st.invalid_capacity_or_load)
     .raw(",\"ambiguous_next_runs\":").u64(st.ambiguous_next_runs)
     .raw(",\"unassigned_queue_lines\":").u64(st.unassigned_queue_lines)
     .raw(",\"doors_unverified_trains\":").u64(st.doors_unverified_trains)
     .raw(",\"segment_oversell_count\":").u64(st.segment_oversell_count)
     .raw(",\"duplicate_reservation_count\":").u64(st.duplicate_reservation_count)
     .raw(",\"total_hook_ms\":").f64(st.total_hook_ms)
     .raw(",\"max_batch_ms\":").f64(st.max_batch_ms)
     .raw("},\"recent_decisions\":[");
    for (size_t i = 0; i < decisions.size(); ++i) {
        const auto& d = decisions[i];
        if (i) j.raw(",");
        j.raw("{\"t\":").i64(d.game_time_ms)
         .raw(",\"entity\":").u64(d.entity_id)
         .raw(",\"src_line\":").u64(d.source_line)
         .raw(",\"src_s0\":").i64(d.source_stop0)
         .raw(",\"src_s1\":").i64(d.source_stop1)
         .raw(",\"tgt_line\":").u64(d.target_line)
         .raw(",\"tgt_s0\":").i64(d.target_stop0)
         .raw(",\"tgt_s1\":").i64(d.target_stop1)
         .raw(",\"orig_grp\":").u64(d.origin_group)
         .raw(",\"dest_grp\":").u64(d.dest_group)
         .raw(",\"c1\":").f64(d.c1)
         .raw(",\"c2\":").f64(d.c2)
         .raw(",\"c_other\":").f64(d.has_other ? static_cast<double>(d.c_other) : std::numeric_limits<double>::quiet_NaN())
         .raw(",\"q1\":").i64(d.source_quota)
         .raw(",\"q2\":").i64(d.target_quota)
         .raw(",\"action\":").str(d.action)
         .raw(",\"reason\":").str(d.reason)
         .raw("}");
    }
    j.raw("]}");
    return j.s;
}

uint32_t handle_command(const Tpf2CommandSlot* command, char* detail, size_t detail_capacity) noexcept {
    if (!command || !detail || detail_capacity == 0) return TPF2_COMMAND_INTERNAL_ERROR;
    if (command->transaction_id != 0) return TPF2_COMMAND_TRANSACTION_CONFLICT;

    if (command->opcode == TPF2_CMD_GET_TICKETING_STATUS) {
        if (command->payload_size != 0) return TPF2_COMMAND_INVALID_PAYLOAD;
        AcquireSRWLockShared(&g_ledger_lock);
        const Config cfg = g_ledger.config();
        const Stats st = g_ledger.stats();
        const size_t ctrl_lines = g_ledger.controlled_line_count();
        const size_t par_ods = g_ledger.parallel_od_pair_count();
        const size_t res_count = g_ledger.active_reservation_count();
        ReleaseSRWLockShared(&g_ledger_lock);
        snprintf(detail, detail_capacity,
                 "mode=%s installed=%d faulted=%d lines=%zu par_od=%zu res=%zu shadow=%llu active=%llu mode_blk=%llu",
                 mode_name(cfg.mode), hooks_installed() ? 1 : 0, is_faulted() ? 1 : 0,
                 ctrl_lines, par_ods, res_count,
                 static_cast<unsigned long long>(st.shadow_would_divert),
                 static_cast<unsigned long long>(st.active_diverted),
                 static_cast<unsigned long long>(st.blocked_by_mode_gate));
        return TPF2_COMMAND_OK;
    }

    if (command->opcode == TPF2_CMD_SET_TICKETING_CONFIG) {
        if (command->payload_size != sizeof(Tpf2TicketingConfigPayload)) return TPF2_COMMAND_INVALID_PAYLOAD;
        const auto* p = reinterpret_cast<const Tpf2TicketingConfigPayload*>(command->payload);
        if (p->od_allowlist_count > TPF2_TICKETING_ALLOWLIST_CAPACITY ||
            p->line_allowlist_count > TPF2_TICKETING_ALLOWLIST_CAPACITY) {
            return TPF2_COMMAND_INVALID_PAYLOAD;
        }
        Config next{};
        next.mode = static_cast<Mode>(p->mode);
        next.max_cost_ratio = p->max_cost_ratio;
        next.max_cost_delta = p->max_cost_delta;
        next.mode_margin = p->mode_margin;
        next.safety_margin = p->safety_margin;
        next.pending_ttl_ms = p->pending_ttl_ms;
        if (!BPlusLedger::is_valid_config(next)) return TPF2_COMMAND_INVALID_PAYLOAD;
        if (next.mode == Mode::Active && (!hooks_installed() || is_faulted())) {
            snprintf(detail, detail_capacity, "CANNOT_ACTIVATE:%s", install_status());
            return TPF2_COMMAND_INTERNAL_ERROR;
        }
        try {
            for (uint32_t i = 0; i < p->od_allowlist_count; ++i) {
                if (!p->od_allowlist[i].origin_group || !p->od_allowlist[i].dest_group) {
                    return TPF2_COMMAND_INVALID_PAYLOAD;
                }
                next.od_allowlist.insert(OdPair{p->od_allowlist[i].origin_group, p->od_allowlist[i].dest_group});
            }
            for (uint32_t i = 0; i < p->line_allowlist_count; ++i) {
                if (!p->line_allowlist[i]) return TPF2_COMMAND_INVALID_PAYLOAD;
                next.line_allowlist.insert(p->line_allowlist[i]);
            }
            AcquireSRWLockExclusive(&g_ledger_lock);
            g_ledger.set_config(next, p->reset_stats != 0);
            ReleaseSRWLockExclusive(&g_ledger_lock);
        } catch (...) {
            return TPF2_COMMAND_INTERNAL_ERROR;
        }
        snprintf(detail, detail_capacity,
                 "TICKETING_CONFIG_UPDATED mode=%s k=%.2f dmax=%.1f eps=%.2f safety=%d od=%u lines=%u",
                 mode_name(next.mode), next.max_cost_ratio, next.max_cost_delta, next.mode_margin,
                 next.safety_margin, p->od_allowlist_count, p->line_allowlist_count);
        return TPF2_COMMAND_OK;
    }

    return TPF2_COMMAND_UNKNOWN_OPCODE;
}

} // namespace tpf2::ticketing
