#pragma once
#include <cstdint>
#include <deque>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace tpf2::ticketing {

enum class Mode : uint32_t {
    Off = 0,
    Shadow = 1,
    Active = 2,
};

enum class TrainState : uint8_t {
    Unknown = 0,
    Boarding = 1,
    Approaching = 2,
    EnRoute = 3,
    Closed = 4,
    Departed = 5,
    DoorsUnverified = 6,
    Depot = 7,
    Stopped = 8,
    OutOfService = 9,
};

enum class ReservationState : uint8_t {
    Pending = 0,
    Waiting = 1,
    LeavingTerminal = 2,
};

struct ControlledLineInput {
    uint32_t line_id{};
    std::vector<uint32_t> stop_groups;
};

struct TrainInput {
    uint32_t vehicle_id{};
    uint32_t line_id{};
    int32_t capacity{};
    int32_t load{};
    int32_t stop_index{-1};
    TrainState state{TrainState::Unknown};
    int32_t remaining_path_edges{-1};
    uint32_t current_edge_id{};
    int8_t current_edge_direction{-1}; // -1 unknown, 0 false, 1 true
    float current_edge_param{-1.0f};
};

struct WaitingInput {
    uint32_t line_id{};
    int32_t stop_index{};
    int32_t waiting_count{};
};

struct OdPair {
    uint32_t origin_group{};
    uint32_t dest_group{};
    bool operator==(const OdPair& o) const noexcept {
        return origin_group == o.origin_group && dest_group == o.dest_group;
    }
};

struct OdPairHash {
    size_t operator()(const OdPair& p) const noexcept {
        return (static_cast<size_t>(p.origin_group) << 32) ^ static_cast<size_t>(p.dest_group);
    }
};

struct LineStopKey {
    uint32_t line_id{};
    int32_t stop_index{};
    bool operator==(const LineStopKey& o) const noexcept {
        return line_id == o.line_id && stop_index == o.stop_index;
    }
};

struct LineStopKeyHash {
    size_t operator()(const LineStopKey& k) const noexcept {
        return (static_cast<size_t>(k.line_id) << 20) ^ static_cast<size_t>(static_cast<uint32_t>(k.stop_index));
    }
};

struct Config {
    Mode mode{Mode::Shadow};
    float max_cost_ratio{1.10f};     // k >= 1.0
    float max_cost_delta{300.0f};    // delta_max >= 0.0
    float mode_margin{1.0f};         // epsilon > 0.0
    int32_t safety_margin{0};        // S >= 0
    int64_t pending_ttl_ms{600000};  // 10 sim minutes
    std::unordered_set<OdPair, OdPairHash> od_allowlist;
    std::unordered_set<uint32_t> line_allowlist;
};

struct DecisionRecord {
    int64_t game_time_ms{};
    uint32_t entity_id{};
    uint32_t source_line{};
    int32_t source_stop0{-1};
    int32_t source_stop1{-1};
    uint32_t target_line{};
    int32_t target_stop0{-1};
    int32_t target_stop1{-1};
    uint32_t origin_group{};
    uint32_t dest_group{};
    float c1{};
    float c2{};
    float c_other{};
    bool has_other{};
    int32_t source_quota{-1};
    int32_t target_quota{-1};
    const char* action{"NONE"};
    const char* reason{"NONE"};
};

struct Stats {
    uint64_t snapshot_refreshes{};
    uint64_t batches{};
    uint64_t evaluated_passengers{};
    uint64_t native_rail_winners{};
    uint64_t source_had_seats{};
    uint64_t source_quota_unknown{};
    uint64_t source_overflows{};
    uint64_t no_parallel_rail{};
    uint64_t secondary_searches{};
    uint64_t shadow_would_divert{};
    uint64_t active_diverted{};
    uint64_t blocked_no_parallel_seats{};
    uint64_t blocked_by_mode_gate{};
    uint64_t blocked_by_allowlist{};
    uint64_t blocked_corridor_mismatch{};
    uint64_t blocked_non_rail{};
    uint64_t reservations_created_source{};
    uint64_t reservations_created_divert{};
    uint64_t reservations_matched_waiting{};
    uint64_t reservations_released{};
    uint64_t reservations_cancelled{};
    uint64_t reservations_expired{};
    uint64_t invalid_capacity_or_load{};
    uint64_t ambiguous_next_runs{};
    uint64_t unassigned_queue_lines{};
    uint64_t doors_unverified_trains{};
    uint64_t segment_oversell_count{};
    uint64_t duplicate_reservation_count{};
    double total_hook_ms{};
    double max_batch_ms{};
};

struct SourceCheck {
    bool is_controlled_rail{false};
    bool allowlist_permitted{false};
    bool source_quota_known{false};
    int32_t source_quota{-1};
    bool has_parallel_structure{false};
    bool has_parallel_with_seats{false};
    uint32_t origin_group{};
    uint32_t dest_group{};
};

struct Reservation {
    uint32_t entity_id{};
    uint32_t line_id{};
    int32_t stop0{-1};
    int32_t stop1{-1};
    uint32_t run_vehicle_id{};
    std::vector<int32_t> segments;
    ReservationState state{ReservationState::Pending};
    int64_t created_ms{};
    int64_t expires_ms{};
    bool diverted{false};
};

// Pure single-writer B+ directed-segment seat ledger.
// All game-thread mutations happen serially on the simulation thread.
class BPlusLedger {
public:
    static bool is_valid_config(const Config& cfg) noexcept;
    static std::vector<int32_t> directed_segments(size_t stop_count, int32_t stop0, int32_t stop1);
    static bool passes_mode_gate(const Config& cfg, float c1, float c2, bool has_other, float c_other) noexcept;

