#!/usr/bin/env bash
# 评测门禁：默认跑「轻量冒烟」（不依赖 Docker / LLM），传 --full 再加一道真实评测门禁。
#
#   冒烟：数据集 → 自测 → quality-v2 格式/口径 → legacy-v1 模拟规则门禁。
#   通过只说明脚手架可用，不代表诊断质量达标。
#   真实（发布前 / 夜间）：--run --ablation all 门禁（需 Docker + LLM 额度）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PY:-$ROOT/backend/.venv/bin/python}"
cd "$ROOT"

echo "== 1/4 旧版数据集格式校验（参考答案待逐例核实）=="
"$PY" evals/run_eval.py --validate

echo "== 2/4 评测脚手架自测 =="
"$PY" -m pytest evals/ -q

echo "== 3/4 quality-v2 格式/口径校验（无模型、无质量达标线）=="
"$PY" evals/quality.py --out evals/results/quality-v2 --legacy-dataset evals/datasets/seed_cases.jsonl

echo "== 4/4 legacy-v1 dry-run 规则门禁（模拟链路冒烟，非模型质量）=="
"$PY" evals/run_eval.py --dry-run --gate --thresholds evals/thresholds.smoke.json

if [ "${1:-}" = "--full" ]; then
  echo "== 5/5 legacy-v1 真实调用启发式规则门禁（需 Docker + LLM，不等于正确率）=="
  "$PY" evals/run_eval.py --run --ablation all --gate --thresholds evals/thresholds.json
fi

echo "✅ 评测脚手架检查通过（未判定诊断质量达标）"
