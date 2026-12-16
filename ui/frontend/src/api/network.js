async function read(path, signal) {
  const response=await fetch(path,{signal,cache:'no-store',headers:{Accept:'application/json'}});
  if(!response.ok)throw Error(`路网数据读取失败（${response.status}）`);
  const data=await response.json();
  return data;
}
export const getNetwork=signal=>read('/api/rail/manifest',signal);
export const getTile=(key,signal)=>read(`/api/rail/tile/${encodeURIComponent(key)}`,signal);
export const getBlockPosts=signal=>read('/api/block-posts',signal);
export async function renameBlockPost(junctionId, name) {
  const response = await fetch(`/api/block-posts/${encodeURIComponent(junctionId)}/name`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ name }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(data.reason || data.error || `重命名失败（${response.status}）`);
  return data;
}
