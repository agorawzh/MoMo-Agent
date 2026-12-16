/** Executor Session tools for reading ticket context, acknowledging requests, managing threads, handing back out-of-scope triggers, and reporting status. */
import { z } from 'zod'
import { momoComputerTools } from './momo-computer.ts'
import { momoPimTools } from './momo-pim.ts'
import { explicitMomoChat, liveTicket, resultTriggerId, type EngineForExecutor, type Ticket } from '../../core/index.ts'
import { IM_WORDS } from '../../infra/text.ts'
import { claimPull, readPull } from '../../sources/github-pull.ts'
import type { SourceContext } from '../../sources/host.ts'
import { readResource, type ResourceHost } from '../resources.ts'
import type { Store } from '../store.ts'
import { reportRelay, threadFollowedNotice } from '../notices.ts'
import type { Sessions } from '../sessions.ts'
import { AcknowledgementSchema, readTool, tool, type Tool } from './tool.ts'

export interface ExecutorToolsHost {
  readonly engine: Pick<EngineForExecutor, 'report' | 'reply' | 'markUnrelated' | 'handback' | 'followForContext'>
  readonly store: Pick<Store, 'tickets' | 'triggers' | 'replyStatus' | 'atomic'>
  readonly sessions: Pick<Sessions, 'relay' | 'notify'>
  readonly resources: ResourceHost
  /** GitHub Source context whose pull-request rules govern claiming a reported PR. */
  readonly github: SourceContext
  sendReplies(): Promise<void>
}

