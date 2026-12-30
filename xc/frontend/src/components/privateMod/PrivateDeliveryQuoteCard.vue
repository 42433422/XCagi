<template>
  <section v-if="versioned" class="private-delivery-quote" aria-label="定制开发报价单">
    <strong>报价 {{ quote.quote_no }} · v{{ quote.revision }}</strong>
    <p>{{ quote.currency }} {{ formattedAmount }} · {{ quote.status === 'accepted' ? '客户已确认' : quote.status === 'sent' ? '待客户确认' : '待重新报价' }}</p>
    <p v-if="quote.valid_until">有效至 {{ quote.valid_until }}</p>
    <p v-if="quote.note">{{ quote.note }}</p>
    <p v-if="quote.customer_decision === 'counter' && quote.counter_amount != null">
      已提出还价 {{ quote.currency }} {{ quote.counter_amount }}，等待新报价。
    </p>
    <div v-if="canDecide" class="private-delivery-quote__actions">
      <button type="button" :disabled="busy" @click="submit('accept')">本人确认这份报价</button>
      <button type="button" :disabled="busy" @click="submit('reject')">不接受报价</button>
      <label>
        期望价格（{{ quote.currency }})
        <input v-model.trim="counterAmount" type="text" inputmode="decimal" placeholder="输入金额" :disabled="busy" />
      </label>
      <button type="button" :disabled="busy || !counterValid" @click="submit('counter')">提出还价</button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'

type Terms = {
  revision?: number
  terms_sha256?: string
  status?: string
  quote_no?: string
  amount?: number
  currency?: string
  valid_until?: string
  note?: string
  customer_decision?: string
  counter_amount?: number
}
type Decision = { revision: number; terms_sha256: string; action: 'accept' | 'counter' | 'reject'; counter_amount?: string }
const props = withDefaults(defineProps<{ quote: Terms; busy?: boolean }>(), { busy: false })
const emit = defineEmits<{ decide: [decision: Decision] }>()
const counterAmount = ref('')
const versioned = computed(() => Number.isInteger(props.quote.revision) && Number(props.quote.revision) > 0)
const canDecide = computed(() => versioned.value && props.quote.status === 'sent' &&
  /^[a-f0-9]{64}$/.test(String(props.quote.terms_sha256 || '')))
const formattedAmount = computed(() => Number.isFinite(props.quote.amount) ? Number(props.quote.amount).toFixed(2) : '待确认')
const counterValid = computed(() => /^\d{1,9}(\.\d{1,2})?$/.test(counterAmount.value) && Number(counterAmount.value) > 0)
watch(() => props.quote.terms_sha256, () => { counterAmount.value = '' })
function submit(action: Decision['action']) {
  if (props.busy || !canDecide.value || (action === 'counter' && !counterValid.value)) return
  // Only a literal customer button click emits a decision. Bind it to the rendered offer.
  emit('decide', { revision: props.quote.revision!, terms_sha256: props.quote.terms_sha256!, action,
    ...(action === 'counter' ? { counter_amount: counterAmount.value } : {}) })
}
</script>
<style scoped>
.private-delivery-quote { border: 1px solid var(--el-border-color, #d5dbe7); border-radius: 10px; padding: 12px; display: grid; gap: 7px; }
.private-delivery-quote p { margin: 0; }
.private-delivery-quote__actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.private-delivery-quote__actions label { display: flex; gap: 6px; align-items: center; }
</style>
