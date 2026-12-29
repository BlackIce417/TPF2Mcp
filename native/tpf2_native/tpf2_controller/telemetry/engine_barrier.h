#pragma once
#include <atomic>
#include <cstdint>
#include <Windows.h>

namespace native_telemetry::barrier {
// Lifetime of this controller. A fuse can only be cleared by a fresh load.
// Never keep any world addresses here, including across script handovers.
struct Observer {
    std::atomic<DWORD> owner{};
    std::atomic_uint32_t writers{};
    std::atomic_uint64_t events{}, cross{}, switches{};
    std::atomic_bool enabled{};
    std::atomic<const char*> fallback{"NOT_INSTALLED"};

    void step(DWORD tid) noexcept {
        DWORD expected = 0;
        if (!owner.compare_exchange_strong(expected, tid) && expected != tid) ++switches;
    }
    // Track callbacks already in progress when the very first step begins.
    struct WriteScope {
        Observer& state;
        WriteScope(Observer& s, DWORD tid) noexcept : state(s) {
            ++s.writers;
            const DWORD sim = s.owner.load();
            if (sim) {
                if (tid != sim) ++s.cross;
                ++s.events;
            }
        }
        ~WriteScope() { --state.writers; }
        WriteScope(const WriteScope&) = delete;
    };
    const char* blocked() const noexcept {
        if (!enabled.load()) return fallback.load();
        if (!owner.load()) return "NO_SIM_THREAD";
        if (cross.load() || switches.load()) return "THREAD_FUSE_TRIPPED";
        if (writers.load()) return "WRITER_ACTIVE";
        return nullptr;
    }
};
static_assert(std::atomic_uint64_t::is_always_lock_free);
inline Observer observer;
using TerminalAddedCb = void (*)(void* system, void* engine, void* entity_ptr) noexcept;
using TerminalRemovedCb = void (*)(void* entity_ptr) noexcept;
inline std::atomic<TerminalAddedCb> terminal_added_cb{nullptr};
inline std::atomic<TerminalRemovedCb> terminal_removed_cb{nullptr};
void install() noexcept;
bool exe_verified() noexcept;
void after_step(void* engine) noexcept;
}