export function executorTools(host: ExecutorToolsHost, ticket: Ticket): Tool[] {
  const ticketId = ticket.id
  return [
    ...momoComputerTools(host, ticketId),
    ...momoPimTools(host, ticketId),
    readTool('Read one page of a resource of this ticket that the resource parameter lists. Follow next_offset, and next_resource where a page names one.',
      true, (resource, offset, limit, signal) => readResource(host.resources, resource, offset, limit, ticketId, signal)),
    tool({
      name: 'orchestrator_ack',
      description: 'Acknowledge an original request or a linked owner correction you have read and accepted. For a question use reply_to_trigger_id in your report. This posts to the named message.',
      schema: z.object({
        trigger_id: z.string(),
        text: AcknowledgementSchema.describe(`At most ${IM_WORDS} words; Markdown is supported.`),
      }).strict(),
      execute: async args => {
        const reply = host.engine.reply({ purpose: 'acknowledgement', ticketId, triggerId: args.trigger_id, text: args.text })
        if (reply.status !== 'sent') await host.sendReplies()
        return { trigger_id: args.trigger_id, acknowledgement: host.store.replyStatus(reply.id)!, reused: reply.reused }
      },
    }),
    tool({
      name: 'orchestrator_thread_unrelated',
      description: 'Stop following an attached thread that is not about this ticket, as the work section says; its own threads cannot be dropped.',
      schema: z.object({
        thread: z.string().min(1).describe('The thread key, which trigger/<id> of one of its messages shows as thread, such as feishu:<chat>:<root> or github:<number>.'),
        reason: z.string().trim().min(1).max(300).describe('One sentence on why the thread is not about this ticket.'),
      }).strict(),
      execute: async args => { host.engine.markUnrelated(ticketId, args.thread, args.reason); return { removed: true, thread: args.thread } },
    }),
    tool({
      name: 'orchestrator_thread_follow',
      description: 'Follow a related thread, such as an Issue or another PR, for context only.',
      schema: z.object({
        thread: z.string().describe('Thread key, such as github:<number>.'),
        reason: z.string().trim().min(1).max(300).describe('How it relates, in one sentence.'),
      }).strict(),
      execute: async args => host.store.atomic(() => {
        const at = args.thread.indexOf(':')
        if (at < 1 || at === args.thread.length - 1) throw new Error('A thread key is <source>:<id>, such as github:<number>')
        const followed = host.engine.followForContext(ticketId, { source: args.thread.slice(0, at), id: args.thread.slice(at + 1) })
        if (followed) host.sessions.notify(...threadFollowedNotice(ticketId, args.thread, args.reason))
        return { followed, thread: args.thread }
      }),
    }),
    tool({
      name: 'orchestrator_trigger_handback',
      description: 'Hand back a message that asks for work beyond this ticket or for another one, for a fresh assessment; once per message. queued is false while another ticket still decides it, and for a message that was never this ticket\'s to decide, such as a bot\'s, which is assessed without it.',
      schema: z.object({
        trigger_id: z.string().min(1),
        reason: z.string().trim().min(1).max(300).describe('One sentence on what it asks for beyond this ticket.'),
      }).strict(),
      execute: async args => ({ trigger_id: args.trigger_id, queued: host.engine.handback(ticketId, args.trigger_id, args.reason) }),
    }),
    tool({
      name: 'orchestrator_report',
      description: 'Report progress, waiting, ready, blocked, failed or dropped, as the work and handoff sections say.',
      schema: z.object({
        state: z.enum(['progress', 'waiting', 'ready', 'blocked', 'failed', 'dropped'])
          .describe('Use waiting on explicit MoMo chat when the requested outcome depends on a pending external review.'),
        summary: z.string().min(1),
        result_text: z.string().trim().min(1).max(8000).optional().describe('For explicit MoMo chat: required for ready, optional for a final failed report without an open question. This is the final message the owner sees; include verified actions, limitations, and any choice card, but no internal paths, diagnostics, or secrets.'),
        human_action: z.string().trim().min(1).max(1000).nullish().describe('One concrete question for a person, also with state=progress; omit to keep the pending one, null to clear it.'),
        question_for_trigger_id: z.string().optional().describe('With human_action: the human message that raised the question, which is asked where that person wrote.'),
        pr_number: z.number().int().positive().nullish().describe(`The ticket's PR: its source PR, or one by ${host.github.deployment.github.login} from a branch named after this ticket (DSH_SUPERAGENT_NAME).`),
        reply_to_trigger_id: z.string().optional().describe('The explicit human question this report answers; never for ordinary progress.'),
      }).strict(),
      execute: async (args, signal) => {
        const current = host.store.tickets.get(ticketId)
        if (!current || !liveTicket(current)) throw new Error('Ticket ended (PR was closed or work finished); do not resume it')
        const origin = host.store.triggers.get(current.origin.triggerId)
        const explicitChat = explicitMomoChat(current, origin)
        if (args.state === 'waiting' && !explicitChat) throw new Error('waiting requires an explicit MoMo chat ticket')
        const waiting = args.human_action || (current.attention && args.human_action === undefined)
        const chatResult = explicitChat && (args.state === 'ready' || (args.state === 'failed' && !waiting && !!args.result_text))
        if (chatResult && !args.result_text) {
          throw new Error('The task is not closed yet. Report ready again with result_text for the owner; do not repeat the work.')
        }
        if (args.result_text && !chatResult) throw new Error('result_text is only for ready or final failed on explicit MoMo chat tickets')
        if (explicitChat && !chatResult && (args.state === 'blocked' || args.state === 'failed')
          && !waiting && !args.reply_to_trigger_id) {
          throw new Error(`The person is waiting in chat. Diagnose what you can. If you need their input, put one question they can answer here in human_action. If no input is needed, give the verified partial result and blocker in summary with reply_to_trigger_id=${current.origin.triggerId}.`)
        }
        const pull = args.pr_number != null ? await readPull(host.github, args.pr_number, signal) : undefined
        // Claim the PR, record the report, and queue the relay atomically so a rejected PR claim or invalid report leaves no partial state, and a recorded report always reaches the main Session.
        return host.store.atomic(() => {
          const refused = pull && claimPull(host.github, ticketId, pull)
          if (refused) throw new Error(refused)
          const active = host.store.tickets.get(ticketId)!
          const answer = args.reply_to_trigger_id
          const followup = explicitChat && answer && answer !== resultTriggerId(active)
          const separate = chatResult && followup
          if (explicitChat && args.state === 'ready' && active.attention && args.human_action !== null) {
            throw new Error('Approval is still pending. Resolve the question explicitly before reporting ready.')
          }
          if (explicitChat && args.state === 'failed' && !waiting && !chatResult && answer !== resultTriggerId(active)) {
            throw new Error('Use result_text for the original task failure and reply_to_trigger_id for the follow-up.')
          }
          if (followup && (!active.inputs.some(input => input.kind === 'trigger' && input.triggerId === answer
            && input.human && !input.context && input.readAt)
            || host.store.triggers.disposition(answer)?.handbacks?.some(item => item.ticketId === ticketId))) {
            throw new Error('reply_to_trigger_id must identify a follow-up read by this worker')
          }
          const autoWaitingAnswer = explicitChat && args.state === 'waiting' && !waiting && !answer
            ? resultTriggerId(active) : undefined
          const effectiveAnswer = answer ?? autoWaitingAnswer
          const report = { state: args.state, summary: args.summary, ...(args.human_action !== undefined ? { question: args.human_action } : {}),
            ...(chatResult && args.state === 'failed' ? { finalFailure: true } : {}),
            ...(args.question_for_trigger_id ? { askedBy: args.question_for_trigger_id } : {}),
            ...(effectiveAnswer && (!chatResult || separate) ? { answers: effectiveAnswer } : {}) }
          const updated = host.engine.report(ticketId, report)
          // Commit the final reply with the report. Engine.reply() persists chatResultReplyId and updatedAt inside this transaction.
          if (args.result_text) {
            if (!updated.ended) throw new Error('Review is still pending. Report progress until the task is finished.')
            const reply = host.engine.reply({ purpose: 'result', ticketId, text: args.result_text, durableChatResult: true })
            const saved = host.store.tickets.get(ticketId) ?? updated
            if (separate) {
              const relay = reportRelay(saved, { ...report, summary: args.result_text })
              if (relay) host.sessions.relay(relay.id, relay.text)
            }
            return { reported: true, notification: 'chat_outbox', delivery: reply.status }
          }
          const relay = reportRelay(updated, report)
          if (relay) host.sessions.relay(relay.id, relay.text)
          const notification = relay ? 'orchestrator' : 'internal_only'
          return { reported: true, notification, ...(updated.attention ? { attention: updated.attention } : {}) }
        })
      },
    }),
  ]
}
