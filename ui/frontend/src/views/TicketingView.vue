<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { t } from '../i18n/index.js';
import { getTicketingStatus, updateTicketingConfig } from '../api/ticketing.js';

const STRATEGIES = {
  conservative: { k: 1.15, dmax: 300, eps: 1.0 },
  standard: { k: 1.5, dmax: 450, eps: 1.0 },
  aggressive: { k: 1.8, dmax: 700, eps: 1.0 },
};

const status = ref(null);
const loading = ref(true);
const busy = ref(false);
const errorMsg = ref('');
const toastMsg = ref('');

// Navigation & filters
const selectedLineId = ref(null);
const lineQuery = ref('');
const activeTab = ref('corridors');
const onlyCongested = ref(false);
const onlyParallel = ref(true);
const tableQuery = ref('');

// Collapsible scope drawer
const showScope = ref(false);
const scopeOd = ref([]);
const scopeLines = ref([]);
const scopeDirty = ref(false);
const pickOrigin = ref('');
const pickDest = ref('');
const pickLine = ref('');

let pollTimer = null;
let toastTimer = null;
let activeController = null;

const available = computed(() => Boolean(status.value?.available));
const currentMode = computed(() => String(status.value?.mode || 'OFFLINE').toUpperCase());
const stats = computed(() => status.value?.stats || {});
const decisions = computed(() => status.value?.recent_decisions || []);
const corridors = computed(() => status.value?.corridors || []);
const stopVisits = computed(() => status.value?.stop_visits || []);
const linesCatalog = computed(() => status.value?.lines_catalog || []);
const groupsCatalog = computed(() => status.value?.station_groups_catalog || []);

const activeStrategy = computed(() => {
  const k = Number(status.value?.config?.max_cost_ratio ?? 1.5);
  if (k <= 1.25) return 'conservative';
  if (k >= 1.65) return 'aggressive';
  return 'standard';
});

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

// Per-line rollups for left sidebar
const lineStatsMap = computed(() => {
  const m = new Map();
  for (const sv of stopVisits.value) {
    const lid = sv.line_id;
    let rec = m.get(lid);
    if (!rec) {
      rec = { waiting: 0, fullStops: 0, maxWait: 0 };
      m.set(lid, rec);
    }
    const w = Number(sv.waiting || 0);
    rec.waiting += w;
    if (w > rec.maxWait) rec.maxWait = w;
    if (sv.net_free === 0) rec.fullStops += 1;
  }
  return m;
});

const sortedLines = computed(() => {
  const q = lineQuery.value.trim().toLowerCase();
  const list = linesCatalog.value.map((ln) => {
    const st = lineStatsMap.value.get(ln.line_id) || { waiting: 0, fullStops: 0, maxWait: 0 };
    return { ...ln, ...st };
  });
  const filtered = q ? list.filter((ln) => ln.name.toLowerCase().includes(q)) : list;
  return filtered.sort((a, b) => (b.fullStops - a.fullStops) || (b.waiting - a.waiting) || a.name.localeCompare(b.name));
});

// Scoped metrics (for selected line or all lines)
const scopedStops = computed(() =>
  selectedLineId.value == null
    ? stopVisits.value
    : stopVisits.value.filter((s) => s.line_id === selectedLineId.value),
);

const scopedCorridors = computed(() =>
  selectedLineId.value == null
    ? corridors.value
    : corridors.value.filter((c) => c.line_id === selectedLineId.value),
);

const totalWaiting = computed(() => scopedStops.value.reduce((acc, s) => acc + Number(s.waiting || 0), 0));

const busiestStop = computed(() => {
  let best = null;
  for (const s of scopedStops.value) {
    if (!best || (s.waiting || 0) > (best.waiting || 0)) best = s;
  }
  return best && (best.waiting || 0) > 0 ? best : null;
});

const fullStopsCount = computed(() => scopedStops.value.filter((s) => s.net_free === 0).length);

const divertableCongestedCount = computed(() =>
  scopedCorridors.value.filter((c) => c.congested && c.has_parallel_seats).length,
);

