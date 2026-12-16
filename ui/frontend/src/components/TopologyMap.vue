<script setup>
import { computed, onMounted, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { getBlockPosts, getNetwork, renameBlockPost } from '../api/network.js';
import { createTopologyRenderer } from '../maps/topology-renderer.js';
import { getLineColor } from '../maps/line-palette.js';

const host = ref(null);
const network = shallowRef(null);
const blockPosts = ref([]);
const view = ref({ scale: 0, x: 0, y: 0, width: 0, height: 0, tiles: 0, loadingTiles: 0 });
const loading = ref(false);
const error = ref('');
const stationQuery = ref('');
const lineQuery = ref('');
const blockPostQuery = ref('');
const station = ref(null);
const line = ref(null);
const blockPost = ref(null);
const blockPostNameDraft = ref('');
const blockPostSaving = ref(false);
const blockPostNotice = ref('');
const labels = ref(true);
const showBlockPosts = ref(true);
const routeColors = ref(true);
const activeTab = ref('lines');

const selectedLineColor = computed(() => (line.value ? getLineColor(line.value) : null));

function uniqueStationCount(l) {
  const seen = new Set();
  for (const stop of l?.stops || []) {
    const sid = stop.station_group_id ?? stop.station_id;
    if (sid != null) seen.add(sid);
  }
  return seen.size;
}

watch(routeColors, val => {
  renderer?.setShowRouteColors?.(val);
});

let renderer = null;
let controller = null;

const stationById = computed(() => {
  const map = new Map();
  for (const s of network.value?.stations || []) map.set(s.entity_id, s);
  return map;
});

const linesByStationId = computed(() => {
  const map = new Map();
  for (const l of network.value?.lines || []) {
    const seen = new Set();
    for (const stop of l.stops || []) {
      const sid = stop.station_group_id ?? stop.station_id;
      if (sid == null || seen.has(sid)) continue;
      seen.add(sid);
      if (!map.has(sid)) map.set(sid, []);
      map.get(sid).push(l);
    }
  }
  return map;
});

const selectedLineStationIds = computed(() => {
  const set = new Set();
  for (const stop of line.value?.stops || []) {
    const sid = stop.station_group_id ?? stop.station_id;
    if (sid != null) set.add(sid);
  }
  return set;
});

const selectedLineStops = computed(() => {
  const result = [];
  for (const stop of line.value?.stops || []) {
    const sid = stop.station_group_id ?? stop.station_id;
    const target = stationById.value.get(sid);
    if (target) result.push(target);
  }
  return result;
});

const stationLines = computed(() => {
  if (!station.value) return [];
  return linesByStationId.value.get(station.value.entity_id) || [];
});

const filteredStations = computed(() => {
  const q = stationQuery.value.trim().toLowerCase();
  const list = network.value?.stations || [];
  return q ? list.filter(s => s.name.toLowerCase().includes(q)) : list;
});

const filteredLines = computed(() => {
  const q = lineQuery.value.trim().toLowerCase();
  const list = network.value?.lines || [];
  return q ? list.filter(l => l.name.toLowerCase().includes(q)) : list;
});

const filteredBlockPosts = computed(() => {
  const q = blockPostQuery.value.trim().toLowerCase();
  const list = blockPosts.value || [];
  if (!q) return list;
  return list.filter(bp =>
    (bp.display_name || '').toLowerCase().includes(q)
    || (bp.auto_name || '').toLowerCase().includes(q)
    || (bp.connections || []).some(c => c.toLowerCase().includes(q)),
  );
});

const blockPostMarkers = computed(() => {
  if (!showBlockPosts.value || !blockPosts.value.length || !view.value.width) return [];
  const { scale, x, y, width, height } = view.value;
  const selectedId = blockPost.value?.id;
  const visible = [];
  for (const bp of blockPosts.value) {
    if (!bp.center) continue;
    const sx = bp.center.x * scale + x;
    const sy = -bp.center.y * scale + y;
    if (sx < -40 || sx > width + 40 || sy < -24 || sy > height + 24) continue;
    const isSelected = bp.id === selectedId;
    visible.push({
      ...bp,
      sx,
      sy,
      isSelected,
      priority: (isSelected ? 1000 : 0) + (bp.name_source !== 'AUTO' ? 200 : 0) + (bp.port_count || 0),
      estWidth: Math.min(150, 26 + (bp.display_name || '').length * 10),
    });
  }
  visible.sort((a, b) => b.priority - a.priority);
  const placed = [];
  const result = [];
  for (const m of visible) {
    const collides = placed.some(
      p => Math.abs(p.sy - m.sy) < 22 && Math.abs(p.sx - m.sx) < (p.estWidth + m.estWidth) * 0.45,
    );
    if (m.isSelected || !collides) {
      placed.push(m);
      result.push(m);
    }
  }
  return result;
});

const markers = computed(() => {
  if (!labels.value || !network.value?.stations?.length || !view.value.width) return [];
  const { scale, x, y, width, height } = view.value;
  const selectedStationId = station.value?.entity_id;
  const lineStops = selectedLineStationIds.value;

  const visible = [];
  for (const s of network.value.stations) {
    const sx = s.center.x * scale + x;
    const sy = -s.center.y * scale + y;
    if (sx < -40 || sx > width + 40 || sy < -24 || sy > height + 24) continue;
    const isSelected = s.entity_id === selectedStationId;
    const onSelectedLine = lineStops.has(s.entity_id);
    const terminals = s.terminals?.length ?? 0;
    const priority = (isSelected ? 1000 : 0) + (onSelectedLine ? 500 : 0) + terminals;
    visible.push({
      ...s,
      sx,
      sy,
      isSelected,
      onSelectedLine,
      priority,
      estWidth: Math.min(140, 22 + s.name.length * 10),
    });
  }

  // Screen-space collision decluttering: keep high-priority stations first.
  visible.sort((a, b) => b.priority - a.priority);
  const placed = [];
  const result = [];
  for (const m of visible) {
    const mustKeep = m.isSelected || m.onSelectedLine;
    const collides = placed.some(
      p => Math.abs(p.sy - m.sy) < 20 && Math.abs(p.sx - m.sx) < (p.estWidth + m.estWidth) * 0.48,
    );
    if (mustKeep || !collides) {
      placed.push(m);
      result.push(m);
    }
  }
  return result;
});

function chooseStation(s) {
  station.value = s;
  blockPost.value = null;
  renderer?.focusStation(s);
}

function chooseBlockPost(bp) {
  blockPost.value = bp;
  station.value = null;
  blockPostNameDraft.value = bp.custom_name || bp.display_name || '';
  blockPostNotice.value = '';
  if (bp.center) {
    renderer?.focusStation({ center: bp.center });
  }
}

async function saveBlockPostName(reset = false) {
  if (!blockPost.value || blockPostSaving.value) return;
  blockPostSaving.value = true;
  blockPostNotice.value = '';
  try {
    const targetName = reset ? '' : blockPostNameDraft.value.trim();
    const res = await renameBlockPost(blockPost.value.id, targetName);
    const updated = res?.item;
    if (updated) {
      blockPosts.value = blockPosts.value.map(bp => (bp.id === updated.id ? updated : bp));
      blockPost.value = updated;
      blockPostNameDraft.value = updated.custom_name || updated.display_name || '';
      blockPostNotice.value = reset ? '已恢复自动命名' : '已保存到独立别名表（重导路网不覆盖）';
    }
  } catch (e) {
    blockPostNotice.value = e.message || '保存失败';
  } finally {
    blockPostSaving.value = false;
  }
}

function chooseLine(l) {
  const next = line.value?.entity_id === l.entity_id ? null : l;
  line.value = next;
  renderer?.selectLine(next, { autoFocus: Boolean(next) });
}

function clearSelection() {
  station.value = null;
  line.value = null;
  blockPost.value = null;
  blockPostNotice.value = '';
  renderer?.selectLine(null);
}

function onKeydown(e) {
  if (e.key === 'Escape' && (station.value || line.value || blockPost.value)) {
    clearSelection();
  }
}

async function load() {
  controller?.abort();
  const current = (controller = new AbortController());
  loading.value = true;
  error.value = '';
  renderer?.destroy();
  renderer = null;
  network.value = null;
  blockPosts.value = [];
  station.value = null;
  line.value = null;
  blockPost.value = null;
  const timer = setTimeout(() => current.abort(), 15000);
  try {
    const [n, bpRes] = await Promise.all([
      getNetwork(current.signal),
      getBlockPosts(current.signal).catch(() => ({ items: [] })),
    ]);
    if (controller !== current) return;
    if (!n.bounds || !n.stations || !n.physical_overview_segments) {
      throw Error('尚无可用路网，请先生成路网数据');
    }
    network.value = n;
    blockPosts.value = bpRes?.items || [];
    renderer = createTopologyRenderer(host.value, n, {
      onView: v => { view.value = v; },
      onError: text => { error.value = text; },
    });
    renderer.setShowRouteColors?.(routeColors.value);
  } catch (e) {
    if (controller === current) {
      error.value = e.name === 'AbortError' ? '路网读取超时，请检查后端服务。' : e.message;
    }
  } finally {
    clearTimeout(timer);
    if (controller === current) loading.value = false;
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown);
  load();
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown);
  controller?.abort();
  controller = null;
  renderer?.destroy();
});
</script>

