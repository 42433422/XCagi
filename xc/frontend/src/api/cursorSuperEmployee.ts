import { superEmployeeTransport } from '@/api/codexSuperEmployee'
export type {
  CodexSuperEmployeeApiOptions as CursorSuperEmployeeApiOptions,
  CodexSuperEmployeeApiScope as CursorSuperEmployeeApiScope,
  CodexSuperEmployeeDispatch as CursorSuperEmployeeDispatch,
  CodexSuperEmployeeMessage as CursorSuperEmployeeMessage,
} from '@/api/codexSuperEmployee'

export const { fetchMessages: fetchCursorSuperEmployeeMessages, sendMessage: sendCursorSuperEmployeeMessage } = superEmployeeTransport('Cursor')
