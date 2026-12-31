<script setup>
// 会话、任务中心与能力治理共享同一套状态。
// 视觉基线遵循 PRD §10.7：中性色为主、状态色语义化、清晰层级、无装饰性动画
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import MarkdownIt from "markdown-it";
import ResultView from "./ResultView.vue";
import EvaluationReport from "./EvaluationReport.vue";
import ProjectMemory from "./ProjectMemory.vue";
import Continuations from "./Continuations.vue";
import RuntimeMetrics from "./RuntimeMetrics.vue";
import { api } from "./api.js";
import { STATUS_TEXT, isTerminal } from "./taskStatus.js";

// 对话流里的 markdown 渲染（与 ResultView 同规则：html:false 防注入）
const md = new MarkdownIt({ html: false, linkify: true }).disable("image");
const mdHtml = (s) => md.render(s || "");

const tab = ref("home");
const tasks = ref([]);
const caps = ref([]);
const memories = ref([]);
const pendingApprovals = ref([]);
const sys = ref(null);
const goalText = ref("");
const messageBox = ref(null);
const followupId = ref(null);
const detail = ref(null);
const detailPanel = ref(null);
const sending = ref(false);
const serviceError = ref("");
let refreshTimer;
let taskTimer;
// 多轮对话线程（与任务卡并存：任务型输入走任务链，对话型挂线程）
const convId = ref(null);
const thread = ref([]);
const openingConversation = ref(false);
const runtimeView = ref("overview");
const showOverview = computed(() => tab.value === "runtime" && runtimeView.value === "overview");
const metricsPanel = ref(null);
const projects = ref([]);
const projectId = ref(null);
const selectedProject = computed(() => projects.value.find(p => p.id === projectId.value));
const projectError = ref("");
let projectLoad = 0;
// 手动选择或开始输入之后，不允许延迟返回的最近会话改变发送范围。
let autoRestore = true;
watch([projectId, goalText], () => { autoRestore = false; });
async function loadProjects() {
  const request = ++projectLoad;
  try {
    const rows = await api("/projects", { signal: AbortSignal.timeout(15000) });
    if (!Array.isArray(rows)) throw new Error();
    if (request === projectLoad) {
      projects.value = rows;
      projectError.value = "";
    }
  } catch {
    if (request === projectLoad) projectError.value = "暂时无法读取项目列表，请重试。";
  }
}
function openProjects() {
  runtimeView.value = "projects";
  tab.value = "runtime";
  loadProjects();
}
function startProject(id) {
  if (!sys.value?.provider.can_toggle || sending.value || openingConversation.value) return;
  newConversation();
  projectId.value = id;
  tab.value = "home";
}
function askProject() {
  const question = goalText.value.trim() || "请根据项目笔记概括当前目标和待确认的问题。";
  if (!/^对话[:：]/.test(question)) goalText.value = "对话：" + question;
  messageBox.value?.focus();
}
watch(convId, () => { followupId.value = null; });
function followUp(id) {
  // 追问只绑定目标，不覆盖已输入的草稿，仍由用户确认发送。
  followupId.value = id;
  messageBox.value?.focus();
}
function newConversation() {
  autoRestore = false;
  projectId.value = null;
  convId.value = null;
  thread.value = [];
  taskCards.value = {};
  convPanel.value = false;
}
// 任务中心就地展开 + 行内管理 + 搜索/批量
const detailId = ref(null);
const searchQuery = ref("");
const selectedIds = ref([]);
function toggleSelect(tid) {
  selectedIds.value = selectedIds.value.includes(tid)
    ? selectedIds.value.filter((x) => x !== tid) : [...selectedIds.value, tid];
}
watch(tasks, (rows) => {
  // 过滤或刷新使任务离开当前页时，清除隐藏的勾选。
  selectedIds.value = selectedIds.value.filter(id => rows.some(t => t.id === id));
});
async function clearSearch() { searchQuery.value = ""; refresh(); }
const allSelected = computed(() =>
  tasks.value.length > 0 && tasks.value.every((t) => selectedIds.value.includes(t.id)));
function toggleSelectAll() {
  // 只全选当前列表（搜索过滤后也成立），不做全库操作——误删面可控
  selectedIds.value = allSelected.value ? [] : tasks.value.map((t) => t.id);
}
async function batchDelete() {
  const ids = selectedIds.value.filter(id => tasks.value.some(t => t.id === id));
  if (!ids.length || !confirm(`确认删除选中的 ${ids.length} 个任务？（审计记录保留）`)) return;
  const result = await api("/tasks/batch_delete", { method: "POST", body: JSON.stringify({ ids }) });
  if (result.error) return alert(result.error);
  const failed = result.detail.filter(item => !item.ok);
  selectedIds.value = failed.map(item => item.id);
  for (const item of result.detail) if (item.ok) taskDeleted(item.id);
  await refresh();
  if (failed.length) alert(`已删除 ${result.deleted} 项，以下任务未删除。\n` +
    failed.map(item => `#${item.id} ${item.error}`).join("\n"));
}
async function toggleDetail(tid, fromChat = false) {
  if (!fromChat && detailId.value === tid) { detailId.value = null; return; }
  tab.value = "tasks";
  detailId.value = tid;
  detail.value = taskCards.value[tid] || null;
  updateCard(tid);
  await nextTick();
  detailPanel.value?.scrollIntoView({ block: "nearest" });
}
function taskDeleted(tid) {
  if (detailId.value === tid) detailId.value = null;
  if (followupId.value === tid) followupId.value = null;
  if (taskCards.value[tid]) updateCard(tid);
}
async function deleteTask(tid) {
  if (!confirm(`确认删除任务 #${tid}？（执行审计记录会保留）`)) return;
  const result = await api(`/tasks/${tid}`, { method: "DELETE" });
  if (result.error) return alert(result.error);
  taskDeleted(tid);
  refresh();
}
// 历史任务全部收在任务中心；首页只保留对话（用户 2026-11-05 定稿）
const newMem = ref({ scope: "preference", content: "" });
// Stage 2：发现与评估
const cands = ref([]);
const candUrl = ref("");
const report = ref(null);
const candError = ref("");
const submittingCand = ref(false);
const testInstance = computed(() => sys.value?.provider?.can_toggle || caps.value.some(c => c.test_blocked));
const advice = { integrate: "建议接入", test: "建议测试", watch: "继续观察", hold: "暂缓", reject: "不建议接入" };
let reportRequest = 0;
const draft = ref(null);
// Stage 4：成长与进化
const proposals = ref([]);
const analyzing = ref(false);

const SCOPE_TEXT = { preference: "偏好", background: "背景", project: "项目" };

const switchingModel = ref(false);
const switchError = ref("");
const modelStatus = computed(() => {
  const model = sys.value?.provider;
  if (model?.mode === "codex") return model.ready ? "Codex 测试" : "Codex 未就绪";
  if (model?.mode === "disabled") return "模型已停用";
  return model?.ready ? "模型已就绪" : "模型未配置";
});
async function toggleCodex() {
  if (switchingModel.value) return;
  const enabled = sys.value.provider.mode !== "codex";
  switchingModel.value = true;
  switchError.value = "";
  try {
    const result = await api("/system/codex", { method: "POST", body: JSON.stringify({ enabled }) });
    if (result.error) switchError.value = result.error;
    else sys.value = result;
  } catch {
    switchError.value = "切换未确认，请刷新后查看当前模式。";
  } finally {
    switchingModel.value = false;
  }
}

async function refresh() {
  try {
    const query = searchQuery.value.trim();
    const responses = await Promise.all([
      api(query ? '/tasks?limit=100&query=' + encodeURIComponent(query) : '/tasks?limit=30'),
      api("/capabilities"), api("/memories"), api("/approvals?status=pending"),
      api("/system/status"), api("/candidates"), api("/proposals")
    ]);
    if (responses.some(r => r.error)) throw new Error();
    if (query !== searchQuery.value.trim()) return;
    [tasks.value, caps.value, memories.value, pendingApprovals.value, sys.value,
     cands.value, proposals.value] = responses;
    serviceError.value = "";
  } catch {
    serviceError.value = "暂时无法连接 Aster，正在重试。";
  }
}

