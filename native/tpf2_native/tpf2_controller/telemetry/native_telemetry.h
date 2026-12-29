#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace tpf2::ticketing {
struct ControlledLineInput;
struct TrainInput;
struct WaitingInput;
}

namespace native_telemetry {
// Called only by the existing, guarded TransportVehicleSystem update hook.
void after_vehicle_update(void* system, void* engine, int count, float dt) noexcept;

using TicketingSnapshotSink = std::string (*)(
    uint64_t epoch,
    int64_t game_time_ms,
    const char* session_id,
    uint64_t sample_sequence,
    const std::vector<tpf2::ticketing::ControlledLineInput>& lines,
    const std::vector<tpf2::ticketing::TrainInput>& trains,
    const std::vector<tpf2::ticketing::WaitingInput>& waiting_queues) noexcept;

void set_ticketing_snapshot_sink(TicketingSnapshotSink sink) noexcept;
}
