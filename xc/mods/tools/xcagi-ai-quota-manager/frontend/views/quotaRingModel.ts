/** Public display contract. No account credentials or raw provider responses. */
export interface ProviderQuotaWindow {
  label: string
  unit: string
  remaining: number | null
  used: number | null
  limit: number | null
  verified: boolean
  sampled_at: string | null
  resets_at: string | null
  refresh_window?: string | null
}
const amount = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x) && x >= 0
export function quotaRingModel(window: ProviderQuotaWindow) {
  const valid = window.verified === true && typeof window.sampled_at === 'string' && Number.isFinite(Date.parse(window.sampled_at))
    && typeof window.unit === 'string' && !!window.unit.trim()
    && amount(window.remaining) && amount(window.limit) && window.limit > 0
    && window.remaining <= window.limit
    && (window.used === null || (amount(window.used) && window.used <= window.limit
      && Math.abs(window.used + window.remaining - window.limit) <= 1e-8 * Math.max(1, window.limit)))
  if (!valid || window.remaining === null || window.limit === null) {
    return { percent: null, color: 'var(--admin-text-faint,var(--xc-color-text-secondary))', label: '余额未知' }
  }
  const percent = window.remaining / window.limit * 100
  return {
    percent,
    color: percent <= 10 ? 'var(--admin-danger-text,var(--xc-color-danger))' : percent <= 25 ? 'var(--admin-warning-text,var(--xc-color-warning))' : 'var(--admin-primary,var(--xc-color-primary))',
    label: `剩余 ${new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(Math.floor(percent * 10) / 10)}%`,
  }
}
