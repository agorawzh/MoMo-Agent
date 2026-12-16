/** What the Executor and its workers report about the Assignments that run tickets. */
import { key } from './ids.ts'
import { UserError } from './errors.ts'
import { latestAssignment, liveTicket, resultTriggerId, runningAssignment } from './model.ts'
import type { ReportState, Ticket, Trigger } from './model.ts'
import { EnginePart, type EngineOptions } from './part.ts'
import type { Replies } from './replies.ts'
import { automatic, type Tickets } from './tickets.ts'

export function explicitMomoChat(ticket: Ticket, origin: Trigger | undefined): boolean {
  return ticket.mandate.strength === 'explicit' && !!origin?.human
    && origin.channel?.source === 'momo' && origin.channel.address.stream === 'chat'
}

/** What an Assignment reports: a worker's report, or the Executor's own (`waiting` after an idle turn, `failed` after an error). */
export interface WorkerReport {
  state: ReportState
  summary: string
  /** Open question for a person: a string asks it, `null` clears an open one, and `undefined` keeps the current one. */
  question?: string | null
  /** The person's message whose request raised the question; routes the question to the channel where it was written. */
  askedBy?: string
  /** The person's question this report answers, which the worker thereby takes up; authorizes the main Session to send an answer reply. */
  answers?: string
  /** The worker supplied a final failure message for the chat outbox. */
  finalFailure?: boolean
  /** Executor-originated failure: authorize an owner-facing answer while keeping the ticket open for recovery or grace settlement. */
  executorFailure?: true
}
const RECOVERY_NOTE = 'The host restarted during this ticket. Inspect the current worktree, git history and GitHub state before continuing. Do not repeat an already completed external operation. Finish the original assignment and report its status.'

/**
 * Assignments records what the Executor and its workers report about the Assignments that run tickets: one started, Inputs
 * reached it or failed to, its worker's Session took Inputs into a step, a turn of its worker ended, a host restart
 * interrupted it, and a worker's report with its question for a person. It depends on
 * Tickets to restart or end a ticket and on Replies to withdraw a question a report replaced; the Engine routes the
 * Executor's lifecycle callbacks and its workers' reports here.
 */
export class Assignments extends EnginePart {
  constructor(options: EngineOptions, private readonly tickets: Tickets, private readonly replies: Replies) { super(options) }

