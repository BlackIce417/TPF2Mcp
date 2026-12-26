#include "pch.h"
#include "detour.h"


static BOOL is_readable_range(const void* address, SIZE_T length)
{
	MEMORY_BASIC_INFORMATION memory_info{};
	if (address == nullptr || length == 0 ||
		VirtualQuery(address, &memory_info, sizeof(memory_info)) == 0 ||
		memory_info.State != MEM_COMMIT ||
		(memory_info.Protect & (PAGE_NOACCESS | PAGE_GUARD))) {
		return FALSE;
	}

	const uintptr_t begin = reinterpret_cast<uintptr_t>(address);
	const uintptr_t region_begin = reinterpret_cast<uintptr_t>(memory_info.BaseAddress);
	if (begin < region_begin || begin - region_begin > memory_info.RegionSize) {
		return FALSE;
	}
	return length <= memory_info.RegionSize - (begin - region_begin);
}

static bool decode_modrm(const unsigned char* code, SIZE_T length, SIZE_T& pos) noexcept
{
	if (pos >= length) return false;
	const unsigned char modrm = code[pos++];
	const unsigned char mod = (modrm >> 6) & 0x3u;
	const unsigned char rm = modrm & 0x7u;
	if (mod == 3u) return true;
	if (mod == 0u && rm == 5u) {
		// RIP-relative addressing ([rip + disp32]): cannot be relocated verbatim.
		return false;
	}
	bool disp32 = false;
	bool disp8 = (mod == 1u);
	if (mod == 2u) disp32 = true;
	if (rm == 4u) {
		if (pos >= length) return false;
		const unsigned char sib = code[pos++];
		const unsigned char base = sib & 0x7u;
		if (mod == 0u && base == 5u) disp32 = true;
	}
	const SIZE_T disp_bytes = disp32 ? 4u : (disp8 ? 1u : 0u);
	if (pos + disp_bytes > length) return false;
	pos += disp_bytes;
	return true;
}

bool DetourManager::validate_prologue_copyable(const unsigned char* code, SIZE_T length) noexcept
{
	if (code == nullptr || length < kMinDetourLength || length > kMaxDetourLength) {
		return false;
	}
	SIZE_T pos = 0;
	while (pos < length) {
		bool has_66 = false;
		bool has_f2 = false;
		bool has_f3 = false;
		unsigned char rex = 0;
		// Legacy prefixes
		for (int prefix_count = 0; pos < length && prefix_count < 4; ++prefix_count) {
			const unsigned char b = code[pos];
			if (b == 0x66) { has_66 = true; ++pos; }
			else if (b == 0xF2) { has_f2 = true; ++pos; }
			else if (b == 0xF3) { has_f3 = true; ++pos; }
			else break;
		}
		if (pos >= length) return false;
		// Optional REX prefix (0x40..0x4F)
		if ((code[pos] & 0xF0u) == 0x40u) {
			rex = code[pos++];
			if (pos >= length) return false;
		}
		const bool rex_w = (rex & 0x08u) != 0;
		const unsigned char op = code[pos++];

		// Explicitly forbid relative branches/calls, returns, and traps.
		if (op == 0xE8 || op == 0xE9 || op == 0xEB ||
			(op >= 0x70 && op <= 0x7F) ||
			(op >= 0xE0 && op <= 0xE3) ||
			op == 0xC2 || op == 0xC3 || op == 0xCA || op == 0xCB || op == 0xCC) {
			return false;
		}

		// 1-byte register push/pop (0x50..0x5F) and nop (0x90)
		if ((op >= 0x50 && op <= 0x5F) || op == 0x90) {
			continue;
		}
		// Standard ALU / mov / lea / test / movsxd with ModRM (no immediate)
		if ((op >= 0x00 && op <= 0x03) || (op >= 0x08 && op <= 0x0B) ||
			(op >= 0x20 && op <= 0x23) || (op >= 0x28 && op <= 0x2B) ||
			(op >= 0x30 && op <= 0x33) || (op >= 0x38 && op <= 0x3B) ||
			op == 0x63 || op == 0x84 || op == 0x85 ||
			(op >= 0x88 && op <= 0x8B) || op == 0x8D) {
			if (!decode_modrm(code, length, pos)) return false;
			continue;
		}
		// ALU r/m, imm8 (0x80, 0x83)
		if (op == 0x80 || op == 0x83) {
			if (!decode_modrm(code, length, pos) || pos + 1 > length) return false;
			pos += 1;
			continue;
		}
		// ALU r/m, imm32/imm16 (0x81)
		if (op == 0x81) {
			const SIZE_T imm = (has_66 && !rex_w) ? 2u : 4u;
			if (!decode_modrm(code, length, pos) || pos + imm > length) return false;
			pos += imm;
			continue;
		}
		// MOV r/m8, imm8 (0xC6) / MOV r/m32/64, imm32/imm16 (0xC7)
		if (op == 0xC6 || op == 0xC7) {
			const SIZE_T imm = (op == 0xC6) ? 1u : ((has_66 && !rex_w) ? 2u : 4u);
			if (!decode_modrm(code, length, pos) || pos + imm > length) return false;
			pos += imm;
			continue;
		}
		// MOV r, imm (0xB8..0xBF)
		if (op >= 0xB8 && op <= 0xBF) {
			const SIZE_T imm = rex_w ? 8u : (has_66 ? 2u : 4u);
			if (pos + imm > length) return false;
			pos += imm;
			continue;
		}
		// 0xFF /6 (push r/m64) only; reject /2 call, /4 jmp etc.
		if (op == 0xFF) {
			if (pos >= length) return false;
			const unsigned char reg = (code[pos] >> 3) & 0x7u;
			if (reg != 6u) return false;
			if (!decode_modrm(code, length, pos)) return false;
			continue;
		}
		// Two-byte opcodes (0x0F xx)
		if (op == 0x0F) {
			if (pos >= length) return false;
			const unsigned char op2 = code[pos++];
			// Reject Jcc rel32 (0x0F 0x80..0x8F)
			if (op2 >= 0x80 && op2 <= 0x8F) return false;
			// Multi-byte NOP (0x0F 0x1F), SSE mov (0x10, 0x11, 0x28, 0x29),
			// movzx/movsx (0xB6, 0xB7, 0xBE, 0xBF)
			if (op2 == 0x1F || op2 == 0x10 || op2 == 0x11 || op2 == 0x28 || op2 == 0x29 ||
				op2 == 0xB6 || op2 == 0xB7 || op2 == 0xBE || op2 == 0xBF) {
				if (!decode_modrm(code, length, pos)) return false;
				(void)has_f2;
				(void)has_f3;
				continue;
			}
			return false;
		}
		// Fail closed on any unrecognized opcode.
		return false;
	}
	return pos == length;
}


