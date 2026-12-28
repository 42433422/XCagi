import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { ref } from 'vue'

const brandRef = ref('修茈科技')
const isAdminRef = ref(false)

vi.mock('@/stores/accountProfile', () => ({
  useAccountProfileStore: () => ({ displayBrand: brandRef, isAdminAccount: isAdminRef }),
}))

import { useSidebarBrand } from './useSidebarBrand'

describe('useSidebarBrand', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    brandRef.value = '修茈科技'
    isAdminRef.value = false
  })

  it('shows 「公司名 · 小C」 with industry name subtitle instead of 通用助手', () => {
    const { sidebarBrandTitle, sidebarBrandSubtitle } = useSidebarBrand()
    expect(sidebarBrandTitle.value).toBe('修茈科技 · 小C')
    expect(sidebarBrandSubtitle.value).not.toContain('修茈科技')
    expect(sidebarBrandSubtitle.value).not.toBe('通用助手')
  })

  it('falls back to 小C when company brand is empty', () => {
    brandRef.value = ''
    const { sidebarBrandTitle } = useSidebarBrand()
    expect(sidebarBrandTitle.value).toBe('小C')
  })
})