const filteredCorridors = computed(() => {
  const q = tableQuery.value.trim().toLowerCase();
  return scopedCorridors.value.filter((c) => {
    if (onlyCongested.value && !c.congested) return false;
    if (onlyParallel.value && !c.has_parallel) return false;
    if (!q) return true;
    const alts = (c.parallel_alternatives || []).map((a) => a.line_name).join(' ');
    return `${c.line_name} ${c.origin_name} ${c.dest_name} ${alts}`.toLowerCase().includes(q);
  });
});

const filteredStops = computed(() => {
  const q = tableQuery.value.trim().toLowerCase();
  return scopedStops.value.filter((s) => {
    if (onlyCongested.value && !(s.net_free === 0 || (s.waiting || 0) >= 50)) return false;
    if (!q) return true;
    return `${s.line_name} ${s.station} ${s.destination}`.toLowerCase().includes(q);
  });
});

const filteredDecisions = computed(() => {
  if (selectedLineId.value == null) return decisions.value;
  return decisions.value.filter(
    (d) => d.src_line === selectedLineId.value || d.tgt_line === selectedLineId.value,
  );
});

const scopeCount = computed(() => scopeOd.value.length + scopeLines.value.length);

const headerSub = computed(() => {
  if (!available.value) return t('tkSubOffline');
  const lines = linesCatalog.value.length || status.value?.ledger?.controlled_lines || 0;
  const full = stopVisits.value.filter((s) => s.net_free === 0).length;
  if (currentMode.value === 'SHADOW') {
    return t('tkSubSim', { lines, congested: full, diverted: stats.value.shadow_would_divert ?? 0 });
  }
  return t('tkSubOnline', { lines, congested: full, diverted: stats.value.active_diverted ?? 0 });
});

function showToast(msg) {
  toastMsg.value = msg;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastMsg.value = '';
  }, 3000);
}

function syncScope(data) {
  if (!data?.available || !data.config || scopeDirty.value) return;
  if (Array.isArray(data.config.applied_od_allowlist)) {
    scopeOd.value = data.config.applied_od_allowlist.map((p) => [Number(p[0]), Number(p[1])]);
  }
  if (Array.isArray(data.config.applied_line_allowlist)) {
    scopeLines.value = data.config.applied_line_allowlist.map((id) => Number(id));
  }
}

async function fetchStatus(manual = false) {
  if (activeController) activeController.abort();
  activeController = new AbortController();
  try {
    if (manual) loading.value = true;
    const data = await getTicketingStatus(true, manual, activeController.signal);
    status.value = data;
    syncScope(data);
    errorMsg.value = '';
  } catch (err) {
    if (err?.name === 'AbortError') return;
    errorMsg.value = err?.message || 'Request failed';
  } finally {
    loading.value = false;
  }
}

async function applySettings({ mode, strategy }) {
  if (busy.value || !available.value) return;
  busy.value = true;
  errorMsg.value = '';
  try {
    const targetMode = mode || (currentMode.value === 'OFFLINE' ? 'shadow' : currentMode.value.toLowerCase());
    const preset = STRATEGIES[strategy || activeStrategy.value] || STRATEGIES.standard;
    await updateTicketingConfig({
      mode: targetMode,
      max_cost_ratio: preset.k,
      max_cost_delta: preset.dmax,
      mode_margin: preset.eps,
      safety_margin: 0,
      pending_ttl_ms: 600000,
      od_allowlist: scopeOd.value,
      line_allowlist: scopeLines.value,
      reset_stats: false,
    });
    scopeDirty.value = false;
    showToast(t('tkAppliedToast'));
    await fetchStatus(true);
  } catch (err) {
    errorMsg.value = err?.message || 'Failed to update settings';
  } finally {
    busy.value = false;
  }
}

function addOdPair() {
  const o = Number(pickOrigin.value);
  const d = Number(pickDest.value);
  if (!o || !d || o === d || scopeOd.value.length >= 32) return;
  if (scopeOd.value.some((p) => p[0] === o && p[1] === d)) return;
  scopeOd.value = [...scopeOd.value, [o, d]];
  scopeDirty.value = true;
}

