<template>
  <section class="admin-card ai-resource-panel" aria-label="AI资源与额度管理">
    <div class="card-header">
      <h3>AI资源与额度管理</h3>
      <button class="btn btn-secondary btn-sm" type="button" :disabled="loading" @click="refresh">{{ loading ? '刷新中…' : '刷新采样' }}</button>
    </div>
    <p class="muted">管理端独享 · 本地记录与供应商额度分别计算，不自动购买或切换模型。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="data">
      <dl class="card-info">
        <dt>本地记录 Token（最近最多500条账本记录）</dt><dd>{{ fmt(data.ledger.total_tokens) }}</dd>
        <dt>输入 / 输出 Token</dt><dd>{{ fmt(data.ledger.prompt_tokens) }} / {{ fmt(data.ledger.completion_tokens) }}</dd>
        <dt>采样时间</dt><dd>{{ dateLabel(data.sampled_at) }}</dd>
        <dt>当前任务剩余成本预算</dt><dd>{{ fmt(data.task_budget.remaining_cost_units) }}<span v-if="data.task_budget.remaining_cost_units !== null"> Cost Units</span></dd>
      </dl>
      <div class="resource-grid">
        <article v-for="provider in data.providers" :key="provider.provider" class="resource-card">
          <h4>{{ provider.provider }}</h4>
          <p class="muted">本地样本 Token：{{ fmt(provider.sample_tokens) }}；不是供应商余额。</p>
          <div v-if="!provider.quota_windows?.length" class="quota-ring-row">
            <div class="quota-ring unknown" aria-label="余额未知">未知</div>
            <p>暂无可信的供应商额度窗口。刷新时间、余额和预计工作时长均未知。</p>
          </div>
          <div v-for="(window, index) in provider.quota_windows" :key="index" class="quota-ring-row">
            <svg viewBox="0 0 100 100" class="quota-ring-svg" role="img" :aria-label="quotaRingModel(window).label">
              <circle cx="50" cy="50" r="41" fill="none" stroke="var(--admin-border)" stroke-width="8" :stroke-dasharray="quotaRingModel(window).percent === null ? '4 4' : undefined" />
              <circle v-if="quotaRingModel(window).percent !== null && (quotaRingModel(window).percent ?? 0) > 0" cx="50" cy="50" r="41" fill="none" stroke-width="8" :stroke="quotaRingModel(window).color" pathLength="100" :stroke-dasharray="`${quotaRingModel(window).percent} 100`" transform="rotate(-90 50 50)" />
              <text x="50" y="54" text-anchor="middle" font-size="11" fill="currentColor">{{ quotaRingModel(window).label }}</text>
            </svg>
            <div>
              <strong>{{ window.label }}</strong>
              <template v-if="quotaRingModel(window).percent !== null">
                <p>剩余 {{ fmt(window.remaining) }} {{ window.unit }} · 已用 {{ fmt(window.used) }} / 总量 {{ fmt(window.limit) }}</p>
                <p>刷新窗口：{{ window.refresh_window || '未知' }}；下次重置：{{ dateLabel(window.resets_at) }}</p>
              </template>
              <p v-else>额度或分母未核实。</p>
              <p>供应商采样时间：{{ dateLabel(window.sampled_at) }}</p>
            </div>
          </div>
          <p>预计可工作：{{ provider.estimated_work_seconds == null ? '未知' : fmt(provider.estimated_work_seconds / 3600) + ' 小时' }}</p>
        </article>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import api from '@/api/core'
import { quotaRingModel, type ProviderQuotaWindow } from '../../utils/quotaRingModel'
type NumberValue = number | null
type Resources = {
  success: boolean; scope: 'platform_admin'; sampled_at: string
  ledger: { total_tokens: NumberValue; prompt_tokens: NumberValue; completion_tokens: NumberValue }
  task_budget: { remaining_cost_units: NumberValue }
  providers: { provider: string; sample_tokens: NumberValue; quota_windows: ProviderQuotaWindow[]; estimated_work_seconds: NumberValue }[]
}
const data = ref<Resources | null>(null)
const error = ref('')
const loading = ref(false)
const fmt = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0 ? new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(v) : '未知'
const dateLabel = (v: unknown) => typeof v === 'string' && Number.isFinite(Date.parse(v)) ? new Date(v).toLocaleString('zh-CN') : '未知'
async function refresh() {
  loading.value = true
  data.value = null
  error.value = ''
  try {
    const raw = await api.get('/api/xcmax/admin/model-resources') as unknown as Resources
    if (raw?.success !== true || raw.scope !== 'platform_admin' || !Array.isArray(raw.providers)) throw new Error('无法确认管理端资源视图')
    data.value = raw
  } catch {
    error.value = '无法读取管理端模型资源，请确认管理员登录后重试。'
  } finally {
    loading.value = false
  }
}
onMounted(refresh)
</script>

<style scoped>
.resource-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr)); gap:12px; }
.resource-card { border:var(--admin-hairline) solid var(--admin-border); border-radius:var(--admin-radius-sm); padding:12px; min-width:0; background:var(--admin-surface-soft); }
.quota-ring-row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
.quota-ring-row p { margin:4px 0; overflow-wrap:anywhere; }
.quota-ring-svg, .quota-ring { width:100px; height:100px; flex:none; }
.quota-ring.unknown { border:6px dashed var(--admin-border-strong); border-radius:50%; display:grid; place-items:center; box-sizing:border-box; color:var(--admin-muted); }
</style>
