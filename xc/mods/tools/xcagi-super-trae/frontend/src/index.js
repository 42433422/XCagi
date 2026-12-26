import { createApp } from 'vue'
import Chat from '../../../../../frontend/src/SuperEmployeeMod.vue'

export function mount(root, sdk) {
  const app = createApp(Chat, { sdk, tool: 'Trae', hint: '拆解开发任务并协作调试' })
  app.mount(root)
  return () => app.unmount()
}
