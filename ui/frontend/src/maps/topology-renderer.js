// Static physical geometry only. Vue owns UI; Pixi owns viewport-local graphics.
import { Application, Container, Graphics } from 'pixi.js';
import { getTile } from '../api/network.js';
import RailBridgeCrossings from './bridge-crossings.js';
import { MAP_COLORS, getLineColor } from './line-palette.js';

function pointInPolygon(px, py, poly) {
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const xi = poly[i].x, yi = poly[i].y;
    const xj = poly[j].x, yj = poly[j].y;
    const intersect = ((yi > py) !== (yj > py)) && (px < ((xj - xi) * (py - yi)) / ((yj - yi) || 1e-9) + xi);
    if (intersect) inside = !inside;
  }
  return inside;
}

function pointInAnyPolygon(px, py, polygons) {
  for (const poly of polygons) {
    if (poly && poly.length >= 3 && pointInPolygon(px, py, poly)) return true;
  }
  return false;
}

export function createTopologyRenderer(host, network, { onView, onError }) {
  const app = new Application({
    resizeTo: host,
    backgroundAlpha: 0,
    antialias: true,
    autoDensity: true,
    resolution: Math.min(devicePixelRatio || 1, 2),
  });
  host.append(app.view);
  app.view.setAttribute('aria-label', '铁路物理拓扑');

  const world = new Container();
  const overview = new Graphics();
  const coloredRoutes = new Graphics();
  const detail = new Container();
  const lineDetail = new Graphics();
  const bridges = new Graphics();
  const platforms = new Graphics();
  const lineOverview = new Graphics();
  app.stage.addChild(world);
  world.addChild(overview, coloredRoutes, detail, lineDetail, bridges, platforms, lineOverview);

  platforms.lineStyle(5.5, MAP_COLORS.platform, 0.88, 0.5, true);
  for (const station of network.stations || []) {
    for (const platform of station.platforms || []) {
      for (const [i, p] of (platform.platform_centerline || []).entries()) {
        i ? platforms.lineTo(p[0], -p[1]) : platforms.moveTo(p[0], -p[1]);
      }
    }
  }

  let scale = 1, x = 0, y = 0, frame = null, disposed = false, drag = null, tileTimer = null;
  let selectedLineValue = null;
  let hasSelectedLine = false;
  let showRouteColors = true;
  const tiles = new Map();
  const pending = new Map();
  let wanted = new Set();

  overview.lineStyle(1.8, MAP_COLORS.trackOverview, 0.92, 0.5, true);
  for (const segment of network.physical_overview_segments || []) {
    segment.forEach((p, i) => (i ? overview.lineTo(p[0], -p[1]) : overview.moveTo(p[0], -p[1])));
  }

  for (const route of network.lines || []) {
    const color = getLineColor(route);
    coloredRoutes.lineStyle(2.2, color.num, 0.78, 0.5, true);
    for (const segment of route.overview_segments || []) {
      segment.forEach((p, i) => (i ? coloredRoutes.lineTo(p[0], -p[1]) : coloredRoutes.moveTo(p[0], -p[1])));
    }
  }

  function applyHighlightDimming() {
    overview.alpha = hasSelectedLine ? 0.22 : 0.92;
    coloredRoutes.alpha = hasSelectedLine ? 0.12 : 0.85;
    detail.alpha = hasSelectedLine ? 0.28 : 1;
    bridges.alpha = hasSelectedLine ? 0.36 : 1;
    platforms.alpha = hasSelectedLine ? 0.5 : 0.9;
  }

  function publish() {
    onView({
      scale,
      x,
      y,
      width: host.clientWidth,
      height: host.clientHeight,
      tiles: tiles.size,
      loadingTiles: pending.size,
    });
  }

  function update() {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      if (disposed) return;
      world.scale.set(scale);
      world.position.set(x, y);
      if (hasSelectedLine && lineOverview.visible) renderSelectedLineOverview();
      if (hasSelectedLine && lineDetail.visible) scheduleBridgeRender();
      publish();
      clearTimeout(tileTimer);
      tileTimer = setTimeout(loadTiles, 120);
    });
  }

  function bounds() {
    return {
      minX: -x / scale,
      maxX: (host.clientWidth - x) / scale,
      minY: (y - host.clientHeight) / scale,
      maxY: y / scale,
    };
  }

  function syncLayerVisibility(fine) {
    // Keep overview visible as fallback while fine tiles are still downloading to avoid blank flicker.
    const allLoaded = fine && wanted.size > 0 && pending.size === 0 && tiles.size > 0;
    overview.visible = !allLoaded;
    coloredRoutes.visible = showRouteColors && !allLoaded;
    lineOverview.visible = hasSelectedLine && !allLoaded;
    lineDetail.visible = hasSelectedLine && allLoaded;
    bridges.visible = fine && tiles.size > 0;
    platforms.visible = fine;
  }

  function drawBezierEdge(g, edge, nodes) {
    const a = nodes.get(edge.node0);
    const bNode = nodes.get(edge.node1);
    if (!a || !bNode) return;
    const delta = { x: bNode.x - a.x, y: bNode.y - a.y };
    const u = edge.tangent0 || delta;
    const v = edge.tangent1 || delta;
    g.moveTo(a.x, -a.y);
    g.bezierCurveTo(a.x + u.x / 3, -a.y - u.y / 3, bNode.x - v.x / 3, -bNode.y + v.y / 3, bNode.x, -bNode.y);
  }

  function renderSelectedLineOverview() {
    lineOverview.clear();
    if (!selectedLineValue) return;
    const segments = selectedLineValue.overview_segments || [];
    if (!segments.length) return;
    const color = getLineColor(selectedLineValue);
    const inv = 1 / Math.max(scale, 0.004);
    // Screen-consistent smooth 3-layer highlight for overview zoom.
    lineOverview.lineStyle({ width: 7.5 * inv, color: 0xffffff, alpha: 0.94, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const segment of segments) {
      segment.forEach((p, i) => (i ? lineOverview.lineTo(p[0], -p[1]) : lineOverview.moveTo(p[0], -p[1])));
    }
    lineOverview.lineStyle({ width: 5.5 * inv, color: color.num, alpha: 0.25, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const segment of segments) {
      segment.forEach((p, i) => (i ? lineOverview.lineTo(p[0], -p[1]) : lineOverview.moveTo(p[0], -p[1])));
    }
    lineOverview.lineStyle({ width: 3.2 * inv, color: color.num, alpha: 1, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const segment of segments) {
      segment.forEach((p, i) => (i ? lineOverview.lineTo(p[0], -p[1]) : lineOverview.moveTo(p[0], -p[1])));
    }
  }

  function renderSelectedLineDetail() {
    lineDetail.clear();
    if (!selectedLineValue || !tiles.size) return;
    const targetLineId = Number(selectedLineValue.entity_id);
    const color = getLineColor(selectedLineValue);

    const matched = [];
    const seenEdges = new Set();
    for (const entry of tiles.values()) {
      for (const edge of entry.tile.edges || []) {
        const eid = Number(edge.entity_id);
        if (seenEdges.has(eid)) continue;
        if (Array.isArray(edge.line_ids) && edge.line_ids.some(id => Number(id) === targetLineId)) {
          seenEdges.add(eid);
          matched.push({ edge, nodes: entry.nodes });
        }
      }
    }
    if (!matched.length) return;

    // Smooth Bézier route highlight sized cleanly to both screen pixels and track gauge (capped at 4.2m).
    const coreW = Math.min(4.2, Math.max(1.6, 3.2 / Math.max(scale, 0.05)));
    const casingW = coreW * 2.1;
    const glowW = coreW * 1.65;

    lineDetail.lineStyle({ width: casingW, color: 0xffffff, alpha: 0.92, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const item of matched) drawBezierEdge(lineDetail, item.edge, item.nodes);

    lineDetail.lineStyle({ width: glowW, color: color.num, alpha: 0.24, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const item of matched) drawBezierEdge(lineDetail, item.edge, item.nodes);

    lineDetail.lineStyle({ width: coreW, color: color.num, alpha: 1, alignment: 0.5, native: false, cap: 'round', join: 'round' });
    for (const item of matched) drawBezierEdge(lineDetail, item.edge, item.nodes);
  }

  let bridgeFrame = null;
  function renderVisibleBridges() {
    bridgeFrame = null;
    if (disposed) return;
    renderSelectedLineDetail();
    bridges.clear();
    if (!tiles.size) return;

    const project = p => ({ x: p.x, y: -p.y });
    const crossings = [];
    const fallbackEdges = [];
    const fallbackNodes = new Map();
    const visibleEdges = new Map();
    const visibleNodes = new Map();
    const visibleEdgeIdsByNode = new Map();

    for (const entry of tiles.values()) {
      for (const [nodeId, pos] of entry.nodes) {
        visibleNodes.set(Number(nodeId), pos);
      }
      for (const edge of entry.tile.edges || []) {
        const edgeId = Number(edge.entity_id);
        visibleEdges.set(edgeId, edge);
        for (const nid of [Number(edge.node0), Number(edge.node1)]) {
          let list = visibleEdgeIdsByNode.get(nid);
          if (!list) {
            list = [];
            visibleEdgeIdsByNode.set(nid, list);
          }
          if (!list.includes(edgeId)) list.push(edgeId);
        }
      }
      if (Array.isArray(entry.tile.grade_separated_crossings)) {
        crossings.push(...entry.tile.grade_separated_crossings);
      } else {
        for (const edge of entry.tile.edges || []) fallbackEdges.push(edge);
        for (const [nodeId, pos] of entry.nodes) fallbackNodes.set(Number(nodeId), pos);
      }
    }

    if (fallbackEdges.length) {
      crossings.push(...RailBridgeCrossings.detect(fallbackEdges, fallbackNodes));
    }
    if (!crossings.length) return;

    const structures = RailBridgeCrossings.resolveStructures(crossings);
    const rendered = structures
      .map(crossing => {
        const preliminaryShape = RailBridgeCrossings.geometry(crossing, project);
        const upperEdgeIds = [
          ...new Set(
            RailBridgeCrossings.expandUpperEdgeIds(
              crossing,
              preliminaryShape,
              visibleEdges,
              visibleNodes,
              visibleEdgeIdsByNode,
            ),
          ),
        ];
        const upperPolylines = upperEdgeIds
          .map(edgeId => {
            const edge = visibleEdges.get(Number(edgeId));
            return edge ? { edge, pts: RailBridgeCrossings.sampleEdge(edge, visibleNodes, { sampleSpacingM: 4 }) } : null;
          })
          .filter(item => item && item.pts && item.pts.length >= 2);
        const shape = RailBridgeCrossings.geometry(crossing, project, { upperPolylines: upperPolylines.map(item => item.pts) });
        return { crossing, upperPolylines, shape };
      })
      .sort((a, b) => Number(a.crossing.upper_z) - Number(b.crossing.upper_z));

    // Composite strictly from low Z to high Z: opaque deck mask occludes lower rails,
    // then restore this bridge's own upper rails, then draw bridge parapets & flared wings.
    for (const { upperPolylines, shape } of rendered) {
      const maskDecks = (shape.maskDecks && shape.maskDecks.length ? shape.maskDecks : [shape.maskDeck]).filter(
        poly => poly && poly.length >= 3,
      );
      if (maskDecks.length) {
        bridges.lineStyle(0);
        bridges.beginFill(MAP_COLORS.bridgeMask, 1);
        for (const poly of maskDecks) {
          bridges.moveTo(poly[0].x, poly[0].y);
          for (let i = 1; i < poly.length; i += 1) {
            bridges.lineTo(poly[i].x, poly[i].y);
          }
          bridges.closePath();
        }
        bridges.endFill();
      }

      // Restore upper rails clipped to this bridge's deck mask.
      const targetLineId = selectedLineValue ? Number(selectedLineValue.entity_id) : null;
      const selectedColor = selectedLineValue ? getLineColor(selectedLineValue) : null;
      let drewUpper = false;
      for (const { edge, pts } of upperPolylines) {
        const isSelectedEdge = targetLineId !== null && Array.isArray(edge.line_ids) && edge.line_ids.some(id => Number(id) === targetLineId);
        if (isSelectedEdge && selectedColor) {
          const upperW = Math.min(4.2, Math.max(1.6, 3.2 / Math.max(scale, 0.05)));
          bridges.lineStyle({ width: upperW, color: selectedColor.num, alpha: 1, alignment: 0.5, native: false, cap: 'round', join: 'round' });
        } else {
          bridges.lineStyle(1.8, MAP_COLORS.bridgeUpperTrack, hasSelectedLine ? 0.45 : 1, 0.5, true);
        }
        for (let i = 1; i < pts.length; i += 1) {
          const p0 = project(pts[i - 1]);
          const p1 = project(pts[i]);
          const mx = (p0.x + p1.x) * 0.5;
          const my = (p0.y + p1.y) * 0.5;
          if (!maskDecks.length || pointInAnyPolygon(mx, my, maskDecks)) {
            bridges.moveTo(p0.x, p0.y).lineTo(p1.x, p1.y);
            drewUpper = true;
          }
        }
      }
      if (!drewUpper) {
        for (const pair of shape.uppers || []) {
          if (pair.length >= 2) {
            bridges.moveTo(pair[0].x, pair[0].y).lineTo(pair[1].x, pair[1].y);
          }
        }
      }

      // Bridge side parapets & 45° flared wing walls.
      bridges.lineStyle(1.6, MAP_COLORS.bridgeParapet, 0.96, 0.5, true);
      for (const side of shape.bridgeSides || []) {
        if (!side || side.length < 2) continue;
        bridges.moveTo(side[0].x, side[0].y);
        for (let i = 1; i < side.length; i += 1) {
          bridges.lineTo(side[i].x, side[i].y);
        }
      }
      for (const wing of shape.bridgeWings || []) {
        if (!wing || wing.length < 2) continue;
        bridges.moveTo(wing[0].x, wing[0].y).lineTo(wing[1].x, wing[1].y);
      }
    }
  }

  function scheduleBridgeRender() {
    if (bridgeFrame !== null || disposed) return;
    bridgeFrame = requestAnimationFrame(renderVisibleBridges);
  }

  async function loadTiles() {
    if (disposed) return;
    const b = bounds();
    const fine = host.clientWidth / scale < Math.max(3000, (network.detail_load_threshold_m || 600) * 5);
    wanted = new Set(
      fine
        ? (network.tiles || [])
            .filter(t => t.max.x >= b.minX && t.min.x <= b.maxX && t.max.y >= b.minY && t.min.y <= b.maxY)
            .map(t => t.key)
        : [],
    );
    let tilesChanged = false;
    for (const [key, entry] of tiles) {
      if (!wanted.has(key)) {
        entry.graphics.destroy();
        tiles.delete(key);
        tilesChanged = true;
      }
    }
    if (tilesChanged) scheduleBridgeRender();
    for (const [key, c] of pending) {
      if (!wanted.has(key)) {
        c.abort();
        pending.delete(key);
      }
    }
    syncLayerVisibility(fine);

    for (const key of wanted) {
      if (tiles.has(key) || pending.has(key)) continue;
      const c = new AbortController();
      pending.set(key, c);
      try {
        const tile = await getTile(key, c.signal);
        if (disposed || c.signal.aborted || !wanted.has(key)) continue;
        if (tile.save_id && tile.save_id !== network.save_id) throw Error('路网存档已变化，请重新读取');
        if (tile.generated_at && tile.generated_at !== network.generated_at) throw Error('路网版本已变化，请重新读取');
        const nodes = new Map(tile.nodes.map(n => [n.entity_id, n.position]));
        const g = new Graphics();
        g.lineStyle(1.8, MAP_COLORS.trackDetail, 0.96, 0.5, true);
        for (const edge of tile.edges) {
          const a = nodes.get(edge.node0);
          const bNode = nodes.get(edge.node1);
          if (!a || !bNode) continue;
          const delta = { x: bNode.x - a.x, y: bNode.y - a.y };
          const u = edge.tangent0 || delta;
          const v = edge.tangent1 || delta;
          g.moveTo(a.x, -a.y);
          g.bezierCurveTo(a.x + u.x / 3, -a.y - u.y / 3, bNode.x - v.x / 3, -bNode.y + v.y / 3, bNode.x, -bNode.y);
        }
        detail.addChild(g);
        tiles.set(key, { graphics: g, tile, nodes });
        scheduleBridgeRender();
      } catch (e) {
        if (e.name !== 'AbortError' && !disposed) {
          overview.visible = true;
          onError(e.message);
        }
      } finally {
        if (pending.get(key) === c) pending.delete(key);
        if (!disposed) {
          syncLayerVisibility(fine);
          publish();
        }
      }
    }
    syncLayerVisibility(fine);
    publish();
  }

  function fitBox(b) {
    const w = Math.max(50, b.max.x - b.min.x);
    const h = Math.max(50, b.max.y - b.min.y);
    scale = Math.min((host.clientWidth - 90) / w, (host.clientHeight - 100) / h);
    scale = Math.max(0.001, Math.min(8, scale));
    x = host.clientWidth / 2 - ((b.min.x + b.max.x) / 2) * scale;
    y = host.clientHeight / 2 + ((b.min.y + b.max.y) / 2) * scale;
    update();
  }

  function fit() {
    fitBox(network.bounds);
  }

  function zoom(f, px = host.clientWidth / 2, py = host.clientHeight / 2) {
    const next = Math.max(0.001, Math.min(8, scale * f));
    const ratio = next / scale;
    x = px - (px - x) * ratio;
    y = py - (py - y) * ratio;
    scale = next;
    update();
  }

  function focusLine(value) {
    const segments = value?.overview_segments || [];
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const seg of segments) {
      for (const p of seg) {
        if (p[0] < minX) minX = p[0];
        if (p[0] > maxX) maxX = p[0];
        if (p[1] < minY) minY = p[1];
        if (p[1] > maxY) maxY = p[1];
      }
    }
    if (Number.isFinite(minX)) {
      const padX = Math.max(250, (maxX - minX) * 0.08);
      const padY = Math.max(250, (maxY - minY) * 0.08);
      fitBox({ min: { x: minX - padX, y: minY - padY }, max: { x: maxX + padX, y: maxY + padY } });
    }
  }

  function selectLine(value, { autoFocus = false } = {}) {
    lineOverview.clear();
    lineDetail.clear();
    selectedLineValue = value || null;
    hasSelectedLine = Boolean(value);
    applyHighlightDimming();
    if (value?.overview_segments?.length) {
      if (autoFocus) focusLine(value);
      renderSelectedLineOverview();
    }
    const fine = host.clientWidth / scale < Math.max(3000, (network.detail_load_threshold_m || 600) * 5);
    syncLayerVisibility(fine);
    scheduleBridgeRender();
  }

  function setShowRouteColors(enabled) {
    showRouteColors = Boolean(enabled);
    const fine = host.clientWidth / scale < Math.max(3000, (network.detail_load_threshold_m || 600) * 5);
    syncLayerVisibility(fine);
  }

  const wheel = e => {
    e.preventDefault();
    const r = host.getBoundingClientRect();
    zoom(e.deltaY < 0 ? 1.2 : 1 / 1.2, e.clientX - r.left, e.clientY - r.top);
  };
  const down = e => {
    if (e.button !== 0) return;
    drag = { px: e.clientX, py: e.clientY, x, y };
    host.setPointerCapture(e.pointerId);
  };
  const move = e => {
    if (!drag) return;
    x = drag.x + e.clientX - drag.px;
    y = drag.y + e.clientY - drag.py;
    update();
  };
  const up = () => { drag = null; };

  host.addEventListener('wheel', wheel, { passive: false });
  host.addEventListener('pointerdown', down);
  host.addEventListener('pointermove', move);
  host.addEventListener('pointerup', up);
  host.addEventListener('pointercancel', up);

  const resize = new ResizeObserver(() => { app.resize(); update(); });
  resize.observe(host);
  fit();

  return {
    fit,
    zoom,
    focusStation(station) {
      const p = station.center;
      fitBox({ min: { x: p.x - 400, y: p.y - 350 }, max: { x: p.x + 400, y: p.y + 350 } });
    },
    focusLine,
    selectLine,
    setShowRouteColors,
    destroy() {
      disposed = true;
      clearTimeout(tileTimer);
      if (frame !== null) cancelAnimationFrame(frame);
      if (bridgeFrame !== null) cancelAnimationFrame(bridgeFrame);
      resize.disconnect();
      for (const c of pending.values()) c.abort();
      for (const [event, fn] of [
        ['wheel', wheel],
        ['pointerdown', down],
        ['pointermove', move],
        ['pointerup', up],
        ['pointercancel', up],
      ]) {
        host.removeEventListener(event, fn);
      }
      app.destroy(true, { children: true });
    },
  };
}
