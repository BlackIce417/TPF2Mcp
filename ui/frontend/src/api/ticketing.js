async function parseJson(response) {
  const ct = response.headers.get('content-type') || '';
  if (!ct.includes('application/json')) {
    throw new Error(`HTTP ${response.status}`);
  }
  const data = await response.json();
  if (!response.ok) {
    throw new Error(data.reason || data.error || `HTTP ${response.status}`);
  }
  return data;
}

export async function getTicketingStatus(includeCorridors = true, refresh = false, signal = undefined) {
  const qs = new URLSearchParams({
    include_corridors: includeCorridors ? 'true' : 'false',
    refresh: refresh ? 'true' : 'false',
  });
  const response = await fetch(`/api/ticketing/status?${qs.toString()}`, {
    cache: 'no-store',
    signal,
    headers: { Accept: 'application/json' },
  });
  return parseJson(response);
}

export async function updateTicketingConfig(config) {
  const response = await fetch('/api/ticketing/config', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(config),
  });
  return parseJson(response);
}

export async function resetTicketingStats(reason = 'UI_RESET') {
  const response = await fetch('/api/ticketing/reset-stats', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ reason }),
  });
  return parseJson(response);
}
