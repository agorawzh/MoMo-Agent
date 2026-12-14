/** The Engine's messages to Channels, each by the rule that allows it. */
import { key } from './ids.ts'
import { UserError } from './errors.ts'
import { latestAssignment, liveTicket, ticketOutcome } from './model.ts'
import type { ChannelRef, Ticket, Trigger } from './model.ts'
import type { ReplyStatus } from './ports.ts'
import { EnginePart } from './part.ts'

/**
 * A message for a Channel, by purpose: an Executor's acknowledgement of a person's request it works on, the answer to a
 * person's question once the worker reported it, the result of a ticket that is `ready`, `completed`, `merged`, or `dropped`,
 * or the ticket's current `question` for a person (`attention`). When `ticketId` is omitted, the ticket that `triggerId` reached is used.
 */
export type ReplyRequest =
  | { purpose: 'acknowledgement'; ticketId: string; triggerId: string; text: string }
  | { purpose: 'answer' | 'result' | 'attention'; ticketId?: string; triggerId?: string; question?: string; text: string; durableChatResult?: true }
/** A queued message: its id, whether it went out, and whether an earlier request had queued it already. */
export interface Reply { id: string; status: ReplyStatus; reused: boolean }

/**
 * Replies writes the Engine's messages to Channels through the Outbox port: an acknowledgement, the answer to a person's
 * question, a ticket's result, and its question for a person, each only when its rule allows it, under a deterministic id
 * that keeps it from going out twice (idempotent). The Engine routes `reply` here; Tickets asks it for the acknowledgement
 * an accept carries, and Assignments asks it to withdraw a question a report replaced.
 */