<template>
  <section id="topology-panel" class="topology-panel">
    <div class="topology-heading">
      <div class="topology-title-row">
        <h1>全路网拓扑</h1>
        <p v-if="network">
          {{ network.counts?.stations ?? network.stations.length }} 座车站 ·
          {{ blockPosts.length }} 处线路所 ·
          {{ network.lines?.length ?? 0 }} 条线路
          <span v-if="view.loadingTiles"> · 正在加载细瓦片…</span>
        </p>
        <p v-else>正在加载路网</p>
      </div>
      <div class="topology-actions">
        <button
          v-if="station || line || blockPost"
          id="topology-clear"
          class="action-btn secondary"
          @click="clearSelection"
        >
          清除选中
        </button>
        <button
          id="topology-reload"
          class="action-btn btn-primary-soft"
          :disabled="loading"
          @click="load"
        >
          {{ loading ? '读取中…' : '重新加载' }}
        </button>
      </div>
    </div>

    <div class="topology-layout">
      <div id="topology-stage" class="topology-stage">
        <div id="topology-canvas" ref="host" class="topology-canvas"></div>
        <div class="station-overlay">
          <button
            v-for="s in markers"
            :key="s.entity_id"
            class="station-marker"
            :class="{ selected: s.isSelected, 'on-line': s.onSelectedLine && !s.isSelected }"
            :style="{
              transform: `translate3d(${s.sx}px, ${s.sy}px, 0) translate(-5px, -50%)`,
              '--line-color': selectedLineColor?.hex || 'var(--accent)',
              '--line-soft': selectedLineColor?.soft || 'var(--accent-soft)',
              '--line-border': selectedLineColor?.border || 'var(--accent-border)',
            }"
            @click="chooseStation(s)"
          >
            <span class="station-pin"></span>
            <span>{{ s.name }}</span>
          </button>
          <button
            v-for="bp in blockPostMarkers"
            :key="bp.id"
            class="station-marker blockpost-marker"
            :class="{ selected: bp.isSelected, custom: bp.name_source !== 'AUTO' }"
            :style="{ transform: `translate3d(${bp.sx}px, ${bp.sy}px, 0) translate(-6px, -50%)` }"
            @click="chooseBlockPost(bp)"
          >
            <span class="blockpost-diamond"></span>
            <span>{{ bp.display_name }}</span>
          </button>
        </div>

        <div class="map-legend" aria-label="图例">
          <span class="legend-item"><i class="legend-line track"></i>股道</span>
          <span class="legend-item"><i class="legend-line platform"></i>站台</span>
          <span class="legend-item"><i class="legend-line bridge"></i>立交桥</span>
          <span class="legend-item"><i class="legend-diamond"></i>线路所</span>
          <span v-if="line" class="legend-item legend-active">
            <i class="legend-dot" :style="{ background: selectedLineColor?.hex }"></i>
            {{ line.name }}
          </span>
        </div>

        <div v-if="loading || error" id="topology-message" class="topology-message" role="status">
          {{ loading ? '正在加载完整路网…' : error }}
          <button v-if="!loading" @click="load">重试</button>
        </div>

        <div class="topology-tools">
          <button aria-label="放大地图" @click="renderer?.zoom(1.5)">＋</button>
          <button aria-label="缩小地图" @click="renderer?.zoom(1 / 1.5)">−</button>
          <button @click="renderer?.fit()">全网</button>
          <label><input v-model="labels" type="checkbox"> 车站</label>
          <label><input v-model="showBlockPosts" type="checkbox"> 线路所</label>
          <label><input v-model="routeColors" type="checkbox"> 线路着色</label>
        </div>

        <div class="topology-footer">
          <span>拖动平移 · 滚轮缩放 · 点击车站/线路联动高亮 · Esc 清除选中</span>
          <span class="mono-num">
            {{ view.scale ? `${Math.round(100 / view.scale).toLocaleString()} m / 100 px` : '' }}
            <template v-if="labels && network"> · 显示 {{ markers.length }}/{{ network.stations.length }} 站</template>
          </span>
        </div>
      </div>

      <aside id="topology-sidebar" class="app-sidebar app-sidebar-r topology-sidebar">
        <div v-if="line" id="topology-line-details" class="station-details line-details" :style="{ '--line-color': selectedLineColor?.hex, '--line-soft': selectedLineColor?.soft, '--line-border': selectedLineColor?.border }">
          <div class="detail-header">
            <h3 class="detail-title-with-dot">
              <span class="route-dot" :style="{ background: selectedLineColor?.hex }"></span>
              {{ line.name }}
            </h3>
            <span class="detail-meta mono-num">{{ uniqueStationCount(line) }} 站</span>
          </div>
          <div class="detail-chips">
            <button
              v-for="(stop, idx) in selectedLineStops"
              :key="`${stop.entity_id}-${idx}`"
              class="chip-btn"
              :class="{ active: station?.entity_id === stop.entity_id }"
              @click="chooseStation(stop)"
            >
              <span class="mono-num">{{ idx + 1 }}.</span> {{ stop.name }}
            </button>
          </div>
        </div>

        <div v-if="station" id="topology-station-details" class="station-details">
          <div class="detail-header">
            <h3>{{ station.name }}</h3>
            <span class="detail-meta mono-num">{{ station.terminals?.length ?? 0 }} 个站台</span>
          </div>
          <p v-if="stationLines.length" class="detail-sub">经停线路（{{ stationLines.length }}）：</p>
          <p v-else class="detail-sub">暂无经停线路记录</p>
          <div v-if="stationLines.length" class="detail-chips">
            <button
              v-for="l in stationLines"
              :key="l.entity_id"
              class="chip-btn chip-with-dot"
              :class="{ active: line?.entity_id === l.entity_id }"
              :style="line?.entity_id === l.entity_id ? { background: getLineColor(l).hex, borderColor: getLineColor(l).hex } : {}"
              @click="chooseLine(l)"
            >
              <span
                class="route-dot small"
                :style="{ background: line?.entity_id === l.entity_id ? '#fff' : getLineColor(l).hex }"
              ></span>
              {{ l.name }}
            </button>
          </div>
        </div>

        <div v-if="blockPost" id="topology-blockpost-details" class="station-details blockpost-details">
          <div class="detail-header">
            <h3 class="detail-title-with-dot">
              <span class="blockpost-diamond"></span>
              {{ blockPost.display_name }}
            </h3>
            <span class="detail-meta mono-num">{{ blockPost.switch_count }} 岔 · {{ blockPost.port_count }} 口</span>
          </div>
          <p class="detail-sub">
            自动名：{{ blockPost.auto_name }}
            <template v-if="blockPost.connections?.length"> · 连接：{{ blockPost.connections.join(' / ') }}</template>
          </p>
          <div class="rename-row">
            <input
              v-model="blockPostNameDraft"
              type="text"
              maxlength="64"
              placeholder="输入自定义线路所名称（如 丹水池线路所）"
              @keyup.enter="saveBlockPostName(false)"
            >
            <button class="rename-save-btn" :disabled="blockPostSaving" @click="saveBlockPostName(false)">
              {{ blockPostSaving ? '保存中' : '保存' }}
            </button>
            <button
              v-if="blockPost.custom_name"
              class="rename-reset-btn"
              :disabled="blockPostSaving"
              title="恢复自动命名"
              @click="saveBlockPostName(true)"
            >
              重置
            </button>
          </div>
          <p v-if="blockPostNotice" class="rename-notice">{{ blockPostNotice }}</p>
        </div>

        <div class="sidebar-tabs three-tabs" role="tablist">
          <button
            role="tab"
            :aria-selected="activeTab === 'lines'"
            :class="{ active: activeTab === 'lines' }"
            @click="activeTab = 'lines'"
          >
            线路 <span class="tab-count mono-num">{{ filteredLines.length }}</span>
          </button>
          <button
            role="tab"
            :aria-selected="activeTab === 'stations'"
            :class="{ active: activeTab === 'stations' }"
            @click="activeTab = 'stations'"
          >
            车站 <span class="tab-count mono-num">{{ filteredStations.length }}</span>
          </button>
          <button
            role="tab"
            :aria-selected="activeTab === 'blockposts'"
            :class="{ active: activeTab === 'blockposts' }"
            @click="activeTab = 'blockposts'"
          >
            线路所 <span class="tab-count mono-num">{{ filteredBlockPosts.length }}</span>
          </button>
        </div>

        <div v-show="activeTab === 'lines'" class="sidebar-block sidebar-list-block">
          <input
            id="topology-line-search"
            v-model="lineQuery"
            type="search"
            placeholder="搜索线路名称或起讫站…"
            aria-label="搜索线路"
          >
          <div class="topology-lines">
            <button
              v-for="l in filteredLines"
              :key="l.entity_id"
              :aria-pressed="line?.entity_id === l.entity_id"
              :style="line?.entity_id === l.entity_id ? {
                borderColor: getLineColor(l).border,
                background: getLineColor(l).soft,
                color: getLineColor(l).hex,
              } : {}"
              @click="chooseLine(l)"
            >
              <span class="line-label">
                <span class="route-dot" :style="{ background: getLineColor(l).hex }"></span>
                <span class="line-name-text">{{ l.name }}</span>
              </span>
              <small class="mono-num">{{ uniqueStationCount(l) }} 站</small>
            </button>
            <p v-if="network && !filteredLines.length" class="empty-hint">没有匹配的线路</p>
          </div>
        </div>

        <div v-show="activeTab === 'stations'" class="sidebar-block sidebar-list-block">
          <input
            id="topology-search"
            v-model="stationQuery"
            type="search"
            placeholder="搜索车站名称…"
            aria-label="搜索车站"
          >
          <div class="topology-stations">
            <button
              v-for="s in filteredStations"
              :key="s.entity_id"
              :aria-pressed="station?.entity_id === s.entity_id"
              @click="chooseStation(s)"
            >
              <span class="line-name-text">{{ s.name }}</span>
              <small class="mono-num">{{ s.terminals?.length ?? 0 }} 台 ↗</small>
            </button>
            <p v-if="network && !filteredStations.length" class="empty-hint">没有匹配的车站</p>
          </div>
        </div>

        <div v-show="activeTab === 'blockposts'" class="sidebar-block sidebar-list-block">
          <input
            id="topology-blockpost-search"
            v-model="blockPostQuery"
            type="search"
            placeholder="搜索线路所或连接方向…"
            aria-label="搜索线路所"
          >
          <div class="topology-stations">
            <button
              v-for="bp in filteredBlockPosts"
              :key="bp.id"
              :aria-pressed="blockPost?.id === bp.id"
              @click="chooseBlockPost(bp)"
            >
              <span class="line-label">
                <span class="blockpost-diamond"></span>
                <span class="line-name-text">{{ bp.display_name }}</span>
              </span>
              <small class="mono-num">{{ bp.name_source !== 'AUTO' ? '自定义' : `${bp.port_count} 口` }}</small>
            </button>
            <p v-if="network && !filteredBlockPosts.length" class="empty-hint">没有匹配的线路所</p>
          </div>
        </div>
      </aside>
    </div>
  </section>
