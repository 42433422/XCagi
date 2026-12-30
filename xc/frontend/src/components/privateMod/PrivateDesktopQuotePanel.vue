<template>
  <div v-if="quote?.revision">
    <PrivateDeliveryQuoteCard :quote="quote" :busy="busy || disabled" @decide="decide" />
    <p v-if="error" role="alert">{{ error }}</p>
    <a v-if="quote.status === 'accepted' && ticket.custom_delivery?.crm?.payment?.status !== 'paid'"
       :href="marketDeliveryUrl" target="_blank" rel="noopener noreferrer">前往市场「我的交付」完成付款</a>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { apiFetch } from '@/utils/apiBase'
import { useAccountProfileStore } from '@/stores/accountProfile'
import PrivateDeliveryQuoteCard from './PrivateDeliveryQuoteCard.vue'
import type { CustomerDeliveryTicket } from '@/maker/api/delivery'

type Decision = { revision: number; terms_sha256: string; action: 'accept' | 'counter' | 'reject'; counter_amount?: string }
const props = withDefaults(defineProps<{ ticket: CustomerDeliveryTicket; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ changed: [] }>()
const account = useAccountProfileStore()
const busy = ref(false)
const error = ref('')
let generation = 0
const quote = computed(() => props.ticket.custom_delivery?.crm?.quote)
const marketDeliveryUrl = String(import.meta.env.VITE_MODSTORE_WEB_URL || 'https://xiu-ci.com/market/').replace(/\/$/, '') + '/deliveries'
watch(() => [account.tenantId, account.marketUserId, account.localUserId, account.impersonatingMarketUserId, props.ticket.id], () => { generation++; busy.value = false; error.value = '' })
onBeforeUnmount(() => { generation++ })
async function decide(decision: Decision) {
  if (busy.value || props.disabled || account.marketUserId == null || account.impersonatingMarketUserId) return
  const origin = generation
  busy.value = true
  error.value = ''
  try {
    const response = await apiFetch(`/api/mod-store/private-delivery/requests/${props.ticket.id}/quote-decision`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(decision), timeoutMs: 60_000,
    })
    const result = await response.json().catch(() => ({}))
    if (origin !== generation) return
    if (!response.ok || result?.success !== true) {
      throw new Error(result?.detail || result?.message || '报价决定待核对，请刷新原工单')
    }
    emit('changed')
  } catch (cause) {
    if (origin === generation) {
      error.value = cause instanceof Error ? cause.message : '报价决定待核对'
      emit('changed')
    }
  } finally {
    if (origin === generation) busy.value = false
  }
}
</script>