  /** Marks a non-ended assignment running, queues delivery of waiting undelivered inputs on an open ticket, and emits `assignment.started`. */
  started(ticketId: string, assignmentId: string): void {
    const ticket = this.require(ticketId)
    const assignment = ticket.assignments.find(item => item.id === assignmentId)
    if (!assignment || assignment.state === 'ended') return
    assignment.state = 'running'; assignment.startedAt ??= this.now()
    ticket.updatedAt = this.now()
    this.repo.tickets.save(ticket)
    if (liveTicket(ticket) && ticket.undelivered.length) this.options.executor.deliver(ticket, assignment)
    this.emit('assignment.started', { ticketId, assignmentId })
  }
  /**
   * Marks `inputIds` delivered on the ticket's running assignment and clears any prior `delivery` failure; ignored if no
   * longer running. Its worker reads each once its Session takes it into a step (see `read`).
   */
  delivered(ticketId: string, assignmentId: string, inputIds: string[]): void {
    const ticket = this.running(ticketId, assignmentId)
    if (!ticket) return
    ticket.undelivered = ticket.undelivered.filter(id => !inputIds.includes(id)); ticket.updatedAt = this.now()
    runningAssignment(ticket)!.deliveredAt = ticket.updatedAt
    for (const input of ticket.inputs) {
      if (input.kind === 'trigger' && inputIds.includes(input.id)) { input.readAt ??= null; input.deliveredTo = assignmentId }
    }
    delete ticket.delivery
    this.repo.tickets.save(ticket)
  }
  /** Records when the worker's Session of an open ticket took `inputIds` into a step, from which its model reads them. */
  read(ticketId: string, inputIds: string[]): void {
    const ticket = this.require(ticketId)
    if (!liveTicket(ticket)) return
    for (const input of ticket.inputs) if (input.kind === 'trigger' && inputIds.includes(input.id)) input.readAt ||= this.now()
    this.repo.tickets.save(ticket)
  }
  /** Commit idle and a missing-result end together, so restart cannot replay an exhausted worker. */
  turnEnded(ticketId: string, assignmentId: string, exhausted: boolean): boolean {
    const ticket = this.running(ticketId, assignmentId)
    if (!ticket) return false
    const assignment = runningAssignment(ticket)!
    assignment.idleAt = this.now()
    this.repo.tickets.save(ticket)
    if (!exhausted || ticket.attention || ticket.delivery || ticket.undelivered.length || ticket.follows?.length
      || ticket.answers?.length || (assignment.report && assignment.report.state !== 'progress')
      || ticket.inputs.some(input => input.kind === 'trigger' && input.human && !input.context
        && input.deliveredTo === assignmentId && !input.readAt)
      || !explicitMomoChat(ticket, this.repo.triggers.get(ticket.origin.triggerId))) return false
    this.tickets.end(ticketId, 'executor', 'failed', assignment.idleAt, 'workerResultMissing')
    return true
  }
  deliveryFailed(ticketId: string, assignmentId: string, error: string): void {
    const ticket = this.running(ticketId, assignmentId)
    if (!ticket) return
    ticket.delivery = { error: error.slice(0, 300), at: this.now() }
    this.repo.tickets.save(ticket)
  }
  /**
   * Handles a running assignment interrupted by a host restart: restarts it with a recovery note unless its latest report is
   * `waiting`, `ready`, `blocked`, or `failed` and no input was delivered after that report, in which case it keeps its
   * session and flushes any waiting undelivered inputs.
   */
  interrupted(ticketId: string, assignmentId: string): void {
    const ticket = this.running(ticketId, assignmentId)
    const running = ticket && runningAssignment(ticket)
    if (!ticket || !running) return
    const report = running.report
    const busy = !!running.deliveredAt && !!report && running.deliveredAt >= report.at
    const settled = !!report && !busy && (!!ticket.attention || ['waiting', 'ready', 'blocked', 'failed'].includes(report.state))
    if (!settled) this.tickets.restart(ticket, running, 'hostRestarted', RECOVERY_NOTE)
    else if (ticket.undelivered.length) this.options.executor.deliver(ticket, running)
  }
  /**
   * Records a worker status report on an open ticket's current assignment, updating `attention`, `answers`, held automated
   * inputs, and ending the ticket when `dropped` or when `ready` and not waiting on followed threads (`followsDone`).
   * @throws UserError for an unknown or ended ticket, an ended assignment, a question combined with a ready result or answer,
   * or a question/answer referencing a non-human or unreached trigger.
   */
  report(ticketId: string, report: WorkerReport): Ticket {
    const ticket = this.require(ticketId)
    if (!liveTicket(ticket)) throw new UserError('ticketEnded')
    // A blocked worker can explain the next step and ask the same person to take it in one attention reply.
    if (report.state === 'blocked' && report.question && report.askedBy && report.answers === report.askedBy) {
      const { answers, ...attentionReport } = report
      report = attentionReport
    }
    if (report.question && (report.state === 'ready' || report.answers)) throw new UserError('questionWithResult')
    if (report.askedBy && !report.question) throw new UserError('askerWithoutQuestion')
    const person = (id: string, channel: boolean) => {
      const trigger = this.repo.triggers.get(id)
      return !!trigger?.human && (!channel || !!trigger.channel) && this.reaches(ticket, trigger, false)
    }
    if (report.askedBy && !person(report.askedBy, true)) throw new UserError('notAsker')
    if (report.answers && !person(report.answers, false)) throw new UserError('notAnswerable')
    const assignment = runningAssignment(ticket) ?? latestAssignment(ticket)
    if (!assignment) throw new UserError('unknownAssignment')
    if (assignment.state === 'ended') throw new UserError('assignmentEnded')
    const at = this.now()
    const previous = ticket.attention
    const ask = (question: string) => ({ id: key('attention', ticketId, question, at), question, ...(report.askedBy ? { triggerId: report.askedBy } : {}) })
    const asked = report.question && report.question !== previous?.question ? ask(report.question) : previous
    const attention = report.question === null || report.state === 'ready' ? undefined : asked
    // Enforce unresolved linked owner corrections inside the Engine across ALL terminal paths (including dropped & post-restart).
    const explicitChat = explicitMomoChat(ticket, this.repo.triggers.get(ticket.origin.triggerId))
    const finalFailure = report.state === 'failed' && !report.executorFailure && (report.finalFailure || report.answers) && !attention
      && explicitChat
    if (explicitChat && (report.state === 'ready' || report.state === 'dropped' || finalFailure)
      && this.hasUnresolvedLinkedInput(ticket, report.answers)) {
      throw new UserError('unresolvedLinkedInput')
    }
    if (attention) ticket.attention = attention
    else delete ticket.attention
    // A replaced or cleared attention question withdraws any pending unsent reply for the previous question from the outbox.
    if (previous && previous.id !== attention?.id) this.replies.withdrawAttention(previous.id)
    const failedAnswerTrigger = report.state === 'failed' && !report.finalFailure && report.answers && !attention && explicitChat
      ? report.answers : undefined
    assignment.report = { state: report.state, summary: report.summary, at,
      ...failedAnswerTrigger ? { failedAnswerTriggerId: failedAnswerTrigger } : {} }
    ticket.updatedAt = at
    if (report.answers && !ticket.answers?.includes(report.answers)) ticket.answers = [...ticket.answers ?? [], report.answers]
    if (failedAnswerTrigger) {
      if (!ticket.failedAnswers?.includes(failedAnswerTrigger)) {
        ticket.failedAnswers = [...ticket.failedAnswers ?? [], failedAnswerTrigger]
      }
    } else if (report.state !== 'failed') {
      // Any non-failed report on the active turn supersedes prior failed-answer authorization (and any pending failed receipt)
      // for that turn while preserving failed-answer authorizations for earlier turns before a resume.
      const cleared = new Set([resultTriggerId(ticket), ...(report.answers ? [report.answers] : [])])
      if (ticket.failedAnswers?.some(item => cleared.has(item))) {
        ticket.failedAnswers = ticket.failedAnswers.filter(item => !cleared.has(item))
      }
      if (ticket.chatResultReplyId) delete ticket.chatResultReplyId
    } else if (report.answers && ticket.failedAnswers?.includes(report.answers)) {
      ticket.failedAnswers = ticket.failedAnswers.filter(item => item !== report.answers)
    }
    if (report.answers) this.takeUp(ticketId, report.answers)
    if (report.state === 'blocked' || report.state === 'failed') ticket.undelivered = ticket.undelivered.filter(id => !automatic(ticket.inputs.find(input => input.id === id)))
    this.repo.tickets.save(ticket)
    // A ticket that follows Threads ends with them: a ready report ends it only once followsDone holds, with that outcome.
    const ready = !ticket.follows?.length ? 'completed' : this.tickets.followsDone(ticket)?.outcome
    const outcome = finalFailure ? 'failed'
      : report.state === 'dropped' ? this.tickets.followsDone(ticket)?.outcome ?? 'dropped'
      : report.state === 'ready' ? ready : undefined
    if (outcome) this.tickets.end(ticketId, 'executor', outcome, at)
    return this.require(ticketId)
  }
  /** The ticket, while it is open and `assignmentId` runs it. */
  private running(ticketId: string, assignmentId: string): Ticket | undefined {
    const ticket = this.require(ticketId)
    return liveTicket(ticket) && runningAssignment(ticket)?.id === assignmentId ? ticket : undefined
  }
}
