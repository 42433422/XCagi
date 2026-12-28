<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError } from '@/api'
import { authApi } from '@/api/auth'
import ConnectionRecovery from '@/components/login/ConnectionRecovery.vue'
import { markEnterpriseSessionValid } from '@/utils/authSessionCache'
import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import { fetchProductSku } from '@/utils/productSku'
import { marketRegisterUrl } from '@/constants/loginBranding'

const route = useRoute()
const router = useRouter()
const admin = isAdminConsoleSpa()
const productSku = ref<string | null>(null)

const email = ref('')
const code = ref('')
const password = ref('')
const confirmPassword = ref('')
const loading = ref(false)
const sending = ref(false)
const cooldown = ref(0)
const errorMessage = ref('')
const infoMessage = ref('')
const registered = ref(false)
const desktopAccess = ref(false)
const purchaseUrl = ref('')
const registeredAccount = ref('')
let tick: ReturnType<typeof setInterval> | null = null

const loginBackRoute = computed(() => ({ name: 'login' as const, query: route.query }))
const emailValid = computed(() => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.value.trim()))
const passwordMismatch = computed(() => confirmPassword.value.length > 0 && password.value !== confirmPassword.value)
const canSubmit = computed(() =>
  emailValid.value && code.value.trim().length >= 4 && password.value.length >= 6 && password.value === confirmPassword.value
)
const redirectTarget = computed(() => {
  const target = String(route.query.redirect || '/')
  return target.startsWith('/') && !target.startsWith('//') ? target : '/'
})

onMounted(async () => {
  if (admin) {
    void router.replace({ name: 'login', query: route.query })
    return
  }
  productSku.value = await fetchProductSku()
})

onBeforeUnmount(() => {
  if (tick) clearInterval(tick)
})

function shortDigest(text: string): string {
  let h = 5381
  for (let i = 0; i < text.length; i += 1) h = ((h << 5) + h) ^ text.charCodeAt(i)
  return (h >>> 0).toString(16).padStart(8, '0')
}

function loginNameForEmail(rawEmail: string): string {
  const em = rawEmail.trim().toLowerCase()
  if (em.length <= 64) return em
  const local = em.split('@')[0].replace(/[^a-z0-9_.-]/g, '') || 'xc'
  return `${local.slice(0, 48)}_${shortDigest(em)}`.slice(0, 64)
}

function extractError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    const d = error.data && typeof error.data === 'object' ? (error.data as Record<string, unknown>) : {}
    const errObj = d.error && typeof d.error === 'object' ? (d.error as Record<string, unknown>) : {}
    return (
      (typeof d.message === 'string' && d.message) ||
      (typeof errObj.message === 'string' && errObj.message) ||
      error.message ||
      fallback
    )
  }
  return (error instanceof Error && error.message) || fallback
}

function startCooldown(sec: number) {
  cooldown.value = sec
  if (tick) clearInterval(tick)
  tick = setInterval(() => {
    cooldown.value -= 1
    if (cooldown.value <= 0 && tick) {
      clearInterval(tick)
      tick = null
    }
  }, 1000)
}

async function sendCode() {
  if (!productSku.value || productSku.value === 'personal' || sending.value || loading.value || cooldown.value > 0) return
  if (!emailValid.value) {
    errorMessage.value = '请先填写有效的邮箱地址'
    return
  }
  sending.value = true
  errorMessage.value = ''
  infoMessage.value = ''
  try {
    const res = await authApi.sendRegisterCode(email.value.trim().toLowerCase())
    const raw = res as unknown as Record<string, unknown>
    infoMessage.value = (typeof raw.message === 'string' && raw.message) || '验证码已发送，请查收邮件（含垃圾邮件箱）'
    startCooldown(60)
  } catch (error: unknown) {
    errorMessage.value = extractError(error, '验证码发送失败，请稍后重试')
  } finally {
    sending.value = false
  }
}

