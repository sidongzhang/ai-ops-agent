<template>
  <div class="answer-presentation">
    <p v-if="status === 'running'" class="answer-progress" role="status">{{ progressLine }}</p>
    <p v-else-if="notice" class="answer-notice" role="status">{{ notice }}</p>
    <slot v-if="activeDraft" name="draft" :text="activeDraft" />
    <slot />
    <footer v-if="status === 'success' && sourceBadges.length" class="answer-sources" aria-label="信息来源">
      <span class="source-caption">来源</span><span v-for="source in sourceBadges" :key="source.key" class="source-badge">{{ source.label }}</span><time v-if="sourceTime" :title="sourceTime">查询于 {{ sourceTime }}</time>
    </footer>
    <details class="answer-details">
      <summary>查看详情</summary>
      <div class="answer-details__body"><slot name="details" /></div>
    </details>
  </div>
</template>
<script>
import { answerSources } from '../answerSources'
export default {
  props: { toolCalls: { type: Array, default: () => [] }, status: String, progress: String, stream: Object, preparation: Object, validation: Object, unverified: [String, Boolean] },
  computed: {
    sourceBadges() { return answerSources(this.toolCalls) },
    sourceTime() {
      const stamp = Math.max(...this.sourceBadges.map(item => item.timestamp || 0))
      return Number.isFinite(stamp) && stamp > 0 ? new Date(stamp).toLocaleString('zh-CN', { hour12: false }) : ''
    },
    activeDraft() {
      if (this.status === 'success') return ''
      const messages = ((this.stream || {}).messages || []).filter(m => m.text && m.state !== 'failed' && m.state !== 'process')
      return messages.length ? messages[messages.length - 1].text : ''
    },
    limited() { return this.preparation && ['partial', 'unavailable'].includes(this.preparation.state) },
    progressLine() {
      const label = this.progress || '正在处理你的问题…'
      if (/排队|停止|提交/.test(label)) return label
      if (this.activeDraft) return '正在生成回答 · 尚未完成校验'
      if (this.limited) return '部分参考资料未及时返回，继续查询实时数据…'
      return label
    },
    notice() {
      if (this.status === 'cancelled') return this.activeDraft ? '已停止；已生成的草稿尚未完成校验。' : '本次已停止。'
      if (this.status === 'failed' || this.status === 'unknown') return this.activeDraft ? '本次未完成；草稿尚未完成校验，请查看下方状态说明。' : '本次未完成，请查看下方状态说明。'
      const notes = []
      if (this.validation && this.validation.flagged) notes.push(this.validation.reason === 'validation_unavailable' ? '证据校验暂不可用' : '部分结论需要核对证据')
      else if (this.unverified) notes.push('本次回答缺少实时取证，请核实后采信')
      if (this.limited && this.preparation.document_question) notes.push('参考资料不完整，涉及文档的结论可能依据不足')
      return notes.length ? notes.join('；') + '，可在详情中查看。' : ''
    },
  },
}
</script>
<style scoped>
.answer-presentation { min-width: 0; }
.answer-sources { display:flex; flex-wrap:wrap; align-items:center; gap:7px; margin-top:18px; color:var(--text-secondary,#64748b); font-size:11px; }.source-caption { margin-right:2px; }.source-badge { padding:3px 8px; background:var(--body-bg,#f1f5f9); border:1px solid var(--border-color,#e2e8f0); border-radius:5px; }.answer-sources time { font-size:11px; margin-left:4px; }
.answer-progress, .answer-notice { font-size: 12px; line-height: 1.65; margin: 0 0 10px; overflow-wrap: anywhere; }
.answer-progress { color: var(--text-subtle, #707a7b); }
.answer-notice { color: var(--warning-color, #92692a); }
.answer-details { margin-top: 12px; color: var(--text-subtle, #707a7b); font-size: 12px; }
.answer-details > summary { cursor: pointer; width: fit-content; padding: 3px 0; user-select: none; }
.answer-details:not([open]) > .answer-details__body { display: none; }
.answer-details__body { border-left: 1px solid var(--border-color, #dce3e3); margin-top: 10px; padding: 2px 0 4px 14px; overflow-wrap: anywhere; }
</style>
