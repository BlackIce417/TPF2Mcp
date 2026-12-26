<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { t } from '../i18n/index.js';
import { getTicketingStatus, resetTicketingStats, updateTicketingConfig } from '../api/ticketing.js';

const status = ref(null);
const loading = ref(true);
const busy = ref(false);
const errorMsg = ref('');
const noticeMsg = ref('');
const autoRefresh = ref(true);
const activeTab = ref('decisions');

// Editable form state synced from controller on initial load (and on explicit apply)
const formDirty = ref(false);
const formMode = ref('shadow');
const formK = ref(1.5);
const formDmax = ref(450);
const formEps = ref(1.0);
const formSafety = ref(0);
const formTtlSec = ref(600);
const formOdAllowlist = ref([]); // [[origId, destId], ...]
const formLineAllowlist = ref([]); // [lineId, ...]
const formResetOnApply = ref(false);

// Scope selector inputs
const pickOrigin = ref('');
const pickDest = ref('');
const pickLine = ref('');

// Table filters
const onlyCongested = ref(true);
const onlyParallel = ref(true);
const searchQuery = ref('');

let pollTimer = null;
let activeController = null;

const available = computed(() => Boolean(status.value?.available));
const currentMode = computed(() => String(status.value?.mode || 'OFFLINE').toUpperCase());
const ledger = computed(() => status.value?.ledger || {});
const stats = computed(() => status.value?.stats || {});
const decisions = computed(() => status.value?.recent_decisions || []);
const corridors = computed(() => status.value?.corridors || []);
const stopVisits = computed(() => status.value?.stop_visits || []);
const linesCatalog = computed(() => status.value?.lines_catalog || []);
const groupsCatalog = computed(() => status.value?.station_groups_catalog || []);

const lineNameById = computed(() => {
  const m = new Map();
  for (const item of linesCatalog.value) m.set(item.line_id, item.name);
  return m;
});

const groupNameById = computed(() => {
  const m = new Map();
  for (const item of groupsCatalog.value) m.set(item.group_id, item.name);
  return m;
});

const safetyAlertCount = computed(() => {
  const s = stats.value;
  return (
    Number(s.segment_oversell_count || 0) +
    Number(s.duplicate_reservation_count || 0) +
    Number(s.invalid_capacity_or_load || 0) +
    Number(s.doors_unverified_trains || 0) +
    (status.value?.faulted ? 1 : 0) +
    (available.value && !status.value?.thread_fuse_ok ? 1 : 0)
  );
});

const filteredCorridors = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  return corridors.value.filter((c) => {
    if (onlyCongested.value && !c.congested) return false;
    if (onlyParallel.value && !c.has_parallel) return false;
    if (!q) return true;
    const hay = `${c.line_name} L${c.line_id} ${c.origin_name} ${c.dest_name} ${(c.parallel_alternatives || []).map((a) => `${a.line_name} L${a.line_id}`).join(' ')}`.toLowerCase();
    return hay.includes(q);
  });
});

const filteredStops = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  return stopVisits.value.filter((s) => {
    if (onlyCongested.value && !(s.net_free === 0 || (s.waiting || 0) >= 50 || s.ambiguous)) return false;
    if (!q) return true;
    const hay = `${s.line_name} L${s.line_id} ${s.station} ${s.destination}`.toLowerCase();
    return hay.includes(q);
  });
});

function syncFormFromStatus(data, force = false) {
  if (!data?.available || !data.config) return;
  if (formDirty.value && !force) return;
  const cfg = data.config;
  const m = String(data.mode || 'shadow').toLowerCase();
  if (m === 'off' || m === 'shadow' || m === 'active') formMode.value = m;
  if (typeof cfg.max_cost_ratio === 'number') formK.value = Number(cfg.max_cost_ratio.toFixed(2));
  if (typeof cfg.max_cost_delta === 'number') formDmax.value = Number(cfg.max_cost_delta.toFixed(1));
  if (typeof cfg.mode_margin === 'number') formEps.value = Number(cfg.mode_margin.toFixed(2));
  if (typeof cfg.safety_margin === 'number') formSafety.value = cfg.safety_margin;
  if (typeof cfg.pending_ttl_ms === 'number') formTtlSec.value = Math.round(cfg.pending_ttl_ms / 1000);
  if (Array.isArray(cfg.applied_od_allowlist)) {
    formOdAllowlist.value = cfg.applied_od_allowlist.map((p) => [Number(p[0]), Number(p[1])]);
  }
  if (Array.isArray(cfg.applied_line_allowlist)) {
    formLineAllowlist.value = cfg.applied_line_allowlist.map((id) => Number(id));
  }
  formDirty.value = false;
}

