<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { generateTimetablePlan, getTimetablePlan } from '../api/timetable.js';
import { getLineColor } from '../maps/line-palette.js';
import { t } from '../i18n/index.js';

const plan = ref(null);
const viewMode = ref('corridor');
const windowMinutes = ref(120);
const selectedLineId = ref(null);
const selectedCorridorId = ref(null);
const lineQuery = ref('');
const loading = ref(false);
const generating = ref(false);
const error = ref('');
let controller = null;

const WINDOW_OPTIONS = [30, 60, 120];

const lines = computed(() => plan.value?.lines || []);
const corridors = computed(() => plan.value?.corridors || []);

const filteredLines = computed(() => {
  const q = lineQuery.value.trim().toLowerCase();
  return q ? lines.value.filter(l => (l.line_name || '').toLowerCase().includes(q)) : lines.value;
});

const filteredCorridors = computed(() => {
  const q = lineQuery.value.trim().toLowerCase();
  if (!q) return corridors.value;
  return corridors.value.filter(
    c =>
      (c.name || '').toLowerCase().includes(q)
      || (c.lines || []).some(l => (l.line_name || '').toLowerCase().includes(q)),
  );
});

const currentLine = computed(() =>
  lines.value.find(l => l.line_id === selectedLineId.value) || lines.value[0] || null,
);

const currentCorridor = computed(() =>
  corridors.value.find(c => c.corridor_id === selectedCorridorId.value) || corridors.value[0] || null,
);

function jumpToLine(lineId) {
  selectedLineId.value = lineId;
  viewMode.value = 'line';
}

const serviceLabel = kind => t({ PASSENGER: 'svcPassenger', FREIGHT: 'svcFreight', MIXED: 'svcMixed' }[kind] || 'svcUnknown');
const platformLabel = status => t({ VERIFIED_FIT: 'platFit', TOO_SHORT: 'platTooShort', UNKNOWN: 'platUnknown' }[status] || 'platUnknown');
const planSourceLabel = src => t({
  CR_PERIODIC_TIMETABLE: 'srcCr',
  OFFLINE_PREVIEW: 'srcOffline',
  SAVED_PLAN: 'srcSaved',
}[src] || 'srcPreview');

function formatClock(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const s = Math.max(0, Math.round(seconds));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
}

function formatKm(meters) {
  if (!Number.isFinite(meters)) return '—';
  return `${(meters / 1000).toFixed(2)} km`;
}

function declutterLabelY(rows, minGap = 15, minY = PAD.top, maxY = 460) {
  if (!rows.length) return [];
  const effectiveGap = Math.min(minGap, (maxY - minY) / Math.max(1, rows.length - 1));
  const placed = rows.map(r => ({ ...r, labelY: r.y }));
  for (let i = 1; i < placed.length; i += 1) {
    if (placed[i].labelY - placed[i - 1].labelY < effectiveGap) {
      placed[i].labelY = placed[i - 1].labelY + effectiveGap;
    }
  }
  const overflow = placed[placed.length - 1].labelY - maxY;
  if (overflow > 0) {
    placed[placed.length - 1].labelY = maxY;
    for (let i = placed.length - 2; i >= 0; i -= 1) {
      if (placed[i + 1].labelY - placed[i].labelY < effectiveGap) {
        placed[i].labelY = placed[i + 1].labelY - effectiveGap;
      }
      if (placed[i].labelY < minY) placed[i].labelY = minY;
    }
  }
  return placed;
}

const SVG_W = 980;
const PAD = { left: 185, right: 32, top: 30, bottom: 40 };

