<script setup>
import { computed, reactive, ref, watch } from "vue";
import { api } from "./api.js";
import { STATUS_TEXT, isTerminal } from "./taskStatus.js";

const props = defineProps({ active: Boolean, providerReady: Boolean, cancelTask: Function });
const emit = defineEmits(["detail", "changed"]);
const state = ref(null);
const readError = ref("");
const error = ref("");
const receipt = ref("");
const busy = ref(false);
const defaults = { max_attempts: 3, ttl_minutes: 1440, max_tokens: 120000 };
const form = reactive({ kind: "local", goal: "", ...defaults });
const planned = computed(() => form.kind === "planned");
const blocked = computed(() => busy.value || !!readError.value || !state.value?.available ||
  !state.value.enabled || state.value.paused || (planned.value && !props.providerReady));
const formatTime = value => value ? new Date(value * 1000).toLocaleString() : "—";
const capabilities = { hot_news_digest: "给定热点去重", text_stats: "文本统计" };

// 轮询进行中遇到开关或提交回执，以操作后的新请求为准。
let reading = null;
async function refresh(force = false) {
  if (reading && !force) return;
  const request = api("/continuations", { signal: AbortSignal.timeout(15000) });
  reading = request;
  try {
    const data = await request;
    if (reading !== request) return;
    if (data.error) readError.value = data.error;
    else {
      state.value = data;
      readError.value = "";
    }
  } catch {
    if (reading === request) readError.value = "后台状态读取失败，正在重试。";
  } finally {
    if (reading === request) reading = null;
  }
}
watch(() => props.active, (active, _, cleanup) => {
  if (!active) return;
  refresh();
  const timer = setInterval(refresh, 5000);
  cleanup(() => clearInterval(timer));
}, { immediate: true });
watch(() => state.value?.items.map(t => [t.id, t.status, t.tokens_used].join(":")).join(","), (_, previous) => {
  if (previous !== undefined) emit("changed");
});

// 请求可能已入库但响应丢失。重试同一份表单时复用编号，避免重复派发。
let pending = null;
async function send(toggle = false) {
  if (busy.value || (!toggle && (blocked.value || !form.goal.trim()))) return;
  busy.value = true;
  error.value = receipt.value = "";
  try {
    const body = toggle ? { enabled: !state.value.enabled } : { ...form, goal: form.goal.trim() };
    if (!toggle) {
      for (const key in defaults) if (body[key] === "") body[key] = defaults[key];
      const key = JSON.stringify(body);
      if (pending?.key !== key) pending = { key, id: crypto.randomUUID() };
      body.request_id = pending.id;
    }
    const result = await api("/continuations", {
      method: toggle ? "PUT" : "POST", body: JSON.stringify(body), signal: AbortSignal.timeout(15000),
    });
    if (result.error) error.value = result.error;
    else if (!toggle) {
      receipt.value = `任务 #${result.id} 已提交。`;
      form.goal = "";
      pending = null;
    }
  } catch {
    error.value = toggle ? "开关状态未确认，请核对当前状态。" : "提交未确认，请先核对任务列表。原内容重试不会重复创建。";
  } finally {
    await refresh(true);
    busy.value = false;
  }
}

async function cancel(id) {
  busy.value = true;
  error.value = "";
  try {
    await props.cancelTask(id);
  } catch {
    error.value = "取消结果未确认，请核对任务状态。";
  } finally {
    await refresh(true);
    busy.value = false;
  }
}
</script>