async function fetchStatus(manual = false) {
  if (activeController) activeController.abort();
  activeController = new AbortController();
  try {
    if (manual) loading.value = true;
    const data = await getTicketingStatus(true, manual, activeController.signal);
    status.value = data;
    syncFormFromStatus(data, false);
    errorMsg.value = '';
  } catch (err) {
    if (err?.name === 'AbortError') return;
    errorMsg.value = err?.message || 'Failed to load ticketing status';
  } finally {
    loading.value = false;
  }
}

async function switchModeQuick(targetMode) {
  if (busy.value || !available.value) return;
  busy.value = true;
  errorMsg.value = '';
  noticeMsg.value = '';
  try {
    const res = await updateTicketingConfig({
      mode: targetMode,
      max_cost_ratio: Number(formK.value),
      max_cost_delta: Number(formDmax.value),
      mode_margin: Number(formEps.value),
      safety_margin: Number(formSafety.value),
      pending_ttl_ms: Math.round(Number(formTtlSec.value) * 1000),
      od_allowlist: formOdAllowlist.value,
      line_allowlist: formLineAllowlist.value,
      reset_stats: false,
    });
    noticeMsg.value = t('tkAppliedMsg', { detail: res.reply?.detail || targetMode.toUpperCase() });
    formMode.value = targetMode;
    formDirty.value = false;
    await fetchStatus(true);
  } catch (err) {
    errorMsg.value = err?.message || 'Mode switch failed';
  } finally {
    busy.value = false;
  }
}

async function applyConfig() {
  if (busy.value || !available.value) return;
  busy.value = true;
  errorMsg.value = '';
  noticeMsg.value = '';
  try {
    const res = await updateTicketingConfig({
      mode: formMode.value,
      max_cost_ratio: Number(formK.value),
      max_cost_delta: Number(formDmax.value),
      mode_margin: Number(formEps.value),
      safety_margin: Number(formSafety.value),
      pending_ttl_ms: Math.round(Number(formTtlSec.value) * 1000),
      od_allowlist: formOdAllowlist.value,
      line_allowlist: formLineAllowlist.value,
      reset_stats: Boolean(formResetOnApply.value),
    });
    noticeMsg.value = t('tkAppliedMsg', { detail: res.reply?.detail || 'OK' });
    formResetOnApply.value = false;
    formDirty.value = false;
    await fetchStatus(true);
  } catch (err) {
    errorMsg.value = err?.message || 'Config apply failed';
  } finally {
    busy.value = false;
  }
}

async function handleResetStats() {
  if (busy.value || !available.value) return;
  busy.value = true;
  errorMsg.value = '';
  noticeMsg.value = '';
  try {
    await resetTicketingStats('UI_BUTTON');
    noticeMsg.value = t('tkResetDoneMsg');
    await fetchStatus(true);
  } catch (err) {
    errorMsg.value = err?.message || 'Reset failed';
  } finally {
    busy.value = false;
  }
}

function applyPreset(k, dmax, eps) {
  formK.value = k;
  formDmax.value = dmax;
  formEps.value = eps;
  formDirty.value = true;
}

function addOdPair() {
  const o = Number(pickOrigin.value);
  const d = Number(pickDest.value);
  if (!o || !d || o === d) return;
  if (formOdAllowlist.value.length >= 32) return;
  if (formOdAllowlist.value.some((p) => p[0] === o && p[1] === d)) return;
  formOdAllowlist.value = [...formOdAllowlist.value, [o, d]];
  formDirty.value = true;
}

function removeOdPair(idx) {
  formOdAllowlist.value = formOdAllowlist.value.filter((_, i) => i !== idx);
  formDirty.value = true;
}

function addLineAllow() {
  const lid = Number(pickLine.value);
  if (!lid || formLineAllowlist.value.length >= 32) return;
  if (formLineAllowlist.value.includes(lid)) return;
  formLineAllowlist.value = [...formLineAllowlist.value, lid];
  formDirty.value = true;
}

function removeLineAllow(idx) {
  formLineAllowlist.value = formLineAllowlist.value.filter((_, i) => i !== idx);
  formDirty.value = true;
}

