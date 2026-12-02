<script setup>
const props = defineProps({ draft: { type: Object, required: true } })
const emit = defineEmits(['update:draft'])
function update(field, value) { emit('update:draft', { ...props.draft, [field]: value }) }
</script>

<template>
  <div class="http-health-fields">
    <p class="hint">HTTP 默认仅 2xx 通过；不跟随重定向。检查通过仅代表此接口，不代表完整业务正常。</p>
    <label>预期 HTTP 状态码（可选）</label>
    <a-input :value="draft.statusCodes" placeholder="留空接受所有2xx；例如 200, 204" @update:value="update('statusCodes', $event)" />
    <div class="json-toggle"><a-switch :checked="draft.jsonEnabled" size="small" @update:checked="update('jsonEnabled', $event)" /> <span>同时检查 JSON 字段</span></div>
    <template v-if="draft.jsonEnabled">
      <label>JSON 字段路径</label>
      <a-input :value="draft.jsonField" placeholder="status 或 components.db.status" @update:value="update('jsonField', $event)" />
      <label>预期值（JSON 格式）</label>
      <a-input :value="draft.jsonValue" placeholder='"UP"（字符串须带双引号）' @update:value="update('jsonValue', $event)" />
      <p class="hint">字符串用双引号；也支持数字、true、false、null。不执行表达式。</p>
    </template>
  </div>
</template>

<style scoped>
.http-health-fields { margin-top: 14px; width: 100%; }
.hint { font-size: 12px; color: var(--text-subtle); line-height: 1.6; margin: 8px 0; }
label { display: block; margin: 10px 0 5px; font-size: 13px; }
.json-toggle { display: flex; align-items: center; gap: 8px; margin-top: 12px; }
</style>