function removeOdPair(idx) {
  scopeOd.value = scopeOd.value.filter((_, i) => i !== idx);
  scopeDirty.value = true;
}

function addLineAllow() {
  const lid = Number(pickLine.value);
  if (!lid || scopeLines.value.length >= 32 || scopeLines.value.includes(lid)) return;
  scopeLines.value = [...scopeLines.value, lid];
  scopeDirty.value = true;
}

function removeLineAllow(idx) {
  scopeLines.value = scopeLines.value.filter((_, i) => i !== idx);
  scopeDirty.value = true;
}

function clearScope() {
  scopeOd.value = [];
  scopeLines.value = [];
  scopeDirty.value = true;
}

function formatSimTime(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return '—';
  const totalSec = Math.floor(ms / 1000);
  const h = Math.floor((totalSec % 86400) / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function decisionLabel(d) {
  if (d.action === 'ACTIVE_DIVERTED') return { text: t('tkActDiverted'), cls: 'pill-ok' };
  if (d.action === 'SHADOW_WOULD_DIVERT') return { text: t('tkActShadow'), cls: 'pill-warn' };
  const reason = String(d.reason || '');
  if (reason.includes('DETOUR')) return { text: t('tkActDetour'), cls: 'pill-muted' };
  if (reason.includes('MISMATCH')) return { text: t('tkActMismatch'), cls: 'pill-muted' };
  if (reason.includes('MODE')) return { text: t('tkActModeGate'), cls: 'pill-muted' };
  if (reason.includes('SEAT') || reason.includes('QUOTA')) return { text: t('tkActNoSeats'), cls: 'pill-muted' };
  return { text: t('tkActRejected'), cls: 'pill-muted' };
}

function costDeltaLabel(d) {
  if (typeof d.cost_ratio !== 'number' || !Number.isFinite(d.cost_ratio)) return '';
  const pct = Math.round((d.cost_ratio - 1) * 100);
  if (pct <= -2) return t('tkTimeFaster', { pct: Math.abs(pct) });
  if (pct >= 2) return t('tkTimeSlower', { pct });
  return t('tkTimeSame');
}

onMounted(() => {
  fetchStatus(true);
  pollTimer = setInterval(() => {
    if (!busy.value) fetchStatus(false);
  }, 2500);
});

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer);
  if (toastTimer) clearTimeout(toastTimer);
  if (activeController) activeController.abort();
});
</script>

