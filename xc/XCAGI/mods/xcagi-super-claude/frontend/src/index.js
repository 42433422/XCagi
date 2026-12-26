import { createApp } from 'vue'
import Chat from '../../../../../frontend/src/SuperEmployeeMod.vue'

export function mount(root, sdk) {
  const app = createApp(Chat, { sdk, tool: 'Claude', hint: '审查实现方案，分析变更风险' })
  app.mount(root)
  return () => app.unmount()
}