function approvalsFor(tid) { return pendingApprovals.value.filter(a => a.task_id === tid); }
async function approveAndRetry(aid, tid) {
  const r = await api('/approvals/' + aid + '/decide', { method: "POST", body: JSON.stringify({ decision: "approved" }) });
  await refresh();
  if (r.error) return alert(r.error);
  if (!approvalsFor(tid).length) await retryTask(tid);
}
async function rejectApproval(aid) {
  const tid = pendingApprovals.value.find(a => a.id === aid)?.task_id;
  await decideApproval(aid, "rejected");
  if (tid) await updateCard(tid);
}
async function runAnalyze() {
  analyzing.value = true;
  await api("/evolution/analyze", { method: "POST" });
  proposals.value = await api("/proposals");
  analyzing.value = false;
}
function confirmReplay(action) {
  const hint = sys.value?.provider.can_toggle
    ? (sys.value.provider_ready ? "可能联网并消耗 Codex 额度。" : "可能联网，模型当前不可用。")
    : "可能联网或产生模型费用。";
  return confirm(action + hint + "确认继续？");
}
async function runExperiment(id) {
  if (!confirmReplay("将执行真实回放。")) return;
  await api(`/proposals/${id}/experiment`, { method: "POST" });
  proposals.value = await api("/proposals");
}
async function applyProposal(id) {
  if (!confirmReplay("将应用参数提案并执行回归。")) return;
  const r = await api('/proposals/' + id + '/apply', { method: "POST", body: JSON.stringify({ human: true }) });
  if (r.error) alert(r.error);
  await refresh();
}
async function rollbackProposal(id) { await api(`/proposals/${id}/rollback`, { method: "POST" }); proposals.value = await api("/proposals"); }

// Stage 2：候选评估流
const LIFECYCLE_TEXT = {
  discovered: "已发现", screened: "初筛过", deep_analysis: "深析过", compared: "已比较",
  isolated_test: "测试过", integration_eval: "接入评估", pending_approval: "待批准",
  integration_verified: "验证过", active: "已接入", archived: "已归档",
};
async function submitCand(url = candUrl.value) {
  const u = url.trim();
  if (!u || submittingCand.value) return;
  submittingCand.value = true;
  candError.value = "";
  try {
    const r = await api("/candidates", { method: "POST", body: JSON.stringify({ repo_url: u }) });
    if (r.error) { candError.value = r.error; return; }
    if (candUrl.value.trim() === u) candUrl.value = "";
    if (report.value?.candidate_id === r.id) closeReport();
    await refresh();
  } catch {
    candError.value = "提交结果未确认，请检查候选列表后再试。";
  } finally {
    submittingCand.value = false;
  }
}
function closeReport() {
  reportRequest++;
  report.value = null;
}
async function openReport(id) {
  closeReport();
  const request = reportRequest;
  candError.value = "";
  try {
    const r = await api('/candidates/' + id + '/report');
    if (request !== reportRequest) return;
    if (r.error) candError.value = r.error;
    else report.value = r;
  } catch {
    if (request === reportRequest) candError.value = "读取报告失败，请稍后重试。";
  }
}
async function genScaffold(id) {
  const r = await api('/candidates/' + id + '/scaffold', { method: "POST" });
  if (r.error) return alert(r.error);
  await openDraft(id);
}
async function openDraft(id) {
  const r = await api('/candidates/' + id + '/draft');
  if (r.error) return alert(r.error);
  draft.value = r;
}
async function testAdapter(id) {
  const r = await api('/candidates/' + id + '/test_adapter', { method: "POST" });
  await refresh();
  if (r.pending) alert("请在设置中审批本次测试，再点击隔离测试。");
  else if (!r.ok) alert(r.error);
}
async function integrateCand(id) {
  const r = await api('/candidates/' + id + '/integrate', { method: "POST" });
  if (r.error) alert(r.error);
  await refresh();
}
async function archiveCand(id) {
  if (!confirm("归档后无法再次提交此仓库，确认归档？")) return;
  try {
    const r = await api('/candidates/' + id + '/archive', { method: "POST", body: JSON.stringify({ reason: "用户手动归档" }) });
    candError.value = r.error || "";
    await refresh();
  } catch {
    candError.value = "归档结果未确认，请刷新后检查。";
  }
}

async function submitGoal(event) {
  if (sending.value || openingConversation.value || event?.isComposing || !goalText.value.trim()) return;
  sending.value = true;
  convPanel.value = false;
  try {
    await sendMessage();
  } catch {
    serviceError.value = "提交未确认，请先查看任务中心，避免重复执行。";
  } finally {
    sending.value = false;
  }
}

async function sendMessage() {
  const goal = goalText.value.trim();
  if (!goal) return;
  // 单一入口：服务端分类——任务型在流里开任务卡气泡，对话/待办型进线程
  const target = followupId.value;
  const body = { message: goal, conversation_id: convId.value || undefined, followup_id: target || undefined };
  if (projectId.value) body.project_id = projectId.value;
  const r = await api("/chat", { method: "POST", body: JSON.stringify(body) });
  if (r.conversation_id) convId.value = r.conversation_id;
  if (r.type && r.type !== "error" && goalText.value.trim() === goal) goalText.value = "";
  if (r.type === "task") {
    thread.value.push({ role: "user", content: goal }, { role: "task", id: r.id });
    taskCards.value[r.id] = { id: r.id, goal, status: "pending" };
    await Promise.all([refresh(), updateCard(r.id)]);
  } else if (r.type === "chat") {
    convId.value = r.conversation_id;
    followupId.value = null;
    thread.value.push({ role: "user", content: target ? `关于任务 #${target}，${goal}` : goal },
                      { role: "assistant", content: r.reply });
  } else if (r.type === "todo") {
    // 待办/闹钟/定时回执进对话线程，同时刷新待办与调度列表
    thread.value.push({ role: "user", content: goal }, { role: "assistant", content: r.reply });
    loadTodos(); loadSchedules();
  } else {
    thread.value.push({ role: "user", content: goal },
                      { role: "assistant", content: r.error || "发送失败" });
  }
}

// 一个计时器跟踪所有未完成卡片，避免每个会话长期占用浏览器的连接名额。
const taskCards = ref({});
const pendingReads = new Map();
const failedReads = ref(new Set());
async function updateCard(id) {
  const request = api('/tasks/' + id, { signal: AbortSignal.timeout(15000) });
  pendingReads.set(id, request);
  try {
    const data = await request;
    if (pendingReads.get(id) !== request) return;
    // 只有 404 能确认任务不存在。临时故障时保留上次结果，避免引导用户重复执行。
    if (data.id !== id && data.httpStatus !== 404) throw new Error();
    failedReads.value.delete(id);
    const card = data.id ? data : { id, status: "failed", goal: "任务已不可用", error: data.error, missing: true };
    if (followupId.value === id && !card.result_summary) followupId.value = null;
    if (detailId.value === id) detail.value = card;
    if (thread.value.some(m => m.role === "task" && m.id === id)) taskCards.value[id] = card;
  } catch {
    if (pendingReads.get(id) === request) failedReads.value.add(id);
  } finally {
    if (pendingReads.get(id) === request) pendingReads.delete(id);
  }
}
function pollCards() {
  // 重新打开会话时，即使另一个标签页里已有详情，仍需补齐当前会话的卡片。
  const cards = new Map(thread.value.filter(m => m.role === "task").map(m => [m.id, taskCards.value[m.id]]));
  if (detailId.value && !cards.has(detailId.value)) cards.set(detailId.value, detail.value);
  for (const [id, card] of cards) {
    if (!pendingReads.has(id) && (failedReads.value.has(id) || !isTerminal(card?.status))) updateCard(id);
  }
}
function restoreThread(data) {
  projectId.value = data.project_id ?? null;
  thread.value = data.messages || [];
  taskCards.value = {};
  pollCards();
}
async function cancelTask(id) {
  const r = await api('/tasks/' + id + '/cancel', { method: "POST" });
  if (!r.ok) alert(r.note || r.error);
  await Promise.all([refresh(), updateCard(id)]);
}
async function retryTask(id) {
  const r = await api('/tasks/' + id + '/retry', { method: "POST" });
  if (!r.ok) alert(r.error || "无法重试");
  await Promise.all([refresh(), updateCard(id)]);
}
async function toggleCap(name, status) {
  const result = await api(`/capabilities/${name}/${status === "active" ? "disable" : "enable"}`, { method: "POST" });
  if (result.error) alert(result.error);
  refresh();
}
async function togglePause() {
  await api(`/system/${sys.value.paused ? "resume" : "pause"}`, { method: "POST" }); refresh();
}
async function decideApproval(id, decision) {
  await api(`/approvals/${id}/decide`, { method: "POST", body: JSON.stringify({ decision }) });
  refresh();
}
async function addMemory() {
  const c = newMem.value.content.trim();
  if (!c) return;
  await api("/memories", { method: "POST", body: JSON.stringify(newMem.value) });
  newMem.value.content = ""; refresh();
}
async function delMemory(id) { await api(`/memories/${id}`, { method: "DELETE" }); refresh(); }

