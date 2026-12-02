export function createHttpHealthDraft(config = {}) {
  return {
    statusCodes: (config.expected_status_codes || []).join(', '),
    jsonEnabled: config.json_check != null,
    jsonField: config.json_check?.field || 'status',
    jsonValue: JSON.stringify(config.json_check ? config.json_check.equals : 'UP'),
  }
}

export function buildHttpHealthRule(draft = createHttpHealthDraft()) {
  const rule = {}
  if (draft.statusCodes.trim()) {
    const values = draft.statusCodes.split(/[,，\s]+/).filter(Boolean)
    if (!values.length || values.some((v) => !/^\d{3}$/.test(v) || Number(v) < 200 || Number(v) > 599 || /^3/.test(v))) {
      throw new Error('预期状态码须为200～599的整数，禁止3xx重定向；多个值用逗号分隔')
    }
    rule.expected_status_codes = [...new Set(values.map(Number))]
  }
  if (draft.jsonEnabled) {
    let value
    try { value = JSON.parse(draft.jsonValue) } catch { throw new Error('预期值请用JSON格式填写，例如 "UP"、true、1 或 null') }
    if (value !== null && typeof value === 'object') throw new Error('JSON预期值不能为对象或数组')
    if (typeof value === 'number' && !Number.isFinite(value)) throw new Error('JSON预期值须为有限数字')
    if (!/^[A-Za-z_][\w-]*(\.[A-Za-z_][\w-]*)*$/.test(draft.jsonField.trim())) throw new Error('请填写JSON对象字段路径，例如 status 或 components.db.status')
    rule.json_check = { field: draft.jsonField.trim(), equals: value }
  }
  return rule
}