DetourManager& DetourManager::Instance() {
    static DetourManager Instance;
    return Instance;
}

DetourManager::HookCallGuard::HookCallGuard(DetourManager& manager)
	: manager_(&manager)
{
}

DetourManager::HookCallGuard::~HookCallGuard()
{
	if (manager_ != nullptr) {
		manager_->leave_hook();
	}
}

DetourManager::HookCallGuard DetourManager::adopt_hook_call()
{
	return HookCallGuard(*this);
}

BOOL DetourManager::is_draining() const
{
	return state_.load(std::memory_order_acquire) == DetourState::Draining;
}

void DetourManager::mark_sticky_resident() noexcept
{
	bool expected = false;
	if (!sticky_resident_.compare_exchange_strong(expected, true, std::memory_order_acq_rel)) {
		return;
	}
	// Pin the containing DLL module so FreeLibrary cannot unmap trampoline/hook code.
	HMODULE pinned = nullptr;
	GetModuleHandleExW(
		GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_PIN,
		reinterpret_cast<LPCWSTR>(&DetourManager::Instance),
		&pinned);
}

bool DetourManager::is_sticky_resident() const noexcept
{
	return sticky_resident_.load(std::memory_order_acquire);
}

void DetourManager::leave_hook()
{
	uint32_t previous = active_calls_.fetch_sub(1, std::memory_order_acq_rel);
	if (previous == 1) {
		active_calls_.notify_all();
	}
}

void DetourManager::wait_for_hook_calls()
{
	for (;;) {
		uint32_t active = active_calls_.load(std::memory_order_acquire);
		if (active == 0) {
			return;
		}
		active_calls_.wait(active, std::memory_order_relaxed);
	}
}

