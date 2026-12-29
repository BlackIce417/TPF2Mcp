#include "pch.h"
#include "engine_barrier.h"
#include "../hooks/detour.h"
#include <bcrypt.h>
#include <intrin.h>
#include <cstring>
#pragma comment(lib, "bcrypt.lib")

namespace native_telemetry::barrier {
namespace {
using Step = void (*)(void*, float);
using Notify = void (*)(void*, void*, void*);
Step original_step{};
Notify original_add{}, original_remove{};
std::atomic_bool g_exe_verified{false};

constexpr unsigned char expected_sha[] = {
    0x78,0x2b,0x90,0x4a,0x8f,0x7b,0xbd,0xac,0x1f,0x7a,0x18,0x52,0x8f,0x1a,0x5c,0x77,
    0x86,0x91,0xe5,0xaa,0x30,0x87,0xc3,0x7c,0x35,0x1b,0xf6,0x91,0x25,0x85,0x17,0x5c};
constexpr unsigned char step_bytes[]{0x40,0x57,0x41,0x54,0x41,0x57,0x48,0x83,0xec,0x40,0x4c,0x8b,0x79,0x30};
constexpr unsigned char add_bytes[]{0x40,0x55,0x53,0x56,0x57,0x41,0x54,0x41,0x56,0x41,0x57,0x48,0x8d,0x6c,0x24,0xd9};
constexpr unsigned char remove_bytes[]{0x48,0x8b,0xc4,0x56,0x57,0x41,0x54,0x41,0x56,0x41,0x57,0x48,0x83,0xec,0x70};

bool verified_exe() noexcept {
    wchar_t path[32768];
    DWORD length = GetModuleFileNameW(nullptr, path, _countof(path));
    if (!length || length >= _countof(path)) return false;
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
                              FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (file == INVALID_HANDLE_VALUE) return false;
    BCRYPT_ALG_HANDLE alg{};
    BCRYPT_HASH_HANDLE hash{};
    bool ok = BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0) >= 0 &&
              BCryptCreateHash(alg, &hash, nullptr, 0, nullptr, 0, 0) >= 0;
    unsigned char buffer[65536], digest[sizeof(expected_sha)];
    while (ok) {
        DWORD bytes{};
        if (!ReadFile(file, buffer, sizeof(buffer), &bytes, nullptr)) { ok = false; break; }
        if (!bytes) break;
        ok = BCryptHashData(hash, buffer, bytes, 0) >= 0;
    }
    ok = ok && BCryptFinishHash(hash, digest, sizeof(digest), 0) >= 0 &&
         !std::memcmp(digest, expected_sha, sizeof(digest));
    if (hash) BCryptDestroyHash(hash);
    if (alg) BCryptCloseAlgorithmProvider(alg, 0);
    CloseHandle(file);
    return ok;
}

template<Notify* Original>
void notify(void* system, void* engine, void* entities) {
    auto guard = DetourManager::Instance().adopt_hook_call();
    const DWORD tid = GetCurrentThreadId();
    {
        Observer::WriteScope scope(observer, tid);
        (*Original)(system, engine, entities);
    }
    const DWORD sim = observer.owner.load(std::memory_order_acquire);
    if (sim && tid == sim && !observer.blocked()) {
        if constexpr (Original == &original_add) {
            if (auto cb = terminal_added_cb.load(std::memory_order_acquire)) cb(system, engine, entities);
        } else if constexpr (Original == &original_remove) {
            if (auto cb = terminal_removed_cb.load(std::memory_order_acquire)) cb(entities);
        }
    }
}

void engine_step(void* engine, float dt) {
    auto& manager = DetourManager::Instance();
    auto guard = manager.adopt_hook_call();
    const bool sim = observer.enabled.load() && reinterpret_cast<uintptr_t>(_ReturnAddress()) ==
        reinterpret_cast<uintptr_t>(GetModuleHandleW(nullptr)) + 0x15ABC0;
    if (sim) observer.step(GetCurrentThreadId());
    original_step(engine, dt);
    if (sim && observer.enabled.load() && !manager.is_draining()) after_step(engine);
}

bool matches(const unsigned char* p, const unsigned char* expected, size_t n) noexcept {
    __try { return std::memcmp(p, expected, n) == 0; }
    __except(EXCEPTION_EXECUTE_HANDLER) { return false; }
}
}

bool exe_verified() noexcept {
    return g_exe_verified.load(std::memory_order_acquire);
}

void install() noexcept {
    auto* base = reinterpret_cast<unsigned char*>(GetModuleHandleW(nullptr));
    observer.fallback = "EXE_SHA256_MISMATCH";
    if (!base || !verified_exe()) return;
    g_exe_verified.store(true, std::memory_order_release);
    observer.fallback = "ENTRY_MISMATCH";
    if (!matches(base + 0x23E1850, step_bytes, sizeof(step_bytes)) ||
        !matches(base + 0xA80D60, add_bytes, sizeof(add_bytes)) ||
        !matches(base + 0xA81110, remove_bytes, sizeof(remove_bytes))) return;
    // Install the barrier last. A partially installed observer is passive and
    // remains owned by the normal DetourManager drain/uninstall lifecycle.
    observer.fallback = "BARRIER_INSTALL_FAILED";
    try {
        auto& manager = DetourManager::Instance();
        if (manager.install_detour(base + 0xA80D60, add_bytes, sizeof(add_bytes),
                    reinterpret_cast<void*>(&notify<&original_add>), reinterpret_cast<void**>(&original_add), nullptr) &&
            manager.install_detour(base + 0xA81110, remove_bytes, sizeof(remove_bytes),
                    reinterpret_cast<void*>(&notify<&original_remove>), reinterpret_cast<void**>(&original_remove), nullptr) &&
            manager.install_detour(base + 0x23E1850, step_bytes, sizeof(step_bytes),
                    reinterpret_cast<void*>(&engine_step), reinterpret_cast<void**>(&original_step), nullptr))
            observer.enabled = true;
    } catch (...) { observer.fallback = "BARRIER_INSTALL_EXCEPTION"; }
}
}