function formatSimTime(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return '—';
  const totalSec = Math.floor(ms / 1000);
  const h = Math.floor((totalSec % 86400) / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function formatNum(v, digits = 2) {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  return v.toFixed(digits);
}

function modeBadgeClass(mode) {
  if (mode === 'ACTIVE') return 'badge-active';
  if (mode === 'SHADOW') return 'badge-shadow';
  if (mode === 'OFF') return 'badge-off';
  return 'badge-offline';
}

function actionBadgeClass(action) {
  if (action === 'ACTIVE_DIVERTED') return 'badge-active';
  if (action === 'SHADOW_WOULD_DIVERT') return 'badge-shadow';
  return 'badge-reject';
}

function restartPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (autoRefresh.value) {
    pollTimer = setInterval(() => {
      if (!busy.value) fetchStatus(false);
    }, 2000);
  }
}

watch(autoRefresh, restartPolling);

onMounted(() => {
  fetchStatus(true);
  restartPolling();
});

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer);
  if (activeController) activeController.abort();
});
</script>

<template>
  <section id="ticketing-page" class="tk-page">
    <!-- Top header bar -->
    <div class="tk-header">
      <div>
        <div class="tk-title-row">
          <h1>{{ t('tkTitle') }}</h1>
          <span class="tk-badge" :class="modeBadgeClass(currentMode)">{{ currentMode }}</span>
        </div>
        <p class="tk-sub">{{ t('tkSub') }}</p>
      </div>
      <div class="tk-toolbar">
        <label class="tk-toggle">
          <input type="checkbox" v-model="autoRefresh" />
          <span>{{ t('tkAutoRefresh') }}</span>
        </label>
        <button type="button" :disabled="busy" @click="fetchStatus(true)">{{ t('tkRefresh') }}</button>
        <button type="button" :disabled="busy || !available" @click="handleResetStats">{{ t('tkResetStats') }}</button>
      </div>
    </div>

    <!-- Health & quick mode strip -->
    <div v-if="available" class="panel tk-mode-bar">
      <div class="tk-mode-group" role="group" aria-label="Ticketing Mode">
        <button
          type="button"
          class="tk-mode-btn"
          :class="{ selected: currentMode === 'OFF' }"
          :disabled="busy"
          :title="t('tkModeOffHint')"
          @click="switchModeQuick('off')"
        >
          {{ t('tkModeOff') }}
        </button>
        <button
          type="button"
          class="tk-mode-btn shadow-btn"
          :class="{ selected: currentMode === 'SHADOW' }"
          :disabled="busy"
          :title="t('tkModeShadowHint')"
          @click="switchModeQuick('shadow')"
        >
          {{ t('tkModeShadow') }}
        </button>
        <button
          type="button"
          class="tk-mode-btn active-btn"
          :class="{ selected: currentMode === 'ACTIVE' }"
          :disabled="busy || !status.hooks_installed"
          :title="t('tkModeActiveHint')"
          @click="switchModeQuick('active')"
        >
          {{ t('tkModeActive') }}
        </button>
      </div>

      <div class="tk-health-pills">
        <span class="tk-pill" :class="status.hooks_installed ? 'pill-ok' : 'pill-warn'">
          {{ status.hooks_installed ? t('tkHooksOk') : t('tkHooksOff') }}
        </span>
        <span v-if="status.sticky_resident" class="tk-pill pill-ok">{{ t('tkStickyOn') }}</span>
        <span class="tk-pill" :class="status.thread_fuse_ok ? 'pill-ok' : 'pill-danger'">
          {{ status.thread_fuse_ok ? t('tkFuseOk') : t('tkFuseTripped') }}
        </span>
        <span v-if="status.faulted" class="tk-pill pill-danger">{{ t('tkFaulted') }}</span>
        <span class="tk-seq-meta">
          {{ t('tkSeqMeta', { seq: status.sample_sequence ?? '—', lines: ledger.controlled_lines ?? 0, od: ledger.parallel_od_pairs ?? 0 }) }}
        </span>
      </div>
    </div>

    <!-- Notices / Errors -->
    <div v-if="noticeMsg" class="tk-banner tk-banner-ok">{{ noticeMsg }}</div>
    <div v-if="errorMsg" class="tk-banner tk-banner-err">{{ errorMsg }}</div>

    <!-- Offline empty state -->
    <div v-if="!loading && !available" class="panel tk-offline">
      <h2>{{ t('tkOfflineTitle') }}</h2>
      <p class="muted">{{ t('tkOfflineBody') }}</p>
      <p v-if="status?.error" class="tk-mono muted">{{ status.error }}</p>
    </div>

    <!-- Main dashboard when online -->
    <template v-if="available">
      <!-- 4 KPI Cards -->
      <div class="tk-kpi-grid">
        <article class="panel tk-kpi">
          <div class="tk-kpi-label">{{ t('tkKpiResTitle') }}</div>
          <div class="tk-kpi-value">
            {{ ledger.reservations_pending ?? 0 }} / {{ ledger.reservations_waiting ?? 0 }} / {{ ledger.reservations_leaving ?? 0 }}
          </div>
          <div class="tk-kpi-sub">
            {{ t('tkKpiResSub', { p: ledger.reservations_pending ?? 0, w: ledger.reservations_waiting ?? 0, l: ledger.reservations_leaving ?? 0 }) }}
          </div>
          <div class="tk-kpi-foot">
            {{ t('tkKpiResFoot', { matched: stats.reservations_matched_waiting ?? 0, released: stats.reservations_released ?? 0, cancelled: stats.reservations_cancelled ?? 0, expired: stats.reservations_expired ?? 0 }) }}
          </div>
        </article>

        <article class="panel tk-kpi">
          <div class="tk-kpi-label">{{ t('tkKpiDivTitle') }}</div>
          <div class="tk-kpi-value tk-accent">
            {{ stats.active_diverted ?? 0 }}
            <span class="tk-kpi-value-sub">/ {{ stats.shadow_would_divert ?? 0 }}</span>
          </div>
          <div class="tk-kpi-sub">
            {{ t('tkKpiDivSub', { active: stats.active_diverted ?? 0, shadow: stats.shadow_would_divert ?? 0 }) }}
          </div>
          <div class="tk-kpi-foot">
            {{ t('tkKpiDivFoot', { ovf: stats.source_overflows ?? 0, sec: stats.secondary_searches ?? 0, had: stats.source_had_seats ?? 0 }) }}
          </div>
        </article>

        <article class="panel tk-kpi">
          <div class="tk-kpi-label">{{ t('tkKpiSafeTitle') }}</div>
          <div class="tk-kpi-value" :class="safetyAlertCount === 0 ? 'tk-ok' : 'tk-danger'">
            {{ safetyAlertCount === 0 ? t('tkKpiSafeAllClear') : t('tkKpiSafeAlert') }}
          </div>
          <div class="tk-kpi-sub">
            {{ status.thread_fuse_reason || 'OK' }} · {{ status.install_status || '' }}
          </div>
          <div class="tk-kpi-foot">
            {{ t('tkKpiSafeFoot', { oversell: stats.segment_oversell_count ?? 0, dup: stats.duplicate_reservation_count ?? 0, modeBlk: stats.blocked_by_mode_gate ?? 0, doors: stats.doors_unverified_trains ?? 0 }) }}
          </div>
        </article>

        <article class="panel tk-kpi">
          <div class="tk-kpi-label">{{ t('tkKpiPerfTitle') }}</div>
          <div class="tk-kpi-value">
            {{ formatNum(stats.avg_batch_ms, 4) }} <span class="tk-unit">ms</span>
          </div>
          <div class="tk-kpi-sub">{{ t('tkKpiPerfSub', { avg: formatNum(stats.avg_batch_ms, 4) }) }}</div>
          <div class="tk-kpi-foot">
            {{ t('tkKpiPerfFoot', { max: formatNum(stats.max_batch_ms, 4), batches: stats.batches ?? 0, eval: stats.evaluated_passengers ?? 0 }) }}
          </div>
        </article>
      </div>

      <!-- Parameters & Scope Panel -->
      <section class="panel tk-config">
        <div class="tk-section-head">
          <h2>{{ t('tkConfigTitle') }}</h2>
          <div class="tk-presets">
            <button type="button" class="tk-chip-btn" @click="applyPreset(1.1, 300, 1.0)">{{ t('tkPresetConservative') }}</button>
            <button type="button" class="tk-chip-btn preset-rec" @click="applyPreset(1.5, 450, 1.0)">{{ t('tkPresetRecommended') }}</button>
            <button type="button" class="tk-chip-btn" @click="applyPreset(1.8, 700, 1.0)">{{ t('tkPresetRelaxed') }}</button>
          </div>
        </div>

        <div class="tk-param-grid">
          <label class="tk-field">
            <span class="tk-field-label">{{ t('tkParamK') }}</span>
            <input type="number" min="1.0" max="10.0" step="0.05" v-model.number="formK" @input="formDirty = true" />
            <span class="tk-field-hint">{{ t('tkParamKHint') }}</span>
          </label>
          <label class="tk-field">
            <span class="tk-field-label">{{ t('tkParamDmax') }}</span>
            <input type="number" min="0" max="100000" step="10" v-model.number="formDmax" @input="formDirty = true" />
            <span class="tk-field-hint">{{ t('tkParamDmaxHint') }}</span>
          </label>
          <label class="tk-field">
            <span class="tk-field-label">{{ t('tkParamEps') }}</span>
            <input type="number" min="0" max="10000" step="0.5" v-model.number="formEps" @input="formDirty = true" />
            <span class="tk-field-hint">{{ t('tkParamEpsHint') }}</span>
          </label>
          <label class="tk-field">
            <span class="tk-field-label">{{ t('tkParamSafety') }}</span>
            <input type="number" min="0" max="500" step="1" v-model.number="formSafety" @input="formDirty = true" />
            <span class="tk-field-hint">{{ t('tkParamSafetyHint') }}</span>
          </label>
          <label class="tk-field">
            <span class="tk-field-label">{{ t('tkParamTtl') }}</span>
            <input type="number" min="5" max="3600" step="30" v-model.number="formTtlSec" @input="formDirty = true" />
            <span class="tk-field-hint">{{ t('tkParamTtlHint') }}</span>
          </label>
        </div>

        <!-- Allowlist Scope -->
        <div class="tk-scope">
          <div class="tk-scope-head">{{ t('tkScopeTitle') }}</div>
          <div class="tk-scope-grid">
            <!-- OD allowlist -->
            <div class="tk-scope-box">
              <div class="tk-scope-label">
                <span>{{ t('tkOdAllowlist', { n: formOdAllowlist.length }) }}</span>
                <button v-if="formOdAllowlist.length" type="button" class="tk-link-btn" @click="formOdAllowlist = []; formDirty = true">
                  {{ t('tkClearAll') }}
                </button>
              </div>
              <div class="tk-scope-controls">
                <select v-model="pickOrigin">
                  <option value="">{{ t('tkPickOrigin') }}</option>
                  <option v-for="g in groupsCatalog" :key="g.group_id" :value="g.group_id">
                    {{ g.name }} ({{ g.group_id }})
                  </option>
                </select>
                <span class="tk-arrow">→</span>
                <select v-model="pickDest">
                  <option value="">{{ t('tkPickDest') }}</option>
                  <option v-for="g in groupsCatalog" :key="g.group_id" :value="g.group_id">
                    {{ g.name }} ({{ g.group_id }})
                  </option>
                </select>
                <button type="button" class="tk-chip-btn" @click="addOdPair">{{ t('tkAdd') }}</button>
              </div>
              <div v-if="formOdAllowlist.length" class="tk-chips">
                <span v-for="(pair, idx) in formOdAllowlist" :key="`${pair[0]}-${pair[1]}`" class="tk-tag-chip">
                  {{ groupNameById.get(pair[0]) || pair[0] }} → {{ groupNameById.get(pair[1]) || pair[1] }}
                  <button type="button" class="tk-tag-x" @click="removeOdPair(idx)">×</button>
                </span>
              </div>
            </div>

            <!-- Line allowlist -->
            <div class="tk-scope-box">
              <div class="tk-scope-label">
                <span>{{ t('tkLineAllowlist', { n: formLineAllowlist.length }) }}</span>
                <button v-if="formLineAllowlist.length" type="button" class="tk-link-btn" @click="formLineAllowlist = []; formDirty = true">
                  {{ t('tkClearAll') }}
                </button>
              </div>
              <div class="tk-scope-controls">
                <select v-model="pickLine">
                  <option value="">{{ t('tkPickLine') }}</option>
                  <option v-for="ln in linesCatalog" :key="ln.line_id" :value="ln.line_id">
                    {{ ln.name }} (L{{ ln.line_id }})
                  </option>
                </select>
                <button type="button" class="tk-chip-btn" @click="addLineAllow">{{ t('tkAdd') }}</button>
              </div>
              <div v-if="formLineAllowlist.length" class="tk-chips">
                <span v-for="(lid, idx) in formLineAllowlist" :key="lid" class="tk-tag-chip">
                  {{ lineNameById.get(lid) || `L${lid}` }}
                  <button type="button" class="tk-tag-x" @click="removeLineAllow(idx)">×</button>
                </span>
              </div>
            </div>
          </div>
        </div>

        <div class="tk-config-foot">
          <label class="tk-toggle">
            <input type="checkbox" v-model="formResetOnApply" />
            <span>{{ t('tkResetOnApply') }}</span>
          </label>
          <button type="button" class="tk-primary-btn" :disabled="busy" @click="applyConfig">
            {{ busy ? t('tkApplying') : t('tkApplyBtn') }}
          </button>
        </div>
      </section>

      <!-- Tabbed Live Data Tables -->
      <section class="panel tk-tables">
        <div class="tk-tabs-head">
          <div class="tk-tabs" role="tablist">
            <button type="button" :class="{ active: activeTab === 'decisions' }" @click="activeTab = 'decisions'">
              {{ t('tkTabDecisions', { n: decisions.length }) }}
            </button>
            <button type="button" :class="{ active: activeTab === 'corridors' }" @click="activeTab = 'corridors'">
              {{ t('tkTabCorridors', { n: filteredCorridors.length }) }}
            </button>
            <button type="button" :class="{ active: activeTab === 'stops' }" @click="activeTab = 'stops'">
              {{ t('tkTabStops', { n: filteredStops.length }) }}
            </button>
          </div>

          <div v-if="activeTab !== 'decisions'" class="tk-table-filters">
            <label class="tk-toggle">
              <input type="checkbox" v-model="onlyCongested" />
              <span>{{ t('tkFilterCongested') }}</span>
            </label>
            <label v-if="activeTab === 'corridors'" class="tk-toggle">
              <input type="checkbox" v-model="onlyParallel" />
              <span>{{ t('tkFilterParallel') }}</span>
            </label>
            <input type="search" class="tk-search" v-model="searchQuery" :placeholder="t('tkSearchCorridor')" />
          </div>
        </div>

        <!-- Tab 1: Recent Decisions -->
        <div v-if="activeTab === 'decisions'" class="tk-table-wrap">
          <p v-if="!decisions.length" class="tk-empty muted">{{ t('tkNoDecisions') }}</p>
          <table v-else class="tk-table">
            <thead>
              <tr>
                <th>{{ t('tkColTime') }}</th>
                <th>{{ t('tkColEntity') }}</th>
                <th>{{ t('tkColOd') }}</th>
                <th>{{ t('tkColSrcLine') }}</th>
                <th>{{ t('tkColTgtLine') }}</th>
                <th>{{ t('tkColCost') }}</th>
                <th>{{ t('tkColOther') }}</th>
                <th>{{ t('tkColAction') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(d, i) in decisions" :key="`${d.t}-${d.entity}-${i}`">
                <td class="tk-mono">{{ formatSimTime(d.t) }}</td>
                <td class="tk-mono">#{{ d.entity }}</td>
                <td>
                  <strong>{{ d.orig_name }}</strong> → <strong>{{ d.dest_name }}</strong>
                </td>
                <td>
                  {{ d.src_line_name }}
                  <span class="tk-dim">({{ d.src_s0 }}→{{ d.src_s1 }}, q={{ d.q1 }})</span>
                </td>
                <td>
                  {{ d.tgt_line_name }}
                  <span class="tk-dim">({{ d.tgt_s0 }}→{{ d.tgt_s1 }}, q={{ d.q2 }})</span>
                </td>
                <td class="tk-mono">
                  {{ formatNum(d.c1, 1) }} → {{ formatNum(d.c2, 1) }}
                  <span v-if="d.cost_ratio != null" class="tk-ratio">{{ formatNum(d.cost_ratio, 2) }}x</span>
                </td>
                <td class="tk-mono">{{ d.c_other == null ? '—' : formatNum(d.c_other, 1) }}</td>
                <td>
                  <span class="tk-badge-sm" :class="actionBadgeClass(d.action)">{{ d.action }}</span>
                  <span v-if="d.reason && d.reason !== 'OK'" class="tk-reason">{{ d.reason }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Tab 2: Parallel Corridors -->
        <div v-else-if="activeTab === 'corridors'" class="tk-table-wrap">
          <table class="tk-table">
            <thead>
              <tr>
                <th>{{ t('tkColSrcLine') }}</th>
                <th>{{ t('tkColOd') }}</th>
                <th>{{ t('tkColWait') }}</th>
                <th>{{ t('tkColSrcSeats') }}</th>
                <th>{{ t('tkColParAlts') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in filteredCorridors.slice(0, 120)" :key="`${c.line_id}-${c.origin_group_id}-${c.dest_group_id}`">
                <td>
                  <strong>{{ c.line_name }}</strong>
                  <span class="tk-dim">L{{ c.line_id }}</span>
                </td>
                <td>{{ c.origin_name }} → {{ c.dest_name }}</td>
                <td class="tk-mono" :class="{ 'tk-warn-num': (c.source_waiting || 0) >= 50 }">{{ c.source_waiting ?? 0 }}</td>
                <td class="tk-mono">
                  <span class="tk-seat-pill" :class="c.source_quota === 0 ? 'seat-zero' : c.source_quota > 0 ? 'seat-ok' : 'seat-unk'">
                    {{ c.source_quota == null ? t('tkUnverified') : t('tkSeatUnit', { n: c.source_quota }) }}
                  </span>
                </td>
                <td>
                  <span v-if="!c.parallel_alternatives?.length" class="tk-dim">{{ t('tkNoParallel') }}</span>
                  <div v-else class="tk-alt-list">
                    <span
                      v-for="a in c.parallel_alternatives"
                      :key="a.line_id"
                      class="tk-seat-pill"
                      :class="a.quota > 0 ? 'seat-ok' : a.quota === 0 ? 'seat-zero' : 'seat-unk'"
                    >
                      {{ a.line_name }}: {{ a.quota == null ? t('tkUnverified') : t('tkSeatUnit', { n: a.quota }) }}
                    </span>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Tab 3: Stop Visits -->
        <div v-else class="tk-table-wrap">
          <table class="tk-table">
            <thead>
              <tr>
                <th>{{ t('tkColSrcLine') }}</th>
                <th>{{ t('tkColStop') }}</th>
                <th>{{ t('tkColNextStop') }}</th>
                <th>{{ t('tkColWait') }}</th>
                <th>{{ t('tkColSrcSeats') }}</th>
                <th>{{ t('tkColTrain') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in filteredStops.slice(0, 120)" :key="`${s.line_id}-${s.stop_index}`">
                <td>
                  <strong>{{ s.line_name }}</strong>
                  <span class="tk-dim">L{{ s.line_id }}</span>
                </td>
                <td>#{{ s.stop_index }} {{ s.station }}</td>
                <td class="tk-dim">→ {{ s.destination }}</td>
                <td class="tk-mono" :class="{ 'tk-warn-num': (s.waiting || 0) >= 50 }">{{ s.waiting ?? 0 }}</td>
                <td class="tk-mono">
                  <span class="tk-seat-pill" :class="s.net_free === 0 ? 'seat-zero' : s.net_free > 0 ? 'seat-ok' : 'seat-unk'">
                    {{ s.net_free == null ? (s.ambiguous ? t('tkAmbiguous') : t('tkUnverified')) : t('tkSeatUnit', { n: s.net_free }) }}
                  </span>
                </td>
                <td class="tk-mono tk-dim">
                  {{ s.vehicle_id ? `#${s.vehicle_id}` : (s.candidates?.length ? s.candidates.map((id) => `#${id}`).join(' / ') : '—') }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </section>
</template>

<style scoped>
.tk-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
  max-width: 1320px;
}

.tk-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
}

.tk-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

.tk-title-row h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
}

.tk-sub {
  margin: 4px 0 0;
  color: var(--ink-muted);
  font-size: 13px;
}

.tk-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tk-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--ink-secondary);
  cursor: pointer;
  user-select: none;
}

.tk-badge {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.6px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid transparent;
}

.tk-badge-sm {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 999px;
  border: 1px solid transparent;
  white-space: nowrap;
}

.badge-active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.badge-shadow {
  background: var(--warn-bg);
  color: var(--warn-ink);
  border-color: var(--warn-border);
}

.badge-off,
.badge-offline {
  background: var(--bg-subtle);
  color: var(--ink-muted);
  border-color: var(--border-subtle);
}

.badge-reject {
  background: #fdf2f2;
  color: #9b1c1c;
  border-color: #f8b4b4;
}

.tk-mode-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 12px 16px;
}

.tk-mode-group {
  display: inline-flex;
  padding: 3px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  gap: 4px;
}

.tk-mode-btn {
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-secondary);
  font-size: 13px;
  font-weight: 600;
  padding: 6px 14px;
  border-radius: 6px;
}

.tk-mode-btn.selected {
  background: var(--bg-surface);
  color: var(--ink-primary);
  border-color: var(--border-subtle);
  box-shadow: var(--shadow-xs);
}

.tk-mode-btn.shadow-btn.selected {
  background: var(--warn-bg);
  color: var(--warn-ink);
  border-color: var(--warn-border);
}

.tk-mode-btn.active-btn.selected {
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}

.tk-health-pills {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tk-pill {
  font-size: 12px;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
}

.pill-ok {
  background: var(--accent-soft);
  color: var(--accent);
}

.pill-warn {
  background: var(--warn-bg);
  color: var(--warn-ink);
}

.pill-danger {
  background: #fdf2f2;
  color: #9b1c1c;
}

.tk-seq-meta {
  font-size: 12px;
  color: var(--ink-muted);
  font-family: var(--font-mono);
}

.tk-banner {
  padding: 9px 14px;
  border-radius: var(--radius-sm);
  font-size: 13px;
  border: 1px solid transparent;
}

.tk-banner-ok {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}

.tk-banner-err {
  background: #fdf2f2;
  border-color: #f8b4b4;
  color: #9b1c1c;
}

.tk-offline {
  padding: 28px 24px;
  text-align: center;
}

.tk-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.tk-kpi {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tk-kpi-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-muted);
}

.tk-kpi-value {
  font-size: 22px;
  font-weight: 700;
  font-family: var(--font-mono);
  line-height: 1.2;
}

.tk-kpi-value-sub {
  font-size: 15px;
  color: var(--ink-muted);
  font-weight: 600;
}

.tk-unit {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-muted);
}