async function submitRegister() {
  if (!productSku.value || productSku.value === 'personal' || loading.value) return
  if (!emailValid.value) {
    errorMessage.value = '请填写有效的邮箱地址'
    return
  }
  if (code.value.trim().length < 4) {
    errorMessage.value = '请填写邮箱收到的验证码'
    return
  }
  if (password.value.length < 6) {
    errorMessage.value = '密码至少需要 6 位'
    return
  }
  if (password.value !== confirmPassword.value) {
    errorMessage.value = '两次输入的密码不一致'
    return
  }
  loading.value = true
  errorMessage.value = ''
  infoMessage.value = ''
  const em = email.value.trim().toLowerCase()
  const account = loginNameForEmail(em)
  try {
    const raw = await authApi.register({
      username: account,
      password: password.value,
      email: em,
      verification_code: code.value.trim(),
    })
    if (raw?.success !== true) {
      errorMessage.value = (typeof raw?.message === 'string' && raw.message) || '注册失败，请稍后重试'
      return
    }
    registeredAccount.value = String((raw.user as { username?: string } | undefined)?.username || account)
    desktopAccess.value = raw.desktop_access !== false
    purchaseUrl.value = typeof raw.purchase_url === 'string' ? raw.purchase_url : ''
    registered.value = true
    if (desktopAccess.value) {
      markEnterpriseSessionValid()
      await router.replace(redirectTarget.value)
    }
  } catch (error: unknown) {
    errorMessage.value = extractError(error, '注册失败，请检查网络后重试')
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main v-if="!admin" class="login-view">
    <section class="login-panel" aria-labelledby="register-title">
      <router-link class="login-register-corner" :to="loginBackRoute">返回登录</router-link>
      <h1 id="register-title" class="login-heading">邮箱注册</h1>

      <p v-if="productSku === null" class="page-hint" role="status">正在确认当前产品版本…</p>
      <template v-else-if="productSku === 'personal'">
        <p class="page-hint">个人账号请在 XCAGI 市场注册。本地账号仍需使用本部署已开通的登录方式。</p>
        <a class="login-submit purchase-link" :href="marketRegisterUrl()" target="_blank" rel="noopener noreferrer">前往市场注册</a>
      </template>
      <template v-else-if="!registered">
        <p class="page-hint">验证邮箱后即可创建 XCAGI 账号。请检查收件箱和垃圾邮件，验证码 5 分钟内有效。</p>
        <form class="login-form" novalidate @submit.prevent="submitRegister">
          <div class="login-field-line code-row">
            <input v-model="email" type="email" name="email" aria-label="邮箱" autocomplete="email" placeholder="邮箱地址" :disabled="loading" autofocus />
            <button type="button" class="btn-resend" :disabled="loading || sending || cooldown > 0 || !email.trim()" @click="sendCode">
              {{ sending ? '发送中…' : cooldown > 0 ? `${cooldown}s` : code ? '重新获取' : '获取验证码' }}
            </button>
          </div>
          <div class="login-field-line">
            <input v-model="code" type="text" inputmode="numeric" maxlength="8" aria-label="邮箱验证码" autocomplete="one-time-code" placeholder="邮箱验证码" :disabled="loading" />
          </div>
          <div class="login-field-line">
            <input v-model="password" type="password" name="new-password" aria-label="密码" autocomplete="new-password" placeholder="密码（至少 6 位）" :disabled="loading" />
          </div>
          <div class="login-field-line">
            <input v-model="confirmPassword" type="password" name="confirm-password" aria-label="确认密码" autocomplete="new-password" placeholder="确认密码" :disabled="loading" />
          </div>

          <p v-if="passwordMismatch" class="login-error" role="alert">两次输入的密码不一致</p>
          <p v-if="errorMessage" class="login-error" role="alert" data-testid="register-error">{{ errorMessage }}</p>
          <p v-if="infoMessage" class="login-success" role="status">{{ infoMessage }}</p>

          <button class="login-submit" type="submit" :disabled="loading || !canSubmit" data-testid="register-submit">
            <span>{{ loading ? '注册中…' : '注册并登录' }}</span>
            <i class="fa fa-long-arrow-right" aria-hidden="true"></i>
          </button>
        </form>

        <p class="page-notice">
          注册即表示你已阅读并同意
          <router-link :to="{ name: 'login-legal', params: { document: 'service-agreement' }, query: route.query }">《服务协议》</router-link>
          和
          <router-link :to="{ name: 'login-legal', params: { document: 'privacy-policy' }, query: route.query }">《隐私政策》</router-link>。
        </p>

        <ConnectionRecovery v-if="errorMessage" code="AUTH_REGISTER" />
      </template>

      <template v-else>
        <p class="login-success register-done" role="status">账号已注册成功</p>
        <div class="account-summary">
          <p>登录账号：<strong>{{ registeredAccount }}</strong></p>
          <p class="page-hint">请牢记刚才设置的密码，后续用该账号和密码登录。</p>
        </div>
        <template v-if="!desktopAccess">
          <p class="page-hint">当前账号尚未开通套餐或方案，完成购买或领取企业方案后即可登录使用桌面端。</p>
          <a v-if="purchaseUrl" class="login-submit purchase-link" :href="purchaseUrl" target="_blank" rel="noopener noreferrer">前往购买 / 领取方案</a>
        </template>
        <router-link class="login-submit purchase-link" :to="{ name: 'login', query: { ...route.query, username: registeredAccount } }">前往登录</router-link>
      </template>
    </section>
  </main>
</template>

<style scoped>
.login-view {
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 40px 16px;
  background: #f3f4f7;
}

.login-panel {
  position: relative;
  width: min(460px, 100%);
  padding: 48px 40px 32px;
  background: #fff;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
}

.login-register-corner {
  position: absolute;
  top: 14px;
  right: 16px;
  font-size: 13px;
  color: #0052d9;
  text-decoration: none;
}

.login-heading {
  margin: 0 0 12px;
  padding-bottom: 14px;
  border-bottom: 1px solid #e6e9ef;
  font-size: 16px;
  font-weight: 500;
  color: #0052d9;
  text-align: center;
}

.page-hint {
  margin: 0 0 24px;
  font-size: 12px;
  line-height: 1.6;
  color: #888;
  text-align: center;
}

.login-form {
  display: flex;
  flex-direction: column;
}

.login-field-line {
  border-bottom: 1px solid #dcdfe6;
  margin-bottom: 12px;
}

.login-field-line input {
  width: 100%;
  height: 48px;
  border: 0;
  outline: none;
  font-size: 14px;
  background: transparent;
}

.code-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.code-row input {
  flex: 1;
  min-width: 0;
}

.btn-resend {
  flex: none;
  border: 0;
  background: transparent;
  color: #0052d9;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
}

.btn-resend:disabled {
  color: #999;
  cursor: not-allowed;
}

.login-error {
  margin: 8px 0 0;
  font-size: 13px;
  color: #c0392b;
  line-height: 1.5;
}

.login-success {
  margin: 8px 0 0;
  font-size: 13px;
  color: #16794c;
  line-height: 1.5;
}

.login-submit {
  margin-top: 28px;
  width: 100%;
  height: 44px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 18px;
  border: 0;
  background: #0052d9;
  color: #fff;
  font-size: 16px;
  cursor: pointer;
  text-decoration: none;
  box-sizing: border-box;
}

.login-submit:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.page-notice {
  margin: 18px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: #888;
}

.page-notice a {
  color: #0052d9;
}

.register-done {
  text-align: center;
  font-size: 16px;
}

.account-summary {
  margin: 20px 0;
  text-align: center;
}
</style>