const diagram = computed(() => {
  const line = currentLine.value;
  if (!line || !line.stops?.length) return null;
  const hasUnifiedTrips = Array.isArray(line.trips) && line.trips.length > 0;
  const period = hasUnifiedTrips
    ? Number(line.window_seconds || plan.value?.window_seconds || line.plan_period_seconds || 7200)
    : Number(line.cycle_seconds || 0);
  if (!period) return null;

  const stops = line.stops;
  const svgH = Math.max(500, Math.min(1120, PAD.top + PAD.bottom + stops.length * 22));
  const plotW = SVG_W - PAD.left - PAD.right;
  const plotH = svgH - PAD.top - PAD.bottom;
  const xOf = t => PAD.left + (t / period) * plotW;

  const totalDist = Number(line.total_distance_m || 0);
  const useMileage = totalDist > 0 && stops.every(s => Number.isFinite(Number(s.distance_from_origin_m)));
  const yOfDist = dist =>
    useMileage ? PAD.top + (Number(dist) / totalDist) * plotH : PAD.top;
  const yOfStop = (stop, idx) =>
    useMileage
      ? yOfDist(stop.distance_from_origin_m)
      : PAD.top + (idx / Math.max(1, stops.length - 1)) * plotH;

  const tickCount = period >= 7200 ? 8 : 6;
  const xTicks = Array.from({ length: tickCount + 1 }, (_, i) => {
    const sec = (period / tickCount) * i;
    return { x: xOf(sec), label: formatClock(sec) };
  });

  const rawRows = stops.map((s, idx) => ({
    y: yOfStop(s, idx),
    label: s.display_name || s.station_name || `站 ${s.station_group_id}`,
    km: useMileage ? formatKm(Number(s.distance_from_origin_m)) : '',
    isBlockPost: s.node_type === 'BLOCK_POST',
  }));
  const yRows = declutterLabelY(rawRows, 15, PAD.top, svgH - PAD.bottom);

  const colors = ['#c81e32', '#1d4ed8', '#047857', '#c2410c', '#6d28d9', '#0f766e'];
  const paths = [];

  if (hasUnifiedTrips) {
    for (const tr of line.trips) {
      if (!tr.points || tr.points.length < 2) continue;
      const color = colors[Math.abs(Number(tr.trip_index || 0)) % colors.length];
      const d = tr.points
        .map((pt, i) => `${i === 0 ? 'M' : 'L'} ${xOf(pt.t).toFixed(1)} ${yOfDist(pt.distance_m).toFixed(1)}`)
        .join(' ');
      const suffix = tr.has_divergent_path ? ` · ${t('divergentPath')}` : '';
      paths.push({
        key: tr.key,
        d,
        color,
        title: `${line.line_name} · ${t('tripIndexLabel', { n: tr.trip_index })} · ${t('cycleLabel')} ${tr.cycle_index >= 0 ? `+${tr.cycle_index}` : tr.cycle_index}${suffix}`,
      });
    }
  } else {
    const phases = line.phase_offsets_seconds?.length ? line.phase_offsets_seconds : [0];
    phases.forEach((phase, pIdx) => {
      const color = colors[pIdx % colors.length];
      const pts = [];
      stops.forEach((stop, sIdx) => {
        const y = yOfStop(stop, sIdx);
        pts.push([phase + stop.arrival_offset_seconds, y]);
        if (stop.departure_offset_seconds > stop.arrival_offset_seconds + 0.1) {
          pts.push([phase + stop.departure_offset_seconds, y]);
        }
      });

      for (const shift of [-period, 0, period]) {
        const shifted = pts.map(([t, y]) => [t + shift, y]);
        if (shifted[shifted.length - 1][0] < 0 || shifted[0][0] > period) continue;
        const d = shifted
          .map(([t, y], i) => `${i === 0 ? 'M' : 'L'} ${xOf(t).toFixed(1)} ${y.toFixed(1)}`)
          .join(' ');
        paths.push({ key: `${pIdx}-${shift}`, d, color, title: line.line_name });
      }
    });
  }

  return { xTicks, yRows, paths, plotW, plotH, svgH, useMileage, hasUnifiedTrips };
});

