export async function getSystemStatus(signal) {
  const response = await fetch('/api/status', {cache: 'no-store', signal, headers: {Accept: 'application/json'}});
  if (!response.ok) throw new Error(`请求失败（${response.status}）`);
  if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('服务未返回有效数据');
  return response.json();
}
