// Provider call markup is never an answer and is never executable UI content.
const marker = /<\s*(?:[|｜]\s*)+DSML(?:\s*[|｜])+/i
export const incompleteAnswer = '本次查询未完成，模型未生成有效答案。已取得的数据保留在“查看详情”中。'
export function displayAnswer(text, pending = false) {
  const value = String(text || '')
  return marker.test(value) ? (pending ? '正在整理查询结果…' : incompleteAnswer) : value
}
