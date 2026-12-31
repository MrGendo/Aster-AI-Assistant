// 与现有调用约定一致，保留状态码，让界面区分数据缺失和临时失败。
export async function api(path, opts) {
  const res = await fetch(`/api${path}`, {
    headers: { "Content-Type": "application/json" }, ...opts,
  });
  if (res.ok) return res.json();
  const { detail } = await res.json().catch(() => ({}));
  return { httpStatus: res.status, error: typeof detail === "string" ? detail : "请求失败，请检查输入后重试。" };
}
