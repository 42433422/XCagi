<template>
  <ModelResourcesView :data="data" :loading="loading" :error="error" @refresh="refresh" />
</template>

<script setup>
import { onMounted, onBeforeUnmount, ref } from 'vue'
import ModelResourcesView from './ModelResourcesView.vue'
const props = defineProps({ sdk: { type: Object, required: true } })
const data = ref(null), loading = ref(false), error = ref('')
let generation = 0
async function refresh() {
  const current = ++generation
  data.value = null
  error.value = ''
  loading.value = true
  try {
    const result = await props.sdk.request('/status', { method: 'GET' })
    const body = await result.json()
    if (current !== generation || props.sdk.signal.aborted) return
    if (!result.ok || body.success !== true || body.scope !== 'customer_byok' || !Array.isArray(body.providers)) throw Error('scope')
    // The only customer payload is the scoped self-provider projection.
    data.value = {
      success: true, scope: 'customer_byok', sampled_at: body.sampled_at,
      providers: body.providers,
    }
  } catch {
    if (current === generation && !props.sdk.signal.aborted) error.value = '自有模型状态暂不可用，请通过软件设置核对账号登录和绑定后重试。'
  } finally {
    if (current === generation) loading.value = false
  }
}
onMounted(refresh)
onBeforeUnmount(() => { generation++; data.value = null })
</script>