.tk-accent {
  color: var(--accent);
}

.tk-ok {
  color: var(--accent);
}

.tk-danger {
  color: #b91c1c;
}

.tk-kpi-sub {
  font-size: 12px;
  color: var(--ink-secondary);
}

.tk-kpi-foot {
  margin-top: 2px;
  font-size: 11px;
  color: var(--ink-muted);
}

.tk-config {
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.tk-section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.tk-section-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
}

.tk-presets {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.tk-chip-btn {
  padding: 4px 10px;
  font-size: 12px;
  font-weight: 600;
  border-radius: 999px;
}

.preset-rec {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.tk-param-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
}

.tk-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tk-field-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.tk-field input,
.tk-scope-controls select,
.tk-search {
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--ink-primary);
  border-radius: 6px;
  padding: 6px 9px;
  font: inherit;
  font-size: 13px;
}

.tk-field input {
  font-family: var(--font-mono);
}

.tk-field-hint {
  font-size: 11px;
  color: var(--ink-muted);
  line-height: 1.35;
}

.tk-scope {
  border-top: 1px solid var(--border-hairline);
  padding-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tk-scope-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.tk-scope-grid {
  display: grid;
  grid-template-columns: 1.3fr 1fr;
  gap: 12px;
}

.tk-scope-box {
  background: var(--bg-canvas);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tk-scope-label {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.tk-scope-controls {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.tk-scope-controls select {
  flex: 1;
  min-width: 130px;
}

.tk-arrow {
  color: var(--ink-muted);
  font-weight: 700;
}

.tk-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tk-tag-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  font-size: 12px;
}

.tk-tag-x {
  border: 0;
  background: transparent;
  padding: 0 2px;
  font-size: 14px;
  line-height: 1;
  color: var(--ink-muted);
}

.tk-link-btn {
  border: 0;
  background: transparent;
  padding: 0;
  font-size: 12px;
  color: var(--accent);
}

.tk-config-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding-top: 6px;
  border-top: 1px solid var(--border-hairline);
}

.tk-primary-btn {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
  font-weight: 600;
}

.tk-primary-btn:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}

.tk-tables {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.tk-tabs-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.tk-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 3px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
}

.tk-tabs button {
  border: 0;
  background: transparent;
  color: var(--ink-secondary);
  font-size: 13px;
  font-weight: 600;
  padding: 6px 12px;
  border-radius: 6px;
}

.tk-tabs button.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  box-shadow: var(--shadow-xs);
}

