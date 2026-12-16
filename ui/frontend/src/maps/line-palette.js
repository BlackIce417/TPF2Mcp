// High-contrast railway cartography palette designed for light alabaster backgrounds (#f7f9f8).
// Every route color maintains strong visual separation and WCAG AA+ contrast on light paper.

export const MAP_COLORS = {
  groundHex: '#f7f9f8',
  ground: 0xf7f9f8,
  trackOverview: 0x3b4f5c,
  trackDetail: 0x2b3f4c,
  platform: 0xd97706,
  bridgeMask: 0xf7f9f8,
  bridgeUpperTrack: 0x1b2e3a,
  bridgeParapet: 0x0f212b,
};

const ROUTE_PALETTE = [
  '#c81e32', // CR 复兴红
  '#1d4ed8', // 高铁钴蓝
  '#047857', // 城际翠绿
  '#c2410c', // 干线赤橙
  '#6d28d9', // 紫罗兰
  '#0f766e', // 深青碧
  '#be185d', // 玫瑰洋红
  '#3730a3', // 靛青蓝
  '#b45309', // 琥珀棕
  '#0369a1', // 海天蓝
  '#15803d', // 松林绿
  '#86198f', // 绛紫
];

function hexToNum(hex) {
  return parseInt(hex.replace('#', ''), 16);
}

function hexToRgba(hex, alpha) {
  const n = hexToNum(hex);
  const r = (n >> 16) & 255;
  const g = (n >> 8) & 255;
  const b = n & 255;
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

export function getLineColor(line) {
  const id = Number(line?.entity_id ?? 0);
  // Knuth multiplicative hash for well-distributed palette assignment across adjacent IDs.
  const idx = Math.abs((id * 2654435761) >>> 0) % ROUTE_PALETTE.length;
  const hex = ROUTE_PALETTE[idx];
  return {
    hex,
    num: hexToNum(hex),
    soft: hexToRgba(hex, 0.12),
    border: hexToRgba(hex, 0.35),
  };
}