</template>

<style scoped>
.topology-panel {
  width: 100%;
}

.topology-heading {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
  gap: 14px;
}

.topology-title-row {
  display: flex;
  align-items: baseline;
  gap: 12px;
  flex-wrap: wrap;
}

.topology-heading h1 {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--ink-primary);
}

.topology-heading p {
  margin: 0;
  color: var(--ink-secondary);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

.mono-num {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

.topology-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.action-btn {
  padding: 6px 14px;
  font-size: 13px;
  height: 34px;
}

.action-btn.secondary {
  background: var(--bg-surface);
  border-color: var(--border-subtle);
  color: var(--ink-secondary);
}

.topology-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 316px;
  gap: 14px;
}

.topology-stage {
  position: relative;
  height: calc(100dvh - 118px);
  min-height: 520px;
  overflow: hidden;
  background-color: var(--bg-map);
  background-image: radial-gradient(#d5dfe3 1px, transparent 1px);
  background-size: 24px 24px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-xs);
}

.map-legend {
  position: absolute;
  top: 12px;
  right: 12px;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 6px 12px;
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(8px);
  border: 1px solid var(--border-hairline);
  border-radius: 999px;
  box-shadow: var(--shadow-xs);
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-secondary);
  pointer-events: none;
  max-width: calc(100% - 24px);
  overflow: hidden;
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
}

