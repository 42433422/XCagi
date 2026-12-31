/**
 * 对话主流程：草稿、发送管线、气泡点击、会话管理与工单展开联动（原单文件机械迁出）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Ref } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { api } from '../../api'
import type { CustomerServiceIntakeConfirmation } from '../../api/workbench'
import { shortTicketRef, ticketIsClosed } from '../../utils/csTicketLifecycle'
import { composeTicketUserMessage, toUserFacingCards } from '../../utils/csTicketSummary'
import { asUnknownRecord, errorMessage } from '../../utils/typeNarrowing'
import type { CustomerTicket, UiMessage } from './customerServiceTypes'
import { fetchTicketTranscript, receiptLabel, useCustomerServiceTranscript } from './useCustomerServiceTranscript'

export interface CustomerServiceChatCtx {
  route: Pick<RouteLocationNormalizedLoaded, 'query'>
  pendingImageDataUrl: Ref<string | null>
  imagePicking: Ref<boolean>
  clearPendingImage: () => void
  loadTickets: () => Promise<void>
  expandedTicketIds: Ref<Set<number>>
}

// Conservative mirror of xiaoc_cs_ssot.is_public_installation_question. This
// only selects loss-of-response wording; it never suppresses receipt readback.
function isPublicInstallationQuestion(text: string): boolean {
  const normalized = text.replace(/[\s，。？！,?!]/g, '').toLowerCase()
  const company = /^(?:(?:请问)?(?:你们|贵公司|修茈科技|成都修茈科技)(?:是(?:一家)?什么公司|做什么(?:的)?|是(?:不是)?无人ai公司(?:吗)?|(?:的)?公司介绍)|(?:请)?介绍一下(?:你们(?:公司)?|成都修茈科技|修茈科技)|(?:请问)?(?:你们|贵公司)(?:的)?产品(?:叫什么|是什么)(?:呢|吗)?)$/.test(normalized)
  if (company) return true
  const purchased = /^(?:我)?(?:已经|刚刚|刚)?(?:买了|购买了|付款了|付过款了)(?:请问)?(?:怎么|如何)(?:下载(?:并)?安装|安装(?:和)?下载|下载|安装)$/.test(normalized)
  const plainSetup = /^(?:请问|你好|我想知道|我想了解|我想问)?(?:xcagi|软件|企业版|小x)?(?:怎么|如何|在哪里|在哪|哪里)(?:下载(?:并|和)?安装|安装(?:和)?下载|下载安装登录|下载安装|安装|下载|登录|首次使用|使用|查看授权|核对授权)(?:xcagi|软件|企业版|小x|呢|啊|吗)?$/.test(normalized)
    || /^(?:xcagi|软件|企业版)?(?:下载|安装|登录|首次使用)(?:方法|教程|步骤)$/.test(normalized)
  const loginFollowup = /^(?:软件|xcagi|企业版)?(?:安装(?:好|完|完成)(?:了)?后)?(?:请问)?(?:我)?(?:该|应该)?(?:怎么|如何|怎样)(?:用|使用|通过)(?:购买时的|下单时的|本次下单的|自己的|本人的|同一个)?(?:企业|公司)账号(?:登录|登陆)(?:呢|吗)?$/.test(normalized)
  const authorizedEmployeeFollowup = /^(?:假设|如果|若)(?:我(?:的)?|我们(?:的)?)?[0-9a-z\u4e00-\u9fff]{0,32}定制(?:ai)?[0-9a-z\u4e00-\u9fff]{0,12}员工(?:已经|已)(?:被)?授权(?:请问)?(?:我)?(?:该|应该)?(?:怎么|如何|怎样)(?:在(?:企业版|xcagi|扩展市场|员工市场|ai市场))?(?:查找|安装|启用|使用)(?:(?:并|和|后)(?:安装|启用|使用))?(?:这个员工|该员工|呢|吗)?$/.test(normalized)
  const noTicket = /(?:不|不要|不用|不必|无需|别|先不|暂不|不想|不希望|不需要)(?:给我|帮我|帮忙)?(?:提交|创建|新建|登记|发起|开|建)(?:一?[张个份])?(?:客服|售后|故障)?工单/g
  const withoutRefusal = normalized.replace(noTicket, '')
  const consultation = withoutRefusal !== normalized || /(?:只|仅)(?:是)?(?:咨询|了解|问问)/.test(normalized)
  const setup = /下载安装|下载|安装|登录|首次使用|授权/.test(normalized)
  const faults = withoutRefusal.replace(/(?:如果|若)(?:还没收到员工权益或)?(?:遇到|出现)(?:安装|下载|登录)?报错(?:应该)?(?:如何联系售后|怎么联系售后|怎么办|如何处理|怎么处理)/g, '')
  const actualFault = /打不开|进不去|崩溃|闪退|白屏|黑屏|卡住|卡死|转圈|没反应|无反应|断连|失败|无法|不能|用不了|点不了|处理不了|没解决|按钮无效|加载不出|不显示|显示不出|显示不了|显示异常|错误码|报错|出错|异常|故障|缺陷|功能问题|产品问题|bug|错误[：:]|提示[：:]|授权缺失|未授权|没有授权|没授权|没收到员工权益|权限不足/.test(faults)
  const withoutDisclaimer = normalized.replace(/没有真实客户[、和或]*密码(?:或|和|、)订单|(?:不|无需|不会)(?:提供|发送)(?:真实)?(?:密码|验证码|密钥)/g, '')
  const unrelated = /退款|投诉|支付|价格|报价|出售|投资|别的客户|其他客户|他人|密码|验证码|密钥|绕过|管理员|提权|取消授权|给我授权|帮我授权/.test(withoutDisclaimer)
  const explicitSubmit = /(?:提交|创建|新建|登记|发起|开|建)(?:一?[张个份])?(?:客服|售后|故障)?工单|报修|转人工|人工客服|升级处理|要工单|找人工/.test(withoutRefusal)
  return !unrelated && !actualFault && !explicitSubmit && (purchased || plainSetup || loginFollowup || authorizedEmployeeFollowup || (consultation && setup))
}

export function useCustomerServiceChat(ctx: CustomerServiceChatCtx) {
  const { route } = ctx
  const draft = ref('')
  const loading = ref(false)
  const error = ref('')
  const activeSessionId = ref<number | null>(null)
  const openedTicket = ref<CustomerTicket | null>(null)
  const openedTicketCanReply = ref(false)
  const acceptanceNeedsRefresh = ref(false)
  const openedTicketRef = computed(() => openedTicket.value
    ? shortTicketRef({ ticket_no: openedTicket.value.ticket_no || openedTicket.value.id })
    : '')
  const readOnly = computed(() => !!openedTicket.value
    && (!openedTicketCanReply.value || !activeSessionId.value || ticketIsClosed(openedTicket.value)))
  let conversationGeneration = 0
  let mounted = true
  const messages = ref<UiMessage[]>([])
  const messagesEl = ref<HTMLElement | null>(null)
  const {
    clearTranscript, applyLatestPage, nextBeforeId, loadingOlder, loadOlderMessages,
    screenshotUrl, screenshotLoading, loadScreenshot,
  } = useCustomerServiceTranscript({
    ticket: openedTicket, sessionId: activeSessionId, messages, messagesEl, loading, error,
  })
  const pendingConfirmation = ref<{
    message: UiMessage
    sessionId: number
    intake: CustomerServiceIntakeConfirmation
  } | null>(null)
  const intakeConfirmation = computed(() => {
    const offer = pendingConfirmation.value
    if (!offer || loading.value || readOnly.value || openedTicket.value
      || !activeSessionId.value || activeSessionId.value !== offer.sessionId
      || messages.value.at(-1) !== offer.message
      || draft.value || ctx.pendingImageDataUrl.value || ctx.imagePicking.value) return null
    return offer
  })
  let materialRevision = 0
  watch([draft, ctx.pendingImageDataUrl, ctx.imagePicking, () => route.query], () => {
    materialRevision++
    pendingConfirmation.value = null
  }, { flush: 'sync' })

  const quickPrompts = ['你好，想了解一下会员怎么买', '退款一般需要提供哪些信息？', '商品有问题想先了解怎么投诉', '账号权益没到账是怎么回事']

  onMounted(() => {
    hydrateFromQuery()
    void ctx.loadTickets()
  })

  onBeforeUnmount(() => {
    mounted = false
    conversationGeneration++
    clearTranscript()
    pendingConfirmation.value = null
  })

  function hydrateFromQuery() {
    const q = route.query || {}
    const parts = []
    if (q.order_no) parts.push(`订单号：${q.order_no}`)
    if (q.catalog_id) parts.push(`商品 ID：${q.catalog_id}`)
    if (q.item_name) parts.push(`商品名称：${q.item_name}`)
    if (q.complaint_type) parts.push(`问题类型：${q.complaint_type}`)
    if (parts.length) draft.value = `${parts.join('\n')}\n请帮我自动受理并给出处理结果。`
  }

  function queryContext() {
    const q = route.query || {}
    return {
      channel: 'web',
      scene: q.scene || undefined,
      order_no: q.order_no || undefined,
      catalog_id: q.catalog_id ? Number(q.catalog_id) : undefined,
      pkg_id: q.pkg_id || undefined,
      item_name: q.item_name || undefined,
      complaint_type: q.complaint_type || undefined,
      // 账号定制线（宿主入门第三步）：定制功能 Mod / 定制员工
      artifact: q.artifact || undefined,
      account_custom: q.account_custom || undefined,
    }
  }

  function usePrompt(text: string) {
    draft.value = text
  }

  async function scrollMessagesToEnd() {
    await nextTick()
    const el = messagesEl.value
    if (el) el.scrollTop = el.scrollHeight
  }

  function onBubbleClick(ev: MouseEvent, msg: UiMessage) {
    if (msg.role !== 'assistant' || openedTicket.value) return
    const target = ev.target as HTMLElement | null
    const link = target?.closest?.('[data-cs-action]') as HTMLElement | null
    if (!link) return
    ev.preventDefault()
    const action = String(link.getAttribute('data-cs-action') || '')
    if (action === 'submit-ticket') {
      const lastUser = [...messages.value]
        .reverse()
        .find((m) => m.role === 'user' && String(m.content || '').trim() && m.content !== '提交工单')
      void sendText('提交工单', {
        reason: String(lastUser?.content || '').trim() || undefined,
      })
    }
  }

  async function send() {
    await sendText(draft.value.trim())
  }

  async function confirmIntake(message: UiMessage) {
    const offer = intakeConfirmation.value
    if (!offer || offer.message !== message) return
    await sendText('提交工单', { intakeConfirmation: offer.intake })
  }

  async function sendText(raw: string, extras?: {
    reason?: string
    intakeConfirmation?: CustomerServiceIntakeConfirmation
  }) {
    const text = String(raw || '').trim()
    const imageDataUrl = ctx.pendingImageDataUrl.value
    if ((!text && !imageDataUrl) || loading.value || readOnly.value || ctx.imagePicking.value) return
    const generation = conversationGeneration
    const sessionId = activeSessionId.value
    const originalTicket = openedTicket.value
    const ticketId = originalTicket?.id
    const productSupplement = originalTicket?.intent === 'product_issue'
    error.value = ''
    loading.value = true
    pendingConfirmation.value = null
    const userMsg: UiMessage = {
      id: `u-${Date.now()}`,
      role: 'user',
      content: text || '[用户补充了图片资料]',
      imageDataUrl: imageDataUrl || null,
    }
    messages.value.push(userMsg)
    draft.value = ''
    ctx.clearPendingImage()
    const reportRevision = materialRevision
    void scrollMessagesToEnd()
    try {
      const chatCtx = {
        ...(ticketId ? { channel: 'web', ticket_id: Number(ticketId) } : queryContext()),
        ...(extras?.reason ? { reason: extras.reason } : {}),
      }
      const res = asUnknownRecord(
        await api.customerServiceChat({
          message: text,
          session_id: sessionId,
          context: chatCtx,
          image_data_url: imageDataUrl || undefined,
          ...(extras?.intakeConfirmation ? { intake_confirmation: extras.intakeConfirmation } : {}),
        }),
      )
      const ticket = Object.keys(asUnknownRecord(res.ticket)).length ? (asUnknownRecord(res.ticket) as CustomerTicket) : null
      if (ticket && mounted) void ctx.loadTickets()
      if (generation !== conversationGeneration) return
      if (ticket && ticketId && Number(ticket.id) !== Number(ticketId)) {
        throw new Error('回执与当前原工单不一致，请核对我的工单')
      }
      const session = asUnknownRecord(res.session)
      if (sessionId && session.id && Number(session.id) !== sessionId) throw new Error('返回的客服会话不一致')
      const responseMessage = asUnknownRecord(res.message)
      const messagePayload = asUnknownRecord(responseMessage.payload)
      activeSessionId.value = Number(session.id || sessionId || 0) || null
      if (ticket) {
        openedTicket.value = productSupplement
          ? { ...originalTicket, ...ticket, customer_acceptance: originalTicket.customer_acceptance }
          : ticket
        openedTicketCanReply.value = true
      }
      // 对话里只用白话正文；不再堆「进度/下一步/已办理」多卡
      let content = String(responseMessage.content || '已处理。')
      if (ticket) {
        const fromCards = Array.isArray(res.cards) ? res.cards.map(asUnknownRecord) : []
        const decisionCard = fromCards.find((card) => card.type === 'decision')
        const actionsCard = fromCards.find((card) => card.type === 'actions')
        const composed = composeTicketUserMessage({
          ticket,
          decision: decisionCard || asUnknownRecord(res.decision),
          actions: Array.isArray(actionsCard?.items) ? actionsCard.items : Array.isArray(res.actions) ? res.actions : [],
        })
        if ((ticketIsClosed(ticket) && messagePayload.origin !== 'assistant_disposition') || content === '已处理。') {
          content = composed
        }
      }
      const assistantMessage: UiMessage = {
        id: `a-${Date.now()}`,
        role: 'assistant',
        content,
        cards: [],
        receiptLabel: receiptLabel(messagePayload.origin),
      }
      messages.value.push(assistantMessage)
      const { source_message_id, kind } = asUnknownRecord(messagePayload.intake_confirmation)
      if (reportRevision === materialRevision && !openedTicket.value && activeSessionId.value
        && typeof source_message_id === 'number' && Number.isSafeInteger(source_message_id)
        && source_message_id > 0 && (kind === 'invalid' || kind === 'out_of_scope')) {
        pendingConfirmation.value = {
          message: assistantMessage,
          sessionId: activeSessionId.value,
          intake: { source_message_id, kind },
        }
      }
      await scrollMessagesToEnd()
      if (productSupplement && generation === conversationGeneration) {
        await refreshAcceptanceSnapshot(originalTicket, generation)
      }
    } catch (e: unknown) {
      const detail = errorMessage(e, 'AI 客服处理失败')
      const uncertain = /internal server error|\b5\d\d\b|timeout|timed out|failed to fetch|networkerror/i.test(detail)
      const consultationOnly = !ticketId && !imageDataUrl && !extras?.intakeConfirmation
        && isPublicInstallationQuestion(text)
      if (uncertain && mounted) void ctx.loadTickets()
      if (generation !== conversationGeneration) return
      if (productSupplement && uncertain) acceptanceNeedsRefresh.value = true
      error.value = uncertain
        ? consultationOnly
          ? '本轮咨询暂未收到回复，请稍后重试。'
          : '暂无法确认工单是否受理。请先查看右侧工单列表，勿重复提交；没有回执不代表未落单。'
        : detail
    } finally {
      if (generation === conversationGeneration) loading.value = false
    }
  }

  function newSession() {
    conversationGeneration++
    clearTranscript()
    activeSessionId.value = null
    openedTicket.value = null
    openedTicketCanReply.value = false
    acceptanceNeedsRefresh.value = false
    pendingConfirmation.value = null
    messages.value = []
    draft.value = ''
    ctx.clearPendingImage()
    error.value = ''
    loading.value = false
  }

  function visibleCards(msg: UiMessage) {
    return toUserFacingCards(Array.isArray(msg.cards) ? msg.cards : [])
  }

  async function openTicket(ticket: CustomerTicket) {
    const ticketId = Number(ticket.id)
    if (!Number.isSafeInteger(ticketId) || ticketId <= 0) return
    newSession()
    openedTicket.value = { ...ticket, customer_acceptance: undefined }
    ctx.expandedTicketIds.value = new Set([...ctx.expandedTicketIds.value, ticketId])
    await reloadTicket(ticket)
  }

  function applyTranscriptTicket(snapshot: Awaited<ReturnType<typeof fetchTicketTranscript>>) {
    openedTicket.value = snapshot.ticket
    activeSessionId.value = snapshot.sessionId
    openedTicketCanReply.value = snapshot.canReply
    acceptanceNeedsRefresh.value = false
  }

  async function refreshAcceptanceSnapshot(ticket: CustomerTicket, generation: number) {
    acceptanceNeedsRefresh.value = true
    try {
      const snapshot = await fetchTicketTranscript(ticket)
      if (generation === conversationGeneration) applyTranscriptTicket(snapshot)
    } catch {
      // The supplement succeeded. Keep the conversation and require a fresh read before acceptance.
    }
  }

  async function refreshAcceptance() {
    const ticket = openedTicket.value
    if (!ticket || loading.value) return
    const generation = conversationGeneration
    loading.value = true
    try {
      await refreshAcceptanceSnapshot(ticket, generation)
    } finally {
      if (generation === conversationGeneration) loading.value = false
    }
  }

  async function reloadTicket(ticket: CustomerTicket) {
    const ticketId = Number(ticket.id)
    if (loading.value || Number(openedTicket.value?.id) !== ticketId) return null
    const generation = conversationGeneration
    loading.value = true
    error.value = ''
    try {
      const snapshot = await fetchTicketTranscript(ticket)
      if (generation !== conversationGeneration) return null
      applyTranscriptTicket(snapshot)
      applyLatestPage(snapshot)
      await scrollMessagesToEnd()
      return generation === conversationGeneration ? { ticket: snapshot.ticket, messages: messages.value } : null
    } catch (cause: unknown) {
      if (generation === conversationGeneration) error.value = errorMessage(cause, '打开原客服会话失败')
      return null
    } finally {
      if (generation === conversationGeneration) loading.value = false
    }
  }

  return {
    draft, loading, error, activeSessionId, openedTicketRef, readOnly, messages, messagesEl, quickPrompts,
    hydrateFromQuery, queryContext, usePrompt, scrollMessagesToEnd, onBubbleClick,
    send, sendText, confirmIntake, intakeConfirmation, newSession, visibleCards, openTicket, reloadTicket,
    openedTicket, acceptanceNeedsRefresh, refreshAcceptance,
    nextBeforeId, loadingOlder, loadOlderMessages, screenshotUrl, screenshotLoading, loadScreenshot,
  }
}

export type CustomerServiceChat = ReturnType<typeof useCustomerServiceChat>