<template>
  <section id="ticketing-page" class="tk-page">
    <!-- Top bar: mirrors TimetableView rhythm -->
    <div class="tk-head">
      <div class="tk-head-left">
        <h1>{{ t('tkTitle') }}</h1>
        <p class="tk-sub">{{ headerSub }}</p>
      </div>

      <div class="tk-controls">
        <!-- Mode segmented switch -->
        <div v-if="available" class="seg-group" role="group" aria-label="Mode">
          <button
            type="button"
            :class="{ active: currentMode === 'OFF' }"
            :disabled="busy"
            @click="applySettings({ mode: 'off' })"
          >
            {{ t('tkModeOff') }}
          </button>
          <button
            type="button"
            class="seg-sim"
            :class="{ active: currentMode === 'SHADOW' }"
            :disabled="busy"
            @click="applySettings({ mode: 'shadow' })"
          >
            {{ t('tkModeShadow') }}
          </button>
          <button
            type="button"
            class="seg-on"
            :class="{ active: currentMode === 'ACTIVE' }"
            :disabled="busy || !status.hooks_installed"
            @click="applySettings({ mode: 'active' })"
          >
            {{ t('tkModeActive') }}
          </button>
        </div>

        <!-- Strategy tendency -->
        <div v-if="available && currentMode !== 'OFF'" class="seg-group" role="group" :aria-label="t('tkStrategyLabel')">
          <button
            type="button"
            :class="{ active: activeStrategy === 'conservative' }"
            :disabled="busy"
            :title="t('tkStrategyConservativeTip')"
            @click="applySettings({ strategy: 'conservative' })"
          >
            {{ t('tkStrategyConservative') }}
          </button>
          <button
            type="button"
            :class="{ active: activeStrategy === 'standard' }"
            :disabled="busy"
            :title="t('tkStrategyStandardTip')"
            @click="applySettings({ strategy: 'standard' })"
          >
            {{ t('tkStrategyStandard') }}
          </button>
          <button
            type="button"
            :class="{ active: activeStrategy === 'aggressive' }"
            :disabled="busy"
            :title="t('tkStrategyAggressiveTip')"
            @click="applySettings({ strategy: 'aggressive' })"
          >
            {{ t('tkStrategyAggressive') }}
          </button>
        </div>

        <button
          v-if="available"
          type="button"
          class="btn-lite"
          :class="{ 'btn-scoped': scopeCount > 0 }"
          @click="showScope = !showScope"
        >
          {{ scopeCount > 0 ? t('tkScopeActive', { n: scopeCount }) : t('tkScopeBtn') }}
        </button>

        <button type="button" class="btn-lite" :disabled="busy" @click="fetchStatus(true)">
          {{ t('tkRefresh') }}
        </button>
      </div>
    </div>

    <!-- Compact toast / error -->
    <div v-if="toastMsg" class="tk-toast">{{ toastMsg }}</div>
    <div v-if="errorMsg" class="tk-err">{{ errorMsg }}</div>

    <!-- Optional collapsible scope panel -->
    <div v-if="available && showScope" class="panel tk-scope-panel">
      <div class="tk-scope-top">
        <span class="muted">{{ t('tkScopeDesc') }}</span>
        <div class="tk-scope-actions">
          <button v-if="scopeCount > 0" type="button" class="btn-lite" @click="clearScope">{{ t('tkClearAll') }}</button>
          <button type="button" class="btn-primary" :disabled="busy" @click="applySettings({})">{{ t('tkApplyScope') }}</button>
        </div>
      </div>
      <div class="tk-scope-cols">
        <div class="tk-scope-col">
          <span class="tk-scope-label">{{ t('tkScopeOd') }} ({{ scopeOd.length }}/32)</span>
          <div class="tk-scope-row">
            <select v-model="pickOrigin">
              <option value="">{{ t('tkPickOrigin') }}</option>
              <option v-for="g in groupsCatalog" :key="g.group_id" :value="g.group_id">{{ g.name }}</option>
            </select>
            <span class="muted">→</span>
            <select v-model="pickDest">
              <option value="">{{ t('tkPickDest') }}</option>
              <option v-for="g in groupsCatalog" :key="g.group_id" :value="g.group_id">{{ g.name }}</option>
            </select>
            <button type="button" class="btn-lite" @click="addOdPair">{{ t('tkAdd') }}</button>
          </div>
          <div v-if="scopeOd.length" class="tk-chips">
            <span v-for="(pair, idx) in scopeOd" :key="`${pair[0]}-${pair[1]}`" class="tk-chip">
              {{ groupNameById.get(pair[0]) || pair[0] }} → {{ groupNameById.get(pair[1]) || pair[1] }}
              <button type="button" @click="removeOdPair(idx)">×</button>
            </span>
          </div>
        </div>
        <div class="tk-scope-col">
          <span class="tk-scope-label">{{ t('tkScopeLine') }} ({{ scopeLines.length }}/32)</span>
          <div class="tk-scope-row">
            <select v-model="pickLine">
              <option value="">{{ t('tkPickLine') }}</option>
              <option v-for="ln in linesCatalog" :key="ln.line_id" :value="ln.line_id">{{ ln.name }}</option>
            </select>
            <button type="button" class="btn-lite" @click="addLineAllow">{{ t('tkAdd') }}</button>
          </div>
          <div v-if="scopeLines.length" class="tk-chips">
            <span v-for="(lid, idx) in scopeLines" :key="lid" class="tk-chip">
              {{ lineNameById.get(lid) || `L${lid}` }}
              <button type="button" @click="removeLineAllow(idx)">×</button>
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- Offline state -->
    <div v-if="!loading && !available" class="panel tk-offline">
      <h2>{{ t('tkOfflineTitle') }}</h2>
      <p class="muted">{{ t('tkOfflineBody') }}</p>
    </div>

    <!-- Full-width 2-column workspace -->
    <div v-if="available" class="tk-body">
      <!-- Left sidebar: passenger rail lines -->
      <aside class="panel tk-lines">
        <div class="tk-lines-head">
          <h2>{{ t('tkLinesHeader', { n: linesCatalog.length }) }}</h2>
          <input type="search" v-model="lineQuery" :placeholder="t('tkSearchLines')" />
        </div>
        <div class="tk-line-list">
          <button
            type="button"
            :aria-pressed="selectedLineId === null"
            @click="selectedLineId = null"
          >
            <span class="tk-line-name">{{ t('tkAllLines') }}</span>
            <small>{{ linesCatalog.length }}</small>
          </button>
          <button
            v-for="ln in sortedLines"
            :key="ln.line_id"
            type="button"
            :aria-pressed="selectedLineId === ln.line_id"
            @click="selectedLineId = ln.line_id"
          >
            <span class="tk-line-name">{{ ln.name }}</span>
            <span
              class="tk-line-tag"
              :class="ln.fullStops > 0 ? 'tag-full' : ln.waiting >= 50 ? 'tag-busy' : 'tag-clear'"
            >
              {{
                ln.fullStops > 0
                  ? t('tkBadgeFull', { w: ln.waiting })
                  : ln.waiting > 0
                    ? t('tkBadgeBusy', { w: ln.waiting })
                    : t('tkBadgeClear')
              }}
            </span>
          </button>
        </div>
      </aside>

      <!-- Right main area: KPIs + side-by-side corridors table & live diversion feed -->
      <div class="tk-main">
        <!-- 3 player-oriented KPI cards -->
        <div class="tk-kpis">
          <article class="kpi-card">
            <span class="kpi-label">{{ t('tkKpiWaitLabel') }}</span>
            <strong>{{ totalWaiting.toLocaleString() }}</strong>
            <small v-if="busiestStop">{{ t('tkKpiWaitSub', { station: busiestStop.station, n: busiestStop.waiting }) }}</small>
            <small v-else>{{ t('tkKpiWaitNone') }}</small>
          </article>

          <article class="kpi-card">
            <span class="kpi-label">{{ t('tkKpiCongLabel') }}</span>
            <strong :class="{ 'num-warn': fullStopsCount > 0 }">{{ fullStopsCount }}</strong>
            <small>{{ t('tkKpiCongSub', { n: divertableCongestedCount }) }}</small>
          </article>

          <article class="kpi-card">
            <span class="kpi-label">{{ currentMode === 'SHADOW' ? t('tkKpiDivSimLabel') : t('tkKpiDivLabel') }}</span>
            <strong class="num-accent">
              {{ currentMode === 'SHADOW' ? (stats.shadow_would_divert ?? 0) : (stats.active_diverted ?? 0) }}
            </strong>
            <small>{{ t('tkKpiDivSub', { ovf: stats.source_overflows ?? 0 }) }}</small>
          </article>
        </div>

        <!-- Wide split: Corridors/Stops table + Recent Diversion Feed -->
        <div class="tk-workspace-split">
          <!-- Primary table panel -->
          <section class="panel tk-table-panel">
            <div class="tk-table-head">
              <div class="seg-group">
                <button type="button" :class="{ active: activeTab === 'corridors' }" @click="activeTab = 'corridors'">
                  {{ t('tkTabCorridors', { n: filteredCorridors.length }) }}
                </button>
                <button type="button" :class="{ active: activeTab === 'stops' }" @click="activeTab = 'stops'">
                  {{ t('tkTabStops', { n: filteredStops.length }) }}
                </button>
              </div>
              <div class="tk-filters">
                <label class="tk-chk">
                  <input type="checkbox" v-model="onlyCongested" />
                  <span>{{ t('tkFilterCongested') }}</span>
                </label>
                <label v-if="activeTab === 'corridors'" class="tk-chk">
                  <input type="checkbox" v-model="onlyParallel" />
                  <span>{{ t('tkFilterParallel') }}</span>
                </label>
                <input type="search" class="tk-search" v-model="tableQuery" :placeholder="t('tkSearchTable')" />
              </div>
            </div>

            <div class="tk-table-scroll">
              <table v-if="activeTab === 'corridors'" class="tk-table">
                <thead>
                  <tr>
                    <th v-if="selectedLineId === null">{{ t('tkColLine') }}</th>
                    <th>{{ t('tkColOd') }}</th>
                    <th>{{ t('tkColWait') }}</th>
                    <th>{{ t('tkColSrcSeats') }}</th>
                    <th>{{ t('tkColParAlts') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="!filteredCorridors.length">
                    <td :colspan="selectedLineId === null ? 5 : 4" class="tk-empty">{{ t('tkNoRows') }}</td>
                  </tr>
                  <tr v-for="c in filteredCorridors.slice(0, 120)" :key="`${c.line_id}-${c.origin_group_id}-${c.dest_group_id}`">
                    <td v-if="selectedLineId === null" class="col-strong">{{ c.line_name }}</td>
                    <td>{{ c.origin_name }} → {{ c.dest_name }}</td>
                    <td class="col-num" :class="{ 'num-warn': (c.source_waiting || 0) >= 50 }">{{ c.source_waiting ?? 0 }}</td>
                    <td>
                      <span class="seat-pill" :class="c.source_quota === 0 ? 'seat-full' : c.source_quota > 0 ? 'seat-ok' : 'seat-unk'">
                        {{ c.source_quota == null ? t('tkSeatPending') : c.source_quota === 0 ? t('tkNoSeats') : t('tkSeatUnit', { n: c.source_quota }) }}
                      </span>
                    </td>
                    <td>
                      <span v-if="!c.parallel_alternatives?.length" class="muted">{{ t('tkNoParallel') }}</span>
                      <div v-else class="alt-wrap">
                        <span
                          v-for="a in c.parallel_alternatives"
                          :key="a.line_id"
                          class="seat-pill"
                          :class="a.quota > 0 ? 'seat-ok' : a.quota === 0 ? 'seat-full' : 'seat-unk'"
                        >
                          {{ a.line_name }} · {{ a.quota == null ? t('tkSeatPending') : a.quota === 0 ? t('tkNoSeats') : t('tkSeatUnit', { n: a.quota }) }}
                        </span>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>

              <table v-else class="tk-table">
                <thead>
                  <tr>
                    <th v-if="selectedLineId === null">{{ t('tkColLine') }}</th>
                    <th>{{ t('tkColStop') }}</th>
                    <th>{{ t('tkColToward') }}</th>
                    <th>{{ t('tkColWait') }}</th>
                    <th>{{ t('tkColSrcSeats') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="!filteredStops.length">
                    <td :colspan="selectedLineId === null ? 5 : 4" class="tk-empty">{{ t('tkNoRows') }}</td>
                  </tr>
                  <tr v-for="s in filteredStops.slice(0, 120)" :key="`${s.line_id}-${s.stop_index}`">
                    <td v-if="selectedLineId === null" class="col-strong">{{ s.line_name }}</td>
                    <td>{{ s.station }}</td>
                    <td class="muted">{{ s.destination }}</td>
                    <td class="col-num" :class="{ 'num-warn': (s.waiting || 0) >= 50 }">{{ s.waiting ?? 0 }}</td>
                    <td>
                      <span class="seat-pill" :class="s.net_free === 0 ? 'seat-full' : s.net_free > 0 ? 'seat-ok' : 'seat-unk'">
                        {{ s.net_free == null ? (s.ambiguous ? t('tkAmbiguous') : t('tkSeatPending')) : s.net_free === 0 ? t('tkNoSeats') : t('tkSeatUnit', { n: s.net_free }) }}
                      </span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <!-- Right feed panel: Recent human-readable diversions -->
          <aside class="panel tk-feed">
            <div class="tk-feed-head">
              <h2>{{ t('tkFeedTitle') }}</h2>
              <span class="muted">{{ filteredDecisions.length }}</span>
            </div>
            <p v-if="!filteredDecisions.length" class="tk-empty">{{ t('tkFeedEmpty') }}</p>
            <ul v-else class="tk-feed-list">
              <li v-for="(d, i) in filteredDecisions" :key="`${d.t}-${d.entity}-${i}`" class="tk-feed-item">
                <div class="tk-feed-top">
                  <strong class="tk-feed-od">{{ d.orig_name }} → {{ d.dest_name }}</strong>
                  <span class="feed-pill" :class="decisionLabel(d).cls">{{ decisionLabel(d).text }}</span>
                </div>
                <div class="tk-feed-route">
                  <span class="route-src">{{ d.src_line_name }}</span>
                  <span class="muted">→</span>
                  <span class="route-tgt">{{ d.tgt_line_name }}</span>
                  <span v-if="d.q2 > 0" class="route-seats">{{ t('tkSeatUnit', { n: d.q2 }) }}</span>
                </div>
                <div class="tk-feed-meta">
                  <span>{{ formatSimTime(d.t) }}</span>
                  <span v-if="costDeltaLabel(d)">{{ costDeltaLabel(d) }}</span>
                </div>
              </li>
            </ul>
          </aside>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.tk-page {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.tk-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}

.tk-head-left h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
}

.tk-sub {
  margin: 3px 0 0;
  font-size: 12.5px;
  color: var(--ink-muted);
}

.tk-controls {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.seg-group {
  display: inline-flex;
  padding: 2px;
  gap: 2px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}

.seg-group button {
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-secondary);
  font-size: 12.5px;
  font-weight: 600;
  padding: 5px 11px;
  border-radius: 6px;
}

.seg-group button.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  border-color: var(--border-subtle);
  box-shadow: var(--shadow-xs);
}

.seg-group button.seg-sim.active {
  background: var(--warn-bg);
  color: var(--warn-ink);
  border-color: var(--warn-border);
}

.seg-group button.seg-on.active {
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}

.btn-lite {
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 600;
}

.btn-scoped {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}

.btn-primary {
  padding: 6px 14px;
  font-size: 12.5px;
  font-weight: 600;
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

.btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}

.tk-toast {
  padding: 8px 14px;
  border-radius: var(--radius-sm);
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
  color: var(--accent);
  font-size: 13px;
}

.tk-err {
  padding: 8px 14px;
  border-radius: var(--radius-sm);
  background: #fdf2f2;
  border: 1px solid #f8b4b4;
  color: #9b1c1c;
  font-size: 13px;
}

.tk-scope-panel {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tk-scope-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  font-size: 12.5px;
}

.tk-scope-actions {
  display: flex;
  gap: 8px;
}

.tk-scope-cols {
  display: grid;
  grid-template-columns: 1.3fr 1fr;
  gap: 12px;
}

.tk-scope-col {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tk-scope-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.tk-scope-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.tk-scope-row select {
  flex: 1;
  min-width: 120px;
  padding: 6px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  background: var(--bg-surface);
  font: inherit;
  font-size: 12.5px;
}

.tk-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tk-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg-canvas);
  border: 1px solid var(--border-subtle);
  font-size: 12px;
}

.tk-chip button {
  border: 0;
  background: transparent;
  padding: 0 2px;
  color: var(--ink-muted);
}

.tk-offline {
  padding: 36px 24px;
  text-align: center;
}

/* Full-width 2-column body matching TimetableView */
.tk-body {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 14px;
  align-items: start;
}

.tk-lines {
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  position: sticky;
  top: 12px;
  max-height: calc(100dvh - 140px);
}

.tk-lines-head {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tk-lines-head h2 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
}

.tk-lines-head input,
.tk-search {
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  border-radius: 6px;
  padding: 6px 9px;
  font: inherit;
  font-size: 12.5px;
  color: var(--ink-primary);
}

.tk-line-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  overflow-y: auto;
  padding-right: 2px;
}