.legend-line {
  display: inline-block;
  width: 14px;
  height: 3px;
  border-radius: 2px;
}

.legend-line.track {
  background: #2b3f4c;
}

.legend-line.platform {
  height: 4px;
  background: #d97706;
}

.legend-line.bridge {
  height: 5px;
  background: #f7f9f8;
  border-top: 1.5px solid #0f212b;
  border-bottom: 1.5px solid #0f212b;
  border-radius: 0;
}

.legend-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}

.legend-active {
  color: var(--ink-primary);
  font-weight: 600;
  padding-left: 8px;
  border-left: 1px solid var(--border-hairline);
}

.topology-canvas {
  position: absolute;
  inset: 0;
  touch-action: none;
  cursor: grab;
}

.topology-canvas:active {
  cursor: grabbing;
}

.topology-canvas :deep(canvas) {
  display: block;
}

.station-overlay {
  position: absolute;
  inset: 0;
  pointer-events: none;
  overflow: hidden;
}

.station-marker {
  position: absolute;
  top: 0;
  left: 0;
  will-change: transform;
  display: flex;
  gap: 6px;
  align-items: center;
  white-space: nowrap;
  padding: 3px 8px;
  background: rgba(255, 255, 255, 0.9);
  border: 1px solid var(--border-hairline);
  border-radius: 999px;
  box-shadow: 0 1px 3px rgba(27, 42, 50, 0.08);
  font-size: 11px;
  font-weight: 500;
  color: var(--ink-primary);
  pointer-events: auto;
}