const corridorDiagram = computed(() => {
  const corr = currentCorridor.value;
  if (!corr || !corr.stations?.length || !corr.period_seconds) return null;
  const period = corr.period_seconds;
  const stations = corr.stations;
  const svgH = Math.max(500, Math.min(960, PAD.top + PAD.bottom + stations.length * 26));
  const plotW = SVG_W - PAD.left - PAD.right;
  const plotH = svgH - PAD.top - PAD.bottom;
  const xOf = t => PAD.left + (t / period) * plotW;

  const totalDist = Number(corr.total_distance_m || 0);
  const useMileage = totalDist > 0 && stations.every(s => Number.isFinite(Number(s.distance_from_origin_m)));
  const yOfDist = dist =>
    useMileage ? PAD.top + (Number(dist) / totalDist) * plotH : PAD.top;

  const tickCount = period >= 7200 ? 8 : 6;
  const xTicks = Array.from({ length: tickCount + 1 }, (_, i) => {
    const sec = (period / tickCount) * i;
    return { x: xOf(sec), label: formatClock(sec) };
  });

  const rawRows = stations.map((s, idx) => ({
    y: useMileage
      ? yOfDist(s.distance_from_origin_m)
      : PAD.top + (idx / Math.max(1, stations.length - 1)) * plotH,
    label: s.display_name || s.station_name || `站 ${s.node_id}`,
    km: useMileage ? formatKm(Number(s.distance_from_origin_m)) : '',
    isBlockPost: s.node_type === 'BLOCK_POST',
  }));
  const yRows = declutterLabelY(rawRows, 15, PAD.top, svgH - PAD.bottom);

  const paths = [];
  for (const tr of corr.trips || []) {
    const color = getLineColor({ entity_id: tr.line_id }).hex;
    const segs = Array.isArray(tr.segments) && tr.segments.length
      ? tr.segments
      : (tr.points?.length >= 2 ? [{ key: tr.key, kind: 'RUN', direction: tr.direction, direction_label: '', points: tr.points }] : []);
    for (const seg of segs) {
      if (!seg.points || seg.points.length < 2) continue;
      const d = seg.points
        .map((pt, i) => `${i === 0 ? 'M' : 'L'} ${xOf(pt.t).toFixed(1)} ${yOfDist(pt.distance_m).toFixed(1)}`)
        .join(' ');
      const dirText = seg.direction_label
        || (seg.kind === 'TURNAROUND' ? t('dirTurnaround') : seg.direction > 0 ? t('dirFwd') : seg.direction < 0 ? t('dirRev') : t('dirMulti'));
      paths.push({
        key: seg.key || tr.key,
        d,
        color,
        kind: seg.kind || 'RUN',
        direction: seg.direction ?? 0,
        lineName: `${tr.line_name} · ${dirText} · ${t('cycleLabel')} ${tr.cycle_index >= 0 ? `+${tr.cycle_index}` : tr.cycle_index}`,
      });
    }
  }

  return { xTicks, yRows, paths, plotW, plotH, svgH, useMileage };
});

async function load() {
  controller?.abort();
  const current = (controller = new AbortController());
  loading.value = true;
  error.value = '';
  const timer = setTimeout(() => current.abort(), 30000);
  try {
    const data = await getTimetablePlan(current.signal, windowMinutes.value * 60);
    if (controller !== current) return;
    plan.value = data;
    if (!lines.value.some(l => l.line_id === selectedLineId.value)) {
      selectedLineId.value = lines.value[0]?.line_id ?? null;
    }
    if (!corridors.value.some(c => c.corridor_id === selectedCorridorId.value)) {
      selectedCorridorId.value = corridors.value[0]?.corridor_id ?? null;
    }
    if (!corridors.value.length) {
      viewMode.value = 'line';
    }
  } catch (e) {
    if (controller === current) {
      error.value = e.name === 'AbortError' ? t('ttTimeout') : e.message;
    }
  } finally {
    clearTimeout(timer);
    if (controller === current) loading.value = false;
  }
}

async function generate() {
  if (generating.value) return;
  controller?.abort();
  const current = (controller = new AbortController());
  generating.value = true;
  loading.value = true;
  error.value = '';
  const timer = setTimeout(() => current.abort(), 120000);
  try {
    const data = await generateTimetablePlan(current.signal, windowMinutes.value * 60, 7200);
    if (controller !== current) return;
    plan.value = data;
    selectedLineId.value = lines.value[0]?.line_id ?? null;
    selectedCorridorId.value = corridors.value[0]?.corridor_id ?? null;
    viewMode.value = corridors.value.length ? 'corridor' : 'line';
  } catch (e) {
    if (controller === current) {
      error.value = e.name === 'AbortError' ? t('ttGenTimeout') : e.message;
    }
  } finally {
    clearTimeout(timer);
    if (controller === current) {
      generating.value = false;
      loading.value = false;
    }
  }
}

function setWindowMinutes(mins) {
  if (windowMinutes.value === mins) return;
  windowMinutes.value = mins;
  load();
}

onMounted(load);
onBeforeUnmount(() => {
  controller?.abort();
  controller = null;
});
</script>

