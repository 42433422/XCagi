import { superEmployeeTransport } from '@/api/codexSuperEmployee'
export type {
  CodexSuperEmployeeApiOptions as ClaudeSuperEmployeeApiOptions,
  CodexSuperEmployeeApiScope as ClaudeSuperEmployeeApiScope,
  CodexSuperEmployeeDispatch as ClaudeSuperEmployeeDispatch,
  CodexSuperEmployeeMessage as ClaudeSuperEmployeeMessage,
} from '@/api/codexSuperEmployee'

export const { fetchMessages: fetchClaudeSuperEmployeeMessages, sendMessage: sendClaudeSuperEmployeeMessage } = superEmployeeTransport('Claude')