export class Replies extends EnginePart {
  /**
   * Queue a message for the Channel its purpose names: an acknowledgement or an answer goes where that person's message was
   * written, attention where the message that raised the question was (or to the ticket's starting conversation), and a
   * result to the conversation where the ticket started (`result` is allowed only for a ticket in `ready`, `completed`,
   * `merged`, or `dropped`). Each message is queued at most once (idempotent). An acknowledgement, even one already queued,
   * records that the ticket's worker took the message up.
   * @throws UserError when the ticket or trigger is unknown or the purpose's rule refuses it, such as a result of a ticket
   * that is not ready, completed, merged, or dropped.
   */
  reply(request: ReplyRequest): Reply {
    return request.purpose === 'acknowledgement' ? this.acknowledge(request) : this.answer(request)
  }
  /**
   * Queue the acknowledgement an accept carries where the message that started the ticket was written, if it has a Channel
   * and a person wrote it.
   */
  acknowledgeAccepted(ticketId: string, trigger: Trigger, text: string): void {
    if (trigger.channel && trigger.human) this.options.outbox.send({ id: key('ack', trigger.id), channel: trigger.channel, text, kind: 'acknowledgement', ticketId })
  }
  /** Withdraw a ticket's question for a person from the outbox, unless it went out already. */
  withdrawAttention(attentionId: string): void { this.options.outbox.withdraw(key('attention-reply', attentionId)) }
  private acknowledge(request: Extract<ReplyRequest, { purpose: 'acknowledgement' }>): Reply {
    const ticket = this.require(request.ticketId)
    if (!liveTicket(ticket)) throw new UserError('ackEnded')
    const trigger = this.repo.triggers.get(request.triggerId)
    if (!trigger) throw new UserError('unknownTrigger')
    // Context-only threads are read-only and cannot receive acknowledgements.
    if (!this.reaches(ticket, trigger, false)) throw new UserError('notReached')
    if (!trigger.channel) throw new UserError('ackNoChannel')
    const id = key('ack', trigger.id)
    const existing = this.options.outbox.status(id)
    if (!existing && !trigger.human) throw new UserError('ackNotPerson')
    // Preserve the automatic or first queued acknowledgement.
    if (!existing) this.options.outbox.send({ id, channel: trigger.channel, text: request.text, kind: 'acknowledgement', ticketId: ticket.id })
    this.takeUp(ticket.id, trigger.id)
    return { id, status: this.options.outbox.status(id) ?? 'pending', reused: existing !== undefined }
  }
  private answer(request: Exclude<ReplyRequest, { purpose: 'acknowledgement' }>): Reply {
    const trigger = request.triggerId ? this.repo.triggers.get(request.triggerId) : undefined
    if (request.triggerId && !trigger) throw new UserError('unknownTrigger')
    const ticket = request.ticketId ? this.require(request.ticketId)
      : trigger ? this.repo.tickets.list().find(item => this.reaches(item, trigger)) : undefined
    const outcome = ticket && ticketOutcome(ticket)
    if (request.purpose === 'result') {
      // A deferred PR close takes effect in the same transaction as the worker's ready report.
      const reported = !!ticket && (liveTicket(ticket) || (request.durableChatResult && outcome === 'closed'))
        && latestAssignment(ticket)?.report?.state === 'ready'
      const ready = outcome === 'merged' || outcome === 'completed' || outcome === 'dropped' || reported
      if (!ticket || !(ready || (request.durableChatResult && outcome === 'failed'))) throw new UserError('notReady')
      if (!request.durableChatResult && ticket.chatResultReplyId) {
        const status = this.options.outbox.status(ticket.chatResultReplyId)
        if (status) return { id: ticket.chatResultReplyId, status, reused: true }
      }
    }
    const attention = request.purpose === 'attention' ? ticket?.attention : undefined
    // Attention replies must match the ticket's currently open question text.
    if (request.purpose === 'attention' && (!attention || attention.question !== request.question)) throw new UserError('notAttention')
    if (request.purpose === 'answer' && !trigger?.human) throw new UserError('notQuestion')
    const asker = attention?.triggerId ? this.repo.triggers.get(attention.triggerId) : undefined
    const channel = request.purpose === 'answer' ? trigger!.channel : asker?.channel
      ?? (ticket ? this.resultChannel(ticket, request.durableChatResult) : undefined)
    if (!channel) throw new UserError('noChannel')
    const resultId = ticket && channel.source === 'momo' && channel.address.stream === 'chat'
      ? key('chat-result', ticket.id, channel.thread, channel.address.messageId ?? '') : undefined
    if (resultId && request.purpose === 'answer') {
      const status = this.options.outbox.status(resultId)
      if (status) return { id: resultId, status, reused: true }
    }
    // Legacy failed reports authorize a separate, owner-facing answer. Never forward the internal summary.
    const answers = ticket?.answers
    const authorized = request.purpose === 'answer' && trigger && ticket && answers && answers.includes(trigger.id)
    const failedAssignment = authorized && ticket.assignments.findLast(item => item.report?.failedAnswerTriggerId === trigger.id)
    const failedAnswer = !!failedAssignment || (authorized && outcome === 'failed' && !ticket.chatResultReplyId
      && !latestAssignment(ticket)?.report?.failedAnswerTriggerId)
    const durable = (request.durableChatResult || failedAnswer) && resultId
    const id = attention ? key('attention-reply', attention.id) : durable || key('reply', trigger?.id ?? ticket?.id ?? '', request.text)
    const existing = this.options.outbox.status(id)
    if (request.purpose === 'answer' && ticket && !authorized && !existing) throw new UserError('noAnswer')
    // The worker's question can contain the only usable approval link or identity choices.
    const text = attention && channel.source === 'momo' && channel.address.stream === 'chat'
      && !request.text.includes(attention.question) ? `${request.text}\n\n${attention.question}` : request.text
    this.options.outbox.send({ id, channel, text, kind: 'reply', ...ticket ? { ticketId: ticket.id } : {},
      ...durable ? { resultOutcome: failedAnswer || outcome === 'failed' ? 'failed' : 'completed' } : {},
      ...attention ? { attentionId: attention.id } : {} })
    if (authorized) {
      ticket.answers = answers.filter(item => item !== trigger.id)
      if (durable && (!failedAssignment || failedAssignment === latestAssignment(ticket))) ticket.chatResultReplyId = id
      this.repo.tickets.save(ticket)
    }
    return { id, status: this.options.outbox.status(id) ?? 'pending', reused: existing !== undefined }
  }
  /** The conversation a ticket started in: its origin Trigger's Channel, else its first Channel. */
  private sourceChannel(ticket: Ticket): ChannelRef | undefined { return this.source(ticket)?.channel ?? ticket.channels[0] }
  /**
   * Where a ticket's closing result goes: normally its origin conversation, or for a MoMo chat ticket with a newer
   * cross-thread attached MoMo chat follow-up, that active follow-up's chat channel so its run settles with the result.
   */
  private resultChannel(ticket: Ticket, latestTurn = false): ChannelRef | undefined {
    const origin = this.sourceChannel(ticket)
    if (origin?.source === 'momo' && origin.address.stream === 'chat') {
      for (let i = ticket.inputs.length - 1; i >= 0; i--) {
        const input = ticket.inputs[i]!
        if (input.kind !== 'trigger' || input.context) continue
        // A later message can arrive while the worker is finalizing its previous turn.
        if (latestTurn && (!input.readAt && !input.deliveredAt
          || this.repo.triggers.disposition(input.triggerId)?.handbacks?.some(item => item.ticketId === ticket.id))) continue
        const latest = this.repo.triggers.get(input.triggerId)
        if (latest?.human && latest.channel?.source === 'momo' && latest.channel.address.stream === 'chat'
          && (latestTurn || latest.channel.thread !== origin.thread)) {
          return latest.channel
        }
      }
    }
    return origin
  }
}
