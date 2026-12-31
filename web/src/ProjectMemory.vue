<script setup>
import { computed, ref, watch } from "vue";
import { api } from "./api.js";

const props = defineProps({
  projects: { type: Array, required: true },
  initialId: Number, listError: String, canSelect: Boolean, busy: Boolean,
});
const emit = defineEmits(["refresh", "select"]);
// 管理界面的选择只用于预览和编辑，只有主动新建会话才会改变首页关联。
const projectId = ref(props.initialId ?? null);
const project = computed(() => props.projects.find(p => p.id === projectId.value));
const name = ref("");
const notes = ref(null);
const editing = ref(null);
const draft = ref("");
const error = ref("");
const saving = ref(false);
const dirty = computed(() => !!editing.value || !!draft.value.trim());
const full = computed(() => notes.value?.length >= 8 && !editing.value);

let readVersion = 0;
async function readNotes() {
  const version = ++readVersion;
  notes.value = null;
  error.value = "";
  if (!projectId.value) return;
  try {
    const rows = await api(`/projects/${projectId.value}/notes`, { signal: AbortSignal.timeout(15000) });
    if (version !== readVersion) return;
    if (Array.isArray(rows)) notes.value = rows;
    else error.value = rows.error;
  } catch {
    if (version === readVersion) error.value = "笔记读取失败，请重试。";
  }
}
watch(projectId, readNotes, { immediate: true });
function edit(note) {
  editing.value = note?.id ?? null;
  draft.value = note?.content ?? "";
  error.value = "";
}
async function save(action, id) {
  if (saving.value) return;
  if (action === "delete" && !confirm("确认删除这条笔记？删除后无法恢复，已有对话中的内容会保留。")) return;
  saving.value = true;
  error.value = "";
  const creating = action === "create";
  const path = creating ? "/projects" : `/projects/${projectId.value}/notes` + (id ? "/" + id : "");
  const method = action === "delete" ? "DELETE" : id ? "PATCH" : "POST";
  const body = creating ? { name: name.value.trim() } : { content: draft.value.trim() };
  try {
    const result = await api(path, { method, body: action === "delete" ? undefined : JSON.stringify(body),
                                     signal: AbortSignal.timeout(15000) });
    if (result.error) { error.value = result.error; return; }
    emit("refresh");
    if (creating) {
      name.value = "";
      projectId.value = result.id;
    } else {
      edit(null);
      await readNotes();
    }
  } catch {
    error.value = "操作结果未确认，请重新读取后核对。";
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <article class="card">
    <h2>项目笔记</h2>
    <p v-if="canSelect">笔记保存在本机，可在多个会话使用。关联项目后，仅以“对话：”或“规划执行：”开头的请求会向 Codex 附带本项目笔记。普通消息和追问不会主动读取笔记，已有对话历史会保留。</p>
    <p v-else>当前实例仅在本地管理项目笔记，不会向模型附带这些笔记。</p>
    <form class="row" @submit.prevent="save('create')">
      <input v-model="name" aria-label="新项目名称" placeholder="新项目名称" maxlength="60" :disabled="saving || dirty">
      <button :disabled="saving || dirty || !name.trim()">新建项目</button>
    </form>
    <div class="row">
      <select v-model="projectId" aria-label="管理的项目" :disabled="saving || dirty">
        <option :value="null">选择项目查看笔记</option>
        <option v-for="p in projects" :key="p.id" :value="p.id">{{ p.name }} · {{ p.count }} 条笔记</option>
      </select>
      <button v-if="canSelect && project" :disabled="busy || saving || dirty || !notes"
              @click="emit('select', projectId)">用此项目新建对话</button>
    </div>
    <p v-if="listError || error" class="form-error" role="alert">
      {{ error || listError }}
      <button class="tiny" :disabled="saving" @click="emit('refresh'); readNotes()">重新读取</button>
    </p>
    <template v-if="notes">
      <form @submit.prevent="save('note', editing)">
        <div class="row spread">
          <label for="note">{{ editing ? "编辑笔记" : "添加笔记" }} · {{ notes.length }}/8 条</label>
          <span class="hint">{{ draft.length }}/800 字</span>
        </div>
        <textarea id="note" v-model="draft" rows="3" maxlength="800" aria-label="项目笔记内容"
                  :placeholder="full ? '已达到上限，可编辑或删除现有笔记。' : '写下项目目标、约定或待确认项。请勿填写凭证。'" :disabled="saving || full"></textarea>
        <div class="row">
          <button class="primary" :disabled="saving || full || !draft.trim()">{{ editing ? "保存修改" : "保存笔记" }}</button>
          <button v-if="dirty" type="button" :disabled="saving" @click="edit(null)">取消编辑</button>
        </div>
      </form>
      <div v-for="note in notes" :key="note.id" class="note">
        <p>{{ note.content }}</p>
        <div class="row">
          <time class="hint">{{ new Date(note.updated_at * 1000).toLocaleString() }}</time>
          <button class="tiny" :disabled="saving || dirty" @click="edit(note)">编辑</button>
          <button class="tiny danger" :disabled="saving || dirty" @click="save('delete', note.id)">删除</button>
        </div>
      </div>
    </template>
    <p v-else-if="projectId && !error" class="meta" role="status">正在读取笔记…</p>
  </article>
</template>

<style scoped>
h2 { margin-top: 0; }
input, select { min-width: 0; flex: 1 1 180px; }
.note { border-top: 1px solid var(--line); }
.note p { white-space: pre-wrap; }
time { margin-right: auto; }
button.danger { color: var(--err); }
</style>
