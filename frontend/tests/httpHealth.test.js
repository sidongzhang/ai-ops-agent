import { test } from 'node:test'
import assert from 'node:assert/strict'
import { buildHttpHealthRule, createHttpHealthDraft } from '../src/features/services/httpHealth.js'

test('default is status-only and does not add JSON check', () => {
  assert.deepEqual(buildHttpHealthRule(createHttpHealthDraft()), {})
})
test('configured codes and typed JSON values round-trip including null', () => {
  for (const value of ['UP', true, false, 1, null]) {
    const config = { expected_status_codes: [200, 204], json_check: { field: 'components.db.status', equals: value } }
    assert.deepEqual(buildHttpHealthRule(createHttpHealthDraft(config)), config)
  }
})
test('invalid code, expression and JSON values are rejected', () => {
  assert.throws(() => buildHttpHealthRule({ ...createHttpHealthDraft(), statusCodes: '302' }), /3xx/)
  assert.throws(() => buildHttpHealthRule({ ...createHttpHealthDraft(), jsonEnabled: true, jsonValue: 'UP' }), /JSON/)
  assert.throws(() => buildHttpHealthRule({ ...createHttpHealthDraft(), jsonEnabled: true, jsonField: 'x[0]' }), /字段/)
  assert.throws(() => buildHttpHealthRule({ ...createHttpHealthDraft(), jsonEnabled: true, jsonValue: '{}' }), /对象/)
})
