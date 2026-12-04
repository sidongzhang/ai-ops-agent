import test from 'node:test'
import assert from 'node:assert/strict'
import { displayAnswer, incompleteAnswer } from './answerProtocol.js'

test('the observed provider protocol and split-stream payload never appear as an answer', () => {
  const raw = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="query_business_mysql">SELECT 1</｜｜DSML｜｜ invoke>'
  assert.equal(displayAnswer(raw), incompleteAnswer)
  assert.equal(displayAnswer(raw.slice(0, 30), true), '正在整理查询结果…')
  assert.equal(displayAnswer('<|DSML|function_calls>payload'), incompleteAnswer)
})
test('normal Chinese answers, SQL examples and the word DSML remain readable', () => {
  for (const text of ['最近一周共 0 条。', 'DSML 是一种标记。', '```sql\nSELECT COUNT(*) FROM t_trigger\n```', '<calls>ordinary XML</calls>']) {
    assert.equal(displayAnswer(text), text)
  }
})
