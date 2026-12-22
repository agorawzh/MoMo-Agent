/** Active session management, transient failure recovery, missing-report nudging, rotation, and priority routing tests. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { LlmError } from '@deepseek-ai/dsh-llm'
import { key, latestAssignment, UserError } from '../src/core/index.ts'
import { formatFailureSummary, transient } from '../src/executor/dsh.ts'
import { KV } from '../src/kv.ts'
import { momoTrigger } from '../src/sources/momo.ts'
import { startRuntime, type Host } from './fixtures/host.ts'

let h: Host
beforeEach(async () => { h = await startRuntime() })
afterEach(async () => { await h.stop() })

function ownerChat() {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({
    ...settings,
    policy: {
      ...settings.policy,
      sources: { ...settings.policy.sources, momo: { allowed: [{ id: 'owner' }], admission: {} } },
    },
  })
  return (id: string, text: string, threadId = `chat:${id}`) =>
    momoTrigger({
      cursor: id,
      id,
      stream: 'chat',
      thread_id: threadId,
      actor_id: 'owner',
      human: true,
      addressed: 'direct',
      at: '2026-12-14T00:00:00Z',
      text,
      reply_allowed: true,
    }, 'http://127.0.0.1:18787')
}

function said(sessionId: string, text: string) {
  const agent = h.agents.get(sessionId) as unknown as { session: { snapshotEvents: () => unknown[] } }
  agent.session.snapshotEvents = () => [{
    type: 'assistant/message',
    data: { message: { role: 'assistant', content: [{ type: 'text', text }] } },
  }]
}

function emitIdle(sessionId: string) {
  const agent = h.agents.get(sessionId)!
  agent.status = 'idle'
  h.ctx.emit('agent/status', { agent, status: 'idle' } as never)
}

function deliveredTexts(sessionId: string): string[] {
  return h.deliveries.mock.calls.map(([call]) => call)
    .filter(call => call.sessionId === sessionId)
    .map(call => call.text)
}

it('classifies WebSocket 1006, stream idle timeout, connection error, and overloaded as transient while rejecting auth/quota errors', () => {
  expect(transient(new Error('LlmError: WebSocket closed before response.completed (code=1006, reason=none)'))).toBe(true)
  expect(transient(new Error('LlmError: WebSocket closed 1006'))).toBe(true)
  expect(transient(new Error('pi-ai stream idle timeout after 300000ms'))).toBe(true)
  expect(transient(new Error('Connection error.'))).toBe(true)
  expect(transient(new Error('Codex error: Our servers are currently overloaded. Please try again later.'))).toBe(true)
  expect(transient(new Error('fetch failed: Connect Timeout Error'))).toBe(true)
  expect(transient({ status: 529, message: 'Overloaded' })).toBe(true)

  expect(transient(new Error('Provided authentication token is expired. Please try signing in again.'))).toBe(false)
  expect(transient(new Error('You have no credits remaining. Add credits to continue.'))).toBe(false)
  expect(transient(new Error('Codex error: The usage limit has been reached'))).toBe(false)
  expect(transient(new Error('401 Unauthorized: WebSocket closed 1006'))).toBe(false)
  expect(transient({ status: 401, message: 'Unauthorized' })).toBe(false)
  expect(transient({ status: 429, message: 'You exceeded your current quota (insufficient_quota)' })).toBe(false)
  expect(transient({ status: 429, message: '已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)' })).toBe(false)
  expect(transient({ status: 429, message: 'You have reached your Token Plan usage limit' })).toBe(false)
  expect(transient({ status: 429, message: '账户余额不足，请充值' })).toBe(false)
  expect(transient({ status: 429, message: 'Too many requests, rate limit' })).toBe(true)
  expect(transient({ status: 529, message: '当前服务集群负载较高，请稍后重试，感谢您的耐心等待。 (2064)' })).toBe(true)

  // Real DSH LlmError stores HTTP status and code inside error.failure.
  expect(transient(new LlmError('Busy', 'RATE_LIMIT', { status: 429 }))).toBe(true)
  expect(transient(new LlmError('WebSocket closed', 'AUTH', { status: 401 }))).toBe(false)
  expect(transient(new LlmError('Rate limit', 'QUOTA'))).toBe(false)
  expect(transient(new LlmError('Cannot switch to momo-custom/deepseek-v4-flash', 'MODEL_SWITCH_COMPACTION_FAILED'))).toBe(false)
  expect(formatFailureSummary(new LlmError('WebSocket closed', 'AUTH', { status: 401 }))).toContain('[code=AUTH status=401]')
})

it('authorizes main-session failure explanation on executor error and respects settle-failure grace window', async () => {
  const chat = ownerChat()
  const origin = chat('fail-race', '修一下 PR #321 的附件问题')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const agent = h.agents.get(sessionId)!

  // Emit a non-transient fatal error on the worker session.
  h.ctx.emit('agent/error', { agent, error: new Error('Provided authentication token is expired. Please try signing in again.') } as never)
  await vi.waitFor(() => expect(latestAssignment(h.runtime.store.tickets.get(ticket.id)!)?.report?.state).toBe('failed'))

  const failedTicket = h.runtime.store.tickets.get(ticket.id)!
  expect(failedTicket.ended).toBeUndefined()
  expect(failedTicket.answers).toContain(origin.id)
  expect(latestAssignment(failedTicket)?.report?.failedAnswerTriggerId).toBe(origin.id)

  // Gateway settle-failure with recover=false and a 45s grace window must NOT kill the ticket immediately while answer is pending.
  const deferred = await h.api('POST', `tickets/${ticket.id}/settle-failure`, {
    updatedAt: failedTicket.updatedAt,
    assignments: failedTicket.assignments.length,
    recover: false,
    graceMs: 45_000,
  })
  expect(deferred.body).toEqual({ outcome: 'unchanged' })
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()

  // Main session inspects and replies with verified progress using purpose='answer' -> SUCCEEDS (no longer locked out!).
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '本地提交 11740cf2 已完成，但模型登录失效导致后续未推送。',
  })
  const afterReply = h.runtime.store.tickets.get(ticket.id)!
  expect(afterReply.answers).not.toContain(origin.id)
  const resultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(resultId)).toMatchObject({
    channel: origin.channel,
    resultOutcome: 'failed',
    text: '本地提交 11740cf2 已完成，但模型登录失效导致后续未推送。',
  })

  // Stale settle-failure using pre-answer updatedAt sees unchanged (answer bumped updatedAt);
  // even with the fresh updatedAt and recover=true, settle-failure must NOT auto-retry after chat-result is already queued.
  const staleRecover = await h.api('POST', `tickets/${ticket.id}/settle-failure`, {
    updatedAt: failedTicket.updatedAt,
    assignments: failedTicket.assignments.length,
    recover: true,
    graceMs: 45_000,
  })
  expect(staleRecover.body).toEqual({ outcome: 'unchanged' })

  const settled = await h.api('POST', `tickets/${ticket.id}/settle-failure`, {
    updatedAt: afterReply.updatedAt,
    assignments: afterReply.assignments.length,
    recover: true,
    graceMs: 45_000,
  })
  expect(settled.body).toEqual({ outcome: 'failed' })
  expect(h.runtime.store.tickets.get(ticket.id)?.ended?.outcome).toBe('failed')
  expect(h.runtime.store.tickets.get(ticket.id)?.assignments).toHaveLength(1)
})

it('clears stale failedAnswers when settle-failure retries so a later progress answer never collides with final ready chat-result', async () => {
  const chat = ownerChat()
  const origin = chat('retry-clear', '检查闪退日志位置')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const agent = h.agents.get(sessionId)!
  h.ctx.emit('agent/error', { agent, error: new Error('Invalid request payload') } as never)
  await vi.waitFor(() => expect(h.runtime.store.tickets.get(ticket.id)?.answers).toContain(origin.id))
  const current = h.runtime.store.tickets.get(ticket.id)!

  const retried = await h.api('POST', `tickets/${ticket.id}/settle-failure`, {
    updatedAt: current.updatedAt,
    assignments: current.assignments.length,
    recover: true,
    graceMs: 45_000,
  })
  expect(retried.body).toEqual({ outcome: 'retried' })
  const restarted = h.runtime.store.tickets.get(ticket.id)!
  expect(restarted.assignments).toHaveLength(2)
  expect(restarted.answers).not.toContain(origin.id)
  expect(restarted.failedAnswers ?? []).not.toContain(origin.id)

  // Start Assignment B, report progress answering origin -> must emit intermediate progress, NOT terminal failed chat-result.
  await h.runtime.pump()
  await h.runtime.idle()
  await h.runTool(sessionId, 'orchestrator_report', {
    state: 'progress',
    summary: '50% complete',
    reply_to_trigger_id: origin.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '已查到一半，正在继续核对日志。',
  })
  const resultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(resultId)).toBeUndefined()

  // Assignment B completes with ready + result_text -> durable chat-result must record the real final answer.
  await h.runTool(sessionId, 'orchestrator_report', {
    state: 'ready',
    summary: 'done',
    result_text: '闪退日志位于 ~/Library/Logs/DiagnosticReports。',
  })
  expect(h.runtime.store.receipts.get(resultId)).toMatchObject({
    channel: origin.channel,
    resultOutcome: 'completed',
    text: '闪退日志位于 ~/Library/Logs/DiagnosticReports。',
  })
})

it('nudges a Turn-1 explicit MoMo chat worker once when unreported, never forges ready on 2nd idle or after progress', async () => {
  const chat = ownerChat()
  const origin = chat('mindmem-like', '通过 agy 研究 MindMem 适配方案')
  const { ticket, sessionId } = await h.acceptedTicket(origin)

  // Turn 1 finishes with real answer text but forgets orchestrator_report.
  said(sessionId, '已经拿到 agy 的方案。建议优先做轻量的主动回忆层。')
  emitIdle(sessionId)

  // Worker receives automatic missing-report nudge instead of getting killed immediately on Turn 1.
  await vi.waitFor(() => expect(deliveredTexts(sessionId).some(text => text.includes('orchestrator_report'))).toBe(true))
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()

  // If the worker STILL ignores orchestrator_report on the 2nd idle, fail honestly as workerResultMissing (never forge ready!).
  emitIdle(sessionId)
  await vi.waitFor(() => expect(h.runtime.store.tickets.get(ticket.id)?.ended).toMatchObject({
    outcome: 'failed',
    reason: 'workerResultMissing',
  }))
  const resultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(resultId)).toBeUndefined()
})

it('enforces unresolved linked owner corrections inside Engine across restarts and dropped reports', async () => {
  const chat = ownerChat()
  const origin = chat('linked-origin', '排查日志问题')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const steer = momoTrigger({
    cursor: 's2', id: 'linked-steer', stream: 'chat', thread_id: 'chat:linked-origin', parent_id: 'linked-origin',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-12-14T00:00:01Z', text: '改成只查昨天', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  expect(h.runtime.receive(steer)).toBe('stored')
  await h.runtime.idle()
  // Mark steer read without calling orchestrator_ack, then simulate restart (new assignment).
  const beforeRestart = h.runtime.store.tickets.get(ticket.id)!
  const steerInput = beforeRestart.inputs.find(i => i.kind === 'trigger' && i.triggerId === steer.id)!
  h.runtime.engine.inputsRead(ticket.id, [steerInput.id])
  h.runtime.engine.assignmentInterrupted(ticket.id, latestAssignment(beforeRestart)!.id)
  await h.runtime.pump()
  await h.runtime.idle()

  // Both ready and dropped reports must be refused by Engine while the linked steer remains unresolved.
  await expect(h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: 'old', result_text: '旧结果' }))
    .rejects.toThrow(UserError)
  await expect(h.runTool(sessionId, 'orchestrator_report', { state: 'dropped', summary: 'skip' }))
    .rejects.toThrow(UserError)
})

it('provides active session board context, deep inspection, nudge with attention clearing, close, and supersedes_ticket_ids', async () => {
  const chat = ownerChat()
  const first = chat('old-task', '修复 PR #318 并改 TestFlight 规则')
  const { ticket: oldTicket, sessionId: oldSession } = await h.acceptedTicket(first)
  await h.runTool(oldSession, 'orchestrator_report', {
    state: 'blocked',
    summary: '缺 workflow 权限',
    human_action: '【需要 Mac 操作】请补 workflow 权限',
    question_for_trigger_id: first.id,
  })
  expect(h.runtime.store.tickets.get(oldTicket.id)?.attention).toBeDefined()

  // Live board context reflects the open attention ticket and stays byte-stable across repeated reads in the same turn.
  const boardText = h.runtime.sessionManager.sessionBoardPrompt()
  expect(boardText).toContain('Active Sessions & Tickets Board')
  expect(boardText).toContain(oldTicket.id)
  expect(boardText).toContain('请补 workflow 权限')
  expect(h.runtime.sessionManager.sessionBoardPrompt()).toBe(boardText)

  // Inspect overview and single ticket session via tool and resource.
  const overview = await h.runTool(h.runtime.masterId, 'orchestrator_session', { op: 'inspect' }) as {
    main_session: { session_id: string }; open_tickets: { ticket_id: string }[]
  }
  expect(overview.main_session.session_id).toBe(h.runtime.masterId)
  expect(overview.open_tickets.map(item => item.ticket_id)).toContain(oldTicket.id)

  const deep = await h.runTool(h.runtime.masterId, 'orchestrator_session', { op: 'inspect', ticket_id: oldTicket.id }) as {
    ticket: { ticket_id: string; attention: { question: string } }; worker_session: { session_id: string }
  }
  expect(deep.ticket.ticket_id).toBe(oldTicket.id)
  expect(deep.ticket.attention.question).toContain('workflow')
  expect(deep.worker_session.session_id).toBe(oldSession)

  const resourceView = await h.runTool(h.runtime.masterId, 'orchestrator_read', { resource: `session/${oldTicket.id}` }) as {
    ticket: { ticket_id: string }
  }
  expect(resourceView.ticket.ticket_id).toBe(oldTicket.id)

  // Nudge with clear_attention + steer clears stale attention, lifts waitsForPerson, and wakes the worker.
  const nudged = await h.runTool(h.runtime.masterId, 'orchestrator_ticket_manage', {
    op: 'steer',
    ticket_id: oldTicket.id,
    instruction: '已改用 Codex CLI，请直接继续并汇报。',
    clear_attention: true,
  }) as { nudged: boolean; cleared_attention: boolean }
  expect(nudged).toMatchObject({ nudged: true, cleared_attention: true })
  const afterNudge = h.runtime.store.tickets.get(oldTicket.id)!
  expect(afterNudge.attention).toBeUndefined()
  // settle-failure must NOT kill a steered ticket because wakes=true lifts waitsForPerson.
  const afterSteerSettle = await h.api('POST', `tickets/${oldTicket.id}/settle-failure`, {
    updatedAt: afterNudge.updatedAt,
    assignments: afterNudge.assignments.length,
    recover: false,
  })
  expect(afterSteerSettle.body).toEqual({ outcome: 'unchanged' })
  await h.runtime.idle()
  expect(deliveredTexts(oldSession).some(text => text.includes('已改用 Codex CLI'))).toBe(true)

  // Accepting a replacement ticket with supersedes_ticket_ids atomically closes the old ticket.
  const replacement = chat('new-task', '改用新工单继续合并和发版')
  h.runtime.receive(replacement)
  await h.runtime.pump()
  await h.runtime.idle()
  const routed = await h.runTool(h.runtime.masterId, 'orchestrator_route', {
    decisions: [{
      kind: 'accept',
      trigger_id: replacement.id,
      title: '继续合并并发布',
      worktree_name: 'continue-release',
      acknowledgement: '我来接手继续合并发版。',
      supersedes_ticket_ids: [oldTicket.id, 'nonexistent-ticket'],
    }],
  }) as { results: { ticket?: { ticket_id: string }; superseded?: string[]; skipped_supersedes?: string[] }[] }
  const newTicketId = routed.results[0]!.ticket!.ticket_id
  expect(routed.results[0]!.superseded).toEqual([oldTicket.id])
  expect(routed.results[0]!.skipped_supersedes).toEqual(['nonexistent-ticket'])
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended).toMatchObject({
    outcome: 'dropped',
    reason: expect.stringContaining(newTicketId),
  })

  // Replaying accept with supersedes_ticket_ids must be purely idempotent and NEVER re-drop an old ticket that later reopened.
  const reopenMsg = chat('reopen-old', '顺便补充一下旧单', 'chat:old-task')
  expect(h.runtime.receive(reopenMsg)).toBe('stored')
  await h.runtime.pump()
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended).toBeUndefined()
  const replayed = await h.runTool(h.runtime.masterId, 'orchestrator_route', {
    decisions: [{
      kind: 'accept',
      trigger_id: replacement.id,
      title: '继续合并并发布',
      worktree_name: 'continue-release',
      acknowledgement: '我来接手继续合并发版。',
      supersedes_ticket_ids: [oldTicket.id],
    }],
  }) as { results: { reason: string }[] }
  expect(replayed.results[0]!.reason).toContain('Already accepted')
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended).toBeUndefined()

  // Closing the replacement ticket directly with outcome=stopped + notify_text preserves resultOutcome='cancelled'.
  const closed = await h.runTool(h.runtime.masterId, 'orchestrator_ticket_manage', {
    op: 'close',
    ticket_id: newTicketId,
    outcome: 'stopped',
    reason: 'Cancelled by user',
    notify_text: '好的，这项发布任务我帮你先停掉啦。',
  }) as { closed: boolean }
  expect(closed.closed).toBe(true)
  expect(h.runtime.store.tickets.get(newTicketId)?.ended?.outcome).toBe('stopped')
  const stoppedResultId = key('chat-result', newTicketId, replacement.channel!.thread, replacement.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(stoppedResultId)).toMatchObject({
    resultOutcome: 'cancelled',
    text: '好的，这项发布任务我帮你先停掉啦。',
  })
})

it('schedules and executes clean main-session rotation with active-ticket handoff and updates KV.runtime.masterId', async () => {
  const chat = ownerChat()
  const origin = chat('keep-alive', '保持活跃的测试任务')
  const { ticket } = await h.acceptedTicket(origin)
  const originalMaster = h.runtime.masterId
  const masterAgent = h.agents.get(originalMaster)!

  // Calling rotate_main while main agent is running schedules rotation for idle transition.
  masterAgent.status = 'running'
  const scheduled = await h.runTool(originalMaster, 'orchestrator_session', {
    op: 'rotate_main',
    reason: 'session file oversized',
  }) as { status: string }
  expect(scheduled.status).toBe('scheduled')
  expect(h.runtime.masterId).toBe(originalMaster)

  // If inbox still has a queued message, rotation must defer without dropping it.
  const inbox = (masterAgent as unknown as { inbox: { nextTurn: unknown[]; nextStep: unknown[] } }).inbox
  inbox.nextStep.length = 0
  inbox.nextTurn.push({ id: 'queued-1', content: [{ type: 'text', text: 'pending' }] })
  const deferred = await h.runtime.sessionManager.rotateMainNow('inbox busy')
  expect(deferred.rotated).toBe(false)
  expect(h.runtime.masterId).toBe(originalMaster)
  inbox.nextTurn.length = 0

  // If creating the replacement session fails, masterId and KV must remain intact (no broken switch).
  const spy = vi.spyOn(h.runtime.sessions, 'ensure').mockRejectedValueOnce(new Error('disk full'))
  masterAgent.status = 'idle'
  await expect(h.runtime.sessionManager.rotateMainNow('simulate ensure failure')).rejects.toThrow('disk full')
  expect(h.runtime.masterId).toBe(originalMaster)
  expect(h.runtime.store.get(KV.runtime.masterId)).toBe(originalMaster)
  spy.mockRestore()

  // When main agent finishes its turn and goes idle with empty inbox, rotation runs automatically.
  masterAgent.status = 'running'
  await h.runTool(originalMaster, 'orchestrator_session', { op: 'rotate_main', reason: 'ready now' })
  masterAgent.status = 'idle'
  h.ctx.emit('agent/status', { agent: masterAgent, status: 'idle' } as never)
  await vi.waitFor(() => expect(h.runtime.masterId).not.toBe(originalMaster))

  const rotatedMaster = h.runtime.masterId
  expect(h.runtime.store.get(KV.runtime.masterId)).toBe(rotatedMaster)
  const newAgent = h.agents.get(rotatedMaster)!
  expect(newAgent).toBeDefined()
  // Confirm the rotated orchestrator session was decorated with orchestrator tools BEFORE masterId switched.
  expect(h.tools.get(rotatedMaster)?.has('orchestrator_session')).toBe(true)
  const injectedTexts = newAgent.inject.mock.calls.map(([msg]) =>
    msg.content.map(block => (block.type === 'text' ? block.text : '')).join(''))
  expect(injectedTexts.some(text => text.includes('orchestrator_session_handoff') && text.includes(ticket.id))).toBe(true)
})

it('prioritizes explicit human chat assessments ahead of backlogged ambient transcript evaluations', async () => {
  const chat = ownerChat()
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({
    ...settings,
    paused: true,
    policy: {
      ...settings.policy,
      sources: { ...settings.policy.sources, momo: { allowed: [{ id: 'owner' }], admission: {} } },
    },
  })

  // Queue ambient transcript triggers first, then an explicit chat message while paused.
  for (let i = 1; i <= 3; i++) {
    h.runtime.receive(momoTrigger({
      cursor: `tr-${i}`,
      id: `transcript:s1:1:${i}:abc${i}`,
      stream: 'transcripts',
      thread_id: `transcript:s1:s${i}`,
      actor_id: 'recorder',
      human: false,
      at: `2026-12-14T00:00:0${i}Z`,
      text: `环境闲聊片段 ${i}`,
      reply_allowed: false,
    }, 'http://127.0.0.1:18787'))
  }
  const explicit = chat('urgent-chat', '帮我查一下今天日程')
  h.runtime.receive(explicit)

  // Unpause: explicit chat trigger must be evaluated and delivered first.
  h.runtime.store.saveSettings({ ...h.runtime.store.settings(), paused: false })
  await h.runtime.pump()
  await h.runtime.idle()
  expect(h.candidates()[0]).toBe(explicit.id)

  // Even on a populated 5,000-row un-analyzed effect table, SQLite must pick effect_kind_priority_seq without temp B-tree.
  h.runtime.store.atomic(() => {
    for (let i = 0; i < 5000; i++) {
      h.runtime.effects.enqueue('assessment', `bulk-${i}`, { triggerId: `bulk-${i}` }, i % 10 === 0 ? 10 : 0)
    }
  })
  const plan = h.runtime.store.db.prepare(
    'EXPLAIN QUERY PLAN SELECT key, value, attempts, generation FROM effect WHERE kind = ? AND due <= ? ORDER BY priority DESC, seq LIMIT ?',
  ).all('assessment', Date.now() + 10_000, 4).map(row => String(row.detail)).join(' | ')
  expect(plan).toContain('effect_kind_priority_seq')
  expect(plan).not.toContain('TEMP B-TREE')
})

it('keeps orchestrator_ticket_manage(op=status) observational on a failed pending launch without relaunching it', async () => {
  const chat = ownerChat()
  const origin = chat('pending-fail', '检查未启动的失败工单')
  const { ticket } = await h.acceptedTicket(origin)
  // Simulate a failed launch where the latest assignment stayed pending with a failed report.
  const stored = h.runtime.store.tickets.get(ticket.id)!
  stored.assignments = [{
    id: 'a-pending-failed',
    state: 'pending',
    createdAt: stored.createdAt,
    report: { state: 'failed', summary: 'PrepareFailed: prepare command failed', at: stored.updatedAt },
  }]
  h.runtime.store.tickets.save(stored)

  const res = await h.runTool(h.runtime.masterId, 'orchestrator_ticket_manage', {
    op: 'status',
    ticket_id: ticket.id,
  }) as { action: string }
  expect(res.action).toBe('observed')
  expect(h.runtime.store.tickets.get(ticket.id)?.assignments).toHaveLength(1)
  expect(h.runtime.store.tickets.get(ticket.id)?.inputs).toHaveLength(0)
})

it('clears active-turn failedAnswers on linked steer acceptance and ordinary progress so delayed answers cannot clobber final ready chat-result', async () => {
  const chat = ownerChat()
  const origin = chat('steer-after-fail', '帮我修这个 bug 并交付')
  const { ticket, sessionId } = await h.acceptedTicket(origin)

  // Executor failure authorizes a failure answer on origin while keeping the ticket open.
  h.runtime.engine.report(ticket.id, {
    state: 'failed',
    summary: 'LlmError: WebSocket closed 1006',
    executorFailure: true,
    answers: origin.id,
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.failedAnswers).toContain(origin.id)

  // Owner sends a linked correction; worker reads it, acks it, and reports ordinary progress (without reply_to_trigger_id).
  const steer = momoTrigger({
    cursor: 'steer-1',
    id: 'steer-1',
    stream: 'chat',
    thread_id: origin.channel!.thread,
    parent_id: origin.channel!.address.messageId!,
    actor_id: 'owner',
    human: true,
    addressed: 'direct',
    at: '2026-12-14T00:01:00Z',
    text: '顺便把单测也跑完',
    reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.receive(steer)
  await h.runtime.idle()
  h.step(sessionId)
  await Promise.resolve()
  await h.runTool(sessionId, 'orchestrator_ack', { trigger_id: steer.id, text: '收到，连同单测一起处理。' })
  await h.runTool(sessionId, 'orchestrator_report', { state: 'progress', summary: '继续修复并跑单测中' })
  expect(h.runtime.store.tickets.get(ticket.id)?.failedAnswers ?? []).toEqual([])

  // A delayed main answer to origin must emit an intermediate progress reply, NEVER consume chat-result.
  const baseResultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '刚才遇到瞬断，正在按你的补充继续处理。',
  })
  expect(h.runtime.store.receipts.get(baseResultId)).toBeUndefined()
  expect(h.runtime.store.receipts.get(key('reply', origin.id, '刚才遇到瞬断，正在按你的补充继续处理。'))).toMatchObject({
    intermediate: true,
  })

  // Final ready report commits the verified completed chat-result cleanly and drains origin from ticket.answers.
  await h.runTool(sessionId, 'orchestrator_report', {
    state: 'ready',
    summary: '已修完并全部通过单测',
    result_text: '已经修完并跑通全部单测。',
  })
  expect(h.runtime.store.receipts.get(baseResultId)).toMatchObject({
    resultOutcome: 'completed',
    text: '已经修完并跑通全部单测。',
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.answers ?? []).not.toContain(origin.id)

  // A delayed origin failure answer arriving AFTER verified ready must reuse the completed receipt and enqueue ZERO extra replies.
  h.runtime.store.receipts.settle(h.runtime.store.receipts.get(baseResultId)!, 'sent')
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '迟到的旧失败解释，绝不能在成功之后再次推送。',
  })
  expect(h.runtime.store.receipts.get(key('reply', origin.id, '迟到的旧失败解释，绝不能在成功之后再次推送。'))).toBeUndefined()
  expect(h.runtime.store.receipts.waiting().filter(r => r.ticketId === ticket.id && r.kind === 'reply' && !r.intermediate)).toHaveLength(0)
})

it('scopes retried assignment chat-result key after an earlier failed answer so manual retry delivers its verified ready result', async () => {
  const chat = ownerChat()
  const origin = chat('manual-retry-result', '帮我跑一下发布检查')
  const { ticket } = await h.acceptedTicket(origin)

  // Assignment 1 fails and main commits a durable failed chat-result under the base key.
  h.runtime.engine.report(ticket.id, {
    state: 'failed',
    summary: 'PrepareFailed: temporary tool error',
    executorFailure: true,
    answers: origin.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '这次准备环境失败了，需要重试。',
  })
  const baseResultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(baseResultId)).toMatchObject({
    resultOutcome: 'failed',
    text: '这次准备环境失败了，需要重试。',
  })
  // Simulate the user already having seen the failed receipt ('sent') before triggering manual retry.
  h.runtime.store.receipts.settle(h.runtime.store.receipts.get(baseResultId)!, 'sent')

  // Manual retry starts Assignment 2 (clearing chatResultReplyId).
  await h.api('POST', `tickets/${ticket.id}/retry`)
  await h.runtime.idle()
  const retried = h.runtime.store.tickets.get(ticket.id)!
  expect(retried.assignments).toHaveLength(2)
  expect(retried.chatResultReplyId).toBeUndefined()
  const secondAssignment = latestAssignment(retried)!
  const secondSession = [...h.agents.keys()].find(id => id.includes(secondAssignment.id)) ?? [...h.agents.keys()].at(-1)!

  // Intermediate progress answer on Assignment 2 must NOT be swallowed by Assignment 1's failed receipt.
  await h.runTool(secondSession, 'orchestrator_report', {
    state: 'progress',
    summary: '重试中',
    reply_to_trigger_id: origin.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '已经在重新跑检查了。',
  })
  expect(h.runtime.store.receipts.get(key('reply', origin.id, '已经在重新跑检查了。'))).toMatchObject({
    intermediate: true,
  })

  // Assignment 2 finishes ready -> commits a new assignment-scoped durable chat-result with outcome completed.
  await h.runTool(secondSession, 'orchestrator_report', {
    state: 'ready',
    summary: '检查全部通过',
    result_text: '重试成功，发布检查全部通过。',
  })
  const finalTicket = h.runtime.store.tickets.get(ticket.id)!
  const scopedResultId = key('chat-result', ticket.id, secondAssignment.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(finalTicket.chatResultReplyId).toBe(scopedResultId)
  expect(h.runtime.store.receipts.get(scopedResultId)).toMatchObject({
    resultOutcome: 'completed',
    text: '重试成功，发布检查全部通过。',
  })
  // Duplicate result call reuses Assignment 2's completed receipt rather than Assignment 1's failed base receipt.
  const dup = await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'result',
    ticket_id: ticket.id,
    text: '重复结果',
  }) as { status: string }
  expect(dup.status).toBe('pending')
  expect(h.runtime.store.receipts.get(scopedResultId)?.text).toBe('重试成功，发布检查全部通过。')
})

it('prevents threadClosed(merged) from ending a ticket while a linked owner correction remains unresolved', async () => {
  const chat = ownerChat()
  const origin = chat('pr-linked-steer', '跟进 PR #42 直到合并')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const pr = { source: 'github', id: '42' }
  h.runtime.engine.bindThread(ticket.id, pr, true)
  await h.runTool(sessionId, 'orchestrator_report', { state: 'progress', summary: 'PR #42 已提交，等待合并' })
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()

  // Owner sends a linked correction before PR merges; worker has not acked/answered/handed back yet.
  const steer = momoTrigger({
    cursor: 'pr-steer',
    id: 'pr-steer',
    stream: 'chat',
    thread_id: origin.channel!.thread,
    parent_id: origin.channel!.address.messageId!,
    actor_id: 'owner',
    human: true,
    addressed: 'direct',
    at: '2026-12-14T00:05:00Z',
    text: '合并后顺便打个 tag 并核对日志',
    reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.receive(steer)
  await h.runtime.idle()
  h.step(sessionId)
  await Promise.resolve()

  // PR merges while linked correction is still unresolved -> ticket MUST stay open.
  h.runtime.engine.threadClosed(pr, 'merged', '2026-12-14T00:06:00Z')
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()

  // Once worker accepts the linked correction and reports ready, ticket closes cleanly as merged.
  await h.runTool(sessionId, 'orchestrator_ack', { trigger_id: steer.id, text: '收到，继续核对日志。' })
  await h.runTool(sessionId, 'orchestrator_report', {
    state: 'ready',
    summary: '已合并并核对日志',
    result_text: 'PR #42 已合并，日志也已核对完成。',
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.ended?.outcome).toBe('merged')
})

it('does not replay supersedes_ticket_ids even after reevaluate and ignore overwrite disposition.decisionId', async () => {
  const chat = ownerChat()
  const oldMsg = chat('old-supersede', '旧任务')
  const { ticket: oldTicket } = await h.acceptedTicket(oldMsg)
  const replacement = chat('new-supersede', '新替代任务')
  h.runtime.receive(replacement)
  await h.runtime.pump()
  await h.runtime.idle()

  // First accept supersedes oldTicket.
  const first = await h.runTool(h.runtime.masterId, 'orchestrator_route', {
    decisions: [{
      kind: 'accept',
      trigger_id: replacement.id,
      title: '新替代任务',
      worktree_name: 'new-supersede',
      acknowledgement: '收到，接手处理。',
      supersedes_ticket_ids: [oldTicket.id],
    }],
  }) as { results: { ticket?: { ticket_id: string }; superseded?: string[] }[] }
  expect(first.results[0]!.superseded).toEqual([oldTicket.id])
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended?.outcome).toBe('dropped')

  // Later oldTicket legitimately reopens, and replacement's origin trigger is reevaluated + ignored (overwriting disposition.decisionId).
  h.runtime.receive(chat('old-reopen', '旧任务还有补充', oldMsg.channel!.thread))
  await h.runtime.pump()
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended).toBeUndefined()
  expect(h.runtime.engine.reevaluate(replacement.id)).toBe(true)
  await h.runtime.pump()
  await h.runtime.idle()
  // disposition.decisionId is now the 'startedTicket' ignore decision, not the original accept decision.
  const disp = h.runtime.store.triggers.disposition(replacement.id)
  expect(h.runtime.store.decisions.get(disp?.decisionId ?? '')?.kind).toBe('ignore')

  // Replaying accept with supersedes_ticket_ids MUST detect the prior accept decision and leave oldTicket open.
  const replay = await h.runTool(h.runtime.masterId, 'orchestrator_route', {
    decisions: [{
      kind: 'accept',
      trigger_id: replacement.id,
      title: '新替代任务',
      worktree_name: 'new-supersede',
      acknowledgement: '收到，接手处理。',
      supersedes_ticket_ids: [oldTicket.id],
    }],
  }) as { results: { reason: string }[] }
  expect(replay.results[0]!.reason).toContain('Already accepted')
  expect(h.runtime.store.tickets.get(oldTicket.id)?.ended).toBeUndefined()
})

it('keeps final ready chat-result intact when delayed failure answer arrives before steer ack OR before steer on same assignment', async () => {
  // Variant A: failure -> linked steer -> delayed answer BEFORE ack/progress -> ack -> progress -> ready
  const chat = ownerChat()
  const originA = chat('steer-before-ack', '帮我完成发布脚本')
  const { ticket: ticketA, sessionId: sessionA } = await h.acceptedTicket(originA)
  h.runtime.engine.report(ticketA.id, {
    state: 'failed',
    summary: 'LlmError: WebSocket closed 1006',
    executorFailure: true,
    answers: originA.id,
  })
  const steerA = momoTrigger({
    cursor: 'steer-a',
    id: 'steer-a',
    stream: 'chat',
    thread_id: originA.channel!.thread,
    parent_id: originA.channel!.address.messageId!,
    actor_id: 'owner',
    human: true,
    addressed: 'direct',
    at: '2026-12-14T00:01:00Z',
    text: '把日志级别改成 info',
    reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.receive(steerA)
  await h.runtime.idle()

  // Delayed failure answer arrives BEFORE worker acks the steer: ticket is no longer waiting on a person, so MUST be intermediate!
  const baseA = key('chat-result', ticketA.id, originA.channel!.thread, originA.channel!.address.messageId ?? '')
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: originA.id,
    text: '刚刚连接闪断了一下，正在继续。',
  })
  expect(h.runtime.store.receipts.get(baseA)).toBeUndefined()
  expect(h.runtime.store.receipts.get(key('reply', originA.id, '刚刚连接闪断了一下，正在继续。'))).toMatchObject({
    intermediate: true,
  })

  h.step(sessionA)
  await Promise.resolve()
  await h.runTool(sessionA, 'orchestrator_ack', { trigger_id: steerA.id, text: '收到，调整日志级别。' })
  await h.runTool(sessionA, 'orchestrator_report', { state: 'progress', summary: '更新日志级别' })
  await h.runTool(sessionA, 'orchestrator_report', {
    state: 'ready',
    summary: '完成',
    result_text: '发布脚本已完成，日志级别已改为 info。',
  })
  expect(h.runtime.store.receipts.get(baseA)).toMatchObject({
    resultOutcome: 'completed',
    text: '发布脚本已完成，日志级别已改为 info。',
  })

  // Variant B: failure -> failed base receipt already sent -> linked steer on SAME assignment -> ack -> ready
  const originB = chat('steer-after-sent-fail', '帮我部署测试环境')
  const { ticket: ticketB, sessionId: sessionB } = await h.acceptedTicket(originB)
  h.runtime.engine.report(ticketB.id, {
    state: 'failed',
    summary: 'PrepareFailed: missing token',
    executorFailure: true,
    answers: originB.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: originB.id,
    text: '部署前缺少 token 失败了。',
  })
  const baseB = key('chat-result', ticketB.id, originB.channel!.thread, originB.channel!.address.messageId ?? '')
  h.runtime.store.receipts.settle(h.runtime.store.receipts.get(baseB)!, 'sent')

  const steerB = momoTrigger({
    cursor: 'steer-b',
    id: 'steer-b',
    stream: 'chat',
    thread_id: originB.channel!.thread,
    parent_id: originB.channel!.address.messageId!,
    actor_id: 'owner',
    human: true,
    addressed: 'direct',
    at: '2026-12-14T00:02:00Z',
    text: '我已补好 token，继续部署',
    reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.receive(steerB)
  await h.runtime.idle()
  h.step(sessionB)
  await Promise.resolve()
  await h.runTool(sessionB, 'orchestrator_ack', { trigger_id: steerB.id, text: '收到，继续部署。' })
  await h.runTool(sessionB, 'orchestrator_report', {
    state: 'ready',
    summary: '部署完成',
    result_text: '测试环境部署已完成。',
  })
  const finalB = h.runtime.store.tickets.get(ticketB.id)!
  expect(finalB.chatResultReplyId).toBeDefined()
  expect(finalB.chatResultReplyId).not.toBe(baseB)
  expect(h.runtime.store.receipts.get(finalB.chatResultReplyId!)).toMatchObject({
    resultOutcome: 'completed',
    text: '测试环境部署已完成。',
  })
})

it('delivers delayed second-retry failure after resume without reusing the first failure receipt, and withdraws superseded pending failures on retry', async () => {
  const chat = ownerChat()
  // Part 1: failed receipt (sent) -> retry -> second failure (A2) -> new turn resumes (A3) -> ready -> delayed answer(origin)
  const origin = chat('retry-fail-then-resume', '帮我核查第一项')
  const { ticket } = await h.acceptedTicket(origin)
  h.runtime.engine.report(ticket.id, {
    state: 'failed',
    summary: 'attempt 1 failed',
    executorFailure: true,
    answers: origin.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '第一次尝试失败。',
  })
  const baseId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  h.runtime.store.receipts.settle(h.runtime.store.receipts.get(baseId)!, 'sent')

  await h.api('POST', `tickets/${ticket.id}/retry`)
  await h.runtime.idle()
  const a2 = latestAssignment(h.runtime.store.tickets.get(ticket.id)!)!
  const session2 = [...h.agents.keys()].find(id => id.includes(a2.id)) ?? [...h.agents.keys()].at(-1)!
  await h.runTool(session2, 'orchestrator_report', {
    state: 'failed',
    summary: 'attempt 2 failed',
    reply_to_trigger_id: origin.id,
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.ended?.outcome).toBe('failed')

  // New turn on the same thread resumes as Assignment 3 and finishes ready.
  const secondTurn = chat('second-turn', '改查第二项', origin.channel!.thread)
  h.runtime.receive(secondTurn)
  await h.runtime.idle()
  const a3 = latestAssignment(h.runtime.store.tickets.get(ticket.id)!)!
  const session3 = [...h.agents.keys()].find(id => id.includes(a3.id)) ?? [...h.agents.keys()].at(-1)!
  h.step(session3)
  await Promise.resolve()
  await h.runTool(session3, 'orchestrator_report', {
    state: 'ready',
    summary: '第二项已完成',
    result_text: '第二项已核查完成。',
  })
  const secondReceiptId = h.runtime.store.tickets.get(ticket.id)!.chatResultReplyId!

  // Delayed answer for A2's failure must emit under A2's scoped receipt (NOT reuse A1's baseId) and drain answers/failedAnswers.
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '第二次重试也失败了。',
  })
  const a2ScopedId = key('chat-result', ticket.id, a2.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.receipts.get(a2ScopedId)).toMatchObject({
    resultOutcome: 'failed',
    text: '第二次重试也失败了。',
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.answers ?? []).not.toContain(origin.id)
  expect(h.runtime.store.tickets.get(ticket.id)?.failedAnswers ?? []).not.toContain(origin.id)
  expect(h.runtime.store.tickets.get(ticket.id)?.chatResultReplyId).toBe(secondReceiptId)

  // Duplicate delayed answer reuses A2's scoped receipt cleanly.
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: origin.id,
    text: '重复转述第二次失败',
  })
  expect(h.runtime.store.receipts.get(a2ScopedId)?.text).toBe('第二次重试也失败了。')

  // Part 2: An in-flight pending failed receipt is NEVER deleted/reused on retry; A2 allocates a distinct receipt ID
  // so settling A1's in-flight failure can never falsely mark A2's verified success receipt as sent.
  const originPending = chat('pending-fail-immutable', '测试在途失败回执不复用 ID')
  const { ticket: pendingTicket } = await h.acceptedTicket(originPending)
  h.runtime.engine.report(pendingTicket.id, {
    state: 'failed',
    summary: 'transient outage',
    executorFailure: true,
    answers: originPending.id,
  })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: originPending.id,
    text: '刚才服务抖动失败了。',
  })
  const pendingBaseId = key('chat-result', pendingTicket.id, originPending.channel!.thread, originPending.channel!.address.messageId ?? '')
  const pendingBaseReceipt = h.runtime.store.receipts.get(pendingBaseId)!
  expect(pendingBaseReceipt.status).toBe('pending')

  await h.api('POST', `tickets/${pendingTicket.id}/retry`)
  await h.runtime.idle()
  expect(h.runtime.store.receipts.get(pendingBaseId)?.status).toBe('pending')
  const retryA2 = latestAssignment(h.runtime.store.tickets.get(pendingTicket.id)!)!
  const retrySession2 = [...h.agents.keys()].find(id => id.includes(retryA2.id)) ?? [...h.agents.keys()].at(-1)!
  await h.runTool(retrySession2, 'orchestrator_report', {
    state: 'ready',
    summary: '重试成功',
    result_text: '重试成功，已交付验证结果。',
  })
  const retryResultId = h.runtime.store.tickets.get(pendingTicket.id)!.chatResultReplyId!
  expect(retryResultId).not.toBe(pendingBaseId)
  // Simulating A1's in-flight delivery finishing after A2 queued its success must ONLY settle A1, leaving A2 pending!
  h.runtime.store.receipts.settle(pendingBaseReceipt, 'sent')
  expect(h.runtime.store.receipts.get(pendingBaseId)?.status).toBe('sent')
  expect(h.runtime.store.receipts.get(retryResultId)).toMatchObject({
    status: 'pending',
    resultOutcome: 'completed',
    text: '重试成功，已交付验证结果。',
  })
})

it('auto-rotates main session on repeated max-tokens truncations and consecutive evaluation timeouts with cooldown protection', async () => {
  const prevCooldown = process.env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS
  process.env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS = '600000'
  try {
    const initialMaster = h.runtime.masterId
    const masterAgent = h.agents.get(initialMaster)!
    masterAgent.status = 'idle'

    // 1. First max-tokens turn alone does NOT rotate immediately.
    h.runtime.sessionManager.observeMasterTurnEnd(initialMaster, 'max-tokens')
    expect(h.runtime.masterId).toBe(initialMaster)

    // 2. Second consecutive max-tokens turn schedules and executes automatic recovery rotation when idle.
    h.runtime.sessionManager.observeMasterTurnEnd(initialMaster, 'max-tokens')
    await vi.waitFor(() => expect(h.runtime.masterId).not.toBe(initialMaster))
    const rotatedMaster = h.runtime.masterId
    expect(h.runtime.store.get(KV.runtime.masterId)).toBe(rotatedMaster)

    // 3. Cooldown prevents immediate thrashing from consecutive timeout decisions inside the 10-minute window.
    h.runtime.sessionManager.observeDecision('unavailable', ['timeout'])
    h.runtime.sessionManager.observeDecision('unavailable', ['timeout'])
    await new Promise(resolve => setTimeout(resolve, 20))
    expect(h.runtime.masterId).toBe(rotatedMaster)

    // 4. With cooldown lowered to 0, two consecutive eval timeouts trigger recovery rotation cleanly.
    process.env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS = '0'
    h.runtime.sessionManager.observeDecision('unavailable', ['timeout'])
    h.runtime.sessionManager.observeDecision('unavailable', ['timeout'])
    await vi.waitFor(() => expect(h.runtime.masterId).not.toBe(rotatedMaster))

    // 5. Privacy-safe masterTelemetry reports structural fields without leaking user/assistant text.
    const telemetry = h.runtime.sessionManager.masterTelemetry()
    expect(telemetry).toMatchObject({
      sessionId: h.runtime.masterId,
      status: 'idle',
      inboxPending: 0,
      consecutiveMaxTokensTurns: 0,
      compactionFailures: 0,
    })
  } finally {
    if (prevCooldown === undefined) delete process.env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS
    else process.env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS = prevCooldown
  }
})
