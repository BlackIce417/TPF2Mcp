const STATUS_MESSAGES = {
  SAVE_MISMATCH: '当前游戏会话尚未排图，请点击「重新排图」为当前存档生成运行图。',
  TOPOLOGY_STALE: '当前存档路网拓扑已变更，旧运行图已失效，请点击「重新排图」。',
  OFFLINE_TOPOLOGY_UNVERIFIED: '当前游戏未运行且缺少已验证的离线拓扑元数据，请先启动游戏进入存档。',
  OFFLINE_JUNCTION_TOPOLOGY_MISMATCH: '离线线路所拓扑版本与运行图不一致，请进入游戏重新刷新路网并重新排图。',
  OFFLINE_METADATA_INCOMPLETE: '离线拓扑元数据不完整或已损坏，请进入游戏重新排图。',
  NO_TIMETABLE_DIR: '尚未生成过运行图计划，请点击「重新排图」。',
  NO_PLANS_FOUND: '当前尚未保存任何运行图计划，请点击「重新排图」。',
};

function formatApiError(data, status) {
  const matchStatus = data?.save_match_status;
  if (matchStatus && STATUS_MESSAGES[matchStatus]) {
    return STATUS_MESSAGES[matchStatus];
  }
  if (data?.reason) {
    return `${data.error || '操作失败'}：${data.reason}`;
  }
  return data?.error || `运行图接口请求失败（${status}）`;
}

async function readJson(path, signal, options = {}) {
  const response = await fetch(path, {
    signal,
    cache: 'no-store',
    headers: { Accept: 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const err = new Error(formatApiError(data, response.status));
    err.code = data?.save_match_status || data?.error || String(response.status);
    throw err;
  }
  return data;
}

export const getTimetablePlan = (signal, windowSeconds = 7200) =>
  readJson(`/api/timetable-plan?window_s=${encodeURIComponent(windowSeconds)}`, signal);

export const generateTimetablePlan = (signal, windowSeconds = 7200, periodSeconds = 7200) =>
  readJson('/api/timetable-plan/generate', signal, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ period_s: periodSeconds, window_s: windowSeconds }),
  });

export const getTimetableLive = (lineId, signal) =>
  readJson(`/api/timetable-live?line_id=${encodeURIComponent(lineId)}`, signal);
