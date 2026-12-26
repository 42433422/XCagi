import { superEmployeeTransport } from '@/api/codexSuperEmployee'
import type {
  CodexSuperEmployeeApiOptions as CursorApiOptions,
  CodexSuperEmployeeDispatch as CursorDispatch,
  CodexSuperEmployeeMessage as CursorMessage,
} from '@/api/codexSuperEmployee'

// Cursor 超级员工与 Codex 同构（同一套消息/派工形状），只是工具与端点不同。
export type CursorSuperEmployeeMessage = CursorMessage
export type CursorSuperEmployeeDispatch = CursorDispatch
export type CursorSuperEmployeeApiScope = 'admin' | 'mobile'
export type CursorSuperEmployeeApiOptions = CursorApiOptions

export const { fetchMessages: fetchCursorSuperEmployeeMessages, sendMessage: sendCursorSuperEmployeeMessage } = superEmployeeTransport('Cursor')