// 待办管理（学 todo.txt/taskwarrior，设计见 docs/superpowers/specs/2026-11-05-todo-management-design.md）
const todoList = ref({ pending: [], done: [] });
const todoText = ref("");
const todoFilter = ref("open");
const todoQuery = ref("");
const editingTodo = ref(null);   // { id, content } 就地编辑
const todoEdit = ref("");
async function loadTodos() { todoList.value = await api("/todos"); }
async function addTodo() {
  const t = todoText.value.trim();
  if (!t) return;
  todoText.value = "";
  await api("/todos", { method: "POST", body: JSON.stringify({ content: t }) });
  loadTodos();
}
async function toggleTodo(t) {
  await api(`/todos/${t.id}`, { method: "PATCH", body: JSON.stringify({ done: !t.done }) });
  loadTodos();
}
async function delTodo(id) { await api(`/todos/${id}`, { method: "DELETE" }); loadTodos(); }
function startEdit(t) { editingTodo.value = t.id; todoEdit.value = t.content; }
async function saveEdit(id) {
  const t = todoEdit.value.trim();
  if (t) await api(`/todos/${id}`, { method: "PATCH", body: JSON.stringify({ content: t }) });
  editingTodo.value = null;
  loadTodos();
}
// 转任务：待办交给 agent 执行（结果不自动勾选——执行完成≠达到目的，由用户判断）
async function runTodo(t) {
  const r = await api(`/todos/${t.id}/run`, { method: "POST" });
  if (r.error) return alert(r.error);
  await loadTodos();
  refresh();
}
function dueBadge(t) {
  if (!t.due) return null;
  const today = new Date().toISOString().slice(0, 10);
  return { text: t.due, cls: t.due < today ? "overdue" : t.due === today ? "today" : "" };
}
// 过滤在客户端做（待办量级小），搜索按 todo.txt 哲学切自由文本
const todoShown = computed(() => {
  const q = todoQuery.value.trim();
  const match = (t) => !q || (t.content + (t.priority || "") + (t.due || "")).includes(q);
  if (todoFilter.value === "open") return todoList.value.pending.filter(match);
  if (todoFilter.value === "done") return todoList.value.done.filter(match);
  return [...todoList.value.pending, ...todoList.value.done].filter(match);
});

// 回归评测（QA 平台化）：能力徽标 / 执行 / 教训沉淀
const evalCases = ref([]);
const lessons = ref([]);
async function loadEval() { evalCases.value = await api("/eval/cases"); }
async function loadLessons() { lessons.value = await api("/lessons"); }
function evalBadge(name) {
  const mine = evalCases.value.filter((c) => c.capability === name || c.capability === "*");
  if (!mine.length) return "";
  const passed = mine.filter((c) => {
    try { return JSON.parse(c.last_result_json || "{}").passed; } catch { return false; }
  }).length;
  return `${passed}/${mine.length} 用例`;
}
async function rememberCase(task) {
  const expect = prompt("输入可验证的验收标准。将保存任务目标，后续运行回归时会重新执行。");
  if (!expect?.trim()) return;
  const cap = task.steps?.find(s => s.capability_id)?.capability_id;
  const capability = caps.value.find(c => c.id === cap)?.name || "*";
  const r = await api("/eval/cases", { method: "POST", body: JSON.stringify({
    capability, name: "任务 #" + task.id, goal: task.goal, expect, source: "task:" + task.id
  }) });
  alert(r.error || "已保存用例，尚未运行。");
  await loadEval();
}
async function runEval(name) {
  if (!confirmReplay("将执行这项能力及全局用例。")) return;
  const r = await api("/eval/run", { method: "POST", body: JSON.stringify({ capability: name }) });
  alert(r.error ? `回归失败：${r.error}` : `回归完成：通过率 ${r.pass_rate}，质量 ${r.quality_pass_rate}`);
  loadEval();
}
async function lessonToCase(id) {
  const r = await api(`/lessons/${id}/to_case`, { method: "POST", body: JSON.stringify({}) });
  if (r.error) return alert(r.error);
  alert(`已沉淀为回归用例：${r.goal.slice(0, 60)}…`);
  loadEval();
}

// 定时调度与通知（APScheduler 后端的界面侧）
const schedules = ref([]);
const notifications = ref([]);
const notifOpen = ref(false);
const schedForm = ref({ kind: "task", goal: "", when: "" });
const scheduleError = ref("");
const addingSchedule = ref(false);
async function loadSchedules() {
  try {
    const rows = await api("/schedules");
    if (Array.isArray(rows)) schedules.value = rows;
    else scheduleError.value = rows.error;
  } catch {
    scheduleError.value = "暂时无法读取定时列表。";
  }
}
async function loadNotifications() {
  try {
    const rows = await api("/notifications?limit=20");
    if (Array.isArray(rows)) notifications.value = rows;
  } catch {
    // 暂时断线时保留已有通知，等待下一次轮询。
  }
}
async function markAllRead() {
  await api("/notifications/read", { method: "POST", body: JSON.stringify({ ids: [] }) });
  loadNotifications();
}
const unreadCount = computed(() => notifications.value.filter((n) => !n.read).length);
// 阅读后不再显示（用户 2026-11-11 需求）：面板合上即视为已读，角标自动清零；
// 通知仍在列表可回看，只是不再以未读形式反复出现
watch(notifOpen, async (open) => {
  if (!open && unreadCount.value) {
    await api("/notifications/read", { method: "POST", body: JSON.stringify({ ids: [] }) });
    loadNotifications();
  }
});
// 触发描述（与后端 describe_trigger 同义，展示用）
function schedDesc(s) {
  const t = JSON.parse(s.trigger_json || "{}");
  if (t.type === "cron") return `每天 ${String(t.hour).padStart(2, "0")}:${String(t.minute || 0).padStart(2, "0")}`;
  if (t.type === "interval") return t.minutes != null ? `每隔 ${t.minutes} 分钟` : `每隔 ${t.hours} 小时`;
  if (t.run_at) return new Date(t.run_at * 1000).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  return "";
}
function oneTimeState(s) {
  const t = JSON.parse(s.trigger_json || "{}");
  if (t.type !== "date" || s.enabled) return "";
  if (s.last_run_at != null) return "已触发，请核对结果";
  return t.run_at * 1000 <= Date.now() ? "已过期" : "";
}
async function changeSchedule(path, method, data) {
  scheduleError.value = "";
  try {
    const r = await api("/schedules" + path, { method, body: JSON.stringify(data) });
    if (r.error) scheduleError.value = r.error;
    return !r.error;
  } catch {
    scheduleError.value = "操作结果未确认，请检查最新列表后再试。";
    return false;
  } finally {
    await loadSchedules();
  }
}
async function addSchedule() {
  if (addingSchedule.value) return;
  const { kind, goal, when } = schedForm.value;
  if (!goal.trim() || !when.trim()) return alert("目标和时间都要填");
  addingSchedule.value = true;
  try {
    const ok = await changeSchedule("", "POST", { kind, goal, when: goal + " " + when });
    if (ok && schedForm.value.goal === goal && schedForm.value.when === when && schedForm.value.kind === kind) {
      schedForm.value = { kind: "task", goal: "", when: "" };
    }
  } finally {
    addingSchedule.value = false;
  }
}
function toggleSched(s) { return changeSchedule("/" + s.id, "PATCH", { enabled: !s.enabled }); }
function delSched(id) { return changeSchedule("/" + id, "DELETE"); }

// 历史会话面板：开新对话后旧会话仍可查看（数据一直在库，此前无入口）
const convList = ref([]);
const convPanel = ref(false);
async function loadConvList() { convList.value = await api("/conversations"); }
async function delConversation(cid) {
  // 不可逆删除：二次确认；删的是当前会话则同时清空对话流回到空态
  if (!confirm("删除这个会话及其全部消息？不可恢复。")) return;
  await api(`/conversations/${cid}`, { method: "DELETE" });
  if (convId.value === cid) newConversation();
  loadConvList();
}
async function openConversation(cid) {
  if (!cid || sending.value || openingConversation.value) return;
  openingConversation.value = true;
  convPanel.value = false;
  try {
    // 先加载成功再一起切换会话和消息，避免把旧草稿发到还没显示的新会话。
    const data = await api(`/chat/${cid}`, { signal: AbortSignal.timeout(15000) });
    if (data.conversation_id !== cid || !Array.isArray(data.messages)) throw new Error();
    convId.value = cid;
    restoreThread(data);
  } catch {
    serviceError.value = "会话读取失败，已保留原对话，请重试。";
  } finally {
    openingConversation.value = false;
  }
}

// 对话流自动滚底（学 chatgpt-web：新消息永远在视野内）
const chatScroll = ref(null);
watch(() => thread.value.length, async () => {
  await nextTick();
  if (chatScroll.value) chatScroll.value.scrollTop = chatScroll.value.scrollHeight;
});