.tk-table-filters {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.tk-search {
  width: 200px;
}

.tk-table-wrap {
  overflow-x: auto;
}

.tk-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.tk-table th {
  text-align: left;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-muted);
  border-bottom: 1px solid var(--border-subtle);
  padding: 8px 10px;
  white-space: nowrap;
}

.tk-table td {
  border-bottom: 1px solid var(--border-hairline);
  padding: 8px 10px;
  vertical-align: middle;
}

.tk-mono {
  font-family: var(--font-mono);
  font-size: 12px;
}

.tk-dim {
  color: var(--ink-muted);
  font-size: 12px;
  margin-left: 4px;
}

.tk-ratio {
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-subtle);
  color: var(--ink-secondary);
  font-size: 11px;
  font-weight: 600;
}

.tk-reason {
  margin-left: 6px;
  font-size: 11px;
  color: var(--ink-muted);
  font-family: var(--font-mono);
}

.tk-warn-num {
  color: #b45309;
  font-weight: 700;
}

.tk-alt-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tk-seat-pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-family: var(--font-mono);
  border: 1px solid transparent;
}

.seat-ok {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.seat-zero {
  background: #fdf2f2;
  color: #9b1c1c;
  border-color: #f8b4b4;
}

.seat-unk {
  background: var(--bg-subtle);
  color: var(--ink-muted);
  border-color: var(--border-subtle);
}

.tk-empty {
  margin: 16px 0;
  text-align: center;
}

@media (max-width: 1100px) {
  .tk-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .tk-param-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .tk-scope-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 680px) {
  .tk-kpi-grid,
  .tk-param-grid {
    grid-template-columns: 1fr;
  }
}
</style>