.tk-line-list button {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  width: 100%;
  text-align: left;
  padding: 8px 10px;
  background: var(--bg-canvas);
  border-color: transparent;
  font-size: 12.5px;
}

.tk-line-list button:hover {
  background: var(--bg-subtle);
  border-color: var(--border-hairline);
}

.tk-line-list button[aria-pressed='true'] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}

.tk-line-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tk-line-tag {
  font-size: 11px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
  flex-shrink: 0;
}

.tag-full {
  background: #fdf2f2;
  color: #9b1c1c;
}

.tag-busy {
  background: var(--warn-bg);
  color: var(--warn-ink);
}

.tag-clear {
  background: var(--bg-surface);
  color: var(--ink-muted);
}

.tk-main {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}

.tk-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.kpi-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-xs);
  padding: 14px 16px;
}

.kpi-label {
  display: block;
  font-size: 12px;
  color: var(--ink-muted);
}

.kpi-card strong {
  display: block;
  font-size: 22px;
  font-weight: 700;
  font-family: var(--font-mono);
  margin: 5px 0 3px;
  color: var(--ink-primary);
}

.kpi-card small {
  font-size: 12px;
  color: var(--ink-secondary);
}

.num-warn {
  color: #b45309 !important;
}

.num-accent {
  color: var(--accent) !important;
}

