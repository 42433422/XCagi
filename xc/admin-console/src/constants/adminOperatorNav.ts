/**
 * 平台管理员 · XCAGI 服务器后台（与太阳鸟企业 ERP 壳分离）
 */

import catalog from '../../../config/core_navigation.json'
import type { CoreMenuCatalogItem } from '@/constants/coreMenuCatalog'

function menuItem(key: string): CoreMenuCatalogItem {
  const { name, iconClass } = catalog.admin_pages.find(row => row.key === key)!
  return { key, name, iconClass }
}

/** 运维顶栏（侧栏置顶，与 6/4 会话一致） */
export const ADMIN_OPERATOR_MENU_ITEMS: CoreMenuCatalogItem[] =
  ['xcmax-admin', 'customer-service-tickets', 'delivery-center', 'market-overview', 'founder-autonomy', 'server-functions', 'approval-hub', 'employee-autonomy'].map(menuItem)

/** 管理端侧栏顶置顺序：智能对话首位 + 运维顶栏三项 */
export const ADMIN_SIDEBAR_PINNED_TOP_KEYS = ['chat', ...ADMIN_OPERATOR_MENU_ITEMS.map((m) => m.key)]

/** 管理端只分组现有可见条目，导航继续使用条目自身的路由。 */
export const ADMIN_SIDEBAR_SECTIONS = catalog.admin_sections

/**
 * 管理端专用宿主菜单（不进企业端 CORE_MENU_ITEMS_TRAILING）。
 * 管理端 modsForUi=[]，Mod 侧栏不注入，须在此显式列出运维常用入口。
 */
export const ADMIN_OPERATOR_AUX_MENU_ITEMS: CoreMenuCatalogItem[] =
  ['im', 'persy-knowledge', 'data-sources', 'tools', 'live-studio'].map(menuItem)

/** 管理员宿主 core/aux 可见 key（不含运维顶栏三项） */
export const ADMIN_OPERATOR_VISIBLE_CORE_KEYS = new Set([
  'chat',
  'ai-ecosystem',
  'employee-workflow',
  'employee-workbench',
  'workflow-employee-space',
  'workflow-employee-stitch-full',
  'workflow-visualization',
  'persy-knowledge',
  'im',
  'tools',
  'data-sources',
  'live-studio',
  'chat-debug',
  'desktop-runtime',
  'duty-roster-graph',
])

/** @deprecated 使用 ADMIN_OPERATOR_VISIBLE_CORE_KEYS */
export const ADMIN_OPERATOR_CORE_KEYS = ADMIN_OPERATOR_VISIBLE_CORE_KEYS

export const ADMIN_OPERATOR_HOME_ROUTE = 'chat'

export const ADMIN_OPERATOR_BRAND_TITLE = 'XCAGI 服务器后台'
export const ADMIN_OPERATOR_BRAND_SUBTITLE = '平台运维 · 系统管理'

export function isAdminOperatorNavContext(
  activeView: string,
  isAdminAccount: boolean,
): boolean {
  if (isAdminAccount) return true
  const key = String(activeView || '').trim()
  if (ADMIN_OPERATOR_MENU_ITEMS.some((m) => m.key === key)) return true
  return Boolean(key && ADMIN_OPERATOR_VISIBLE_CORE_KEYS.has(key))
}

/** 管理员可访问的路由 name */
export const ADMIN_OPERATOR_ROUTE_NAMES = new Set([
  ...ADMIN_OPERATOR_MENU_ITEMS.map((m) => m.key),
  'automation-policy',
  'autonomy-approval-hub',
  ...ADMIN_OPERATOR_VISIBLE_CORE_KEYS,
  'admin-entitlements',
  'settings',
  'login',
  'login-help',
  'login-forgot-account',
  'login-forgot-password',
  'lan-gate',
  'product-onboarding',
  'workflow-employee-load-remove',
  'brain',
  'mod-landing',
  'attendance-industry-home',
  'attendance-industry-settings',
  'taiyangniao-pro-home',
  'taiyangniao-pro-settings',
])

export const ADMIN_OPERATOR_HIDDEN_MOD_IDS = new Set([
  'coating-industry',
  'sz-qsm-pro',
  'xcagi-workflow-visualization-bridge',
])

export const ADMIN_OPERATOR_ATTENDANCE_MOD_IDS = new Set(['attendance-industry', 'taiyangniao-pro'])

export const ADMIN_OPERATOR_ERP_MOD_MENU_ALLOWLIST = new Set(['mod-erp-data-sources'])

export const ADMIN_OPERATOR_HIDDEN_HOST_KEYS = new Set([
  'products',
  'materials',
  'materials-list',
  'traditional-mode',
  'orders',
  'orders-create',
  'shipment-records',
  'customers',
  'print',
  'printer-list',
  'template-preview',
  'enterprise-customer-service',
  'internal-customer-service',
  'mod-internal-customer-service',
  'mod-store',
])

export const ADMIN_OPERATOR_BLOCKED_ROUTE_NAMES = new Set([
  ...ADMIN_OPERATOR_HIDDEN_HOST_KEYS,
  'approval-workspace',
  'approval-flow-management',
  'approval-rules',
  'inventory',
  'kitten-finance',
])