<template>
  <article class="card">
    <div class="row spread">
      <h2>后台续跑</h2>
      <button v-if="state" :disabled="busy || (!state.enabled && (!state.available || !!readError))"
              :aria-pressed="state.enabled" @click="send(true)">{{ state.enabled ? "关闭后台续跑" : "启用后台续跑" }}</button>
    </div>
    <p v-if="readError" class="form-error" role="alert">{{ readError }}</p>
    <p v-else-if="!state" role="status">正在读取后台状态…</p>
    <template v-if="state">
      <p>{{ state.enabled ? "已启用" : "已关闭" }} · 仅处理在此提交的任务。关闭后停止领取，执行中的步骤可能已发出。要终止任务请点取消。</p>
      <p v-if="state.paused" class="warn-note">系统已暂停，可在设置中查看。</p>
      <p v-if="!state.enabled && state.items.some(t => t.kind === 'planned' && t.status === 'pending')" class="warn-note">
        启用后会继续处理等待中的 Codex 规划任务，可能消耗额度。
      </p>
      <p v-if="state.reason" class="warn-note">{{ state.reason }}</p>
      <div class="sandbox">
        <b>严格沙箱 · {{ !state.sandbox.enabled ? "未启用" : state.sandbox.available ? "可用" : "不可用" }}</b>
        <span v-if="state.sandbox.backend"> · {{ state.sandbox.backend }}</span>
        <p v-if="state.sandbox.reason">{{ state.sandbox.reason }}</p>
        <p v-if="state.sandbox.allowed.length">允许的工具 · {{ state.sandbox.allowed.map(k => capabilities[k] || k).join("、") }}</p>
        <p class="meta">隔离范围仅限上述工具的子进程。</p>
      </div>
      <form v-if="state.enabled && state.available" @submit.prevent="send()">
        <fieldset :disabled="busy">
          <div class="row">
            <label for="kind">任务类型</label>
            <select id="kind" v-model="form.kind">
              <option value="local">本地文本统计</option>
              <option value="planned">Codex 多步规划</option>
            </select>
          </div>
          <p v-if="planned" class="warn-note">规划、文本加工和评审会向 Codex 发送任务材料并消耗额度。每个任务最多发起 8 次推理，单次返回可能超过 token 上限。{{ providerReady ? "" : "当前模型不可用。" }}</p>
          <p v-else class="meta">直接输入要统计的正文，不调用模型。</p>
          <textarea v-model="form.goal" aria-label="后台任务内容" :placeholder="planned ? '填写规划目标和可用于测试的材料' : '输入正文'" required maxlength="4000" rows="3"></textarea>
          <div class="limits">
            <label>最多尝试次数<input v-model.number="form.max_attempts" type="number" min="1" max="5" :placeholder="defaults.max_attempts"></label>
            <label>有效期（分钟）<input v-model.number="form.ttl_minutes" type="number" min="5" max="10080" :placeholder="defaults.ttl_minutes"></label>
            <label>token 上限<input v-model.number="form.max_tokens" type="number" min="1000" max="300000" :placeholder="defaults.max_tokens"></label>
          </div>
          <button class="primary" :disabled="blocked || !form.goal.trim()">{{ planned ? "提交 Codex 规划" : "提交本地统计" }}</button>
        </fieldset>
      </form>
      <p v-if="receipt" role="status">{{ receipt }}</p>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      <h3>后台任务</h3>
      <p v-if="!state.items.length" class="meta">还没有后台任务。</p>
      <div v-for="t in state.items" :key="t.id" class="task">
        <div class="row spread">
          <b>#{{ t.id }} · {{ t.kind === "planned" ? "Codex 规划" : "本地统计" }}</b>
          <span class="st" :class="t.status">{{ STATUS_TEXT[t.status] || t.status }}</span>
        </div>
        <p>{{ t.goal.slice(0, 120) }}{{ t.goal.length > 120 ? "…" : "" }}</p>
        <p>进度 {{ t.done_steps }}/{{ t.total_steps }} 步 · 尝试 {{ t.attempts }}/{{ t.max_attempts }} 次 · {{ t.tokens_used }}/{{ t.max_tokens }} token</p>
        <p v-if="t.error" class="err">{{ t.error }}</p>
        <div class="row">
          <span class="meta">
            <template v-if="t.status === 'pending' && t.next_run_at">下次尝试 {{ formatTime(t.next_run_at) }} · </template>
            到期 {{ formatTime(t.expires_at) }}
          </span>
          <button class="tiny" @click="$emit('detail', t.id)">查看详情</button>
          <button v-if="!isTerminal(t.status)" class="tiny"
                  :disabled="busy || t.cancel_requested" @click="cancel(t.id)">{{ t.cancel_requested ? "正在取消" : "取消" }}</button>
        </div>
      </div>
    </template>
  </article>
</template>

<style scoped>
h2 { margin: 0; }
h3 { font-size: 14px; }
p { margin: 6px 0; }
.sandbox { font-size: 13px; background: var(--bg); border-radius: 8px; padding: 10px 12px; }
.sandbox p { margin-bottom: 0; }
fieldset { padding: 0; margin: 4px 0; border: 0; min-width: 0; }
select { width: auto; max-width: 100%; }
.limits { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 12px; margin: 6px 0 12px; }
.limits label { font-size: 13px; }
.limits input { display: block; margin-top: 3px; }
.task { border-top: 1px solid var(--line); font-size: 13px; }
.task .meta { margin-right: auto; }
</style>