<template>
  <section id="timetable-view" class="tt-page">
    <div class="tt-heading">
      <div>
        <h1>{{ t('ttTitle') }}</h1>
        <p class="tt-sub">
          <template v-if="plan">
            {{ t('ttSubLines', { n: plan.counts?.planned_lines ?? lines.length }) }}
            <template v-if="corridors.length"> · {{ t('ttSubCorridors', { n: corridors.length }) }}</template>
            <template v-if="plan.plan_period_seconds"> · {{ t('ttSubPeriod', { m: Math.round(plan.plan_period_seconds / 60) }) }}</template> ·
            {{ t('ttSubSource', { src: planSourceLabel(plan.plan_source) }) }}
          </template>
          <template v-else>{{ t('ttSubInit') }}</template>
        </p>
      </div>
      <div class="tt-head-actions">
        <div class="tt-mode-switch" role="group" aria-label="Time window">
          <button
            v-for="mins in WINDOW_OPTIONS"
            :key="mins"
            :class="{ active: windowMinutes === mins }"
            @click="setWindowMinutes(mins)"
          >
            {{ t('winUnit', { m: mins }) }}
          </button>
        </div>
        <div v-if="corridors.length" class="tt-mode-switch" role="tablist">
          <button role="tab" :aria-selected="viewMode === 'corridor'" :class="{ active: viewMode === 'corridor' }" @click="viewMode = 'corridor'">
            {{ t('modeCorridor') }}
          </button>
          <button role="tab" :aria-selected="viewMode === 'line'" :class="{ active: viewMode === 'line' }" @click="viewMode = 'line'">
            {{ t('modeLine') }}
          </button>
        </div>
        <button id="timetable-generate" class="tt-btn btn-primary-soft" :disabled="loading || generating" @click="generate">
          {{ generating ? t('replanBusy') : t('replanBtn') }}
        </button>
        <button id="timetable-reload" class="tt-btn" :disabled="loading || generating" @click="load">
          {{ loading && !generating ? t('topoLoadingBtn') : t('refreshTtBtn') }}
        </button>
      </div>
    </div>

    <div v-if="error" id="timetable-error" class="notice" role="status">
      <span>{{ error }}</span>
      <div class="notice-actions">
        <button class="btn-primary-soft" :disabled="generating" @click="generate">
          {{ generating ? t('replanBusy') : t('replanForSession') }}
        </button>
        <button :disabled="loading || generating" @click="load">{{ t('topoRetry') }}</button>
      </div>
    </div>

    <div v-if="viewMode === 'corridor' && corridors.length" class="tt-layout">
      <aside id="timetable-corridor-sidebar" class="app-sidebar app-sidebar-l tt-sidebar">
        <h2>{{ t('corridorListTitle', { n: filteredCorridors.length }) }}</h2>
        <input
          v-model="lineQuery"
          type="search"
          :placeholder="t('searchCorridor')"
          :aria-label="t('searchCorridor')"
        >
        <div class="tt-line-list">
          <button
            v-for="c in filteredCorridors"
            :key="c.corridor_id"
            :aria-pressed="currentCorridor?.corridor_id === c.corridor_id"
            @click="selectedCorridorId = c.corridor_id"
          >
            <span>{{ c.name }}</span>
            <small>{{ t('corridorLineStops', { lines: c.line_count, stops: c.station_count }) }}</small>
          </button>
        </div>
      </aside>

      <div v-if="currentCorridor" class="tt-main">
        <div class="tt-corridor-legend panel">
          <div class="corridor-title-bar">
            <strong>{{ t('corridorChartTitle', { name: currentCorridor.name, km: formatKm(currentCorridor.total_distance_m) }) }}</strong>
            <span class="corridor-meta">
              {{ t('corridorMeta', {
                win: formatClock(currentCorridor.period_seconds),
                period: formatClock(currentCorridor.plan_period_seconds || 7200),
                axis: corridorDiagram?.useMileage ? t('axisMileage') : t('axisSchematic'),
              }) }}
            </span>
          </div>
          <div class="corridor-chips">
            <button
              v-for="m in currentCorridor.lines"
              :key="m.line_id"
              class="corridor-chip"
              @click="jumpToLine(m.line_id)"
            >
              <span class="corridor-dot" :style="{ background: getLineColor({ entity_id: m.line_id }).hex }"></span>
              <span>{{ m.line_name }}</span>
              <small>{{ t('chipTrainHeadway', { n: m.vehicle_count, m: Math.round(m.headway_seconds / 60) }) }}</small>
            </button>
          </div>
        </div>

        <div v-if="corridorDiagram" class="panel tt-chart-panel">
          <svg
            id="timetable-corridor-svg"
            :viewBox="`0 0 ${SVG_W} ${corridorDiagram.svgH}`"
            class="tt-svg"
            role="img"
            :aria-label="`${currentCorridor.name} 区间运行图`"
          >
            <defs>
              <clipPath id="tt-corr-clip">
                <rect :x="PAD.left" :y="PAD.top" :width="corridorDiagram.plotW" :height="corridorDiagram.plotH" />
              </clipPath>
            </defs>
            <rect
              :x="PAD.left"
              :y="PAD.top"
              :width="corridorDiagram.plotW"
              :height="corridorDiagram.plotH"
              fill="#fafdfc"
              stroke="#d6e2de"
            />
            <g v-for="(tick, idx) in corridorDiagram.xTicks" :key="`cx-${idx}`">
              <line :x1="tick.x" :y1="PAD.top" :x2="tick.x" :y2="PAD.top + corridorDiagram.plotH" stroke="#e8f0ed" />
              <text :x="tick.x" :y="corridorDiagram.svgH - 12" text-anchor="middle" class="axis-text">{{ tick.label }}</text>
            </g>
            <g v-for="(row, idx) in corridorDiagram.yRows" :key="`cy-${idx}`">
              <line
                :x1="PAD.left"
                :y1="row.y"
                :x2="PAD.left + corridorDiagram.plotW"
                :y2="row.y"
                :stroke="row.isBlockPost ? '#c4b5fd' : '#dce7e3'"
                :stroke-dasharray="row.isBlockPost ? '5 4' : undefined"
              />
              <line
                v-if="Math.abs(row.labelY - row.y) > 1"
                :x1="PAD.left - 8"
                :y1="row.labelY"
                :x2="PAD.left"
                :y2="row.y"
                stroke="#cbd5e1"
                stroke-width="1"
              />
              <rect
                v-if="row.isBlockPost"
                :x="PAD.left - 4"
                :y="row.y - 4"
                width="8"
                height="8"
                fill="#6d28d9"
                :transform="`rotate(45 ${PAD.left} ${row.y})`"
              />
              <text
                :x="PAD.left - 12"
                :y="row.labelY + 4"
                text-anchor="end"
                class="axis-text"
                :fill="row.isBlockPost ? '#5b21b6' : undefined"
              >
                {{ row.label }} {{ row.km }}
              </text>
            </g>
            <g clip-path="url(#tt-corr-clip)">
              <path
                v-for="p in corridorDiagram.paths"
                :key="p.key"
                :d="p.d"
                fill="none"
                :stroke="p.color"
                :stroke-width="p.kind === 'TURNAROUND' ? 3.0 : 2.1"
                :stroke-dasharray="p.kind === 'RUN' && p.direction < 0 ? '6 2.5' : undefined"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <title>{{ p.lineName }}</title>
              </path>
            </g>
          </svg>
        </div>
      </div>
    </div>

    <div v-else-if="lines.length" class="tt-layout">
      <aside id="timetable-sidebar" class="app-sidebar app-sidebar-l tt-sidebar">
        <h2>{{ t('lineListTitle', { n: filteredLines.length }) }}</h2>
        <input
          id="timetable-line-search"
          v-model="lineQuery"
          type="search"
          :placeholder="t('searchLineSimple')"
          :aria-label="t('searchLineSimple')"
        >
        <div class="tt-line-list">
          <button
            v-for="item in filteredLines"
            :key="item.line_id"
            :aria-pressed="currentLine?.line_id === item.line_id"
            @click="selectedLineId = item.line_id"
          >
            <span>{{ item.line_name }}</span>
            <small>{{ t('lineTrainsHeadway', { n: item.vehicle_count, s: Math.round(item.headway_seconds) }) }}</small>
          </button>
        </div>
      </aside>

      <div v-if="currentLine" id="timetable-main" class="tt-main">
        <div class="tt-kpis">
          <div class="kpi-card">
            <span class="kpi-label">{{ t('kpiLineType') }}</span>
            <strong>{{ currentLine.line_name }}</strong>
            <small>{{ serviceLabel(currentLine.service_class) }} · {{ t('kpiPlatform', { status: platformLabel(currentLine.platform_feasibility?.status) }) }}</small>
          </div>
          <div class="kpi-card">
            <span class="kpi-label">{{ t('kpiCycleHeadway') }}</span>
            <strong>{{ formatClock(currentLine.cycle_seconds) }}</strong>
            <small>{{ t('kpiTrainsAvg', { n: currentLine.vehicle_count, hw: formatClock(currentLine.headway_seconds) }) }}</small>
          </div>
          <div class="kpi-card">
            <span class="kpi-label">{{ t('kpiSpeedPhase') }}</span>
            <strong>{{ currentLine.speed_class_kmh ?? '—' }} km/h</strong>
            <small>{{ t('kpiPhaseShift', { s: currentLine.global_phase_shift_seconds ?? 0 }) }}</small>
          </div>
        </div>

        <div v-if="diagram" class="panel tt-chart-panel">
          <svg
            id="timetable-svg"
            :viewBox="`0 0 ${SVG_W} ${diagram.svgH}`"
            class="tt-svg"
            role="img"
            :aria-label="`${currentLine.line_name} 运行图`"
          >
            <defs>
              <clipPath id="tt-plot-clip">
                <rect :x="PAD.left" :y="PAD.top" :width="diagram.plotW" :height="diagram.plotH" />
              </clipPath>
            </defs>
            <rect
              :x="PAD.left"
              :y="PAD.top"
              :width="diagram.plotW"
              :height="diagram.plotH"
              fill="#fafdfc"
              stroke="#d6e2de"
            />
            <g v-for="(tick, idx) in diagram.xTicks" :key="`x-${idx}`">
              <line :x1="tick.x" :y1="PAD.top" :x2="tick.x" :y2="PAD.top + diagram.plotH" stroke="#e8f0ed" />
              <text :x="tick.x" :y="diagram.svgH - 12" text-anchor="middle" class="axis-text">{{ tick.label }}</text>
            </g>
            <g v-for="(row, idx) in diagram.yRows" :key="`y-${idx}`">
              <line
                :x1="PAD.left"
                :y1="row.y"
                :x2="PAD.left + diagram.plotW"
                :y2="row.y"
                :stroke="row.isBlockPost ? '#c4b5fd' : '#dce7e3'"
                :stroke-dasharray="row.isBlockPost ? '5 4' : undefined"
              />
              <line
                v-if="Math.abs(row.labelY - row.y) > 1"
                :x1="PAD.left - 8"
                :y1="row.labelY"
                :x2="PAD.left"
                :y2="row.y"
                stroke="#cbd5e1"
                stroke-width="1"
              />
              <text
                :x="PAD.left - 12"
                :y="row.labelY + 4"
                text-anchor="end"
                class="axis-text"
                :fill="row.isBlockPost ? '#5b21b6' : undefined"
              >
                {{ row.label }} {{ row.km }}
              </text>
            </g>
            <g clip-path="url(#tt-plot-clip)">
              <path
                v-for="p in diagram.paths"
                :key="p.key"
                :d="p.d"
                fill="none"
                :stroke="p.color"
                stroke-width="2"
                stroke-linecap="round"
              >
                <title>{{ p.title }}</title>
              </path>
            </g>
          </svg>
        </div>

        <div class="panel tt-table-panel">
          <h3>{{ t('stopTableTitle') }}</h3>
          <table class="tt-table">
            <thead>
              <tr>
                <th>{{ t('colIdx') }}</th>
                <th>{{ t('colStation') }}</th>
                <th>{{ t('colArr') }}</th>
                <th>{{ t('colDep') }}</th>
                <th>{{ t('colDwell') }}</th>
                <th>{{ t('colNextRun') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="stop in currentLine.stops" :key="stop.stop_index">
                <td>{{ stop.stop_index + 1 }}</td>
                <td>{{ stop.station_name || `站 ${stop.station_group_id}` }}</td>
                <td>{{ formatClock(stop.arrival_offset_seconds) }}</td>
                <td>{{ formatClock(stop.departure_offset_seconds) }}</td>
                <td>{{ stop.scheduled_dwell_seconds }}s</td>
                <td>{{ stop.next_leg_running_seconds }}s</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <div v-else-if="!loading && !error" class="panel tt-empty">
      当前后端暂无可展示的运行图计划。请确认已启动 Web API（<code>python ui/backend/start_api.py</code>）且当前存档已生成路网快照。
    </div>
  </section>
</template>

<style scoped>
.tt-page {
  width: 100%;
}

.tt-heading {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 16px;
}

.tt-heading h1 {
  margin: 0;
  font-size: 21px;
  font-weight: 600;
  color: var(--ink-primary);
}

.tt-sub {
  margin: 4px 0 0;
  color: var(--ink-muted);
  font-size: 12.5px;
}

.tt-btn {
  padding: 6px 14px;
  font-size: 13px;
  height: 34px;
}

.tt-layout {
  display: grid;
  grid-template-columns: 268px minmax(0, 1fr);
  gap: 16px;
}

.tt-sidebar {
  padding: 16px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-xs);
  max-height: calc(100dvh - 144px);
  overflow: auto;
}

.tt-sidebar h2 {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.tt-sidebar input {
  width: 100%;
  padding: 8px 11px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-canvas);
  color: var(--ink-primary);
  font-size: 12.5px;
  margin-bottom: 8px;
}

.tt-sidebar input:focus {
  outline: none;
  border-color: var(--accent);
  background: var(--bg-surface);
}

.tt-line-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tt-line-list button {
  display: flex;
  justify-content: space-between;
  align-items: center;
  width: 100%;
  text-align: left;
  padding: 8px 10px;
  background: var(--bg-canvas);
  border-color: transparent;
  color: var(--ink-primary);
  font-size: 12.5px;
}

.tt-line-list button:hover {
  background: var(--bg-subtle);
  border-color: var(--border-hairline);
}

.tt-line-list button[aria-pressed=true] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 500;
}