    void set_config(const Config& cfg, bool reset_stats = false);
    const Config& config() const noexcept { return config_; }

    void reset_session(uint64_t epoch);
    uint64_t epoch() const noexcept { return epoch_; }
    int64_t game_time_ms() const noexcept { return game_time_ms_; }
    bool snapshot_ready() const noexcept { return snapshot_ready_; }

    void refresh_snapshot(
        uint64_t epoch,
        int64_t game_time_ms,
        const std::vector<ControlledLineInput>& lines,
        const std::vector<TrainInput>& trains,
        const std::vector<WaitingInput>& waiting_queues);

    // Lifecycle hooks (called on sim thread).
    bool has_pending_reservation(uint32_t entity_id) const noexcept;
    bool has_reservation(uint32_t entity_id) const noexcept;
    void on_entity_repath(uint32_t entity_id);
    void on_terminal_entity_added(uint32_t entity_id, uint32_t actual_line, int32_t actual_stop);
    void on_terminal_entity_removed(uint32_t entity_id);

    // Batch lifecycle (clears per-batch shadow temporary deductions).
    void begin_batch();
    void end_batch(double elapsed_ms);

    // Read-only queries (using current snapshot + in-batch deductions).
    bool is_controlled_rail_line(uint32_t line_id) const noexcept;
    bool line_od_groups(uint32_t line_id, int32_t stop0, int32_t stop1,
                        uint32_t& out_origin, uint32_t& out_dest) const noexcept;

    // Returns -1 if quota is unknown/unverified, else >= 0.
    int32_t query_quota(uint32_t line_id, int32_t stop0, int32_t stop1, bool include_shadow_batch = false) const;

    SourceCheck evaluate_source(uint32_t entity_id, uint32_t source_line, int32_t stop0, int32_t stop1);

    // Used inside PushSegment filter during isolated secondary FindPathLines.
    bool should_block_in_secondary_search(uint32_t blocked_source_line,
                                          uint32_t cand_line, int32_t cand_stop0, int32_t cand_stop1) const;

    // Evaluates an alternative candidate produced by isolated secondary FindPathLines.
    // Returns true ONLY in Active mode when all gates pass and seat reservation commits atomically.
    bool evaluate_and_commit_diversion(
        uint32_t entity_id,
        uint32_t source_line, int32_t source_stop0, int32_t source_stop1,
        uint32_t target_line, int32_t target_stop0, int32_t target_stop1,
        float c1, float c2, bool has_other, float c_other);

    // Reserve on source line when source still has seats (Active mode) so herd waves account for seats.
    bool reserve_source_seat(uint32_t entity_id, uint32_t source_line, int32_t stop0, int32_t stop1);

    // Introspection for diagnostics / tests.
    const Stats& stats() const noexcept { return stats_; }
    Stats& mutable_stats() noexcept { return stats_; }
    size_t controlled_line_count() const noexcept { return lines_.size(); }
    size_t parallel_od_pair_count() const noexcept { return parallel_od_count_; }
    size_t active_reservation_count() const noexcept { return reservations_.size(); }
    void count_reservation_states(uint32_t& pending, uint32_t& waiting, uint32_t& leaving) const noexcept;
    const std::deque<DecisionRecord>& recent_decisions() const noexcept { return recent_decisions_; }

private:
    struct LineRecord {
        uint32_t line_id{};
        uint64_t layout_hash{};
        std::vector<uint32_t> stop_groups;
    };
    struct ParallelOption {
        uint32_t line_id{};
        int32_t stop0{};
        int32_t stop1{};
    };

    static uint64_t hash_stops(const std::vector<uint32_t>& stops) noexcept;
    void rebuild_parallel_index();
    void rebuild_free_seats();
    bool is_od_allowed(uint32_t source_line, uint32_t origin_group, uint32_t dest_group) const noexcept;
    void push_decision(const DecisionRecord& rec);
    bool commit_reservation_internal(uint32_t entity_id, uint32_t line_id, int32_t stop0, int32_t stop1, bool diverted);
    void cancel_reservation_internal(uint32_t entity_id);

    Config config_{};
    uint64_t epoch_{0};
    int64_t game_time_ms_{0};
    bool snapshot_ready_{false};

    std::unordered_map<uint32_t, LineRecord> lines_;
    std::unordered_map<OdPair, std::vector<ParallelOption>, OdPairHash> od_options_;
    size_t parallel_od_count_{0};

    std::unordered_map<uint32_t, TrainInput> trains_;       // vehicle_id -> TrainInput
    std::unordered_map<uint32_t, int32_t> first_stop_;      // vehicle_id -> first boardable stop
    std::unordered_map<LineStopKey, uint32_t, LineStopKeyHash> next_run_; // (line, stop) -> vehicle_id
    std::unordered_map<LineStopKey, int32_t, LineStopKeyHash> waiting_queues_;
    std::unordered_map<uint32_t, std::vector<int32_t>> free_seats_;       // vehicle_id -> free[stop]
    std::unordered_map<uint32_t, std::vector<int32_t>> shadow_deducted_;  // per-batch shadow-only deductions

    std::unordered_map<uint32_t, Reservation> reservations_; // entity_id -> Reservation
    Stats stats_{};
    std::deque<DecisionRecord> recent_decisions_;
};

} // namespace tpf2::ticketing