onMounted(() => {
  refresh();
  loadProjects();
  loadTodos();
  loadSchedules();
  loadNotifications();
  // 最新会话可能比用户首次发送更晚返回，不得覆盖新消息。
  api("/chat/latest").then((d) => {
    if (autoRestore && d?.conversation_id && !convId.value && !thread.value.length && !sending.value && !openingConversation.value) {
      convId.value = d.conversation_id;
      restoreThread(d);
    }
  });
  // 待审批/任务状态/通知自动刷新：否则审批角标与闹钟不出现（实测反馈）
  refreshTimer = setInterval(() => {
    refresh();
    loadNotifications();
    if (tab.value === "sched") loadSchedules();
  }, 5000);
  taskTimer = setInterval(pollCards, 1500);
});
onUnmounted(() => {
  clearInterval(refreshTimer);
  clearInterval(taskTimer);
});
// 切到待办页时重拉：在首页对话里加的待办否则看不到（实测踩坑）
watch(tab, (t) => { if (t === "todos") loadTodos(); if (t === "sched") loadSchedules();
                      if (t === "disc") loadLessons(); if (t === "caps") loadEval(); });
</script>

<template>
  <div class="shell">
    <nav class="side">
      <div class="brand">Aster</div>
      <button v-for="t in [['home','首页'],['todos','待办'],['sched','定时'],['tasks','任务中心'],['runtime','运行中心'],['caps','能力中心'],['disc','发现与评估'],['evo','成长与进化'],['settings','设置']]" :key="t[0]"
              :class="{ on: tab === t[0] }" @click="tab = t[0]; runtimeView = 'overview'">{{ t[1] }}</button>
      <!-- 通知铃铛：闹钟/定时任务完成推送（点开看最近通知） -->
      <div class="bell-wrap">
        <button class="bell" :class="{ on: notifOpen }" @click="notifOpen = !notifOpen">
          通知 <span v-if="unreadCount" class="badge">{{ unreadCount }}</span>
        </button>
        <div v-if="notifOpen" class="notif-pop">
          <div class="row spread" style="padding:6px 10px">
            <b style="font-size:13px">通知</b>
            <button class="ghost tiny" @click="markAllRead">全部已读</button>
          </div>
          <div v-for="n in notifications" :key="n.id" class="notif-item" :class="{ unread: !n.read }">
            <div class="notif-text">{{ n.text }}</div>
            <div class="hint">{{ new Date(n.created_at * 1000).toLocaleString() }}</div>
          </div>
          <p v-if="!notifications.length" class="empty" style="padding:10px">还没有通知</p>
        </div>
      </div>
      <div v-if="sys" class="side-status" :class="{ warn: sys.paused }">
        {{ sys.paused ? "已暂停" : modelStatus }}
        <span v-if="pendingApprovals.length" class="badge">{{ pendingApprovals.length }} 待审批</span>
      </div>
    </nav>

    <main>
      <!-- 首页 = 主战场：输入 → 执行流程 → 审批 → 结果，一条流全在这（用户实测反馈重构） -->
      <!-- 首页 = 纯对话（学 chatgpt-web/lobe-chat 三段式：消息流+底部输入+自动滚底） -->
      <section v-if="tab === 'home'" class="chat-home">
        <div class="chat-top">
          <span class="chat-title">{{ sys?.provider.can_toggle ? modelStatus : "对话" }}</span>
          <span class="hint">{{ sys?.provider.mode === "codex" ? "使用 Codex 额度" : sys?.provider_ready ? "模型已就绪" : "本地工具可用" }} · 跟踪任务和审批</span>
          <button class="ghost" :disabled="sending || openingConversation" @click="convPanel = !convPanel; loadConvList()">{{ openingConversation ? "正在读取…" : "历史会话" }}</button>
          <button v-if="convId" :disabled="sending || openingConversation" class="ghost" @click="newConversation">新对话</button>
        </div>
        <div v-if="sys?.provider.can_toggle || projectId" class="project-context">
          <div class="row">
            <label for="chat-project">项目</label>
            <select id="chat-project" v-model="projectId" aria-label="会话项目" :disabled="!!convId || sending || openingConversation">
              <option :value="null">不使用项目记忆</option>
              <option v-if="projectId && !selectedProject" :value="projectId">项目名称暂不可用</option>
              <option v-for="p in projects" :key="p.id" :value="p.id">{{ p.name }} · {{ p.count }} 条笔记</option>
            </select>
            <button class="tiny" @click="openProjects">管理笔记</button>
            <button v-if="projectId && sys?.provider.mode === 'codex'" class="tiny"
                    :disabled="sending || openingConversation || !!followupId || goalText.trim().length > 3997" @click="askProject">询问项目</button>
          </div>
          <p v-if="projectError" class="err" role="alert">{{ projectError }} <button class="tiny" @click="loadProjects">重新读取</button></p>
          <p v-if="projectId" class="meta">
            <strong v-if="selectedProject?.name.length > 10">{{ selectedProject.name }} · </strong>
            仅“对话：”或“规划执行：”开头的消息会向 Codex 附带项目笔记。历史消息会保留。{{ convId ? "换项目请新建对话。" : "" }}
          </p>
          <p v-else-if="convId" class="meta">当前会话未关联项目。选择项目请新建对话。</p>
        </div>
        <!-- 历史会话面板：点标题切回该会话查看全部往来 -->
        <div v-if="convPanel" class="conv-panel">
          <div v-for="c in convList" :key="c.id" class="conv-item"
               :class="{ cur: c.id === convId }" @click="openConversation(c.id)">
            <span class="conv-title">{{ (c.title || '对话').slice(0, 26) }}</span>
            <span class="row" style="gap:8px;margin:0">
              <span class="hint">{{ c.n }} 条 · {{ new Date((c.last_at || c.created_at) * 1000).toLocaleString() }}</span>
              <button class="ghost danger tiny" @click.stop="delConversation(c.id)">删除</button>
            </span>
          </div>
          <p v-if="!convList.length" class="empty" style="padding:10px">还没有历史会话</p>
        </div>
        <div class="chat-scroll" ref="chatScroll">
          <div v-if="!thread.length" class="chat-empty">
            <h1>想交给 Aster 什么任务？</h1>
            <p v-if="sys?.provider.mode === 'codex'">{{ sys.provider.reason || "发送任务会使用 Codex 额度，请只输入可用于测试的内容。" }}</p>
            <p v-else>选择示例填入输入框，确认后发送。</p>
            <button v-if="sys?.provider.mode === 'codex' && sys.provider_ready" class="primary"
                    @click="goalText = '规划执行：分别调用两次文本统计工具，独立统计「春风」和「山河入梦」的字符数，不计引号。用文本加工步骤根据两次统计写一句中文，按顺序列出两项字符数和总和，使用阿拉伯数字。最后独立核对该结论和两个原始统计值。'">测试多步规划</button>
            <button @click="goalText = '统计字数：今天完成了两个任务。'">统计文本字数</button>
            <button @click="goalText = '日报：发布新版本；完成集成测试；发布新版本'">整理并去重日报</button>
            <button @click="goalText = '比较 https://github.com/pallets/flask 和 https://github.com/fastapi/fastapi'">对比两个公开仓库</button>
            <button @click="goalText = '提醒我 30 分钟后休息'">设置提醒</button>
          </div>
          <template v-for="(m, i) in thread" :key="i">
            <div v-if="m.role === 'user'" class="bub user">{{ m.content }}</div>
            <div v-else-if="m.role === 'assistant'" class="bub bot md" v-html="mdHtml(m.content)"></div>
            <!-- 任务卡气泡：状态实时刷新；审批内联（保持"审批不离开首页"） -->
            <div v-else-if="m.role === 'task' && taskCards[m.id]" class="task-bub">
              <div class="row spread">
                <span class="st" :class="taskCards[m.id].status">
                  {{ taskCards[m.id].status === 'executing' ? '▸ 执行中' :
                     STATUS_TEXT[taskCards[m.id].status] || taskCards[m.id].status }}
                </span>
                <div v-if="!taskCards[m.id].missing">
                  <button v-if="!isTerminal(taskCards[m.id].status)" class="ghost tiny"
                          :disabled="!!taskCards[m.id].cancel_requested" @click="cancelTask(m.id)">
                    {{ taskCards[m.id].cancel_requested ? "正在取消" : "取消" }}
                  </button>
                  <button v-if="sys?.provider_ready && ['completed','partial'].includes(taskCards[m.id].status) && taskCards[m.id].result_summary"
                          class="ghost tiny" :disabled="sending || openingConversation" @click="followUp(m.id)">追问</button>
                  <button class="ghost tiny" @click="toggleDetail(m.id, true)">详情</button>
                </div>
              </div>
              <div class="task-goal">{{ taskCards[m.id].goal }}</div>
              <p v-if="taskCards[m.id].tokens_used > 0" class="meta">任务累计 {{ taskCards[m.id].tokens_used.toLocaleString() }} token</p>
              <!-- 紧凑步骤列表：进度与流程在聊天卡内实时可见（自动进化/多步任务） -->
              <div v-if="(taskCards[m.id].steps || []).length" class="task-steps">
                <div v-for="s in taskCards[m.id].steps" :key="s.id" class="mini-step"
                     :class="s.status">
                  <span class="ic">{{ s.status === 'done' ? '✓' : s.status === 'running' ? '▸' :
                            s.status === 'failed' ? '✗' : s.status === 'skipped' ? '−' : '·' }}</span>
                  {{ s.step_desc.slice(0, 46) }}
                </div>
              </div>
              <div v-for="a in approvalsFor(m.id)" :key="a.id" class="approval-inline">
                <span>{{ a.reason }}</span>
                <span>
                  <button class="primary tiny" @click="approveAndRetry(a.id, m.id)">批准并继续</button>
                  <button class="tiny" @click="rejectApproval(a.id)">拒绝</button>
                </span>
              </div>
              <p v-if="taskCards[m.id].error" class="err" role="status">{{ taskCards[m.id].error }}</p>
              <button v-if="taskCards[m.id].status === 'awaiting_user' && !approvalsFor(m.id).length"
                      class="tiny" @click="retryTask(m.id)">继续任务</button>
              <template v-if="isTerminal(taskCards[m.id].status) && !taskCards[m.id].missing">
                <div v-if="taskCards[m.id].result_summary" class="md task-sum"
                     v-html="mdHtml(String(taskCards[m.id].result_summary))"></div>
                <div class="row" v-if="taskCards[m.id].result_ref">
                  <a :href="`/api/tasks/${m.id}/file`" download><button class="tiny">下载产物</button></a>
                </div>
                <div class="row" v-if="['failed','cancelled','partial'].includes(taskCards[m.id].status)">
                  <button class="tiny" @click="retryTask(m.id)">重试</button>
                </div>
              </template>
            </div>
            <p v-if="m.role === 'task' && failedReads.has(m.id)" class="warn-note" role="status">
              任务 #{{ m.id }} 状态暂时不可用，正在重试。
            </p>
          </template>
        </div>
        <p v-if="serviceError" class="err" role="alert">{{ serviceError }}</p>
        <div v-if="followupId" class="row spread followup">
          <span>追问任务 #{{ followupId }} · {{ taskCards[followupId]?.goal }}</span>
          <button class="ghost tiny" :disabled="sending" @click="followUp(null)">取消追问</button>
        </div>
        <div class="chat-input">
          <textarea v-model="goalText" ref="messageBox" aria-label="任务或消息" rows="2" maxlength="4000"
                    placeholder="描述目标 / 提问 / 加待办 / 设提醒…（Enter 发送，Shift+Enter 换行）"
                    @keydown.enter.exact.prevent="submitGoal"></textarea>
          <button class="primary" :disabled="sending || openingConversation || !goalText.trim()" @click="submitGoal">{{ sending ? "提交中" : "发送" }}</button>
        </div>
      </section>

      <!-- 待办管理：学 todo.txt（自由文本+语法）与 taskwarrior（due 驱动排序） -->
      <section v-if="tab === 'todos'">
        <div class="row spread">
          <h1>待办</h1>
          <div class="row" style="margin:0">
            <input v-model="todoQuery" style="width:180px" placeholder="搜索待办" />
            <button v-for="f in [['open','进行中'],['done','已完成'],['all','全部']]":key="f[0]"
                    :class="{ ghost: todoFilter !== f[0] }" @click="todoFilter = f[0]">{{ f[1] }}</button>
          </div>
        </div>
        <div class="card row">
          <input v-model="todoText" style="flex:1" placeholder="新增待办，支持语法：(A) 优先级 · @2026-11-08 或 截止2026-11-08 或 明天"
                 @keydown.enter="addTodo" />
          <button class="primary" @click="addTodo">添加</button>
        </div>
        <div v-for="t in todoShown" :key="t.id" class="card todo-row" :class="{ done: t.done }">
          <input type="checkbox" :checked="t.done" @change="toggleTodo(t)" />
          <span v-if="t.priority" class="pri">{{ t.priority }}</span>
          <span v-if="dueBadge(t)" class="due" :class="dueBadge(t).cls">{{ dueBadge(t).text }}</span>
          <template v-if="editingTodo === t.id">
            <input v-model="todoEdit" style="flex:1" @keydown.enter="saveEdit(t.id)"
                   @keydown.esc="editingTodo = null" />
            <button class="primary" @click="saveEdit(t.id)">保存</button>
          </template>
          <template v-else>
            <span class="todo-content" @dblclick="startEdit(t)">{{ t.content }}</span>
            <span v-if="t.done" class="hint">完成于 {{ new Date((t.done_at || 0) * 1000).toLocaleDateString() }}</span>
            <span v-if="t.task_id" class="tag">任务#{{ t.task_id }}</span>
            <span class="row-actions">
              <button v-if="!t.done" class="ghost" @click="startEdit(t)">编辑</button>
              <button v-if="!t.done && !t.task_id" class="ghost" @click="runTodo(t)">转任务</button>
              <button class="ghost danger" @click="delTodo(t.id)">删除</button>
            </span>
          </template>
        </div>
        <p v-if="!todoShown.length" class="empty">没有符合条件的待办</p>
      </section>

      <!-- 定时：定时任务与闹钟（APScheduler：每天/每隔/一次性三类触发） -->
      <section v-if="tab === 'sched'">
        <div class="row spread">
          <h1>定时</h1>
          <span class="hint">定时任务到点照常走门禁（L1 需批准）· 闹钟到点推通知</span>
        </div>
        <div class="card row">
          <select v-model="schedForm.kind">
            <option value="task">定时任务</option>
            <option value="alarm">闹钟</option>
          </select>
          <input v-model="schedForm.goal" style="flex:1"
                 :placeholder="schedForm.kind === 'task' ? '任务目标，如：给我热点日报' : '提醒内容，如：开会'" />
          <input v-model="schedForm.when" style="width:220px"
                 placeholder="时间：每天 9:30 / 每 30 分钟 / 明天 15 点" @keydown.enter="addSchedule" />
          <button class="primary" :disabled="addingSchedule" @click="addSchedule">添加</button>
        </div>
        <p v-if="scheduleError" role="alert" class="form-error">{{ scheduleError }}</p>
        <div v-for="s in schedules" :key="s.id" class="card task-row">
          <span class="tag">{{ s.kind === 'task' ? '任务' : '闹钟' }}</span>
          <span class="goal">{{ s.goal.slice(0, 60) }}</span>
          <span class="hint">{{ schedDesc(s) }}</span>
          <span v-if="s.next_run_at" class="hint">下次 {{ new Date(s.next_run_at * 1000).toLocaleString() }}</span>
          <span v-if="s.last_task_id" class="tag">最近 #{{ s.last_task_id }}</span>
          <span class="row-actions">
            <span v-if="oneTimeState(s)" class="hint">{{ oneTimeState(s) }}</span>
            <button v-else class="ghost" @click="toggleSched(s)">{{ s.enabled ? '停用' : '启用' }}</button>
            <button class="ghost danger" @click="delSched(s.id)">删除</button>
          </span>
        </div>
        <p v-if="!schedules.length" class="empty">还没有定时。试试上面加一个"每天 9:30 热点日报"</p>
      </section>

      <!-- 任务中心：搜索 + 多选批量 + 行内管理 -->
      <section v-if="tab === 'tasks'">
        <div class="row spread">
          <h1>任务中心</h1>
          <div class="row" style="margin:0">
            <input v-model="searchQuery" style="width:220px" placeholder="关键词搜索目标/结果/错误"
                   @keydown.enter="refresh" />
            <button @click="refresh">搜索</button>
            <button v-if="searchQuery" class="ghost" @click="clearSearch">清空</button>
          </div>
        </div>
        <!-- 详情独立于搜索结果，历史会话中的任务可能已不在最近列表。 -->
        <div v-if="detailId" class="card detail" ref="detailPanel">
          <div class="row spread">
            <h2>#{{ detailId }} <span v-if="detail" class="st" :class="detail.status">{{ STATUS_TEXT[detail.status] }}</span></h2>
            <button class="ghost" @click="detailId = null">收起</button>
          </div>
          <p v-if="failedReads.has(detailId)" class="warn-note" role="status">任务状态暂时不可用，正在重试。</p>
          <p v-else-if="!detail" class="hint">正在读取任务…</p>
          <template v-if="detail">
            <p class="goal-full">{{ detail.goal }}</p>
            <button v-if="!detail.missing && isTerminal(detail.status) && !['self_improve','platform','evolve'].includes(detail.intent)"
                    @click="rememberCase(detail)">保存为回归用例</button>
            <ResultView :key="detail.id" :task="detail" :pending="pendingApprovals"
                        @approve="approveAndRetry" @reject="(aid) => rejectApproval(aid)" />
          </template>
        </div>
        <div v-if="selectedIds.length" class="card batch-bar">
          已选 {{ selectedIds.length }} 项
          <button class="danger" @click="batchDelete">批量删除</button>
          <button class="ghost" @click="selectedIds = []">取消选择</button>
        </div>
        <div v-if="tasks.length" class="select-all-row" @click="toggleSelectAll">
          <input type="checkbox" :checked="allSelected" @click.stop="toggleSelectAll" />
          <span class="hint">全选当前列表（{{ tasks.length }} 项{{ searchQuery ? " · 搜索结果" : "" }}）</span>
        </div>
        <template v-for="t in tasks" :key="t.id">
          <div class="card task-row" @click="toggleDetail(t.id)">
            <input type="checkbox" :checked="selectedIds.includes(t.id)"
                   @click.stop="toggleSelect(t.id)" />
            <span class="st" :class="t.status">{{ STATUS_TEXT[t.status] || t.status }}</span>
            <span class="goal">{{ t.goal.slice(0, 70) }}</span>
            <span class="time">{{ new Date(t.created_at * 1000).toLocaleString() }}</span>
            <span class="row-actions" @click.stop>
              <button v-if="!isTerminal(t.status)" class="ghost" @click="cancelTask(t.id)">取消</button>
              <button v-if="!t.background && ['failed','cancelled','partial','awaiting_user'].includes(t.status)" class="ghost" @click="retryTask(t.id)">重试</button>
              <button v-if="isTerminal(t.status)" class="ghost danger" @click="deleteTask(t.id)">删除</button>
            </span>
          </div>
        </template>

        <!-- 集成教训 → 一键沉淀为回归用例（经验驱动 → 规则化闭环） -->
        <h2>集成教训</h2>
        <p class="hint">踩过的坑一键转为回归用例，能力变更时由门禁自动守住</p>
        <div v-for="l in lessons" :key="l.id" class="card task-row">
          <span class="tag">{{ l.stage_failed }}</span>
          <span class="goal">{{ l.reason.slice(0, 70) }}</span>
          <span class="row-actions">
            <button class="ghost" @click="lessonToCase(l.id)">沉淀为用例</button>
          </span>
        </div>
        <p v-if="!lessons.length" class="empty">还没有教训记录——失败并不可怕，可怕的是不留痕</p>
      </section>

      <!-- 保留未确认的续跑表单和请求编号，切换页面时停止轮询。 -->
      <section v-show="tab === 'runtime'">
        <h1>运行中心</h1>
        <div class="row">
          <button :aria-pressed="runtimeView === 'overview'" :class="{primary: runtimeView === 'overview'}" @click="runtimeView = 'overview'">运行概览</button>
          <button :aria-pressed="runtimeView === 'projects'" :class="{primary: runtimeView === 'projects'}" @click="openProjects">项目记忆</button>
        </div>
        <ProjectMemory v-if="tab === 'runtime' && runtimeView === 'projects'" :projects="projects" :initial-id="projectId" :list-error="projectError"
                       :can-select="!!sys?.provider.can_toggle" :busy="sending || openingConversation"
                       @refresh="loadProjects" @select="startProject" />
        <Continuations v-show="showOverview" :active="showOverview" :provider-ready="!!sys?.provider_ready"
                       :cancel-task="cancelTask" @detail="toggleDetail($event, true)" @changed="metricsPanel?.load()" />
        <RuntimeMetrics v-if="showOverview" ref="metricsPanel" />
      </section>

      <!-- 能力中心 -->
      <section v-if="tab === 'caps'">
        <h1>能力中心</h1>
        <p class="hint">候选能力未经验证，不会被执行；正式能力可随时停用。</p>
        <div v-for="c in caps" :key="c.id" class="card cap">
          <div class="row spread">
            <b>{{ JSON.parse(c.descriptor_json).name }}</b>
            <div class="row">
              <span v-if="c.test_blocked" class="hint">测试模式不可用</span>
              <span v-else class="st" :class="c.status === 'active' ? 'completed' : 'pending'">
                {{ { active: "正式可用", candidate: "候选（未开放）", disabled: "已停用", archived: "已归档" }[c.status] }}
              </span>
              <button v-if="!c.test_blocked && c.status === 'active'" @click="toggleCap(c.name, c.status)">停用</button>
              <button v-else-if="!c.test_blocked && c.status === 'disabled'" @click="toggleCap(c.name, c.status)">启用</button>
            </div>
          </div>
          <p>{{ JSON.parse(c.descriptor_json).purpose }}</p>
          <p class="meta">风险 {{ c.risk_level }} · 输入 {{ JSON.parse(c.descriptor_json).input }} · {{ JSON.parse(c.descriptor_json).cost }}</p>
          <p v-if="!c.test_blocked && evalBadge(c.name)" class="meta">
            回归 {{ evalBadge(c.name) }} · <button class="ghost tiny" @click.stop="runEval(c.name)">跑回归</button>
          </p>
        </div>
      </section>

      <!-- 发现与评估（Stage 2）：结论先行，证据可展开（PRD §10.6） -->
      <section v-if="tab === 'disc'">
        <h1>发现与评估</h1>
        <p v-if="sys?.strict_sandbox" class="hint">严格沙箱仅开放本地计算。请在普通测试实例评估公开仓库。</p>
        <p v-else class="hint">仅支持公开 GitHub 仓库。会联网读取主仓及最多两个对照仓。{{ sys?.provider_ready ? "模型分析将消耗当前模型额度。" : "当前只采集静态证据。" }}</p>
        <form v-if="!sys?.strict_sandbox" class="row cand-form" @submit.prevent="submitCand()">
          <input aria-label="公开仓库地址" v-model="candUrl" placeholder="https://github.com/owner/repo" />
          <button class="primary" :disabled="!candUrl.trim() || submittingCand">评估</button>
        </form>
        <p role="alert" v-if="candError" class="form-error">{{ candError }}</p>
        <div v-for="c in cands" :key="c.id" class="card cand">
          <div class="row spread">
            <div>
              <b>{{ c.repo_url.replace("https://github.com/", "") }}</b>
              <span v-if="c.evaluating" class="tag">正在评估…</span>
              <template v-else>
                <span class="tag">{{ LIFECYCLE_TEXT[c.lifecycle] || c.lifecycle }}</span>
                <span v-if="c.recommendation" class="tag rec">{{ advice[c.recommendation] || "待核查" }}</span>
              </template>
            </div>
            <div v-if="!c.evaluating" class="cand-actions">
              <button v-if="report?.candidate_id === c.id && report.id === c.report_id" @click="closeReport">收起报告</button>
              <button v-else-if="c.report_id" @click="openReport(c.id)">查看报告</button>
              <button v-if="!sys?.strict_sandbox && c.lifecycle !== 'archived'" :disabled="submittingCand" @click="submitCand(c.repo_url)">重新评估</button>
              <template v-if="!testInstance">
                <button v-if="c.lifecycle === 'compared'" @click="genScaffold(c.id)">生成适配草稿</button>
                <button v-if="['compared','pending_approval'].includes(c.lifecycle)" @click="openDraft(c.id)">看草稿</button>
                <button v-if="['compared','integration_eval','pending_approval'].includes(c.lifecycle)" @click="testAdapter(c.id)">隔离测试</button>
                <button v-if="c.lifecycle === 'pending_approval'" class="primary" @click="integrateCand(c.id)">批准接入</button>
              </template>
              <button class="ghost" v-if="c.lifecycle !== 'archived'" @click="archiveCand(c.id)">归档</button>
            </div>
          </div>
          <EvaluationReport v-if="!c.evaluating && report?.candidate_id === c.id && report.id === c.report_id" :report="report" />
        </div>
        <div v-if="draft" class="card">
          <div class="row spread"><b>适配草稿（须人工审阅后才可隔离测试）</b><button class="ghost" @click="draft = null">关闭</button></div>
          <p>依赖包 {{ draft.requirements?.join("、") || "无" }} · 仅独立运行目录，未隔离网络与文件系统</p>
          <pre class="result">{{ draft.script }}</pre>
        </div>
      </section>

      <!-- 成长与进化：让用户看懂系统为什么变、变了什么、是否更好（PRD §14.2） -->
      <section v-if="tab === 'evo'">
        <div class="row spread">
          <h1>成长与进化</h1>
          <button class="primary" :disabled="analyzing" @click="runAnalyze">
            {{ analyzing ? "分析中…" : "分析运行瓶颈" }}
          </button>
        </div>
        <p class="hint">系统从真实运行数据发现瓶颈并提改进方案；平台功能需求只生成待人工处理的提案，不会自动改码、合并或重启。</p>
        <div v-for="p in proposals" :key="p.id" class="card">
          <div class="row spread">
            <div>
              <b>提案 #{{ p.id }}</b>
              <span class="tag">{{ { manual_review: "待人工处理", draft: "草稿", experimented: "已实验", applied: "已应用", rolled_back: "已回滚", rejected: "已拒绝" }[p.status] || p.status }}</span>
              <span class="tag" :class="p.risk === 'high' ? 'err' : ''">{{ p.risk }} 风险</span>
            </div>
            <div>
              <button v-if="p.status === 'draft'" @click="runExperiment(p.id)">回放实验</button>
              <button v-if="['approved', 'experimented'].includes(p.status)" class="primary" @click="applyProposal(p.id)">应用</button>
              <button v-if="p.status === 'applied'" @click="rollbackProposal(p.id)">回滚</button>
            </div>
          </div>
          <p>{{ p.hypothesis }}</p>
          <details>
            <summary>证据 · 变更 · 冻结验收标准</summary>
            <p class="meta">证据：{{ p.evidence_json }}</p>
            <p class="meta">变更：{{ p.change_json }}</p>
            <p class="meta">验收标准（冻结，仅人工可改）：{{ p.acceptance_frozen }}</p>
            <pre v-if="p.experiment_result_json" class="result">{{ p.experiment_result_json }}</pre>
          </details>
        </div>
        <p v-if="!proposals.length" class="empty">暂无提案——点右上「分析运行瓶颈」，系统会从能力统计与失败记录里找问题。</p>
      </section>

      <!-- 设置 -->
      <section v-if="tab === 'settings'">
        <h1>设置</h1>
        <div class="card">
          <div class="row spread">
            <b>系统</b>
            <button @click="togglePause">{{ sys?.paused ? "恢复运行" : "紧急停止" }}</button>
          </div>
          <p v-if="sys?.provider.mode === 'anthropic'" class="meta">
            {{ sys.provider.model }}（{{ sys.provider.base_url }}）· {{ modelStatus }}
          </p>
          <p v-else-if="sys && !sys.provider.can_toggle" class="meta">{{ sys.provider.reason }}</p>
          <!-- 启用能力数随 /system/status 一起返回，refresh() 时自动更新 -->
          <p v-if="sys" class="meta">启用能力：{{ sys.enabledCapabilities ?? 0 }} 个</p>
        </div>

        <div v-if="sys?.provider.can_toggle" class="card">
          <div class="row spread">
            <b>模型测试</b>
            <span class="st" :class="sys.provider_ready ? 'completed' : 'pending'" aria-live="polite">{{ modelStatus }}</span>
          </div>
          <p class="meta">Codex 会把输入和对话上下文发送给 ChatGPT，并消耗现有额度。此实例不调用付费模型 API。</p>
          <p class="meta">切换至离线会停止当前模型调用，本地工具仍可使用。切换仅对本次启动有效。</p>
          <p v-if="sys.provider.mode === 'codex' && sys.provider.reason" role="alert">{{ sys.provider.reason }}</p>
          <p v-if="switchError" class="st failed" role="alert">{{ switchError }}</p>
          <div class="row">
            <button :disabled="switchingModel" @click="toggleCodex">
              {{ switchingModel ? "正在切换…" : sys.provider.mode === "codex" ? "切换至离线" : "启用 Codex 测试" }}
            </button>
          </div>
        </div>
        <div v-if="pendingApprovals.length" class="card">
          <b>等待审批</b>
          <div v-for="a in pendingApprovals" :key="a.id" class="approval-inline">
            <span>{{ a.reason }}</span>
            <button v-if="a.task_id" @click="approveAndRetry(a.id, a.task_id)">批准并继续</button>
            <button v-else @click="decideApproval(a.id, 'approved')">批准一次</button>
            <button @click="rejectApproval(a.id)">拒绝</button>
          </div>
        </div>
        <div class="card">
          <b>普通记忆</b>
          <p class="meta">Codex 不读取普通记忆。需要在多个会话使用的项目笔记可在运行中心管理。</p>
          <div class="row">
            <select v-model="newMem.scope">
              <option value="preference">偏好</option><option value="background">背景</option><option value="project">项目</option>
            </select>
            <input v-model="newMem.content" placeholder="例如：回复请用中文" @keydown.enter="addMemory" />
            <button class="primary" @click="addMemory">添加</button>
          </div>
          <div v-for="m in memories" :key="m.id" class="row spread mem">
            <span><span class="tag">{{ SCOPE_TEXT[m.scope] }}</span> {{ m.content }}</span>
            <button class="ghost" @click="delMemory(m.id)">删除</button>
          </div>
        </div>
      </section>
    </main>
  </div>