.tt-line-list small {
  color: var(--ink-muted);
  font-size: 11px;
  flex-shrink: 0;
}

.tt-main {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}

.tt-kpis {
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
  font-size: 11.5px;
  color: var(--ink-muted);
}

.kpi-card strong {
  display: block;
  font-size: 19px;
  font-weight: 600;
  margin: 6px 0 4px;
  color: var(--ink-primary);
}

.kpi-card small {
  font-size: 12px;
  color: var(--ink-secondary);
}

.tt-chart-panel {
  padding: 16px;
}

.tt-svg {
  width: 100%;
  height: auto;
  display: block;
}

.axis-text {
  fill: #647b87;
  font-size: 11px;
}

.tt-table-panel {
  padding: 18px;
  overflow-x: auto;
}

.tt-table-panel h3 {
  margin: 0 0 12px;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink-primary);
}

.tt-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.tt-table th,
.tt-table td {
  padding: 9px 12px;
  border-bottom: 1px solid var(--border-hairline);
  text-align: left;
}

.tt-table th {
  color: var(--ink-muted);
  font-size: 12px;
  font-weight: 500;
  background: var(--bg-canvas);
}

.tt-table tbody tr:hover {
  background: var(--bg-canvas);
}

.tt-empty {
  color: var(--ink-secondary);
  font-size: 13.5px;
  line-height: 1.75;
}

.tt-empty code {
  padding: 2px 6px;
  border-radius: 5px;
  background: var(--bg-subtle);
  color: var(--accent);
  font-size: 12px;
}

@media (max-width: 900px) {
  .tt-layout,
  .tt-kpis {
    grid-template-columns: 1fr;
  }
}
.tt-head-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.tt-mode-switch {
  display: inline-flex;
  padding: 3px;
  gap: 3px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
}

.tt-mode-switch button {
  padding: 5px 12px;
  font-size: 12.5px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  border-radius: 6px;
}

.tt-mode-switch button.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  font-weight: 600;
  box-shadow: var(--shadow-xs);
}

.tt-corridor-legend {
  padding: 14px 16px;
}

.corridor-title-bar {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.corridor-meta {
  font-size: 12px;
  color: var(--ink-muted);
}

.corridor-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.corridor-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 5px 10px;
  font-size: 12px;
  background: var(--bg-canvas);
  border: 1px solid var(--border-hairline);
  border-radius: 999px;
}

.corridor-chip:hover {
  border-color: var(--accent-border);
  background: var(--bg-surface);
}

.corridor-chip small {
  color: var(--ink-muted);
  font-family: var(--font-mono);
}

.corridor-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
}

</style>
