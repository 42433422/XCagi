import { createApp, h } from 'vue'
import { createPinia } from 'pinia'
import { RouterView, createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import '../style.css'

const pinia = createPinia()
const router = createRouter({
  history: createWebHistory('/market/'),
  routes: [
    { path: '/account-plans', name: 'account-plans', component: () => import('../views/public/AccountLicensePlansView.vue') },
    { path: '/plans', name: 'plans', component: () => import('../views/public/PaymentPlansView.vue') },
    { path: '/login', name: 'login', component: () => import('../views/public/LoginView.vue') },
    { path: '/login-email', name: 'login-email', component: () => import('../views/public/LoginByEmailView.vue') },
    { path: '/register', name: 'register', component: () => import('../views/public/RegisterView.vue') },
    { path: '/forgot-password', name: 'forgot-password', component: () => import('../views/public/ForgotPasswordView.vue') },
    { path: '/checkout/:orderId', name: 'checkout', component: () => import('../views/PaymentCheckoutView.vue'), meta: { auth: true } },
    { path: '/orders', name: 'orders', component: () => import('../views/OrderListView.vue'), meta: { auth: true } },
    { path: '/order/:orderId', name: 'order-detail', component: () => import('../views/OrderDetailView.vue'), meta: { auth: true } },
    { path: '/wallet', component: () => import('../views/WalletLayoutView.vue'), meta: { auth: true }, children: [
      { path: '', name: 'wallet', component: () => import('../views/WalletView.vue') },
      { path: 'purchased', name: 'wallet-purchased', component: () => import('../views/MyStoreView.vue') },
      { path: 'earnings', name: 'wallet-earnings', component: () => import('../views/WalletEarningsView.vue') },
    ] },
    { path: '/refunds', name: 'refunds', component: () => import('../views/RefundApplyView.vue'), meta: { auth: true } },
    { path: '/recharge', name: 'recharge', component: () => import('../views/WalletRechargeView.vue'), meta: { auth: true } },
    { path: '/analytics', name: 'analytics', component: () => import('../views/AnalyticsView.vue'), meta: { auth: true } },
    { path: '/account', name: 'account', component: () => import('../views/AccountSettingsView.vue'), meta: { auth: true } },
    { path: '/deliveries', name: 'customer-deliveries', component: () => import('../views/CustomerDeliveriesView.vue'), meta: { auth: true } },
    // Original login default, but never mount the former market shell.
    { path: '/workbench/home', name: 'workbench-home', redirect: { name: 'account-plans' } },
  ],
})
router.beforeEach(async to => {
  if (!to.meta.auth) return true
  const auth = useAuthStore(pinia)
  if (!auth.hasToken() || !await auth.refreshSession()) return { name: 'login', query: { redirect: to.fullPath } }
  return true
})
const app = createApp({ render: () => h(RouterView) })
app.use(pinia)
app.use(router)
void router.isReady().then(() => app.mount('#app'))