</template>

<style>
/* 视觉基线：中性底、单一主色、状态色仅表义（PRD §10.7） */
:root { --bg: #f7f7f8; --card: #fff; --line: #e5e5e8; --text: #1d1d1f; --dim: #86868b;
        --accent: #316ef3; --ok: #2f9e63; --run: #316ef3; --warn: #d97a06; --err: #d64545; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #1e1e20; --card: #2a2a2d; --line: #3a3a3e; --text: #e8e8ea; --dim: #98989d; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
       font: 14px/1.6 -apple-system, "PingFang SC", sans-serif; }
.shell { display: flex; min-height: 100vh; }
.side { width: 168px; padding: 20px 12px; border-right: 1px solid var(--line);
        display: flex; flex-direction: column; gap: 4px; position: sticky; top: 0; height: 100vh; }
.brand { font-size: 20px; font-weight: 700; margin-bottom: 16px; }
.side button { text-align: left; border: 0; background: none; padding: 8px 10px; border-radius: 8px;
               font-size: 14px; color: var(--text); cursor: pointer; }
.side button.on { background: var(--card); font-weight: 600; }
.side-status { margin-top: auto; font-size: 12px; color: var(--dim); }
.side-status.warn { color: var(--warn); }
.badge { background: var(--warn); color: #fff; border-radius: 8px; padding: 0 6px; margin-left: 4px; }
main { flex: 1; min-width: 0; padding: 28px 36px; max-width: 1080px; margin: 0 auto; }
/* 首页对话区：占满视口高三段式（消息流滚动 + 输入常底），学 chatgpt-web */
.chat-home { display: flex; flex-direction: column; height: 100dvh; margin: -28px -36px; padding: 0 36px; }
.chat-top { display: flex; align-items: center; gap: 12px; padding: 14px 0 10px; border-bottom: 1px solid var(--line); }
.chat-top .chat-title { font-weight: 700; font-size: 16px; }
.chat-top .hint { flex: 1; }
.project-context { border-bottom: 1px solid var(--line); font-size: 13px; padding: 6px 0; }
.project-context .row { margin: 0; }
.project-context select { width: auto; min-width: 0; max-width: 290px; flex: 1; padding: 5px 8px; }
.project-context button { white-space: nowrap; }
.chat-scroll { flex: 1; overflow-y: auto; padding: 16px 4px; display: flex; flex-direction: column; gap: 10px; }
.chat-empty { margin: auto; color: var(--dim); text-align: center; }
.bub { max-width: 76%; padding: 9px 14px; border-radius: 14px; font-size: 14px; white-space: pre-wrap; }
.bub.user { align-self: flex-end; background: var(--accent); color: #fff; border-bottom-right-radius: 4px; }
.bub.bot { align-self: flex-start; background: var(--card); border: 1px solid var(--line); border-bottom-left-radius: 4px; }
.bub.bot :is(p, ul, ol) { margin: 4px 0; }
.bub.bot code { background: rgba(127,127,127,.15); border-radius: 4px; padding: 1px 5px; }
.chat-input { display: flex; gap: 10px; align-items: flex-end; padding: 12px 0 18px; border-top: 1px solid var(--line); }
/* 历史会话面板 */
.conv-panel { border: 1px solid var(--line); border-radius: 10px; margin: 8px 0;
              max-height: 220px; overflow-y: auto; background: var(--card); }
.conv-item { display: flex; justify-content: space-between; gap: 10px; padding: 8px 12px;
             cursor: pointer; border-bottom: 1px solid var(--line); font-size: 13px; }
.conv-item:last-child { border-bottom: none; }
.conv-item:hover { background: var(--bg); }
.conv-item.cur { background: rgba(49,110,243,.08); }
.conv-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-input textarea { flex: 1; resize: none; }
.followup { color: var(--accent); font-size: 13px; }
.followup span { flex: 1; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.task-bub { align-self: flex-start; width: 82%; background: var(--card); border: 1px solid var(--line);
            border-left: 3px solid var(--accent); border-radius: 10px; padding: 10px 14px; }
.task-goal { font-weight: 600; margin: 4px 0; }
.task-sum { font-size: 13px; border-top: 1px dashed var(--line); margin-top: 8px; padding-top: 8px; }
.approval-inline { display: flex; justify-content: space-between; gap: 8px; align-items: center;
                   background: rgba(217,122,6,.08); border-radius: 8px; padding: 8px 10px; margin: 8px 0; font-size: 13px; }
.task-steps { margin: 6px 0 2px; display: flex; flex-direction: column; gap: 2px; }
.mini-step { font-size: 12px; color: var(--dim); display: flex; gap: 6px; }
.mini-step.done { color: var(--dim); }
.mini-step.running { color: var(--run); font-weight: 600; }
.mini-step.failed { color: var(--err); }
.mini-step .ic { width: 12px; }
button.tiny, .tiny { font-size: 12px; padding: 3px 10px; }
/* 侧栏通知铃铛 */
.bell-wrap { position: relative; margin-top: auto; }
.bell { width: 100%; text-align: left; }
.bell.on { background: var(--bg); }
.notif-pop { position: absolute; bottom: 36px; left: 0; width: 300px; max-height: 380px; overflow-y: auto;
             background: var(--card); border: 1px solid var(--line); border-radius: 10px;
             box-shadow: 0 8px 24px rgba(0,0,0,.12); z-index: 30; }
.notif-item { padding: 8px 10px; border-top: 1px solid var(--line); }
.notif-item.unread { background: rgba(49,110,243,.05); }
.notif-text { font-size: 13px; white-space: pre-wrap; }
.side-status { margin-top: 0 !important; }
h1 { font-size: 20px; margin: 0 0 16px; } h2 { font-size: 15px; margin: 20px 0 10px; }
textarea, input, select { width: 100%; border: 1px solid var(--line); border-radius: 8px; padding: 10px;
       background: var(--card); color: var(--text); font: inherit; }
/* 勾选框豁免：不吃全宽+内边距（待办/任务行里曾被撑成占满整行的大块，实测反馈） */
input[type="checkbox"] { width: auto; padding: 0; accent-color: var(--accent); }
textarea { resize: vertical; }
.row { display: flex; gap: 8px; align-items: center; margin: 10px 0; }
.row.spread { justify-content: space-between; }
button { border: 1px solid var(--line); background: var(--card); color: var(--text); border-radius: 8px;
         padding: 6px 14px; cursor: pointer; font: inherit; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.ghost { border-color: transparent; color: var(--dim); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 14px 16px; margin-bottom: 10px; }
.cand, .form-error { overflow-wrap: anywhere; }
.form-error { color: var(--err); }
.cand .row, .cand-actions { flex-wrap: wrap; }
.cand-actions { display: flex; gap: 6px; }
.cand-form input { flex: 1; min-width: 0; }
.card.running { border-color: var(--run); }
.task-row { display: flex; gap: 10px; align-items: center; cursor: pointer; }
.goal { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.time { color: var(--dim); font-size: 12px; }
.st { font-size: 12px; padding: 1px 8px; border-radius: 8px; white-space: nowrap;
      background: var(--bg); color: var(--dim); }
.st.completed { color: var(--ok); } .st.executing, .st.planning, .st.verifying { color: var(--run); }
.st.failed { color: var(--err); } .st.awaiting_user { color: var(--warn); } .st.cancelled { color: var(--dim); }
.step { padding: 4px 0; color: var(--dim); font-size: 13px; }
.err { color: var(--err); }
.warn-note { color: var(--warn); font-size: 13px; }
.result { background: var(--bg); border-radius: 8px; padding: 12px; white-space: pre-wrap; font-size: 13px; }
.goal-full { color: var(--dim); }
.meta { color: var(--dim); font-size: 12px; margin: 4px 0; }
.hint { color: var(--dim); font-size: 12px; }
.empty { color: var(--dim); }
.detail { margin-top: 14px; }
.mem .tag { background: var(--bg); border-radius: 6px; padding: 0 6px; font-size: 12px; color: var(--dim); }
/* AIHOT 风格事件卡榜单 */
.hotboard { display: flex; flex-direction: column; gap: 8px; margin: 8px 0; }
.hotcard { display: flex; gap: 12px; align-items: flex-start; padding: 10px 12px;
           background: var(--bg); border-radius: 10px; }
.rank { min-width: 26px; height: 26px; border-radius: 8px; display: flex; align-items: center;
        justify-content: center; font-weight: 700; font-size: 13px; background: var(--line); color: var(--dim); }
.rank.r1 { background: #fde2e2; color: #c53030; } .rank.r2 { background: #fff3d6; color: #b7791f; }
.rank.r3 { background: #e6ffed; color: #2f855a; }
.hottitle { font-weight: 600; color: var(--text); text-decoration: none; }
a.hottitle:hover { color: var(--accent); }
.hotmeta { display: flex; gap: 10px; font-size: 12px; color: var(--dim); margin-top: 3px; align-items: center; }
.heat { color: var(--warn); }
.hotorig { font-size: 12px; color: var(--dim); margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hotsum { font-size: 13px; margin-top: 4px; opacity: .85; }
.approval span { font-size: 13px; }
/* 待办：学 taskwarrior 的逾期强调与 todo.txt 的完成沉底 */
.todo-row { display: flex; gap: 10px; align-items: center; padding: 8px 12px; }
.todo-row .todo-content { flex: 1; font-size: 14px; }
.todo-row.done .todo-content { text-decoration: line-through; color: var(--dim); }
.pri { font-size: 12px; font-weight: 700; color: #b7791f;
       background: #fff3d6; border-radius: 6px; padding: 1px 7px; }
.due { font-size: 12px; color: var(--dim); }
.due.overdue { color: #c53030; font-weight: 600; }
.due.today { color: #b7791f; font-weight: 600; }
.row-actions { display: flex; gap: 6px; }
.chat-empty h1 { color: var(--text); font-size: 24px; }
.chat-empty button { margin: 5px; }
.chat-empty button:hover { border-color: var(--accent); color: var(--accent); }
button:disabled { opacity: .6; cursor: default; }
.chat-scroll > * { flex-shrink: 0; overflow-wrap: anywhere; }
.task-sum, .md, .result { overflow-x: auto; }
.md table { border-collapse: collapse; width: 100%; }
.md td, .md th { padding: 6px; border-bottom: 1px solid var(--line); text-align: left; min-width: 76px; }
@media (max-width: 720px) {
  .shell { display: block; }
  .side { width: 100%; height: 56px; padding: 6px; flex-direction: row; overflow-x: auto;
          background: var(--card); z-index: 5; align-items: center; }
  .side > *, .side button { white-space: nowrap; flex-shrink: 0; }
  .brand { margin: 0 6px; font-size: 16px; }
  .notif-pop { position: fixed; left: 8px; top: 56px; bottom: auto; }
  main { padding: 14px; }
  .chat-home { margin: -14px; padding: 0 14px; height: calc(100dvh - 56px); }
  .chat-top .hint, .task-row .time { display: none; }
  .chat-top { justify-content: space-between; }
  .task-bub { width: 100%; }
  .row, .task-row, .approval-inline { flex-wrap: wrap; }
  .goal, .goal-full { overflow-wrap: anywhere; }
}
</style>
<style scoped>
/* 审批盒与运行步骤的视觉强调（首页主流程用） */
.approval-box { border-left: 3px solid var(--warn); padding: 8px 12px; margin: 8px 0;
                background: var(--bg); border-radius: 8px; }
.step.running { color: var(--run); font-weight: 600; }
</style>
<style scoped>
/* 对话式回答呈现（借鉴 shadcn-chatbot 模式，零依赖自实现） */
.q-bubble { background: color-mix(in srgb, var(--accent) 12%, transparent);
            border: 1px solid color-mix(in srgb, var(--accent) 30%, transparent);
            border-radius: 12px 12px 4px 12px; padding: 10px 14px; margin: 8px 0;
            font-weight: 500; }
.answer-panel { border: 1px solid var(--accent); border-radius: 10px;
                margin: 10px 0 4px; overflow: hidden; }
.answer-head { background: color-mix(in srgb, var(--accent) 15%, transparent);
               color: var(--accent); font-size: 12px; font-weight: 700;
               padding: 4px 12px; letter-spacing: 2px; }
.answer-panel .result { border-radius: 0; margin: 0; }
.row-actions button { padding: 2px 8px; font-size: 12px; }
button.danger { color: var(--err); }
</style>
<style scoped>
.batch-bar { display: flex; align-items: center; gap: 10px; border-color: var(--err);
             font-size: 13px; padding: 8px 14px; }
.task-row input[type="checkbox"] { width: auto; }
</style>
<style scoped>
.select-all-row { display: flex; align-items: center; gap: 8px; padding: 4px 8px;
                  cursor: pointer; font-size: 13px; }
.select-all-row input { width: auto; }
</style>
<style scoped>
.trace-step { cursor: pointer; padding: 2px 4px; border-radius: 6px; }
.trace-step:hover { background: var(--bg); }
.io-box { margin: 6px 0 4px 18px; }
.io-box b { font-size: 12px; color: var(--dim); }
</style>