.tk-workspace-split {
  display: grid;
  grid-template-columns: minmax(0, 1.75fr) minmax(300px, 0.95fr);
  gap: 14px;
  align-items: start;
}

.tk-table-panel {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.tk-table-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.tk-filters {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.tk-chk {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  color: var(--ink-secondary);
  cursor: pointer;
}

.tk-search {
  width: 170px;
}

.tk-table-scroll {
  overflow-x: auto;
}

.tk-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.tk-table th,
.tk-table td {
  padding: 9px 10px;
  border-bottom: 1px solid var(--border-hairline);
  text-align: left;
  vertical-align: middle;
}

.tk-table th {
  color: var(--ink-muted);
  font-size: 12px;
  font-weight: 600;
  background: var(--bg-canvas);
  white-space: nowrap;
}

.tk-table tbody tr:hover {
  background: var(--bg-canvas);
}

.col-strong {
  font-weight: 600;
}

.col-num {
  font-family: var(--font-mono);
  font-weight: 600;
}

.alt-wrap {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.seat-pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-family: var(--font-mono);
  border: 1px solid transparent;
  white-space: nowrap;
}

.seat-ok {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}

.seat-full {
  background: #fdf2f2;
  color: #9b1c1c;
  border-color: #f8b4b4;
}

.seat-unk {
  background: var(--bg-subtle);
  color: var(--ink-muted);
  border-color: var(--border-subtle);
}

.tk-feed {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: calc(100dvh - 250px);
  overflow-y: auto;
}

.tk-feed-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.tk-feed-head h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.tk-feed-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tk-feed-item {
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--bg-canvas);
  border: 1px solid var(--border-hairline);
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.tk-feed-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}

.tk-feed-od {
  font-size: 13px;
}

.feed-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}

