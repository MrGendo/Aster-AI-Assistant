<script setup>
import { ref, watch } from "vue";
import { api } from "./api.js";
import { STATUS_TEXT } from "./taskStatus.js";

const days = ref(7);
const metrics = ref(null);
const error = ref("");
const percent = value => value == null ? "—" : value.toLocaleString("zh-CN", { style: "percent", maximumFractionDigits: 1 });
const seconds = value => value == null ? "—" : value.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) + " 秒";

let version = 0;
async function load() {
  const current = ++version;
  metrics.value = null;
  error.value = "";
  try {
    const result = await api(`/evals/metrics?days=${days.value}`, { signal: AbortSignal.timeout(15000) });
    if (current !== version) return;
    if (result.error) error.value = result.error;
    else metrics.value = result;
  } catch {
    if (current === version) error.value = "读取运行统计失败，请重试。";
  }
}
watch(days, load, { immediate: true });
defineExpose({ load });
</script>

<template>
  <article class="card">
    <div class="row spread">
      <h2>任务统计</h2>
      <div class="row">
        <select v-model="days" aria-label="统计时间范围">
          <option v-for="n in [1, 7, 30, 90]" :key="n" :value="n">近 {{ n }} 天</option>
        </select>
        <button class="tiny" @click="load">刷新统计</button>
      </div>
    </div>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <p v-else-if="!metrics" role="status">正在读取统计…</p>
    <template v-else>
      <p class="meta">共 {{ metrics.total }} 项任务，{{ metrics.terminal }} 项已结束。只计入明确的评审结果，未评审 {{ metrics.quality.unreviewed }} 项。</p>
      <dl class="measures">
        <div>
          <dt>完成率</dt>
          <dd>{{ percent(metrics.completion_rate) }}</dd>
          <span>完成 {{ metrics.completed }} / 已结束 {{ metrics.terminal }}</span>
        </div>
        <div>
          <dt>评审覆盖率</dt>
          <dd>{{ percent(metrics.terminal ? metrics.quality.reviewed / metrics.terminal : null) }}</dd>
          <span>已评审 {{ metrics.quality.reviewed }} / 已结束 {{ metrics.terminal }}</span>
        </div>
        <div>
          <dt>评审通过率</dt>
          <dd>{{ percent(metrics.quality.pass_rate) }}</dd>
          <span>通过 {{ metrics.quality.passed }} / 已评审 {{ metrics.quality.reviewed }}</span>
        </div>
      </dl>
      <p v-if="!metrics.total" class="empty">这段时间内还没有任务。</p>
      <template v-else>
        <div class="row summary">
          <template v-for="(count, key) in metrics.by_status" :key="key">
            <span v-if="count">{{ STATUS_TEXT[key] || key }} {{ count }}</span>
          </template>
        </div>
        <p>耗时含等待，{{ metrics.duration.samples }} 个样本 · 平均 {{ seconds(metrics.duration.avg_seconds) }} · P95 {{ seconds(metrics.duration.p95_seconds) }}</p>
        <p>已记录 {{ metrics.tokens_used.toLocaleString() }} token · 费用记录 {{ metrics.cost_usd ?? "—" }} 美元</p>
        <p class="meta">按任务创建时间统计，实际额度和费用以服务商记录为准。</p>
        <details v-if="metrics.by_intent.length">
          <summary>按任务类型查看</summary>
          <table>
            <thead><tr><th>类型</th><th>总数</th><th>完成 / 已结束</th><th>完成率</th></tr></thead>
            <tbody>
              <tr v-for="row in metrics.by_intent" :key="row.intent">
                <td>{{ row.intent }}</td><td>{{ row.total }}</td>
                <td>{{ row.completed }} / {{ row.terminal }}</td><td>{{ percent(row.completion_rate) }}</td>
              </tr>
            </tbody>
          </table>
        </details>
      </template>
    </template>
  </article>
</template>

<style scoped>
h2, .row { margin: 0; }
select { width: auto; padding: 4px 8px; }
.measures { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 12px; }
dd { margin: 0; font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }
.measures span { font-size: 12px; color: var(--dim); }
.summary { flex-wrap: wrap; gap: 4px 16px; }
summary { cursor: pointer; }
table { width: 100%; font-size: 13px; border-collapse: collapse; }
th, td { padding: 6px 4px; text-align: right; border-bottom: 1px solid var(--line); }
th:first-child, td:first-child { text-align: left; overflow-wrap: anywhere; }
</style>
