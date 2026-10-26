<template>
  <div v-if="preparation && preparation.state !== 'skipped'" class="reference-preparation">
    <p v-if="limited && (status === 'running' || preparation.document_question)" class="reference-preparation__notice" role="status">{{ status === 'running' ? '部分参考资料未及时返回，继续查询实时数据。' : '参考资料不完整；涉及文档内容的结论可能依据不足，请结合下方来源核实。' }}</p>
    <details>
      <summary>参考资料 · {{ stateLabel }}</summary>
      <div class="reference-preparation__details">
        <p>已取得 {{ preparation.sources }} 项资料<span v-if="preparation.duration_ms != null"> · 准备 {{ (preparation.duration_ms / 1000).toFixed(2) }} 秒</span><span v-if="preparation.limit_ms"> · 等待上限 {{ preparation.limit_ms / 1000 }} 秒</span></p>
        <p v-if="preparation.reasons && preparation.reasons.length">{{ preparation.reasons.map(reasonLabel).join('；') }}</p>
        <p v-if="limited">使用截止前取得的资料继续；迟到结果不加入本次回答。资料缺失不代表实时工具检查失败。</p>
        <p v-for="phase in preparation.phases || []" :key="phase.name">{{ phaseLabel(phase.name) }}：{{ phase.status === 'complete' ? '已结束' : phase.status === 'running' ? '结束状态未确认' : '未完成' }}<span v-if="phase.duration_ms != null"> · {{ (phase.duration_ms / 1000).toFixed(2) }} 秒</span></p>
      </div>
    </details>
  </div>
</template>
<script>
export default {
  props: { preparation: { type: Object, default: null }, status: { type: String, default: '' } },
  computed: {
    limited() { return this.preparation && ['partial', 'unavailable'].includes(this.preparation.state) },
    stateLabel() { return ({ complete: '已准备', empty: '无匹配资料', partial: '部分可用', unavailable: '暂不可用' })[this.preparation.state] || '准备中' },
  },
  methods: {
    phaseLabel(value) { return ({ keyword: '关键词检索', vector: '语义检索', memories: '历史经验', rerank: '资料重排' })[value] || value },
    reasonLabel(value) {
      if (value === 'capacity_exhausted') return '资料查询满载，未排队等待'
      if (value === 'deadline_exceeded') return '已到资料准备等待上限'
      if (value === 'cancelled') return '资料准备已停止等待'
      return this.phaseLabel(value.split('_')[0]) + '未及时取得完整结果'
    },
  },
}
</script>
<style scoped>
.reference-preparation { font-size: 12px; color: inherit; margin: 8px 0; opacity: .85; }
.reference-preparation summary { cursor: pointer; }
.reference-preparation__details { padding: 4px 10px; border-left: 2px solid currentColor; margin-top: 8px; }
.reference-preparation__details p { margin: 4px 0; line-height: 1.6; }
.reference-preparation__notice { line-height: 1.6; }
</style>