.pill-ok {
  background: var(--accent-soft);
  color: var(--accent);
}

.pill-warn {
  background: var(--warn-bg);
  color: var(--warn-ink);
}

.pill-muted {
  background: var(--bg-subtle);
  color: var(--ink-muted);
}

.tk-feed-route {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12.5px;
}

.route-src {
  color: var(--ink-secondary);
}

.route-tgt {
  font-weight: 600;
  color: var(--ink-primary);
}

.route-seats {
  font-size: 11px;
  font-family: var(--font-mono);
  color: var(--accent);
  background: var(--accent-soft);
  padding: 1px 6px;
  border-radius: 999px;
}

.tk-feed-meta {
  display: flex;
  justify-content: space-between;
  font-size: 11.5px;
  color: var(--ink-muted);
  font-family: var(--font-mono);
}

.tk-empty {
  text-align: center;
  color: var(--ink-muted);
  font-size: 13px;
  padding: 24px 10px;
  margin: 0;
}

@media (max-width: 1280px) {
  .tk-workspace-split {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 960px) {
  .tk-body {
    grid-template-columns: 1fr;
  }
  .tk-lines {
    position: static;
    max-height: 260px;
  }
  .tk-kpis,
  .tk-scope-cols {
    grid-template-columns: 1fr;
  }
}
</style>