int DetourManager::RegisterHook(UINT64* target, DWORD length) {
	if (target == nullptr) {
		OutputDebugStringA("DetourManager::RegisterHook: target is nullptr\n");
		return 3;
	}
	if (hookMap_.find(target) != hookMap_.end()) {
		OutputDebugStringA("DetourManager::RegisterHook: already registered\n");
		return 1;
	}
	struct HookTarget bp;
    bp.target = target;
    if (length) {
        bp.length = length;
    }
	std::unique_lock vec_lock(vec_hook_lock);
	std::unique_lock map_lock(map_hook_lock);
	hooks_.push_back(bp);
	hookMap_[target] = bp;
	return 0;
}

BOOL DetourManager::AllocateTrampolinePage(struct HookTarget& bp)
{
	std::unique_lock _vec_page_lock(vec_page_lock);
	for (size_t i = 0; i < trampolinePages_.size(); ++i) {
		TrampolinePage& page = trampolinePages_[i];
		if (page.left_size < page.block_size || page.used_blocks >= kTrampolineBlocksPerPage) {
            continue;
		}
		bp.page = page.page_base;
        bp.start_in_page = page.used_blocks * page.block_size;
        page.used_blocks++;
        page.left_size -= page.block_size;
		return TRUE;
	}
	// If no suitable page was found, allocate a new one
	VOID* new_page = VirtualAlloc(NULL, kTrampolinePageSize, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE);
	if (new_page == nullptr) {
		return FALSE;
	}
	struct TrampolinePage new_trampoline_page;
	new_trampoline_page.page_base = (UINT64*)new_page;
	new_trampoline_page.used_blocks = 1;
	new_trampoline_page.left_size -= new_trampoline_page.block_size;

	trampolinePages_.push_back(new_trampoline_page);
	TrampolinePage& stored = trampolinePages_.back();
	bp.page = stored.page_base;
	bp.start_in_page = 0;

	std::unique_lock _map_page_lock(map_page_lock);
	trampolineMap_[stored.page_base] = &stored;
	return TRUE;
}

int DetourManager::install_detour(unsigned char* target, const unsigned char* expected, SIZE_T length,
    void* hook, void** original, const char* failure)
{
	std::unique_lock manager_guard(lock_);
	if (target == nullptr || expected == nullptr || hook == nullptr || original == nullptr ||
		length < kMinDetourLength || length > kMaxDetourLength || !is_readable_range(target, length) ||
		!validate_prologue_copyable(expected, length) ||
		state_.load(std::memory_order_acquire) == DetourState::Draining) {
		OutputDebugStringA("DetourManager::install_detour: invalid arguments or unsafe prologue\n");
		return 0;
	}
	if (memcmp(target, expected, length) != 0) {
		OutputDebugStringA(failure != nullptr ? failure : "DetourManager::install_detour: signature mismatch\n");
		return 0;
	}

	*original = nullptr;
	if (RegisterHook((UINT64*)target, (DWORD)length) != 0) {
		OutputDebugStringA("DetourManager::install_detour: RegisterHook failed\n");
		return 0;
	}

	struct HookTarget bp = hookMap_[(UINT64*)target];
	auto remove_registration = [&]() {
		std::unique_lock vec_lock(vec_hook_lock);
		std::unique_lock map_lock(map_hook_lock);
		for (auto entry = hooks_.begin(); entry != hooks_.end(); ++entry) {
			if (entry->target == bp.target) {
				hooks_.erase(entry);
				break;
			}
		}
		hookMap_.erase(bp.target);
	};
	if (!AllocateTrampolinePage(bp))
	{
		OutputDebugStringA("DetourManager::install_detour: AllocateTrampolinePage failed\n");
		remove_registration();
		return 0;
	}
	auto* block = reinterpret_cast<unsigned char*>(bp.page) + bp.start_in_page;
	auto* gateway = block + offsetof(TrampolineBlock, gateway);
	auto* trampoline = block + offsetof(TrampolineBlock, original);
	SIZE_T gateway_offset = 0;
	gateway[gateway_offset++] = 0x50;
	gateway[gateway_offset++] = 0x48;
	gateway[gateway_offset++] = 0xB8;
	*reinterpret_cast<uint64_t*>(gateway + gateway_offset) =
		reinterpret_cast<uint64_t>(&active_calls_);
	gateway_offset += sizeof(uint64_t);
	gateway[gateway_offset++] = 0xF0;
	gateway[gateway_offset++] = 0xFF;
	gateway[gateway_offset++] = 0x00;
	gateway[gateway_offset++] = 0x58;
	gateway[gateway_offset++] = 0xFF;
	gateway[gateway_offset++] = 0x25;
	*reinterpret_cast<uint32_t*>(gateway + gateway_offset) = 0;
	gateway_offset += sizeof(uint32_t);
	*reinterpret_cast<uint64_t*>(gateway + gateway_offset) = reinterpret_cast<uint64_t>(hook);
	gateway_offset += sizeof(uint64_t);
	while (gateway_offset < sizeof(TrampolineBlock::gateway)) {
		gateway[gateway_offset++] = 0x90;
	}

    memcpy(trampoline, bp.target, length);
	trampoline[length] = 0xFF;
	trampoline[length + 1] = 0x25;
    *(uint32_t*)(trampoline + length + 2) = 0;
    *(uint64_t*)(trampoline + length + 6) = (uint64_t)(target + length);
	FlushInstructionCache(GetCurrentProcess(), block, sizeof(TrampolineBlock));
    *original = trampoline;
	bp.original = (UINT64*)trampoline;
	bp.length = (DWORD)length;
	{
		std::unique_lock vec_lock(vec_hook_lock);
		std::unique_lock map_lock(map_hook_lock);
		for (HookTarget& hook_target : hooks_) {
			if (hook_target.target == bp.target) {
				hook_target = bp;
				break;
			}
		}
		hookMap_[bp.target] = bp;
	}
    DWORD old;
	if (!VirtualProtect(target, length, PAGE_EXECUTE_READWRITE, &old)) {
		*original = nullptr;
		remove_registration();
        return 0;
	}
	state_.store(DetourState::Active, std::memory_order_release);
    target[0] = 0xFF;
    target[1] = 0x25;
    *(uint32_t*)(target + 2) = 0;
	*(uint64_t*)(target + 6) = (uint64_t)gateway;
    for (SIZE_T i = kAbsoluteJumpSize; i < length; ++i)
        target[i] = 0x90;
    FlushInstructionCache(GetCurrentProcess(), target, length);
	DWORD ignored = 0;
	if (!VirtualProtect(target, length, old, &ignored)) {
		memcpy(target, trampoline, length);
		FlushInstructionCache(GetCurrentProcess(), target, length);
		VirtualProtect(target, length, old, &ignored);
		*original = nullptr;
		remove_registration();
		return 0;
	}
    return 1;
}