.station-marker.on-line {
  color: var(--line-color, var(--accent));
  background: rgba(255, 255, 255, 0.96);
  border-color: var(--line-color, var(--accent));
  font-weight: 600;
  box-shadow: 0 2px 8px rgba(19, 33, 43, 0.14);
}

.station-marker:hover,
.station-marker.selected {
  color: #ffffff;
  background: var(--line-color, var(--accent));
  border-color: var(--line-color, var(--accent));
  box-shadow: 0 3px 12px rgba(19, 33, 43, 0.24);
  z-index: 2;
}

.station-pin {
  width: 6px;
  height: 6px;
  background: #3b4f5c;
  border-radius: 50%;
  flex-shrink: 0;
}

.station-marker.on-line .station-pin {
  background: var(--line-color, var(--accent));
}

.station-marker:hover .station-pin,
.station-marker.selected .station-pin {
  background: #ffffff;
}

.topology-tools {
  position: absolute;
  bottom: 48px;
  left: 14px;
  display: flex;
  gap: 6px;
  align-items: center;
}

.topology-tools button {
  padding: 6px 11px;
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(6px);
  border-color: var(--border-hairline);
  color: var(--ink-primary);
  box-shadow: var(--shadow-xs);
  font-size: 13px;
}

.topology-tools label {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--ink-secondary);
  padding: 6px 11px;
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(6px);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  box-shadow: var(--shadow-xs);
  cursor: pointer;
}

