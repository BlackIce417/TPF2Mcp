#pragma once
#include "bplus_ledger.h"
#include "../../shared/native_command_ipc.h"
#include <cstdint>
#include <string>
#include <vector>

namespace tpf2::ticketing {

// Installs Phase 2 pathfinding/ticketing hooks (gated by full EXE SHA-256 + exact prologues).
// Irreversibly marks DetourManager as sticky-resident once installation begins.
// Defaults to Mode::Shadow (zero game mutations).
void install_hooks() noexcept;

// Switches ticketing to Mode::Off logically (used if unload is requested while sticky-resident).
void disable_logically() noexcept;

bool hooks_installed() noexcept;
bool is_faulted() noexcept;
const char* install_status() noexcept;

// Called at Engine::Step post-return barrier with coherent single-frame data.
void on_step_snapshot(
    uint64_t epoch,
    int64_t game_time_ms,
    const std::vector<ControlledLineInput>& lines,
    const std::vector<TrainInput>& trains,
    const std::vector<WaitingInput>& waiting_queues) noexcept;

// Called from SimEntityAtTerminalSystem::EntityAdded / EntityToBeRemoved hooks on sim thread.
void on_terminal_added(void* system, void* engine, void* entity_ptr) noexcept;
void on_terminal_removed(void* entity_ptr) noexcept;

// Builds JSON status payload for operational-telemetry-ticketing_status.json.
std::string build_status_json(const char* session_id, uint64_t sample_sequence, int64_t game_time_ms);

// Handles TPF2_CMD_SET_TICKETING_CONFIG / TPF2_CMD_GET_TICKETING_STATUS from IPC thread.
uint32_t handle_command(const Tpf2CommandSlot* command, char* detail, size_t detail_capacity) noexcept;

} // namespace tpf2::ticketing
