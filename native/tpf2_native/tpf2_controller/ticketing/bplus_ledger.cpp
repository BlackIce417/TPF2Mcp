#include "pch.h"
#include "bplus_ledger.h"
#include <algorithm>
#include <cmath>
#include <limits>
#include <tuple>

namespace tpf2::ticketing {
namespace {
constexpr size_t kMaxRecentDecisions = 16;
constexpr float kFltMaxSentinel = 3.4e38f;

bool valid_finite_cost(float c) noexcept {
    return std::isfinite(c) && c >= 0.0f && c < kFltMaxSentinel;
}

int state_priority(TrainState s) noexcept {
    switch (s) {
        case TrainState::Closed:
        case TrainState::Departed:
            return -1;
        case TrainState::Boarding:
            return 0;
        case TrainState::Approaching:
            return 1;
        case TrainState::EnRoute:
            return 2;
        default:
            return 0;
    }
}

uint32_t resolve_edge_leader(
    const std::vector<uint32_t>& candidates,
    const std::unordered_map<uint32_t, TrainInput>& trains) noexcept
{
    if (candidates.empty()) return 0;
    auto first_it = trains.find(candidates[0]);
    if (first_it == trains.end()) return 0;
    const TrainInput& first = first_it->second;
    if (first.state != TrainState::Approaching && first.state != TrainState::EnRoute) return 0;
    if (first.remaining_path_edges <= 0 || first.current_edge_id == 0 || first.current_edge_direction < 0) return 0;

    float best = -1.0f;
    uint32_t leader = 0;
    for (uint32_t vid : candidates) {
        auto it = trains.find(vid);
        if (it == trains.end()) return 0;
        const TrainInput& t = it->second;
        if (t.state != first.state || t.stop_index != first.stop_index ||
            t.remaining_path_edges <= 0 || t.remaining_path_edges != first.remaining_path_edges ||
            t.current_edge_id == 0 || t.current_edge_id != first.current_edge_id ||
            t.current_edge_direction < 0 || t.current_edge_direction != first.current_edge_direction ||
            !std::isfinite(t.current_edge_param) || t.current_edge_param < 0.0f || t.current_edge_param > 1.0f) {
            return 0;
        }
        const float progress = t.current_edge_direction ? t.current_edge_param : (1.0f - t.current_edge_param);
        if (progress > best) {
            best = progress;
            leader = vid;
        } else if (progress == best) {
            leader = 0;
        }
    }
    return leader;
}
} // namespace

bool BPlusLedger::is_valid_config(const Config& cfg) noexcept {
    if (cfg.mode != Mode::Off && cfg.mode != Mode::Shadow && cfg.mode != Mode::Active) return false;
    if (!std::isfinite(cfg.max_cost_ratio) || cfg.max_cost_ratio < 1.0f || cfg.max_cost_ratio > 10.0f) return false;
    if (!std::isfinite(cfg.max_cost_delta) || cfg.max_cost_delta < 0.0f) return false;
    if (!std::isfinite(cfg.mode_margin) || cfg.mode_margin <= 0.0f) return false;
    if (cfg.safety_margin < 0 || cfg.safety_margin > 10000) return false;
    if (cfg.pending_ttl_ms <= 0 || cfg.pending_ttl_ms > 36000000LL) return false;
    return true;
}

std::vector<int32_t> BPlusLedger::directed_segments(size_t stop_count, int32_t stop0, int32_t stop1) {
    std::vector<int32_t> out;
    if (stop_count < 2 || stop0 < 0 || stop1 < 0 ||
        static_cast<size_t>(stop0) >= stop_count || static_cast<size_t>(stop1) >= stop_count ||
        stop0 == stop1) {
        return out;
    }
    int32_t cur = stop0;
    const int32_t n = static_cast<int32_t>(stop_count);
    for (int32_t step = 0; step < n && cur != stop1; ++step) {
        out.push_back(cur);
        cur = (cur + 1) % n;
    }
    if (cur != stop1) out.clear();
    return out;
}

bool BPlusLedger::passes_mode_gate(const Config& cfg, float c1, float c2, bool has_other, float c_other) noexcept {
    if (!is_valid_config(cfg)) return false;
    if (!valid_finite_cost(c1) || !valid_finite_cost(c2)) return false;
    float upper = (std::min)(cfg.max_cost_ratio * c1, c1 + cfg.max_cost_delta);
    if (!std::isfinite(upper)) return false;
    if (has_other) {
        if (!valid_finite_cost(c_other)) return false;
        const float other_bound = c_other - cfg.mode_margin;
        if (!std::isfinite(other_bound)) return false;
        upper = (std::min)(upper, other_bound);
        if (!(c2 < c_other)) return false;
    }
    return c2 <= upper;
}

uint64_t BPlusLedger::hash_stops(const std::vector<uint32_t>& stops) noexcept {
    uint64_t h = 0xcbf29ce484222325ULL;
    for (uint32_t g : stops) {
        h ^= g;
        h *= 0x100000001b3ULL;
    }
    h ^= stops.size();
    h *= 0x100000001b3ULL;
    return h;
}

void BPlusLedger::set_config(const Config& cfg, bool reset_stats) {
    if (!is_valid_config(cfg)) return;
    config_ = cfg;
    if (reset_stats) {
        stats_ = {};
        recent_decisions_.clear();
    }
    if (snapshot_ready_) {
        rebuild_free_seats();
    }
}

void BPlusLedger::reset_session(uint64_t epoch) {
    epoch_ = epoch;
    game_time_ms_ = 0;
    snapshot_ready_ = false;
    lines_.clear();
    od_options_.clear();
    parallel_od_count_ = 0;
    trains_.clear();
    first_stop_.clear();
    next_run_.clear();
    waiting_queues_.clear();
    free_seats_.clear();
    shadow_deducted_.clear();
    reservations_.clear();
    recent_decisions_.clear();
}

void BPlusLedger::rebuild_parallel_index() {
    od_options_.clear();
    parallel_od_count_ = 0;
    for (const auto& [lid, rec] : lines_) {
        const size_t n = rec.stop_groups.size();
        if (n < 2) continue;
        // Identify turnaround stops where prev == next group (cannot ride through a turn).
        std::vector<uint8_t> is_turn(n, 0);
        if (n >= 3) {
            for (size_t i = 0; i < n; ++i) {
                const uint32_t prev = rec.stop_groups[(i + n - 1) % n];
                const uint32_t next = rec.stop_groups[(i + 1) % n];
                if (prev == next) is_turn[i] = 1;
            }
        }
        for (size_t s0 = 0; s0 < n; ++s0) {
            const uint32_t orig = rec.stop_groups[s0];
            if (!orig) continue;
            for (size_t step = 1; step < n; ++step) {
                const size_t s1 = (s0 + step) % n;
                const uint32_t dest = rec.stop_groups[s1];
                if (!dest) break;
                if (dest == orig) break;
                od_options_[OdPair{orig, dest}].push_back(
                    ParallelOption{lid, static_cast<int32_t>(s0), static_cast<int32_t>(s1)});
                if (is_turn[s1]) break;
            }
        }
    }
    for (const auto& [od, opts] : od_options_) {
        uint32_t first_line = 0;
        bool has_two_lines = false;
        for (const auto& opt : opts) {
            if (!first_line) first_line = opt.line_id;
            else if (opt.line_id != first_line) { has_two_lines = true; break; }
        }
        if (has_two_lines) ++parallel_od_count_;
    }
}

void BPlusLedger::refresh_snapshot(
    uint64_t epoch,
    int64_t game_time_ms,
    const std::vector<ControlledLineInput>& lines,
    const std::vector<TrainInput>& trains,
    const std::vector<WaitingInput>& waiting_queues)
{
    if (epoch != epoch_) {
        reset_session(epoch);
    }
    if (game_time_ms < game_time_ms_) {
        // Save reload / clock rollback -> hard reset.
        reset_session(epoch);
    }
    game_time_ms_ = game_time_ms;
    ++stats_.snapshot_refreshes;

    // 1. Update controlled rail line index and detect any layout edits.
    std::unordered_map<uint32_t, LineRecord> next_lines;
    next_lines.reserve(lines.size());
    bool topology_changed = (lines.size() != lines_.size());
    std::unordered_set<uint32_t> changed_lines;
    for (const auto& in : lines) {
        if (!in.line_id || in.stop_groups.size() < 2) continue;
        bool ok = true;
        for (uint32_t g : in.stop_groups) {
            if (!g) { ok = false; break; }
        }
        if (!ok) continue;
        LineRecord rec{in.line_id, hash_stops(in.stop_groups), in.stop_groups};
        auto old_it = lines_.find(in.line_id);
        if (old_it == lines_.end() || old_it->second.layout_hash != rec.layout_hash) {
            topology_changed = true;
            changed_lines.insert(in.line_id);
        }
        next_lines.emplace(in.line_id, std::move(rec));
    }
    lines_.swap(next_lines);
    if (topology_changed) {
        rebuild_parallel_index();
    }

    // 2. Purge leaving / expired / topology-invalidated reservations.
    for (auto it = reservations_.begin(); it != reservations_.end();) {
        const auto& r = it->second;
        if (r.state == ReservationState::LeavingTerminal) {
            ++stats_.reservations_released;
            it = reservations_.erase(it);
        } else if (lines_.find(r.line_id) == lines_.end() || changed_lines.count(r.line_id)) {
            ++stats_.reservations_cancelled;
            it = reservations_.erase(it);
        } else if (r.state == ReservationState::Pending && game_time_ms_ >= r.expires_ms) {
            ++stats_.reservations_expired;
            it = reservations_.erase(it);
        } else {
            ++it;
        }
    }

    // 3. Load waiting queues (only valid controlled line/stop pairs).
    waiting_queues_.clear();
    waiting_queues_.reserve(waiting_queues.size());
    for (const auto& w : waiting_queues) {
        auto lit = lines_.find(w.line_id);
        if (lit == lines_.end()) continue;
        if (w.stop_index < 0 || static_cast<size_t>(w.stop_index) >= lit->second.stop_groups.size()) continue;
        if (w.waiting_count < 0) continue;
        waiting_queues_[LineStopKey{w.line_id, w.stop_index}] = w.waiting_count;
    }

    // 4. Rank trains to find unique next_run[(line_id, stop_index)].
    trains_.clear();
    first_stop_.clear();
    next_run_.clear();

    std::unordered_map<uint32_t, int> seen_vehicle;
    std::unordered_map<LineStopKey, bool, LineStopKeyHash> edges_comparable;
    for (const auto& t : trains) {
        ++seen_vehicle[t.vehicle_id];
        if (t.state == TrainState::Approaching || t.state == TrainState::EnRoute || t.state == TrainState::Boarding) {
            LineStopKey k{t.line_id, t.stop_index};
            auto it = edges_comparable.find(k);
            const bool has_edges = t.remaining_path_edges > 0;
            if (it == edges_comparable.end()) edges_comparable.emplace(k, has_edges);
            else it->second = it->second && has_edges;
        }
    }

    using Rank = std::tuple<int32_t, int32_t, int32_t>; // (delta, priority, progress)
    std::unordered_map<LineStopKey, Rank, LineStopKeyHash> ranks;
    std::unordered_map<LineStopKey, std::vector<uint32_t>, LineStopKeyHash> ties;
    std::unordered_set<uint32_t> uncertain_lines;
    std::unordered_set<LineStopKey, LineStopKeyHash> unknown_doors;

    for (const auto& t : trains) {
        auto lit = lines_.find(t.line_id);
        if (lit == lines_.end()) continue;
        const int32_t n = static_cast<int32_t>(lit->second.stop_groups.size());
        if (t.capacity <= 0 || t.load < 0 || t.load > t.capacity) {
            ++stats_.invalid_capacity_or_load;
            uncertain_lines.insert(t.line_id);
            continue;
        }
        if (t.stop_index < 0 || t.stop_index >= n || seen_vehicle[t.vehicle_id] != 1) {
            uncertain_lines.insert(t.line_id);
            continue;
        }
        if (t.state == TrainState::DoorsUnverified) {
            unknown_doors.insert(LineStopKey{t.line_id, t.stop_index});
            ++stats_.doors_unverified_trains;
        } else if (t.state != TrainState::Boarding && t.state != TrainState::Approaching &&
                   t.state != TrainState::EnRoute && t.state != TrainState::Closed &&
                   t.state != TrainState::Departed) {
            if (t.state != TrainState::Depot && t.state != TrainState::Stopped &&
                t.state != TrainState::OutOfService) {
                uncertain_lines.insert(t.line_id);
            }
            continue;
        }

        trains_.emplace(t.vehicle_id, t);
        const bool left = (t.state == TrainState::Closed || t.state == TrainState::Departed ||
                           t.state == TrainState::DoorsUnverified);
        const int32_t first = (t.stop_index + (left ? 1 : 0)) % n;
        first_stop_[t.vehicle_id] = first;

        int32_t progress = 0;
        if (t.state == TrainState::Approaching || t.state == TrainState::EnRoute) {
            auto eit = edges_comparable.find(LineStopKey{t.line_id, t.stop_index});
            if (eit != edges_comparable.end() && eit->second) {
                progress = t.remaining_path_edges;
            }
        }
        const int32_t prio = state_priority(t.state);
        for (int32_t delta = left ? 1 : 0; delta < n; ++delta) {
            const LineStopKey key{t.line_id, (t.stop_index + delta) % n};
            const Rank rank{delta, prio, progress};
            auto rit = ranks.find(key);
            if (rit == ranks.end() || rank < rit->second) {
                ranks[key] = rank;
                next_run_[key] = t.vehicle_id;
                ties.erase(key);
            } else if (rank == rit->second) {
                auto& vec = ties[key];
                if (vec.empty()) vec.push_back(next_run_[key]);
                vec.push_back(t.vehicle_id);
            }
        }
    }

    // Resolve ties strictly via directed edge leader; otherwise drop as ambiguous.
    for (const auto& [key, cands] : ties) {
        const uint32_t leader = resolve_edge_leader(cands, trains_);
        if (leader) {
            next_run_[key] = leader;
        } else {
            next_run_.erase(key);
            ++stats_.ambiguous_next_runs;
        }
    }

    // Remove uncertain lines and doors_unverified stops.
    for (auto it = next_run_.begin(); it != next_run_.end();) {
        if (uncertain_lines.count(it->first.line_id) || unknown_doors.count(it->first)) {
            it = next_run_.erase(it);
        } else {
            ++it;
        }
    }

    // If any stop with waiting > 0 has no unique next_run, conservatively block that whole line.
    std::unordered_set<uint32_t> unassigned_lines;
    for (const auto& [key, count] : waiting_queues_) {
        if (count > 0 && next_run_.find(key) == next_run_.end()) {
            unassigned_lines.insert(key.line_id);
        }
    }
    if (!unassigned_lines.empty()) {
        stats_.unassigned_queue_lines += unassigned_lines.size();
        for (auto it = next_run_.begin(); it != next_run_.end();) {
            if (unassigned_lines.count(it->first.line_id)) it = next_run_.erase(it);
            else ++it;
        }
    }

    // Cancel reservations referencing trains that vanished or switched line.
    for (auto it = reservations_.begin(); it != reservations_.end();) {
        auto tit = trains_.find(it->second.run_vehicle_id);
        if (tit == trains_.end() || tit->second.line_id != it->second.line_id) {
            ++stats_.reservations_cancelled;
            it = reservations_.erase(it);
        } else {
            ++it;
        }
    }

    rebuild_free_seats();
    snapshot_ready_ = true;
}

void BPlusLedger::rebuild_free_seats() {
    free_seats_.clear();
    for (const auto& [vid, t] : trains_) {
        auto lit = lines_.find(t.line_id);
        if (lit == lines_.end()) continue;
        const size_t n = lit->second.stop_groups.size();
        const int32_t base = t.capacity - t.load - config_.safety_margin;
        free_seats_.emplace(vid, std::vector<int32_t>(n, base));
    }

    auto queues = waiting_queues_;
    for (const auto& [eid, r] : reservations_) {
        if (r.state == ReservationState::LeavingTerminal) continue;
        auto fit = free_seats_.find(r.run_vehicle_id);
        if (fit == free_seats_.end()) continue;
        if (r.state == ReservationState::Waiting) {
            auto qit = queues.find(LineStopKey{r.line_id, r.stop0});
            if (qit != queues.end() && qit->second > 0) {
                --qit->second;
            }
        }
        auto& vec = fit->second;
        for (int32_t seg : r.segments) {
            if (seg >= 0 && static_cast<size_t>(seg) < vec.size()) {
                --vec[static_cast<size_t>(seg)];
            }
        }
    }

    for (auto& [vid, vec] : free_seats_) {
        auto tit = trains_.find(vid);
        auto fsit = first_stop_.find(vid);
        if (tit == trains_.end() || fsit == first_stop_.end()) continue;
        const uint32_t lid = tit->second.line_id;
        const int32_t n = static_cast<int32_t>(vec.size());
        const int32_t first = fsit->second;
        int32_t burden = 0;
        for (int32_t j = 0; j < n; ++j) {
            const int32_t i = (first + j) % n;
            const LineStopKey key{lid, i};
            auto nrit = next_run_.find(key);
            if (nrit != next_run_.end() && nrit->second == vid) {
                auto qit = queues.find(key);
                if (qit != queues.end() && qit->second > 0) {
                    burden += qit->second;
                }
            }
            const int32_t net = vec[static_cast<size_t>(i)] - burden;
            vec[static_cast<size_t>(i)] = net > 0 ? net : 0;
        }
    }
}

void BPlusLedger::cancel_reservation_internal(uint32_t entity_id) {
    auto it = reservations_.find(entity_id);
    if (it == reservations_.end()) return;
    if (it->second.state == ReservationState::Pending) {
        // Restore segments on the vehicle immediately if present in current free_seats_?
        // Conservative: erase and rebuild free_seats_ only when needed or leave safe until refresh.
        // For exactness within the same tick, erase and add back +1 up to capacity if in Pending.
        auto fit = free_seats_.find(it->second.run_vehicle_id);
        if (fit != free_seats_.end()) {
            for (int32_t seg : it->second.segments) {
                if (seg >= 0 && static_cast<size_t>(seg) < fit->second.size()) {
                    ++fit->second[static_cast<size_t>(seg)];
                }
            }
        }
    }
    reservations_.erase(it);
    ++stats_.reservations_cancelled;
}

void BPlusLedger::on_entity_repath(uint32_t entity_id) {
    auto it = reservations_.find(entity_id);
    if (it != reservations_.end() && it->second.state == ReservationState::Pending) {
        cancel_reservation_internal(entity_id);
    }
}

bool BPlusLedger::has_pending_reservation(uint32_t entity_id) const noexcept {
    auto it = reservations_.find(entity_id);
    return it != reservations_.end() && it->second.state == ReservationState::Pending;
}

bool BPlusLedger::has_reservation(uint32_t entity_id) const noexcept {
    return reservations_.find(entity_id) != reservations_.end();
}

void BPlusLedger::on_terminal_entity_added(uint32_t entity_id, uint32_t actual_line, int32_t actual_stop) {
    auto it = reservations_.find(entity_id);
    if (it == reservations_.end()) return;
    if (it->second.state != ReservationState::Pending) return;
    if (actual_line == it->second.line_id && actual_stop == it->second.stop0) {
        it->second.state = ReservationState::Waiting;
        ++stats_.reservations_matched_waiting;
    } else {
        // Passenger entered a different line/stop than reserved -> cancel stale reservation.
        cancel_reservation_internal(entity_id);
    }
}

void BPlusLedger::on_terminal_entity_removed(uint32_t entity_id) {
    auto it = reservations_.find(entity_id);
    if (it == reservations_.end()) return;
    if (it->second.state == ReservationState::Waiting || it->second.state == ReservationState::Pending) {
        it->second.state = ReservationState::LeavingTerminal;
    }
}

void BPlusLedger::begin_batch() {
    shadow_deducted_.clear();
    ++stats_.batches;
}

void BPlusLedger::end_batch(double elapsed_ms) {
    shadow_deducted_.clear();
    if (std::isfinite(elapsed_ms) && elapsed_ms >= 0.0) {
        stats_.total_hook_ms += elapsed_ms;
        if (elapsed_ms > stats_.max_batch_ms) stats_.max_batch_ms = elapsed_ms;
    }
}

bool BPlusLedger::is_controlled_rail_line(uint32_t line_id) const noexcept {
    return lines_.find(line_id) != lines_.end();
}

bool BPlusLedger::line_od_groups(uint32_t line_id, int32_t stop0, int32_t stop1,
                                 uint32_t& out_origin, uint32_t& out_dest) const noexcept {
    auto lit = lines_.find(line_id);
    if (lit == lines_.end()) return false;
    const auto& groups = lit->second.stop_groups;
    if (stop0 < 0 || stop1 < 0 ||
        static_cast<size_t>(stop0) >= groups.size() || static_cast<size_t>(stop1) >= groups.size() ||
        stop0 == stop1) {
        return false;
    }
    out_origin = groups[static_cast<size_t>(stop0)];
    out_dest = groups[static_cast<size_t>(stop1)];
    return out_origin != 0 && out_dest != 0 && out_origin != out_dest;
}

int32_t BPlusLedger::query_quota(uint32_t line_id, int32_t stop0, int32_t stop1, bool include_shadow_batch) const {
    auto lit = lines_.find(line_id);
    if (lit == lines_.end()) return -1;
    auto segs = directed_segments(lit->second.stop_groups.size(), stop0, stop1);
    if (segs.empty()) return -1;
    auto nrit = next_run_.find(LineStopKey{line_id, stop0});
    if (nrit == next_run_.end()) return -1;
    const uint32_t vid = nrit->second;
    auto fit = free_seats_.find(vid);
    if (fit == free_seats_.end()) return -1;
    const auto& vec = fit->second;
    const std::vector<int32_t>* svec = nullptr;
    if (include_shadow_batch) {
        auto sit = shadow_deducted_.find(vid);
        if (sit != shadow_deducted_.end()) svec = &sit->second;
    }
    int32_t q = (std::numeric_limits<int32_t>::max)();
    for (int32_t seg : segs) {
        if (seg < 0 || static_cast<size_t>(seg) >= vec.size()) return -1;
        int32_t val = vec[static_cast<size_t>(seg)];
        if (svec && static_cast<size_t>(seg) < svec->size()) {
            val -= (*svec)[static_cast<size_t>(seg)];
        }
        if (val < 0) val = 0;
        if (val < q) q = val;
    }
    return q == (std::numeric_limits<int32_t>::max)() ? -1 : q;
}

bool BPlusLedger::is_od_allowed(uint32_t source_line, uint32_t origin_group, uint32_t dest_group) const noexcept {
    if (!config_.line_allowlist.empty() && !config_.line_allowlist.count(source_line)) {
        return false;
    }
    if (!config_.od_allowlist.empty() && !config_.od_allowlist.count(OdPair{origin_group, dest_group})) {
        return false;
    }
    return true;
}

SourceCheck BPlusLedger::evaluate_source(uint32_t entity_id, uint32_t source_line, int32_t stop0, int32_t stop1) {
    SourceCheck out{};
    on_entity_repath(entity_id);
    if (!snapshot_ready_) return out;
    if (!line_od_groups(source_line, stop0, stop1, out.origin_group, out.dest_group)) {
        return out;
    }
    out.is_controlled_rail = true;
    ++stats_.native_rail_winners;

    out.allowlist_permitted = is_od_allowed(source_line, out.origin_group, out.dest_group);
    if (!out.allowlist_permitted) {
        ++stats_.blocked_by_allowlist;
        return out;
    }

    const bool use_shadow = (config_.mode == Mode::Shadow);
    out.source_quota = query_quota(source_line, stop0, stop1, use_shadow);
    out.source_quota_known = (out.source_quota >= 0);
    if (!out.source_quota_known) {
        ++stats_.source_quota_unknown;
        return out;
    }
    if (out.source_quota > 0) {
        ++stats_.source_had_seats;
        return out;
    }

    // Source line has 0 remaining seats on next run -> check parallel controlled rail lines.
    ++stats_.source_overflows;
    auto oit = od_options_.find(OdPair{out.origin_group, out.dest_group});
    if (oit == od_options_.end()) {
        ++stats_.no_parallel_rail;
        return out;
    }
    for (const auto& opt : oit->second) {
        if (opt.line_id == source_line) continue;
        out.has_parallel_structure = true;
        if (query_quota(opt.line_id, opt.stop0, opt.stop1, use_shadow) > 0) {
            out.has_parallel_with_seats = true;
            break;
        }
    }
    if (!out.has_parallel_structure) {
        ++stats_.no_parallel_rail;
    } else if (!out.has_parallel_with_seats) {
        ++stats_.blocked_no_parallel_seats;
    }
    return out;
}

bool BPlusLedger::should_block_in_secondary_search(
    uint32_t blocked_source_line,
    uint32_t cand_line, int32_t cand_stop0, int32_t cand_stop1) const
{
    if (cand_line == blocked_source_line) return true;
    if (!is_controlled_rail_line(cand_line)) return false; // Never block feeder buses/trams/etc.
    const bool use_shadow = (config_.mode == Mode::Shadow);
    const int32_t q = query_quota(cand_line, cand_stop0, cand_stop1, use_shadow);
    return q <= 0; // Block full or unverified controlled rail segments.
}

void BPlusLedger::push_decision(const DecisionRecord& rec) {
    if (recent_decisions_.size() >= kMaxRecentDecisions) {
        recent_decisions_.pop_front();
    }
    recent_decisions_.push_back(rec);
}

bool BPlusLedger::commit_reservation_internal(
    uint32_t entity_id, uint32_t line_id, int32_t stop0, int32_t stop1, bool diverted)
{
    if (!entity_id) return false;
    if (reservations_.find(entity_id) != reservations_.end()) {
        ++stats_.duplicate_reservation_count;
        return false;
    }
    auto lit = lines_.find(line_id);
    if (lit == lines_.end()) return false;
    auto segs = directed_segments(lit->second.stop_groups.size(), stop0, stop1);
    if (segs.empty()) return false;
    auto nrit = next_run_.find(LineStopKey{line_id, stop0});
    if (nrit == next_run_.end()) return false;
    const uint32_t vid = nrit->second;
    auto fit = free_seats_.find(vid);
    if (fit == free_seats_.end()) return false;
    auto& vec = fit->second;
    for (int32_t seg : segs) {
        if (seg < 0 || static_cast<size_t>(seg) >= vec.size() || vec[static_cast<size_t>(seg)] < 1) {
            return false;
        }
    }
    for (int32_t seg : segs) {
        --vec[static_cast<size_t>(seg)];
        if (vec[static_cast<size_t>(seg)] < 0) {
            ++stats_.segment_oversell_count;
        }
    }
    Reservation r{};
    r.entity_id = entity_id;
    r.line_id = line_id;
    r.stop0 = stop0;
    r.stop1 = stop1;
    r.run_vehicle_id = vid;
    r.segments = std::move(segs);
    r.state = ReservationState::Pending;
    r.created_ms = game_time_ms_;
    r.expires_ms = game_time_ms_ + config_.pending_ttl_ms;
    r.diverted = diverted;
    reservations_.emplace(entity_id, std::move(r));
    if (diverted) ++stats_.reservations_created_divert;
    else ++stats_.reservations_created_source;
    return true;
}

bool BPlusLedger::reserve_source_seat(uint32_t entity_id, uint32_t source_line, int32_t stop0, int32_t stop1) {
    if (config_.mode != Mode::Active) return false;
    return commit_reservation_internal(entity_id, source_line, stop0, stop1, false);
}

bool BPlusLedger::evaluate_and_commit_diversion(
    uint32_t entity_id,
    uint32_t source_line, int32_t source_stop0, int32_t source_stop1,
    uint32_t target_line, int32_t target_stop0, int32_t target_stop1,
    float c1, float c2, bool has_other, float c_other)
{
    DecisionRecord rec{};
    rec.game_time_ms = game_time_ms_;
    rec.entity_id = entity_id;
    rec.source_line = source_line;
    rec.source_stop0 = source_stop0;
    rec.source_stop1 = source_stop1;
    rec.target_line = target_line;
    rec.target_stop0 = target_stop0;
    rec.target_stop1 = target_stop1;
    rec.c1 = c1;
    rec.c2 = c2;
    rec.c_other = c_other;
    rec.has_other = has_other;

    uint32_t src_orig = 0, src_dest = 0, tgt_orig = 0, tgt_dest = 0;
    if (!line_od_groups(source_line, source_stop0, source_stop1, src_orig, src_dest)) {
        return false;
    }
    rec.origin_group = src_orig;
    rec.dest_group = src_dest;

    const bool use_shadow = (config_.mode == Mode::Shadow);
    rec.source_quota = query_quota(source_line, source_stop0, source_stop1, use_shadow);

    if (target_line == source_line || !line_od_groups(target_line, target_stop0, target_stop1, tgt_orig, tgt_dest)) {
        ++stats_.blocked_non_rail;
        rec.action = "REJECT";
        rec.reason = "TARGET_NOT_CONTROLLED_RAIL";
        push_decision(rec);
        return false;
    }
    if (tgt_orig != src_orig || tgt_dest != src_dest) {
        ++stats_.blocked_corridor_mismatch;
        rec.action = "REJECT";
        rec.reason = "CORRIDOR_OD_MISMATCH";
        push_decision(rec);
        return false;
    }
    if (!is_od_allowed(source_line, src_orig, src_dest)) {
        ++stats_.blocked_by_allowlist;
        rec.action = "REJECT";
        rec.reason = "ALLOWLIST_BLOCKED";
        push_decision(rec);
        return false;
    }
    rec.target_quota = query_quota(target_line, target_stop0, target_stop1, use_shadow);
    if (rec.target_quota <= 0) {
        ++stats_.blocked_no_parallel_seats;
        rec.action = "REJECT";
        rec.reason = "TARGET_NO_SEATS";
        push_decision(rec);
        return false;
    }
    if (!passes_mode_gate(config_, c1, c2, has_other, c_other)) {
        ++stats_.blocked_by_mode_gate;
        rec.action = "REJECT";
        rec.reason = (has_other && !(c2 <= c_other - config_.mode_margin && c2 < c_other))
            ? "MODE_STEALING_BLOCKED" : "DETOUR_COST_EXCEEDED";
        push_decision(rec);
        return false;
    }

    if (config_.mode == Mode::Shadow) {
        // Deduct temporarily within this batch only so residual-seat cap is verified in Shadow Mode.
        auto lit = lines_.find(target_line);
        auto nrit = next_run_.find(LineStopKey{target_line, target_stop0});
        if (lit != lines_.end() && nrit != next_run_.end()) {
            const uint32_t vid = nrit->second;
            auto& svec = shadow_deducted_[vid];
            if (svec.size() < lit->second.stop_groups.size()) {
                svec.resize(lit->second.stop_groups.size(), 0);
            }
            for (int32_t seg : directed_segments(lit->second.stop_groups.size(), target_stop0, target_stop1)) {
                if (seg >= 0 && static_cast<size_t>(seg) < svec.size()) {
                    ++svec[static_cast<size_t>(seg)];
                }
            }
        }
        ++stats_.shadow_would_divert;
        rec.action = "SHADOW_WOULD_DIVERT";
        rec.reason = "OK";
        push_decision(rec);
        return false;
    }

    if (config_.mode == Mode::Active) {
        if (!commit_reservation_internal(entity_id, target_line, target_stop0, target_stop1, true)) {
            ++stats_.blocked_no_parallel_seats;
            rec.action = "REJECT";
            rec.reason = "RESERVATION_COMMIT_FAILED";
            push_decision(rec);
            return false;
        }
        ++stats_.active_diverted;
        rec.action = "ACTIVE_DIVERTED";
        rec.reason = "OK";
        push_decision(rec);
        return true;
    }

    return false;
}

void BPlusLedger::count_reservation_states(uint32_t& pending, uint32_t& waiting, uint32_t& leaving) const noexcept {
    pending = waiting = leaving = 0;
    for (const auto& [eid, r] : reservations_) {
        if (r.state == ReservationState::Pending) ++pending;
        else if (r.state == ReservationState::Waiting) ++waiting;
        else ++leaving;
    }
}

} // namespace tpf2::ticketing
