<script setup>
import { computed } from 'vue'
import { displayMetricValue } from './prometheusMetricNames'

const props = defineProps({ series: { type: Object, required: true } })
const height = 140
const width = 600
const minimum = computed(() => Math.min(...props.series.samples.map(point => point.value)))
const maximum = computed(() => Math.max(...props.series.samples.map(point => point.value)))
const scale = computed(() => {
  const { start, end, step, samples } = props.series
  const span = maximum.value - minimum.value
  const segments = []
  let previous
  for (const point of samples) {
    if (previous === undefined || point.timestamp - previous > step * 1.5) segments.push([])
    segments.at(-1).push({
      x: (point.timestamp - start) / (end - start) * width,
      y: span ? height - (point.value - minimum.value) / span * (height - 12) - 6 : height / 2,
    })
    previous = point.timestamp
  }
  return segments
})
const axisLabels = computed(() => maximum.value === minimum.value
  ? [format(maximum.value)] : [format(maximum.value), format((maximum.value + minimum.value) / 2), format(minimum.value)])
const timeFormat = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
const format = value => displayMetricValue(value, props.series.metric, props.series.unit)
const clock = value => timeFormat.format(value * 1000)
</script>

<template>
  <figure class="trend-figure">
    <div class="trend-grid">
      <div class="trend-axis" :class="{ flat: axisLabels.length === 1 }" aria-hidden="true">
        <span v-for="(label, index) in axisLabels" :key="index">{{ label }}</span>
      </div>
      <div>
        <svg :viewBox="`0 0 ${width} ${height}`" preserveAspectRatio="none" class="trend-plot" role="img"
          :aria-label="`从 ${clock(series.start)} 到 ${clock(series.end)}，最低 ${format(minimum)}，最高 ${format(maximum)}`">
          <path :d="`M0 6H${width} M0 ${height / 2}H${width} M0 ${height - 6}H${width}`" class="trend-guides" />
          <template v-for="(segment, index) in scale" :key="index">
            <circle v-if="segment.length === 1" :cx="segment[0].x" :cy="segment[0].y" r="3" class="trend-dot" />
            <polyline v-else :points="segment.map(({ x, y }) => `${x},${y}`).join(' ')" class="trend-line" />
          </template>
        </svg>
        <div class="trend-time"><span>{{ clock(series.start) }}</span><span>{{ clock(series.end) }}</span></div>
      </div>
    </div>
    <figcaption>Prometheus · {{ series.samples.length }} 个采样点 · 间隔 {{ series.step }} 秒</figcaption>
  </figure>
</template>

<style scoped>
.trend-figure { margin:0; color:var(--text-secondary,#64748b); font-size:12px; }
.trend-grid { display:grid; grid-template-columns:auto minmax(0,1fr); gap:8px; }
.trend-axis { height:140px; display:flex; flex-direction:column; justify-content:space-between; text-align:right; max-width:100px; overflow-wrap:anywhere; }
.trend-axis.flat { justify-content:center; }
.trend-plot { display:block; width:100%; height:140px; overflow:visible; }
.trend-guides { fill:none; stroke:var(--border-color,#e2e8f0); vector-effect:non-scaling-stroke; }
.trend-line { fill:none; stroke:var(--primary-color,#477f9c); stroke-width:2; stroke-linejoin:round; vector-effect:non-scaling-stroke; }
.trend-dot { fill:var(--primary-color,#477f9c); }
.trend-time { display:flex; justify-content:space-between; flex-wrap:wrap; gap:4px; margin-top:6px; }
figcaption { margin-top:8px; }
</style>
