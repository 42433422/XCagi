import { superEmployeeTransport } from '@/api/codexSuperEmployee'
import type {
  CodexSuperEmployeeApiOptions as ClaudeApiOptions,
  CodexSuperEmployeeDispatch as ClaudeDispatch,
  CodexSuperEmployeeMessage as ClaudeMessage,
} from '@/api/codexSuperEmployee'

// Claude 超级员工与 Codex 同构（同一套消息/派工形状），只是工具与端点不同。
export type ClaudeSuperEmployeeMessage = ClaudeMessage
export type ClaudeSuperEmployeeDispatch = ClaudeDispatch
export type ClaudeSuperEmployeeApiScope = 'admin' | 'mobile'
export type ClaudeSuperEmployeeApiOptions = ClaudeApiOptions

export const { fetchMessages: fetchClaudeSuperEmployeeMessages, sendMessage: sendClaudeSuperEmployeeMessage } = superEmployeeTransport('Claude')
