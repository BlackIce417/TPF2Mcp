import { t } from '../i18n/index.js';

const STATUS_KEYS = {
  SAVE_MISMATCH: 'errSaveMismatch',
  TOPOLOGY_STALE: 'errTopoStale',
  OFFLINE_TOPOLOGY_UNVERIFIED: 'errOfflineUnverified',
  OFFLINE_JUNCTION_TOPOLOGY_MISMATCH: 'errOfflineJuncMismatch',
  OFFLINE_METADATA_INCOMPLETE: 'errOfflineMetaIncomplete',
  NO_TIMETABLE_DIR: 'errNoDir',
  NO_PLANS_FOUND: 'errNoPlans',
};

function formatApiError(data, status) {
  const matchStatus = data?.save_match_status;
  if (matchStatus && STATUS_KEYS[matchStatus]) {
    return t(STATUS_KEYS[matchStatus]);
  }
  if (data?.reason) {
    return `${data.error || 'Error'}: ${data.reason}`;
  }
  return data?.error || t('errGeneric', { status });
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