int DetourManager::uninstall_all_detours()
{
	std::unique_lock manager_guard(lock_);
	if (sticky_resident_.load(std::memory_order_acquire)) {
		OutputDebugStringA("DetourManager::uninstall_all_detours: refused (sticky resident process-lifetime hooks)\n");
		return 0;
	}
	state_.store(DetourState::Draining, std::memory_order_release);
	int result = 1;
	std::unique_lock vec_hook_guard(vec_hook_lock);
	std::unique_lock map_hook_guard(map_hook_lock);

	for (auto hook = hooks_.rbegin(); hook != hooks_.rend(); ++hook) {
		if (hook->target == nullptr || hook->original == nullptr || hook->length == 0) {
			result = 0;
			continue;
		}

		DWORD old_protect = 0;
		if (!VirtualProtect(hook->target, hook->length, PAGE_EXECUTE_READWRITE, &old_protect)) {
			result = 0;
			continue;
		}

		memcpy(hook->target, hook->original, hook->length);
		FlushInstructionCache(GetCurrentProcess(), hook->target, hook->length);

		DWORD ignored = 0;
		if (!VirtualProtect(hook->target, hook->length, old_protect, &ignored)) {
			result = 0;
		}
	}
	if (!result) {
		return 0;
	}
	wait_for_hook_calls();

	hooks_.clear();
	hookMap_.clear();
	vec_hook_guard.unlock();
	map_hook_guard.unlock();

	std::unique_lock vec_page_guard(vec_page_lock);
	std::unique_lock map_page_guard(map_page_lock);
	std::deque<TrampolinePage> remaining_pages;
	for (const TrampolinePage& page : trampolinePages_) {
		if (page.page_base != nullptr && !VirtualFree(page.page_base, 0, MEM_RELEASE)) {
			result = 0;
			remaining_pages.push_back(page);
		}
	}
	trampolinePages_ = std::move(remaining_pages);
	trampolineMap_.clear();
	for (TrampolinePage& page : trampolinePages_) {
		trampolineMap_[page.page_base] = &page;
	}
	if (trampolinePages_.empty()) {
		state_.store(DetourState::Uninstalled, std::memory_order_release);
	}

	return result;
}

DetourManager::DetourManager() = default;
DetourManager::~DetourManager() = default;

