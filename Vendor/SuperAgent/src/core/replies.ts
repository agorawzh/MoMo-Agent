/** The Engine's messages to Channels, each by the rule that allows it. */
import { key } from './ids.ts'
import { UserError } from './errors.ts'
import { latestAssignment, liveTicket, resultTriggerId, ticketOutcome, waitsForPerson } from './model.ts'
import type { Assignment, ChannelRef, Ticket, Trigger } from './model.ts'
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
  /** Queue a concise closing message for an orchestrator-closed ticket on its originating channel if no final chat result went out yet. */
  deliverClosingNote(ticket: Ticket, text: string, outcome: 'completed' | 'stopped' | 'dropped'): Reply | undefined {
    const channel = this.resultChannel(ticket)
    if (!channel) return undefined
    if (ticket.chatResultReplyId) {
      const status = this.options.outbox.status(ticket.chatResultReplyId)
      if (status) return { id: ticket.chatResultReplyId, status, reused: true }
    }
    const momoChat = this.isMomoChat(channel)
    const id = momoChat
      ? this.chatResultKey(ticket, channel, { assignment: latestAssignment(ticket), durable: true })
      : key('reply', ticket.id, text)
    const existing = this.options.outbox.status(id)
    if (!existing) {
      this.options.outbox.send({
        id,
        channel,
        text,
        kind: 'reply',
        ticketId: ticket.id,
        ...(momoChat ? { resultOutcome: outcome === 'completed' ? 'completed' : 'cancelled' } : {}),
      })
      if (momoChat) {
        const current = resultTriggerId(ticket)
        ticket.chatResultReplyId = id
        if (ticket.answers?.includes(current)) ticket.answers = ticket.answers.filter(item => item !== current)
        if (ticket.failedAnswers?.includes(current)) ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== current)
        ticket.updatedAt = this.now()
        this.repo.tickets.save(ticket)
      }
    }
    return { id, status: this.options.outbox.status(id) ?? 'pending', reused: existing !== undefined }
  }
  private acknowledge(request: Extract<ReplyRequest, { purpose: 'acknowledgement' }>): Reply {
    const ticket = this.require(request.ticketId)
    if (!liveTicket(ticket)) throw new UserError('ackEnded')
    const trigger = this.repo.triggers.get(request.triggerId)
    if (!trigger) throw new UserError('unknownTrigger')
    // Context-only threads are read-only and cannot receive acknowledgements.
    if (!this.reaches(ticket, trigger, false)) throw new UserError('notReached')
    if (trigger.parentTriggerId) {
      const input = ticket.inputs.findLast(item => item.kind === 'trigger' && item.triggerId === trigger.id)
      if (input?.kind !== 'trigger' || !input.readAt || !this.owners(trigger).includes(ticket.id)) throw new UserError('notReached')
      input.acceptedSteer = true
      const currentTurn = resultTriggerId(ticket)
      if (ticket.failedAnswers?.includes(currentTurn)) {
        ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== currentTurn)
      }
      if (ticket.chatResultReplyId) delete ticket.chatResultReplyId
      this.repo.tickets.save(ticket)
    } else if (trigger.human && this.isMomoChat(trigger.channel) && trigger.id !== resultTriggerId(ticket)) {
      // Unlinked MoMo chat follow-ups attached via orchestrator_route(attach) have no parentTriggerId;
      // once the worker has read the input and explicitly acknowledges taking it up, mark acceptedSteer
      // so the combined final result settles the follow-up turn without a false timeout receipt.
      const input = ticket.inputs.findLast(item => item.kind === 'trigger' && item.triggerId === trigger.id)
      if (input?.kind === 'trigger' && input.readAt && this.owners(trigger).includes(ticket.id)) {
        input.acceptedSteer = true
        const currentTurn = resultTriggerId(ticket)
        if (ticket.failedAnswers?.includes(currentTurn)) {
          ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== currentTurn)
        }
        if (ticket.chatResultReplyId) delete ticket.chatResultReplyId
        this.repo.tickets.save(ticket)
      }
    }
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
    const tickets = !request.ticketId && trigger ? this.repo.tickets.list() : []
    const ticket = request.ticketId ? this.require(request.ticketId)
      : trigger ? tickets.find(item => item.answers?.includes(trigger.id)) ?? tickets.find(item => this.reaches(item, trigger)) : undefined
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
    if (request.purpose === 'answer' && trigger?.parentTriggerId && !ticket) throw new UserError('notReached')
    const asker = attention?.triggerId ? this.repo.triggers.get(attention.triggerId) : undefined
    const channel = request.purpose === 'answer' ? trigger!.channel : asker?.channel
      ?? (ticket ? this.resultChannel(ticket) : undefined)
    if (!channel) throw new UserError('noChannel')
    const latest = ticket ? latestAssignment(ticket) : undefined
    // Only treat an answer as a failed-turn durable result when explicitly authorized by a failed report on `ticket.failedAnswers`
    // (still waiting on a person if live and targeting the active turn; preserved for earlier turns before a resume), or legacy tickets.
    const answers = ticket?.answers
    const authorized = request.purpose === 'answer' && trigger && ticket && answers && answers.includes(trigger.id)
    const currentTurn = ticket ? trigger?.id === resultTriggerId(ticket) : false
    const stillFailed = !currentTurn
      || Boolean(ticket && (liveTicket(ticket)
        ? latest?.report?.state === 'failed' && waitsForPerson(ticket) && !this.hasUnresolvedLinkedInput(ticket)
        : outcome === 'failed'))
    const explicitFailedAuth = Boolean(authorized && stillFailed && ticket.failedAnswers?.includes(trigger.id))
    const legacyFailedAuth = Boolean(authorized && ticket.failedAnswers === undefined && !liveTicket(ticket) && outcome === 'failed'
      && !ticket.chatResultReplyId)
    const failedAnswer = explicitFailedAuth || legacyFailedAuth
    const failedAssignment = ticket && trigger
      ? ticket.assignments.findLast(item => item.report?.failedAnswerTriggerId === trigger.id)
      : undefined
    const targetAssignment = failedAnswer ? (failedAssignment ?? latest) : latest
    const durable = Boolean((request.durableChatResult || failedAnswer) && ticket && this.isMomoChat(channel))
    const resultId = ticket && this.isMomoChat(channel)
      ? this.chatResultKey(ticket, channel, {
        triggerId: trigger?.id,
        assignment: targetAssignment,
        durable,
        failedAssignment,
      })
      : undefined
    if (resultId && request.purpose === 'answer' && !authorized) {
      const status = this.options.outbox.status(resultId)
      if (status) return { id: resultId, status, reused: true }
    }
    const id = attention ? key('attention-reply', attention.id) : (durable ? resultId! : key('reply', trigger?.id ?? ticket?.id ?? '', request.text))
    const existing = this.options.outbox.status(id)
    if (request.purpose === 'answer' && ticket && !authorized && !existing) throw new UserError('noAnswer')
    // The worker's question can contain the only usable approval link or identity choices.
    const text = attention && this.isMomoChat(channel)
      && !request.text.includes(attention.question) ? `${request.text}\n\n${attention.question}` : request.text
    this.options.outbox.send({ id, channel, text, kind: 'reply', ...ticket ? { ticketId: ticket.id } : {},
      ...durable ? { resultOutcome: failedAnswer || outcome === 'failed' ? 'failed' : 'completed' } : {},
      ...authorized && resultId && !durable && liveTicket(ticket) && trigger.id === resultTriggerId(ticket)
        ? { intermediate: true } : {},
      ...authorized && resultId && !durable && trigger.id !== resultTriggerId(ticket)
        ? { resultOutcome: 'completed' } : {},
      ...attention ? { attentionId: attention.id } : {} })
    if (authorized) {
      ticket.answers = answers.filter(item => item !== trigger.id)
      if (ticket.failedAnswers?.length) ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== trigger.id)
      if (durable && (!failedAssignment || failedAssignment === latestAssignment(ticket))) ticket.chatResultReplyId = id
      ticket.updatedAt = this.now()
      this.repo.tickets.save(ticket)
    } else if (durable && ticket && request.purpose === 'result') {
      const current = resultTriggerId(ticket)
      let changed = ticket.chatResultReplyId !== id
      if (changed) ticket.chatResultReplyId = id
      if (ticket.answers?.includes(current)) {
        ticket.answers = ticket.answers.filter(item => item !== current)
        changed = true
      }
      if (ticket.failedAnswers?.includes(current)) {
        ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== current)
        changed = true
      }
      if (changed) {
        ticket.updatedAt = this.now()
        this.repo.tickets.save(ticket)
      }
    }
    return { id, status: this.options.outbox.status(id) ?? 'pending', reused: existing !== undefined }
  }
  private isMomoChat(channel: ChannelRef | undefined): boolean {
    return channel?.source === 'momo' && channel.address.stream === 'chat'
  }
  /**
   * Deterministic durable chat-result receipt key for a MoMo chat channel.
   * Preserves the legacy base key whenever unused, scopes to the owning assignment (and report timestamp if reused on the
   * same assignment after a steer) when an earlier receipt already occupies the base key, and resolves the newest receipt on replay.
   */
  private chatResultKey(
    ticket: Ticket,
    channel: ChannelRef,
    options: {
      triggerId?: string
      assignment?: Assignment
      durable: boolean
      failedAssignment?: Assignment
    },
  ): string {
    const base = key('chat-result', ticket.id, channel.thread, channel.address.messageId ?? '')
    const scoped = (assignment: Assignment) => key('chat-result', ticket.id, assignment.id, channel.thread, channel.address.messageId ?? '')
    const reportScoped = (assignment: Assignment) => assignment.report?.at
      ? key('chat-result', ticket.id, assignment.id, assignment.report.at, channel.thread, channel.address.messageId ?? '')
      : scoped(assignment)
    const targetsCurrentTurn = options.triggerId === undefined || options.triggerId === resultTriggerId(ticket)
    if (!options.durable) {
      if (targetsCurrentTurn && ticket.chatResultReplyId && this.options.outbox.status(ticket.chatResultReplyId) !== undefined) {
        return ticket.chatResultReplyId
      }
      if (options.failedAssignment) {
        const rep = reportScoped(options.failedAssignment)
        if (this.options.outbox.status(rep) !== undefined) return rep
        const asc = scoped(options.failedAssignment)
        if (this.options.outbox.status(asc) !== undefined) return asc
      }
      return base
    }
    if (targetsCurrentTurn && ticket.chatResultReplyId && this.options.outbox.status(ticket.chatResultReplyId) !== undefined) {
      return ticket.chatResultReplyId
    }
    if (this.options.outbox.status(base) === undefined) return base
    const owner = options.assignment
    if (!owner) return base
    const asc = scoped(owner)
    if (this.options.outbox.status(asc) === undefined) return asc
    const rep = reportScoped(owner)
    if (this.options.outbox.status(rep) === undefined) return rep
    return key('chat-result', ticket.id, owner.id, ticket.ended?.at ?? this.now(), channel.thread, channel.address.messageId ?? '')
  }
  /** The conversation a ticket started in: its origin Trigger's Channel, else its first Channel. */
  private sourceChannel(ticket: Ticket): ChannelRef | undefined { return this.source(ticket)?.channel ?? ticket.channels[0] }
  private resultChannel(ticket: Ticket): ChannelRef | undefined {
    const origin = this.sourceChannel(ticket)
    if (this.isMomoChat(origin)) {
      const turn = this.repo.triggers.get(resultTriggerId(ticket))
      if (turn?.human && this.isMomoChat(turn.channel)
        && !this.repo.triggers.disposition(turn.id)?.handbacks?.some(item => item.ticketId === ticket.id)) return turn.channel
    }
    return origin
  }
}
