import { createApp } from 'vue'
import Chat from '../../../../../frontend/src/SuperEmployeeMod.vue'

export function mount(root, sdk) {
  const app = createApp(Chat, { sdk, tool: 'Codex', hint: '实现代码变更并验证测试结果' })
  app.mount(root)
  return () => app.unmount()
}