.topology-tools input[type="checkbox"] {
  accent-color: var(--accent);
}

.topology-footer {
  position: absolute;
  bottom: 0;
  left: 0;
  right: 0;
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 9px 14px;
  color: var(--ink-muted);
  background: rgba(255, 255, 255, 0.88);
  backdrop-filter: blur(6px);
  border-top: 1px solid var(--border-hairline);
  font-size: 11px;
}

.topology-sidebar {
  padding: 14px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-xs);
  height: calc(100dvh - 118px);
  min-height: 520px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.sidebar-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 3px;
  background: var(--bg-subtle);
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}

.sidebar-tabs button {
  padding: 6px 8px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  font-size: 12.5px;
  font-weight: 500;
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
}

.sidebar-tabs button.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  font-weight: 600;
  box-shadow: var(--shadow-xs);
}

.tab-count {
  font-size: 11px;
  color: var(--ink-muted);
}

.sidebar-list-block {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.topology-stations,
.topology-lines {
  flex: 1;
  min-height: 0;
  overflow: auto;
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-right: 2px;
}

.line-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.line-name-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.route-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
  box-shadow: inset 0 0 0 1px rgba(0, 0, 0, 0.12);
}

.route-dot.small {
  width: 7px;
  height: 7px;
}

.detail-title-with-dot {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}

