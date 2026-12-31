<script setup>
import { computed } from "vue";

const props = defineProps({ report: { type: Object, required: true } });
const evidence = computed(() => props.report.evidence_json || {});
const assessed = computed(() => Object.keys(props.report.dimensions_json || {}).length > 0);

// 旧报告可能包含模型填写的网址和提交号。只有限定域名且绑定完整提交的快照可跳转。
function commitUrl(source) {
  if (/^https:\/\/github\.com\/[\w-]+\/(?!\.{1,2}$)[\w.-]+$/.test(source.url) && /^[a-f0-9]{40}$/.test(source.commit)) {
    return source.url + "/tree/" + source.commit;
  }
}
</script>

<template>
  <article class="evaluation">
    <p>{{ report.reason }}</p>
    <template v-if="Array.isArray(evidence.sources)">
      <h3>仓库快照</h3>
      <p v-if="!evidence.sources.length">没有可核验的主仓快照。</p>
      <div v-for="(s, i) in evidence.sources" :key="s.url" class="source">
        <strong>{{ i === 0 ? "主仓" : "对照仓" }} · {{ s.url.replace("https://github.com/", "") }}</strong>
        <a v-if="commitUrl(s)" :href="commitUrl(s)" target="_blank" rel="noreferrer" :title="s.commit">{{ s.commit.slice(0, 10) }} ↗</a>
        <div>{{ s.languages || "语言未知" }} · 测试相关文件 {{ s.test_files }} 个，未运行测试</div>
        <div>许可文件　{{ s.license_files.join("、") || "未发现" }}</div>
        <div>依赖清单　{{ s.manifests.join("、") || "未发现" }}</div>
      </div>
      <p v-if="evidence.scorecard">OpenSSF Scorecard 评分 {{ evidence.scorecard.score }} / 10（独立来源，可能对应其他版本）</p>
      <p v-else-if="evidence.sources.length" class="hint">未取得 OpenSSF Scorecard 评分，无法据此判断质量。</p>
      <p v-for="url in evidence.missing" :key="url">未采集到快照 · {{ url }}</p>
    </template>
    <details v-else>
      <summary>历史记录缺少快照，未重新核验</summary>
      <pre class="result">{{ JSON.stringify(evidence.verified || [], null, 2) }}</pre>
    </details>
    <details v-if="assessed">
      <summary>模型判断 · 自评置信度 {{ Math.round(report.confidence * 100) }}%</summary>
      <dl>
        <template v-for="(value, key) in report.dimensions_json" :key="key">
          <dt>{{ key }}</dt>
          <dd>{{ value }}</dd>
        </template>
      </dl>
      <p v-for="(item, i) in evidence.inferred" :key="i">未经核实 · {{ item }}</p>
    </details>
  </article>
</template>

<style scoped>
.evaluation { border-top: 1px solid var(--line); line-height: 1.65; font-size: 14px; }
h3 { font-size: 14px; margin-bottom: 6px; }
.source { background: var(--bg); border-radius: 8px; margin: 6px 0; padding: 10px 12px; }
a { color: var(--accent); margin-left: 8px; white-space: nowrap; }
summary { cursor: pointer; font-weight: 600; margin-top: 12px; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; }
dt { font-weight: 600; }
dd { margin: 0; }
</style>
