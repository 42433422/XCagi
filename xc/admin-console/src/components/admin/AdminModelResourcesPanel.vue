<template>
  <ModelResourcesView :data="data" :loading="loading" :error="error" @refresh="refresh" />
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import api from '@/api/core'
import ModelResourcesView from '../../../../mods/tools/xcagi-ai-quota-manager/frontend/views/ModelResourcesView.vue'
import '../../../../mods/tools/xcagi-ai-quota-manager/frontend/views/model-resources.css'
import type { ProviderQuotaWindow } from '../../utils/quotaRingModel'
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