.chip-with-dot {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.topology-sidebar h2,
.topology-sidebar h3 {
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.4px;
  margin: 0 0 8px;
  color: var(--ink-secondary);
}

.topology-sidebar input {
  width: 100%;
  padding: 8px 11px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-canvas);
  color: var(--ink-primary);
  font-size: 12.5px;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.topology-sidebar input:focus {
  outline: none;
  border-color: var(--accent);
  background: var(--bg-surface);
}

.topology-stations button,
.topology-lines button {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
  width: 100%;
  text-align: left;
  padding: 7px 10px;
  background: var(--bg-canvas);
  border-color: transparent;
  color: var(--ink-primary);
  font-size: 12.5px;
  font-weight: 500;
}

.topology-stations button:hover,
.topology-lines button:hover {
  background: var(--bg-subtle);
  border-color: var(--border-hairline);
}

.topology-stations button[aria-pressed=true],
.topology-lines button[aria-pressed=true] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 500;
}

.topology-stations small,
.topology-lines small {
  color: var(--ink-muted);
  font-size: 11px;
  flex-shrink: 0;
}

.empty-hint {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--ink-muted);
}

.station-details {
  padding: 11px 12px;
  background: var(--bg-canvas);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  flex-shrink: 0;
  max-height: 170px;
  overflow: auto;
}

