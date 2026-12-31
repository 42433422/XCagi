<template>
  <section class="admin-card ai-resource-panel" aria-label="AI资源与额度管理">
    <div class="card-header">
      <h3>AI资源与额度管理</h3>
      <button class="btn btn-secondary btn-sm" type="button" :disabled="loading" @click="$emit('refresh')">{{ loading ? '刷新中…' : '刷新采样' }}</button>
    </div>
    <p class="muted">{{ data?.scope === "platform_admin" ? "管理端独享 · 本地记录与供应商额度分别计算" : "仅当前账号自己绑定的模型" }}，不自动购买或切换模型。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="data">
      <dl v-if="data.scope === 'platform_admin' && data.ledger && data.task_budget" class="card-info">
        <dt>本地记录 Token（最近最多500条账本记录）</dt><dd>{{ fmt(data.ledger.total_tokens) }}</dd>
        <dt>输入 / 输出 Token</dt><dd>{{ fmt(data.ledger.prompt_tokens) }} / {{ fmt(data.ledger.completion_tokens) }}</dd>
        <dt>采样时间</dt><dd>{{ dateLabel(data.sampled_at) }}</dd>
        <dt>当前任务剩余成本预算</dt><dd>{{ fmt(data.task_budget.remaining_cost_units) }}<span v-if="data.task_budget.remaining_cost_units !== null"> Cost Units</span></dd>
      </dl>
      <p v-else>自有账号元数据采样：{{ dateLabel(data.sampled_at) }}</p>
      <p v-if="!data.providers.length">暂无已确认的自有模型账号绑定，请使用软件现有模型账户设置完成绑定后刷新。</p>
      <div class="resource-grid">
        <article v-for="provider in data.providers" :key="provider.provider" class="resource-card">
          <h4>{{ provider.provider }}</h4>
          <p class="muted">本地样本 Token：{{ fmt(provider.sample_tokens) }}；不是供应商余额。</p>
          <div v-if="!provider.quota_windows?.length" class="quota-ring-row">
            <div class="quota-ring unknown" aria-label="余额未知">未知</div>
            <p>{{ provider.quota_status === 'stale' ? '额度采样已过期，请刷新。' : '暂无可信的供应商额度窗口。' }} 刷新时间、余额和预计工作时长均未知。</p>
          </div>
          <div v-for="(window, index) in provider.quota_windows" :key="index" class="quota-ring-row">
            <svg viewBox="0 0 100 100" class="quota-ring-svg" role="img" :aria-label="quotaRingModel(window).label">
              <circle cx="50" cy="50" r="41" fill="none" stroke="var(--admin-border,var(--xc-color-border))" stroke-width="8" :stroke-dasharray="quotaRingModel(window).percent === null ? '4 4' : undefined" />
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
import { quotaRingModel, type ProviderQuotaWindow } from './quotaRingModel'
type NumberValue = number | null
type Resources = {
  success: boolean; scope: 'platform_admin' | 'customer_byok'; sampled_at: string | null
  ledger?: { total_tokens: NumberValue; prompt_tokens: NumberValue; completion_tokens: NumberValue }
  task_budget?: { remaining_cost_units: NumberValue }
  providers: { provider: string; sample_tokens: NumberValue; quota_status?: string; quota_windows: ProviderQuotaWindow[]; estimated_work_seconds: NumberValue }[]
}
defineProps<{ data: Resources | null; loading: boolean; error: string }>()
defineEmits<{ refresh: [] }>()
const fmt = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0 ? new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(v) : '未知'
const dateLabel = (v: unknown) => typeof v === 'string' && Number.isFinite(Date.parse(v)) ? new Date(v).toLocaleString('zh-CN') : '未知'
</script>