.line-details {
  background: var(--line-soft, var(--accent-soft));
  border-color: var(--line-border, var(--accent-border));
}

.detail-header {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 6px;
}

.detail-header h3 {
  margin: 0;
  font-size: 14px;
  color: var(--ink-primary);
}

.detail-meta {
  font-size: 11px;
  color: var(--accent);
  font-weight: 500;
  flex-shrink: 0;
}

.detail-sub {
  margin: 0 0 8px;
  font-size: 11.5px;
  color: var(--ink-secondary);
}

.detail-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.chip-btn {
  padding: 4px 8px;
  font-size: 11px;
  border-radius: 6px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  color: var(--ink-secondary);
}

.chip-btn:hover {
  border-color: var(--accent-border);
  color: var(--accent);
}

.chip-btn.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

.topology-message {
  position: absolute;
  top: 36%;
  left: 50%;
  transform: translateX(-50%);
  width: min(420px, 84%);
  padding: 20px 24px;
  border: 1px solid var(--border-hairline);
  background: rgba(255, 255, 255, 0.95);
  backdrop-filter: blur(8px);
  box-shadow: var(--shadow-sm);
  border-radius: var(--radius-md);
  text-align: center;
  font-size: 13.5px;
  color: var(--ink-primary);
}

.topology-message button {
  display: block;
  margin: 14px auto 0;
}

.sidebar-tabs.three-tabs {
  grid-template-columns: repeat(3, 1fr);
}

.blockpost-diamond,
.legend-diamond {
  display: inline-block;
  width: 7px;
  height: 7px;
  background: #6d28d9;
  transform: rotate(45deg);
  border-radius: 1px;
  flex-shrink: 0;
}

.blockpost-marker {
  border-color: rgba(109, 40, 217, 0.35);
  color: #4c1d95;
  background: rgba(250, 245, 255, 0.94);
}

.blockpost-marker.custom {
  border-color: #6d28d9;
  font-weight: 600;
}

.blockpost-marker:hover,
.blockpost-marker.selected {
  background: #6d28d9;
  border-color: #6d28d9;
  color: #ffffff;
}

.blockpost-marker:hover .blockpost-diamond,
.blockpost-marker.selected .blockpost-diamond {
  background: #ffffff;
}

.blockpost-details {
  background: #faf5ff;
  border-color: #ddd6fe;
}

.rename-row {
  display: flex;
  gap: 6px;
  align-items: center;
  margin-top: 6px;
}

.rename-row input {
  flex: 1;
  min-width: 0;
  padding: 6px 8px;
  font-size: 12px;
  background: #ffffff;
}

.rename-save-btn {
  padding: 5px 10px;
  font-size: 12px;
  background: #6d28d9;
  border-color: #6d28d9;
  color: #ffffff;
  flex-shrink: 0;
}

.rename-save-btn:hover:not(:disabled) {
  background: #5b21b6;
  border-color: #5b21b6;
}

.rename-reset-btn {
  padding: 5px 8px;
  font-size: 12px;
  flex-shrink: 0;
}

.rename-notice {
  margin: 6px 0 0;
  font-size: 11px;
  color: #5b21b6;
}

@media (max-width: 1040px) {
  .topology-layout {
    grid-template-columns: minmax(0, 1fr) 248px;
  }
}

@media (max-width: 760px) {
  .topology-layout {
    grid-template-columns: 1fr;
  }

  .topology-stage {
    height: 60dvh;
    min-height: 380px;
  }

  .topology-sidebar {
    max-height: none;
  }

  .topology-footer {
    flex-direction: column;
    padding: 8px 10px;
  }
}
</style>
