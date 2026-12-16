/** Session tool registration, role-scoped resource reads, and routing/settings tool contracts. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { TICKET_STATES } from '../src/app/cards.ts'
import { builtInBase, builtInParts, defaultPrompts } from '../src/app/prompts.ts'
import { momoTrigger } from '../src/sources/momo.ts'
import { key, UserError } from '../src/core/index.ts'
import { KV } from '../src/kv.ts'
import { RESOURCES } from '../src/app/resources.ts'
import { CliError, Commands } from '../src/infra/commands.ts'
import { IM_WORDS, NOTE_WORDS } from '../src/infra/text.ts'
import { CHAT, feishu, startRuntime, type Host } from './fixtures/host.ts'

let h: Host
beforeEach(async () => { h = await startRuntime() })
afterEach(async () => { await h.stop() })
const words = (count: number) => Array.from({ length: count }, () => 'word').join(' ')
const read = (resource: string, page: { offset?: number; limit?: number } = {}) =>
  h.runTool(h.runtime.masterId, 'orchestrator_read', { resource, ...page })

it('reads the lists, a ticket, a decision, the settings, the prompts and the models as resources', async () => {
  const { ticket, trigger } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  await h.acceptedTicket(feishu('2', '@bot 再修一个'))
  const tickets = await read('tickets', { limit: 1 })
  expect(tickets).toEqual({ items: [expect.objectContaining({ ticket_id: expect.any(String), state: 'working' })], next_offset: 1 })
  expect(await read('tickets', { offset: 1 })).toMatchObject({ items: [expect.objectContaining({ ticket_id: ticket.id })], next_offset: null })
  const triggers = await read('triggers') as { items: { trigger_id: string }[] }
  expect(triggers.items.map(item => item.trigger_id)).toEqual([expect.any(String), trigger.id])
  expect(await read('threads')).toMatchObject({ items: expect.arrayContaining([expect.objectContaining({ tickets: [ticket.id] })]) })
  const decisions = await read('decisions') as { items: { decision_id: string; read: string }[] }
  const accepted = expect.objectContaining({ kind: 'accept', ticket_id: ticket.id, trigger_ids: [trigger.id], read: expect.stringMatching(/^decision\//) })
  expect(decisions.items).toContainEqual(accepted)
  expect(await read(decisions.items.at(-1)!.read)).toMatchObject({ kind: 'accept', ticket_id: ticket.id, mandate: { strength: 'explicit' } })
  expect(await read(`ticket/${ticket.id}`)).toMatchObject({ ticket_id: ticket.id, state: 'working', directory: ticket.execution!.directory,
    trigger_id: trigger.id, assignments: { items: [expect.objectContaining({ state: 'running' })] }, assignment: `ticket/${ticket.id}/assignment` })
  // The settings name each block's revision and hold the small blocks; a block reads whole by the name a save takes.
  const settings = await read('settings')
  expect(settings).toMatchObject({ eval: { value: { mode: 'auto' } }, policy: { revision: expect.any(Number), allowed: { feishu: 1, github: 1 }, read: 'settings/policy' },
    pause: { value: { paused: false } }, sources: expect.arrayContaining([expect.objectContaining({ id: 'github', read: 'settings/source:github' })]) })
  expect(JSON.stringify(settings)).not.toContain('ou_alice')
  for (const block of ['policy', 'eval', 'executor', 'pause', 'source:github']) {
    const page = await read(`settings/${block}`) as { text: string }
    expect(JSON.parse(page.text)).toEqual({ block, revision: h.runtime.store.blockRevision(block as 'policy'), value: h.runtime.settings.block(block).value })
  }
  expect(JSON.parse((await read('settings/policy') as { text: string }).text).value.sources.feishu.allowed).toEqual([{ id: 'ou_alice', name: 'Alice' }])
  await expect(read('settings/source:retired')).rejects.toThrow('Unknown settings block')
  const skills = { built_in: ['dsh-superagent-feishu', 'dsh-superagent-github'], team: [] }
  expect(await read('prompts')).toMatchObject({ revision: 0, read: 'prompts/0', skills, items: [expect.objectContaining({ revision: 0 })], next_offset: null })
  const models = [{ id: 'm1', name: 'One' }, { id: 'm2', name: 'Two' }]
  const catalog = { default: { provider: 'p', model: 'm1' }, groups: [{ id: 'p', name: 'Provider', models }], failures: [] }
  Object.assign(h.controller, { modelCatalog: vi.fn(async () => catalog) })
  expect(await read('models')).toMatchObject({ providers: [{ id: 'p', count: 2, read: 'models/p' }], roles: expect.any(Object) })
  expect(await read('models/p', { limit: 1 })).toEqual({ items: [models[0]], next_offset: 1 })
  await expect(read('ticket')).rejects.toThrow('Unknown context resource')
  // A list page holds at most 50 items, the prompt history too.
  const config = h.runtime.prompts.current().config
  for (let revision = 0; revision < 51; revision++) h.runtime.prompts.save({ ...config, scope: `Scope ${revision}.` }, revision, 'panel')
  expect(await read('prompts', { limit: 8000 })).toMatchObject({ items: expect.objectContaining({ length: 50 }), next_offset: 50 })
})

it('lists in prompts the built-in parts whose text changed since the team overrode them, and the built-in parts in prompts/defaults', async () => {
  const read = (resource: string, offset = 0) => h.runTool(h.runtime.masterId, 'orchestrator_read', { resource, offset, limit: 8000 })
  expect(await read('prompts')).not.toHaveProperty('default_changed')
  // An override edited from the built-in text of an earlier version.
  h.runtime.prompts.save({ ...defaultPrompts(), overrides: { 'runtime/dispatch': { text: '## dispatch\nOurs.', base: 'earlier' } } }, 0, 'panel')
  expect(await read('prompts')).toMatchObject({ default_changed: ['runtime/dispatch'] })
  // A text page at a time, which the whole text joins.
  let text = '', offset: number | null = 0
  while (offset !== null) {
    const page = await read('prompts/defaults', offset) as { text: string; next_offset: number | null }
    text += page.text; offset = page.next_offset
  }
  const defaults = JSON.parse(text) as { parts: Record<string, string> }
  expect(defaults.parts).toEqual(Object.fromEntries(Object.entries(builtInParts()).map(([key, part]) => [key, part.text])))
})

it('saves with the prompt save tool an override without its base, refuses a part no version has, and drops a removed one read back', async () => {
  const save = (overrides: Record<string, unknown>) => h.runTool(h.runtime.masterId, 'orchestrator_prompts_save',
    { config: { ...defaultPrompts(), overrides }, baseRevision: h.runtime.prompts.current().revision })
  await expect(save({ constructor: { text: 'x' } })).rejects.toThrow(new UserError('unknownPromptPart', { part: 'constructor' }))
  await save({ 'runtime/dispatch': { text: '## dispatch\nOurs.' } })
  const dispatch = { text: '## dispatch\nOurs.', base: builtInBase(builtInParts()['runtime/dispatch'].text) }
  expect(h.runtime.prompts.current().config.overrides).toEqual({ 'runtime/dispatch': dispatch })
  // The saved version overrides a part this version no longer has: saving back the configuration as read drops it.
  const { revision } = h.runtime.prompts.current(), read = { ...defaultPrompts(), overrides: { 'runtime/dispatch': dispatch,
    'runtime/retired': { text: 'Old.', base: 'b' } } }
  h.runtime.store.set(KV.prompts.version(revision + 1), { revision: revision + 1, previousRevision: revision, savedAt: '', source: 'panel', config: read })
  h.runtime.store.set(KV.prompts.revision, revision + 1)
  await h.runTool(h.runtime.masterId, 'orchestrator_prompts_save', { config: read, baseRevision: revision + 1 })
  expect(h.runtime.prompts.current().config.overrides).toEqual({ 'runtime/dispatch': dispatch })
  // The tool describes the overrides once, in its schema.
  const tool = h.tools.get(h.runtime.masterId)!.get('orchestrator_prompts_save') as unknown as { description: string }
  expect(tool.description).not.toContain('overrides')
})

it('keeps the main Session\'s resources from an Executor Session, which lists only its own', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  for (const resource of ['tickets', 'triggers', 'threads', 'decisions', 'settings', 'prompts', 'models']) {
    await expect(h.runTool(sessionId, 'orchestrator_read', { resource })).rejects.toThrow('belongs to the main Session')
  }
  expect(await h.runTool(sessionId, 'orchestrator_read', { resource: `ticket/${ticket.id}` })).toMatchObject({ ticket_id: ticket.id })
  type Registered = { description: string; parameters: { properties: { resource: { description: string } } } }
  const registered = h.tools.get(sessionId)!.get('orchestrator_read') as unknown as Registered
  const offered = registered.description + registered.parameters.properties.resource.description
  for (const { name, executor } of RESOURCES) expect(offered.includes(`${name}:`), name).toBe(!!executor)
  expect(offered).not.toMatch(/preview/i)
})

it('answers every routing tool in one shape: the decision it recorded, why, and the ticket card', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const card = expect.objectContaining({ ticket_id: ticket.id })
  const run = (name: string, args: unknown) => h.runTool(h.runtime.masterId, name, args)
  const route = async (item: Record<string, unknown>) => ((await run('orchestrator_route', { decisions: [item] })).results as unknown[])[0]
  const other = feishu('3', '@bot 顺便看看这个')
  h.runtime.receive(other); await h.runtime.idle()
  expect(await route({ kind: 'attach', ticket_id: ticket.id, trigger_id: other.id })).toEqual({ trigger_id: other.id, kind: 'attach',
    reason: expect.any(String), ticket: card })
  const status = await run('orchestrator_ticket_request_status', { ticket_id: ticket.id })
  expect(status).toEqual({ reason: 'The worker is not waiting; nothing was sent', ticket: card })
  await h.runTool(sessionId, 'orchestrator_report', { state: 'failed', summary: 'The build broke.' })
  expect(await run('orchestrator_ticket_retry', { ticket_id: ticket.id })).toEqual({ reason: 'Started a new assignment', ticket: card })
  const chatter = feishu('4', '@bot 谢谢')
  h.runtime.receive(chatter); await h.runtime.idle()
  expect(await route({ kind: 'ignore', trigger_id: chatter.id, reason: 'thanks' })).toEqual({ trigger_id: chatter.id, kind: 'ignore', decision: 'ignore',
    reason: 'thanks' })
  // A stop needs the person's stop message, which the gate judges; the ticket keeps the reason given.
  await expect(run('orchestrator_route', { decisions: [{ kind: 'stop', ticket_id: ticket.id, reason: 'Not needed after all' }] })).rejects.toThrow()
  expect(h.runtime.store.tickets.get(ticket.id)!.ended).toBeUndefined()
  const request = feishu('5', '@bot 不用修了')
  h.runtime.receive(request); await h.runtime.idle()
  const stopped = await route({ kind: 'stop', ticket_id: ticket.id, trigger_id: request.id, reason: 'Not needed after all' }) as { ticket: { state: string } }
  const ended = expect.objectContaining({ by: 'human', reason: 'Not needed after all' })
  expect(stopped).toEqual({ trigger_id: request.id, kind: 'stop', decision: 'stop', reason: 'Not needed after all',
    ticket: expect.objectContaining({ ticket_id: ticket.id, state: 'stopped', ended }) })
  expect(TICKET_STATES).toContain(stopped.ticket.state)
})

it('routes several triggers in one call, in order, and answers a refused or failed item without undoing the others', async () => {
  const { ticket } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const thanks = feishu('2', '@bot 谢谢'), request = feishu('3', '@bot 另一个问题'), other = feishu('4', '@bot 顺便看看这个'), more = feishu('6', '@bot 还有这个')
  for (const trigger of [thanks, request, other, more]) h.runtime.receive(trigger)
  await h.runtime.idle()
  // One attach fails unexpectedly, as a busy database would.
  const attach = h.runtime.engine.attach.bind(h.runtime.engine)
  vi.spyOn(h.runtime.engine, 'attach').mockImplementation((ticketId, triggerId, note) => {
    if (triggerId === more.id) throw new Error('database is locked')
    return attach(ticketId, triggerId, note)
  })
  const { results } = await h.runTool(h.runtime.masterId, 'orchestrator_route', { decisions: [
    { kind: 'ignore', trigger_id: thanks.id, reason: 'Thanks only.' },
    // A stop without its ticket is refused, alone.
    { kind: 'stop', trigger_id: request.id },
    { kind: 'accept', trigger_id: request.id, title: 'Other', worktree_name: 'fix-other', acknowledgement: '收到。' },
    { kind: 'attach', trigger_id: other.id, ticket_id: 'no-such-ticket' },
    { kind: 'attach', trigger_id: more.id, ticket_id: ticket.id },
  ] }) as { results: Record<string, unknown>[] }
  expect(results).toEqual([
    { trigger_id: thanks.id, kind: 'ignore', decision: 'ignore', reason: 'Thanks only.' },
    { trigger_id: request.id, kind: 'stop', refused: 'stop needs ticket_id' },
    expect.objectContaining({ trigger_id: request.id, kind: 'accept', decision: 'accept', ticket: expect.objectContaining({ title: 'Other' }) }),
    { trigger_id: other.id, kind: 'attach', refused: 'Unknown ticket' },
    // An unexpected failure recorded nothing, which the item may be sent again for.
    { trigger_id: more.id, kind: 'attach', refused: 'Not recorded: database is locked; retry this item' },
  ])
  expect(h.runtime.store.tickets.list()).toHaveLength(2)
})

it('refuses alone an item that lacks a field its kind needs or breaks a field\'s limit, naming the field, and ignores unused fields', async () => {
  const triggers = ['2', '3', '4', '5', '6'].map(id => feishu(id, `@bot 请求 ${id}`))
  for (const trigger of triggers) h.runtime.receive(trigger)
  await h.runtime.idle()
  const [a, b, c, d, e] = triggers.map(trigger => trigger.id) as [string, string, string, string, string]
  const accept = { kind: 'accept', title: 'Fix', acknowledgement: '收到。' }
  const { results } = await h.runTool(h.runtime.masterId, 'orchestrator_route', { decisions: [
    { ...accept, trigger_id: a },
    { ...accept, trigger_id: b, worktree_name: 'one-two-three-four-five' },
    { ...accept, trigger_id: c, worktree_name: 'fix-c', note: words(NOTE_WORDS + 1) },
    { ...accept, trigger_id: d, worktree_name: 'fix-d', title: '' },
    // Fields of another kind, null or not, are left unread.
    { kind: 'ignore', trigger_id: e, reason: 'chat', ticket_id: null, title: null, note: null },
  ] }) as { results: Record<string, unknown>[] }
  expect(results).toEqual([
    { trigger_id: a, kind: 'accept', refused: 'accept needs worktree_name' },
    { trigger_id: b, kind: 'accept', refused: expect.stringMatching(/^worktree_name: /) },
    { trigger_id: c, kind: 'accept', refused: expect.stringMatching(new RegExp(`^note: .*${NOTE_WORDS} words`)) },
    { trigger_id: d, kind: 'accept', refused: 'accept needs title' },
    { trigger_id: e, kind: 'ignore', decision: 'ignore', reason: 'chat' },
  ])
  expect(h.runtime.store.tickets.list()).toEqual([])
})

it('decides a candidate\'s batch with its card\'s trigger: a second accept keeps the first, and no other decision contradicts it', async () => {
  await h.runtime.settings.pause(true, 'panel')
  const first = feishu('1', '@bot 首页的标题'), second = feishu('2', '@bot 改成“浏览网页”', { root_id: 'om_1' })
  h.runtime.receive(first); h.runtime.receive(second)
  await h.runtime.settings.pause(false, 'panel')
  await h.runtime.pump(); await h.runtime.idle()
  const accept = { kind: 'accept', worktree_name: 'retitle', acknowledgement: '收到。' }
  const { results } = await h.runTool(h.runtime.masterId, 'orchestrator_route', { decisions: [
    { ...accept, trigger_id: first.id, title: 'Retitle' },
    { ...accept, trigger_id: second.id, title: 'Another title' },
    { kind: 'ignore', trigger_id: second.id, reason: 'chat' },
  ] }) as { results: { ticket?: { ticket_id: string } }[] }
  const ticketId = results[0]!.ticket!.ticket_id
  expect(results).toEqual([
    expect.objectContaining({ trigger_id: first.id, decision: 'accept' }),
    expect.objectContaining({ trigger_id: second.id, decision: 'accept', reason: `Already accepted as ${ticketId}; title and acknowledgement unchanged` }),
    { trigger_id: second.id, kind: 'ignore', refused: `Decided in this call with ${first.id}, whose Decision took its batch` },
  ])
  expect(h.runtime.store.tickets.get(ticketId)!.title).toBe('Retitle')
})

it('states each routing field\'s limit in its description, which the schema leaves to the item\'s check', () => {
  type Schema = { parameters: { properties: { decisions: { items: { properties: Record<string, { description?: string }> } } } } }
  const fields = (h.tools.get(h.runtime.masterId)!.get('orchestrator_route') as unknown as Schema).parameters.properties.decisions.items.properties
  const limits: Record<string, string[]> = { title: ['200 characters'], worktree_name: ['kebab-case', '32 characters'],
    acknowledgement: [`${IM_WORDS} words`], note: [`${NOTE_WORDS} words`, 'Never add implementation instructions'], reason: ['500 characters'] }
  for (const [field, phrases] of Object.entries(limits)) for (const phrase of phrases) expect(fields[field]!.description, field).toContain(phrase)
})

it('stops one follow-up for each ticket it reached, in one call', async () => {
  const one = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const two = await h.acceptedTicket(feishu('3', '@bot 另一件事'))
  // The second ticket follows the first's thread too, so a person's stop there reaches both.
  h.runtime.engine.bindThread(two.ticket.id, { source: 'feishu', id: `${CHAT}:om_1` }, false)
  const stop = feishu('7', '都先停一下', { mentions: [], root_id: 'om_1' })
  h.runtime.receive(stop); await h.runtime.idle()
  const { results } = await h.runTool(h.runtime.masterId, 'orchestrator_route', { decisions: [
    { kind: 'stop', trigger_id: stop.id, ticket_id: one.ticket.id }, { kind: 'stop', trigger_id: stop.id, ticket_id: two.ticket.id }] }) as
    { results: Record<string, unknown>[] }
  expect(results.map(result => result.decision)).toEqual(['stop', 'stop'])
  expect([one, two].map(item => h.runtime.store.tickets.get(item.ticket.id)!.ended?.outcome)).toEqual(['stopped', 'stopped'])
})

it('ignores a proactive candidate from its card beside other decisions, marked so, and leaves accepting one to an assessment', async () => {
  const chat = feishu('2', '中午吃什么', { mentions: [] }), thanks = feishu('3', '@bot 谢谢'), proposal = feishu('4', '把标题改短一点', { mentions: [] })
  for (const trigger of [chat, thanks, proposal]) h.runtime.receive(trigger)
  await h.runtime.pump(); await h.runtime.idle()
  const { results } = await h.runTool(h.runtime.masterId, 'orchestrator_route', { decisions: [
    { kind: 'ignore', trigger_id: chat.id, reason: 'Lunch chat.' },
    { kind: 'ignore', trigger_id: thanks.id, reason: 'Thanks only.' },
    { kind: 'accept', trigger_id: proposal.id, title: 'Shorter title', worktree_name: 'short-title', acknowledgement: '收到。' },
  ] }) as { results: Record<string, unknown>[] }
  expect(results).toEqual([
    { trigger_id: chat.id, kind: 'ignore', decision: 'ignore', reason: 'Ignored from its card, without a rule assessment; Lunch chat.' },
    { trigger_id: thanks.id, kind: 'ignore', decision: 'ignore', reason: 'Thanks only.' },
    { trigger_id: proposal.id, kind: 'accept', refused: expect.stringContaining('assess proactive candidates with orchestrator_eval') },
  ])
})

it('keeps a blocked direct chat actionable with a question or a verified partial answer', async () => {
  const origin = momoTrigger({ cursor: '1', id: 'review', stream: 'chat', thread_id: 'chat:review',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-12T15:36:00Z', text: '再看看群里的进展', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const report = (args: Record<string, unknown>) => h.runTool(sessionId, 'orchestrator_report', args)
  await expect(report({ state: 'blocked', summary: 'Could not read the group.' })).rejects.toThrow('human_action')
  const question = '可以用之前授权的本人身份只读复查吗？'
  await report({ state: 'blocked', summary: '新消息尚未读取。', human_action: question, question_for_trigger_id: origin.id })
  const attention = h.runtime.store.tickets.get(ticket.id)!.attention!
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'attention', ticket_id: ticket.id, human_action: question, text: question })
  expect(h.runtime.store.receipts.get(key('attention-reply', attention.id))).toMatchObject({ attentionId: attention.id, channel: origin.channel, text: question })
  await report({ state: 'failed', summary: '服务暂时不可用。上次核实的是两项。', human_action: null, reply_to_trigger_id: origin.id })
  expect(h.runtime.store.tickets.get(ticket.id)?.answers).toContain(origin.id)
  expect(h.runtime.store.tickets.get(ticket.id)?.ended?.outcome).toBe('failed')
  const view = async () => (await h.api('GET', `tickets/${ticket.id}`)).body
  expect((await view()).pendingAnswerTriggerIds).toEqual([origin.id])
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: origin.id, text: '上次核实的是两项。' })
  expect((await view()).resultDelivery).toBe('pending')
  expect(h.runtime.store.receipts.get(h.runtime.store.tickets.get(ticket.id)!.chatResultReplyId!))
    .toMatchObject({ resultOutcome: 'failed', channel: origin.channel, text: '上次核实的是两项。' })
})

it('commits the durable ready reply when a deferred unmerged close ends the ticket', async () => {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const origin = momoTrigger({ cursor: '1', id: 'close', stream: 'chat', thread_id: 'chat:close',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-12T15:36:00Z', text: '复查 PR', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const pr = { source: 'github', id: '12' }
  h.runtime.engine.bindThread(ticket.id, pr, true)
  h.runtime.engine.threadClosed(pr, 'closed', '2020-01-01T00:00:00Z')
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()
  await h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: 'checked', result_text: '已关闭，未合并。' })
  const updated = h.runtime.store.tickets.get(ticket.id)!
  expect(updated.ended?.outcome).toBe('closed')
  expect(h.runtime.store.receipts.get(updated.chatResultReplyId!)).toMatchObject({
    status: 'pending', channel: origin.channel, text: '已关闭，未合并。', resultOutcome: 'completed',
  })
  expect(() => h.runtime.engine.reply({ purpose: 'result', ticketId: ticket.id, text: 'duplicate' }))
    .toThrow(new UserError('notReady'))
})

it('answers a MoMo follow-up in its own chat and preserves the worker’s exact authorization instructions', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 接入飞书'))
  const followup = momoTrigger({ cursor: '2', id: 'question', stream: 'chat', thread_id: 'chat:followup',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-12T13:51:44Z', text: '我在哪里授权', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.store.triggers.save(followup)
  const attach = { kind: 'attach', trigger_id: followup.id, ticket_id: ticket.id }
  const reply = '还没有登录链接，我去确认这个机器人能否读取该群。'
  await expect(h.route(attach)).rejects.toThrow('needs acknowledgement')
  expect(h.runtime.store.tickets.get(ticket.id)!.inputs).toHaveLength(0)
  await h.route({ ...attach, acknowledgement: reply })
  const receipt = h.runtime.store.receipts.get(key('ack', followup.id))
  expect(receipt).toMatchObject({ kind: 'acknowledgement', channel: followup.channel, text: reply, ticketId: ticket.id })
  expect(h.runtime.store.tickets.get(ticket.id)!.inputs).toEqual([expect.objectContaining({ triggerId: followup.id })])
  const workerAck = await h.runTool(sessionId, 'orchestrator_ack', { trigger_id: followup.id, text: '重复确认。' })
  expect(workerAck).toMatchObject({ reused: true })

  const question = '请在本条聊天回复「使用群机器人」。手机和 Mac 都可以在这里回复。'
  await h.runTool(sessionId, 'orchestrator_report', { state: 'blocked', summary: '等待选择读取身份。',
    human_action: question, question_for_trigger_id: followup.id, reply_to_trigger_id: followup.id })
  const attention = h.runtime.store.tickets.get(ticket.id)!.attention!
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'attention', ticket_id: ticket.id,
    human_action: question, text: '目前没有生成链接。' })
  expect(h.runtime.store.receipts.get(key('attention-reply', attention.id))).toMatchObject({
    channel: followup.channel, text: `目前没有生成链接。\n\n${question}`,
  })
})

function ownerChat() {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  return (id: string, text: string, parent_id?: string, thread_id = 'chat:optimize') =>
    momoTrigger({ cursor: id, id, stream: 'chat', thread_id, parent_id,
      actor_id: 'owner', human: true, addressed: 'direct', at: '2026-12-14T00:00:00Z', text, reply_allowed: true,
    }, 'http://127.0.0.1:18787')
}

it.each([false, true])('keeps linked owner corrections on one task, blocked=%s', async blocked => {
  const chat = ownerChat()
  const origin = chat('start', '优化一下')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const other = await h.acceptedTicket(chat('other', '另一件事', undefined, 'chat:other'))
  h.runtime.engine.bindThread(other.ticket.id, origin.threads[0]!, false)
  const read = () => h.runtime.store.tickets.get(ticket.id)!
  if (blocked) await h.runTool(sessionId, 'orchestrator_report', {
    state: 'blocked', summary: '等待批准', human_action: '是否允许对外发送？', question_for_trigger_id: origin.id,
  })
  const attention = read().attention
  const model = chat('model', '用 6.3', 'start')
  const cli = chat('cli', '用 Codex CLI 跑 6.3', 'model')
  for (const trigger of [model, cli]) {
    expect(h.runtime.receive(trigger)).toBe('stored')
    expect(h.runtime.receive(trigger)).toBe('duplicate')
    await h.runtime.idle()
    const ack = { trigger_id: trigger.id, text: '已收到这条更正。' }
    await expect(h.runTool(sessionId, 'orchestrator_ack', ack)).rejects.toThrow('does not belong')
    expect(h.runtime.store.receipts.get(key('ack', trigger.id))).toBeUndefined()
    await expect(h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: '旧结果', result_text: '完成了' }))
      .rejects.toThrow(blocked ? 'Approval is still pending' : 'linked owner message')
    h.step(sessionId)
    await Promise.resolve()
    await h.runTool(sessionId, 'orchestrator_ack', ack)
    expect(h.runtime.store.receipts.get(key('ack', trigger.id))).toMatchObject({ ticketId: ticket.id, channel: trigger.channel })
    expect(h.runtime.store.triggers.disposition(trigger.id)?.fanout).toEqual([ticket.id])
  }
  const view = (await h.api('GET', `tickets/${ticket.id}`)).body
  expect(view).toMatchObject({ acceptedSteerTriggerIds: [model.id, cli.id], chatOriginTriggerId: origin.id })
  expect(read().origin).toEqual(ticket.origin)
  expect(read().mandate).toEqual(ticket.mandate)
  expect(read().attention).toEqual(attention)
  expect(read().inputs.map(input => input.kind === 'trigger' && input.triggerId)).toEqual([model.id, cli.id])
  for (const trigger of [origin, model, cli]) expect(h.runtime.store.triggers.get(trigger.id)?.text).toBe(trigger.text)
  expect(h.runtime.store.tickets.get(other.ticket.id)?.inputs).toEqual([])
  const wrong = chat('wrong', '改成 CLI', 'start', 'chat:other')
  const guest = { ...chat('guest', '同意发送', 'start'), actor: { source: 'momo', id: 'guest' } }
  const mode = chat('mode', '改成 CLI', 'start')
  mode.meta.chatMode = 'creator'
  for (const trigger of [wrong, guest, mode]) {
    h.runtime.receive(trigger)
    await h.runtime.pump()
    expect(h.runtime.store.triggers.disposition(trigger.id)?.fanout).toEqual([])
  }
  await h.runtime.idle()
  expect(h.candidates()).not.toContain(cli.id)
  expect(read().inputs).toHaveLength(2)
  expect(h.runtime.store.tickets.get(other.ticket.id)?.inputs).toEqual([])
  expect(h.runtime.store.tickets.list()).toHaveLength(2)
  h.runtime.engine.stopTicket(ticket.id)
  const stale = chat('stale', '继续', 'cli')
  h.runtime.receive(stale)
  await h.runtime.idle()
  expect(h.runtime.store.triggers.disposition(stale.id)?.fanout).toEqual([])
  expect(read().ended?.outcome).toBe('stopped')
  await expect(h.route({ kind: 'accept', trigger_id: stale.id, title: '继续', worktree_name: 'restart', acknowledgement: '已更新' }))
    .rejects.toThrow()
  expect(h.runtime.store.receipts.get(key('ack', stale.id))).toBeUndefined()
})

it('keeps the initial request primary when a linked correction arrives before dispatch', async () => {
  const chat = ownerChat()
  const origin = chat('start', '优化一下')
  const correction = chat('model', '用 6.3', 'start')
  const cli = chat('cli', '用 Codex CLI 跑 6.3', 'model')
  h.runtime.receive(origin)
  h.runtime.receive(correction)
  h.runtime.receive(cli)
  await h.runtime.pump()
  await h.runtime.idle()
  expect(h.candidates()).toEqual([origin.id])
  await h.route({ kind: 'accept', trigger_id: origin.id, title: '优化', worktree_name: 'optimize', acknowledgement: '开始优化。' })
  await h.runtime.pump()
  await h.runtime.idle()
  expect(h.runtime.store.tickets.list()).toMatchObject([{ origin: { triggerId: origin.id },
    inputs: [{ triggerId: correction.id }, { triggerId: cli.id }] }])
  expect(h.candidates()).toEqual([origin.id])
})

it('does not close a MoMo chat for a partial result or pending review', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(ownerChat()('start', '优化一下'))
  h.runtime.engine.bindThread(ticket.id, { source: 'github', id: '7' }, true)
  await h.runTool(sessionId, 'orchestrator_report', { state: 'progress', summary: '等待复核', reply_to_trigger_id: ticket.origin.triggerId })
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: ticket.origin.triggerId, text: '等待复核。' })
  expect(h.runtime.store.receipts.get(key('reply', ticket.origin.triggerId, '等待复核。'))).toMatchObject({ intermediate: true })
  await expect(h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: '等待复核', result_text: '全部完成' }))
    .rejects.toThrow('Review is still pending')
  const current = h.runtime.store.tickets.get(ticket.id)!
  expect(current.ended).toBeUndefined()
  expect(current.chatResultReplyId).toBeUndefined()
  expect(current.assignments.at(-1)?.report?.state).toBe('progress')
  await h.runTool(sessionId, 'orchestrator_report', { state: 'waiting', summary: '等待审阅人确认' })
  expect((await h.api('GET', `tickets/${ticket.id}`)).body).toMatchObject({ state: 'open', stage: 'idle' })
})

it('authorizes orchestrator answers on explicit MoMo chat waiting milestones without reply_to_trigger_id', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(ownerChat()('pr-req', '看看可不可以让 codex 提个 PR'))
  h.runtime.engine.bindThread(ticket.id, { source: 'github', id: '339' }, true)

  // First waiting report after opening the PR (omitting reply_to_trigger_id): must still authorize answering the owner.
  await h.runTool(sessionId, 'orchestrator_report', { state: 'waiting', summary: 'Codex 已提交 PR #339，等待检查与审查。' })
  expect(h.runtime.store.tickets.get(ticket.id)?.answers).toContain(ticket.origin.triggerId)
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: ticket.origin.triggerId,
    text: 'Codex 已提交 PR #339，等待检查和审查。',
  })
  expect(h.runtime.store.receipts.get(key('reply', ticket.origin.triggerId, 'Codex 已提交 PR #339，等待检查和审查。'))).toMatchObject({
    intermediate: true,
  })

  // Second waiting report after review bot passes: orchestrator must again be authorized to relay the milestone update.
  await h.runTool(sessionId, 'orchestrator_report', {
    state: 'waiting',
    summary: 'PR #339 机器人审查结论为可合并，两项 CI 均通过，仍需人工正式审查。',
  })
  expect(h.runtime.store.tickets.get(ticket.id)?.answers).toContain(ticket.origin.triggerId)
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', {
    purpose: 'answer',
    trigger_id: ticket.origin.triggerId,
    text: 'PR #339 两项 CI 和机器人审查都通过了，等你确认或合并。',
  })
  expect(h.runtime.store.receipts.get(key('reply', ticket.origin.triggerId, 'PR #339 两项 CI 和机器人审查都通过了，等你确认或合并。'))).toMatchObject({
    intermediate: true,
  })
  expect((await h.api('GET', `tickets/${ticket.id}`)).body).toMatchObject({ state: 'open', stage: 'idle' })
})

it.each(['ready', 'failed'])('routes a %s result to its origin and authorizes only the named follow-up answer', async state => {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const origin = momoTrigger({ cursor: '1', id: 'origin', stream: 'chat', thread_id: 'chat:work-1',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T09:10:00Z', text: '帮我改周一评审时间', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const followup = momoTrigger({ cursor: '2', id: 'followup', stream: 'chat', thread_id: 'chat:work-2',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T15:30:00Z', text: 'Alex 回复了吗？', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.store.triggers.save(followup)
  await h.route({ kind: 'attach', trigger_id: followup.id, ticket_id: ticket.id, acknowledgement: '我去查一下 Alex 有没有回复。' })
  expect(h.runtime.store.receipts.get(key('ack', followup.id))).toMatchObject({
    kind: 'acknowledgement', channel: followup.channel, ticketId: ticket.id,
  })
  expect(h.runtime.store.receipts.replied(followup.channel!)).toBe(false)
  await h.runtime.idle()
  h.step(sessionId)
  await Promise.resolve()
  const later = ownerChat()('later', '还有多久？', undefined, 'chat:later')
  h.runtime.store.triggers.save(later)
  await h.route({ kind: 'attach', trigger_id: later.id, ticket_id: ticket.id, acknowledgement: '我会核对进度。' })
  await h.runtime.idle()
  const report = { state, summary: 'Internal evidence: /private/fixture.log', reply_to_trigger_id: followup.id }
  const resultText = state === 'ready' ? 'Alex 确认了周一 1–2 点，我已把设计评审改到这个时间。' : 'Alex 已确认，改期失败。'
  const send = (args: Record<string, unknown>) => h.runTool(sessionId, 'orchestrator_report', args)
  if (state === 'ready') await expect(send(report)).rejects.toThrow('result_text')
  await expect(send({ ...report, reply_to_trigger_id: later.id, result_text: resultText })).rejects.toThrow('read by this worker')
  const reply = vi.spyOn(h.runtime.engine, 'reply').mockImplementationOnce(() => { throw new Error('outbox fault') })
  try { await expect(send({ ...report, result_text: resultText })).rejects.toThrow('outbox fault') }
  finally { reply.mockRestore() }
  expect(h.runtime.store.tickets.get(ticket.id)?.ended).toBeUndefined()
  expect(h.runtime.store.receipts.replied(followup.channel!)).toBe(false)
  await expect(send({ ...report, result_text: resultText })).resolves.toMatchObject({ reported: true, notification: 'chat_outbox' })
  const outcome = state === 'ready' ? 'completed' : 'failed'
  expect(h.runtime.store.tickets.get(ticket.id)?.ended?.outcome).toBe(outcome)
  await h.runtime.idle()
  expect(h.relays(h.runtime.masterId)).toContainEqual(expect.objectContaining({ kind: 'worker_report', answer_to: followup.id, summary: resultText }))
  expect((await h.api('GET', `tickets/${ticket.id}`)).body.pendingAnswerTriggerIds).toEqual([followup.id])
  const resultId = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId ?? '')
  expect(h.runtime.store.tickets.get(ticket.id)?.chatResultReplyId).toBe(resultId)
  expect(h.runtime.store.receipts.get(resultId)).toMatchObject({
    kind: 'reply', channel: origin.channel, ticketId: ticket.id, text: resultText, resultOutcome: outcome,
  })
  const duplicate = '另一个措辞，不应重复发送。'
  if (state === 'ready') await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'result', ticket_id: ticket.id, text: duplicate })
  expect(h.runtime.store.receipts.get(key('reply', ticket.id, duplicate))).toBeUndefined()
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: followup.id, text: 'Alex 已确认。' })
  expect(h.runtime.store.receipts.get(key('reply', followup.id, 'Alex 已确认。')))
    .toMatchObject({ channel: followup.channel, resultOutcome: 'completed' })
  await expect(h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: followup.id, text: duplicate })).rejects.toThrow()
  expect(h.runtime.store.receipts.get(key('reply', followup.id, duplicate))).toBeUndefined()
  expect(h.runtime.store.receipts.replied(followup.channel!)).toBe(true)
  expect(h.runtime.store.receipts.replied(later.channel!)).toBe(false)
  expect(h.runtime.store.tickets.get(ticket.id)?.chatResultReplyId).toBe(resultId)
})

it('keeps a failed answer authorized across resume without replacing the new assignment’s result', async () => {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const chat = (id: string) => momoTrigger({ cursor: id, id, stream: 'chat', thread_id: 'chat:review',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T09:10:00Z', text: '再核对一次', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const origin = chat('first')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const read = () => h.runtime.store.tickets.get(ticket.id)!
  await h.runTool(sessionId, 'orchestrator_report', { state: 'failed', summary: 'internal', reply_to_trigger_id: origin.id })
  h.runtime.receive(chat('second'))
  await h.runtime.idle()
  expect(read().ended).toBeUndefined()
  h.step(sessionId)
  await Promise.resolve()
  await h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: 'checked', result_text: '已核对。' })
  const second = read().chatResultReplyId!
  const answer = (text: string) => h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: origin.id, text })
  await answer('只核实了两项。')
  await answer('重复转述')
  const first = key('chat-result', ticket.id, origin.channel!.thread, origin.channel!.address.messageId!)
  expect(h.runtime.store.receipts.get(first)).toMatchObject({ resultOutcome: 'failed', channel: origin.channel, text: '只核实了两项。' })
  expect(read().answers).not.toContain(origin.id)
  expect(read().chatResultReplyId).toBe(second)
  expect(h.runtime.store.receipts.get(second)).toMatchObject({ resultOutcome: 'completed', channel: chat('second').channel })
})

it('resumes only on a new human turn and does not reuse the previous turn’s pending result', async () => {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const chat = (id: string) => momoTrigger({ cursor: id, id, stream: 'chat', thread_id: 'chat:review',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T09:10:00Z', text: '再核对一次', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const { ticket, sessionId } = await h.acceptedTicket(chat('first'))
  const read = () => h.runtime.store.tickets.get(ticket.id)!
  const ready = () => h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: 'checked', result_text: '已核对。' })
  await ready()
  const first = read().chatResultReplyId!
  h.runtime.executor.resume()
  await h.runtime.idle()
  expect(read().assignments).toHaveLength(1)
  h.runtime.receive(chat('second'))
  await h.runtime.idle()
  expect(read().assignments).toHaveLength(2)
  expect(read().chatResultReplyId).toBeUndefined()
  h.step(sessionId)
  await Promise.resolve()
  await ready()
  expect(h.runtime.store.receipts.get(first)).toMatchObject({ channel: chat('first').channel, resultOutcome: 'completed' })
  expect(h.runtime.store.receipts.get(read().chatResultReplyId!)?.channel).toEqual(chat('second').channel)
})

it('keeps a final failed result on the original chat when an unread message arrives and survives resume', async () => {
  const settings = h.runtime.store.settings()
  h.runtime.store.saveSettings({ ...settings, policy: { ...settings.policy, sources: { ...settings.policy.sources,
    momo: { allowed: [{ id: 'owner' }], admission: {} },
  } } })
  const origin = momoTrigger({ cursor: '1', id: 'original', stream: 'chat', thread_id: 'chat:original',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T09:10:00Z', text: '检查日历', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const followup = momoTrigger({ cursor: '2', id: 'later', stream: 'chat', thread_id: 'chat:later',
    actor_id: 'owner', human: true, addressed: 'direct', at: '2026-11-15T09:11:00Z', text: '进度？', reply_allowed: true,
  }, 'http://127.0.0.1:18787')
  h.runtime.store.triggers.save(followup)
  await h.route({ kind: 'attach', trigger_id: followup.id, ticket_id: ticket.id, acknowledgement: '收到。' })
  await h.runtime.idle()
  const text = '日历服务未响应，尚未修改。'
  await h.runTool(sessionId, 'orchestrator_report', { state: 'failed', summary: 'Connection error /private/log', result_text: text })
  h.runtime.executor.resume()
  const updated = h.runtime.store.tickets.get(ticket.id)!
  expect(updated.ended?.outcome).toBe('failed')
  expect(updated.assignments).toHaveLength(1)
  expect(h.runtime.store.receipts.get(updated.chatResultReplyId!)).toMatchObject({
    status: 'pending', channel: origin.channel, text, resultOutcome: 'failed',
  })
  expect((await h.api('GET', `tickets/${ticket.id}`)).body.resultDelivery).toBe('pending')
  expect(h.runtime.store.receipts.replied(followup.channel!)).toBe(false)
})

it('marks an unlinked attached MoMo chat follow-up as acceptedSteer only after the worker reads and acknowledges it', async () => {
  const chat = ownerChat()
  const origin = chat('origin', '查一下项目状态', undefined, 'chat:origin')
  const { ticket, sessionId } = await h.acceptedTicket(origin)
  const followup = chat('attached', '顺便看下测试日志', undefined, 'chat:attached')
  h.runtime.store.triggers.save(followup)
  await h.route({ kind: 'attach', trigger_id: followup.id, ticket_id: ticket.id, acknowledgement: '我去一起核对测试日志。' })
  await h.runtime.idle()

  // Before the worker reads the attached input, acknowledging it must not prematurely mark acceptedSteer.
  await h.runTool(sessionId, 'orchestrator_ack', { trigger_id: followup.id, text: '先记下了。' })
  expect((await h.api('GET', `tickets/${ticket.id}`)).body.acceptedSteerTriggerIds).toEqual([])

  // Once the worker reads the input and acknowledges taking it up, acceptedSteer is projected on the ticket.
  h.step(sessionId)
  await Promise.resolve()
  await h.runTool(sessionId, 'orchestrator_ack', { trigger_id: followup.id, text: '已读到，一起核对测试日志。' })
  expect((await h.api('GET', `tickets/${ticket.id}`)).body.acceptedSteerTriggerIds).toEqual([followup.id])
})

it('refuses to ignore an unanswered direct MoMo chat trigger unless replied or covered by a recent handled sibling', async () => {
  const chat = ownerChat()
  const at = (iso: string, id: string, text: string) => ({
    ...chat(id, text, undefined, `chat:${id}`),
    at: iso,
  })
  const greeting = at('2026-12-14T16:21:46.000Z', 'greeting', '嗨？')
  const concrete = at('2026-12-14T16:21:30.000Z', 'concrete', '帮我看看这个截图')
  const stale = at('2026-12-14T16:15:00.000Z', 'stale', '很久以前的消息')
  const unreplied = at('2026-12-14T16:21:40.000Z', 'unreplied', '另一条未回复消息')
  for (const t of [greeting, concrete, stale, unreplied]) {
    h.runtime.receive(t)
  }
  await h.runtime.idle()

  // Unanswered direct MoMo chat cannot be ignored bare or with invalid/unhandled/stale/self covered_by_trigger_id.
  await expect(h.route({ kind: 'ignore', trigger_id: greeting.id, reason: 'greeting' }))
    .rejects.toThrow(/Direct MoMo chat messages cannot be ignored without a reply/)
  await expect(h.route({ kind: 'ignore', trigger_id: greeting.id, reason: 'self', covered_by_trigger_id: greeting.id }))
    .rejects.toThrow(/different sibling/)
  await expect(h.route({ kind: 'ignore', trigger_id: greeting.id, reason: 'missing', covered_by_trigger_id: 'momo:missing' }))
    .rejects.toThrow(/recent MoMo chat user trigger/)
  await expect(h.route({ kind: 'ignore', trigger_id: greeting.id, reason: 'unreplied', covered_by_trigger_id: unreplied.id }))
    .rejects.toThrow(/recent MoMo chat user trigger/)

  // Even a replied sibling older than 120s cannot cover the greeting.
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: stale.id, text: '早安。' })
  await expect(h.route({ kind: 'ignore', trigger_id: greeting.id, reason: 'too old', covered_by_trigger_id: stale.id }))
    .rejects.toThrow(/within 120s/)

  // A recent direct MoMo chat sibling with an answer reply verifies covered_by_trigger_id and records structured coveredBy.
  await h.runTool(h.runtime.masterId, 'orchestrator_reply', { purpose: 'answer', trigger_id: concrete.id, text: '我在，截图我看完了。' })
  const covered = await h.route({
    kind: 'ignore',
    trigger_id: greeting.id,
    reason: 'Covered by concrete reply',
    covered_by_trigger_id: concrete.id,
  })
  expect(covered).toMatchObject({ decision: 'ignore', reason: `Covered by ${concrete.id}` })
  const decision = h.runtime.store.decisions.byThread(`momo:chat:${greeting.id.replace('momo:', '')}`).at(-1)
  expect(decision?.reason).toEqual([{ code: 'coveredBy', values: { trigger: concrete.id } }])

  // Once a direct MoMo chat trigger itself has a queued reply, normal ignore without covered_by_trigger_id succeeds.
  const answered = await h.route({ kind: 'ignore', trigger_id: concrete.id, reason: 'Answered directly in chat' })
  expect(answered).toMatchObject({ decision: 'ignore', reason: 'Answered directly in chat' })

  // A sibling handled via accepted ticket also satisfies covered_by_trigger_id.
  const work = at('2026-12-14T16:22:00.000Z', 'work', '帮我修一下构建')
  const ping = at('2026-12-14T16:22:15.000Z', 'ping', '在吗？')
  h.runtime.receive(work)
  h.runtime.receive(ping)
  await h.runtime.idle()
  await h.route({ kind: 'accept', trigger_id: work.id, title: '修构建', worktree_name: 'fix-build', acknowledgement: '我去排查构建。' })
  const coveredByTicket = await h.route({
    kind: 'ignore',
    trigger_id: ping.id,
    reason: 'Covered by accepted ticket',
    covered_by_trigger_id: work.id,
  })
  expect(coveredByTicket).toMatchObject({ decision: 'ignore', reason: `Covered by ${work.id}` })
})

it('returns where a reply stands: sent, or dropped when its conversation can no longer receive it', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  await h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary: 'Done.' })
  const reply = (text: string) => h.runTool(h.runtime.masterId, 'orchestrator_reply', { ticket_id: ticket.id, purpose: 'result', text })
  expect(await reply('修好了。')).toEqual({ status: 'sent' })
  vi.mocked(Commands.prototype.lark).mockRejectedValue(new CliError('the message was withdrawn', 230011))
  expect(await reply('修好了，请看 PR。')).toEqual({ status: 'dropped' })
})

it('checks an acknowledgement against the IM word limit, not a character count', async () => {
  const trigger = feishu('1', '@bot 修一下回归')
  h.runtime.receive(trigger); await h.runtime.idle()
  const accept = (acknowledgement: string) => h.route({ kind: 'accept', trigger_id: trigger.id, title: 'Fix', worktree_name: 'fix-regression', acknowledgement })
  await expect(accept(words(IM_WORDS + 1))).rejects.toThrow(`at most ${IM_WORDS} words`)
  expect(await accept(words(IM_WORDS))).toMatchObject({ decision: 'accept', ticket: { title: 'Fix' } })
})

it('saves a settings block by name, a Source\'s block with the Source\'s id', async () => {
  const save = (args: Record<string, unknown>) => h.runTool(h.runtime.masterId, 'orchestrator_settings_save', args)
  const github = { config: h.runtime.store.settings().sources.github!.config, revision: h.runtime.store.blockRevision('source:github') }
  const off = { enabled: false, config: github.config }
  await expect(save({ block: 'source', value: off, revision: github.revision })).rejects.toThrow('source names the Source')
  await expect(save({ block: 'source:github', value: off, revision: github.revision })).rejects.toThrow()
  await expect(save({ block: 'source', source: 'github', value: off, revision: github.revision })).rejects.toThrow('management panel')
  const value = { enabled: true, config: { ...github.config, pollSeconds: 150 } }
  expect(await save({ block: 'source', source: 'github', value, revision: github.revision })).toMatchObject({ saved: true })
  expect(h.runtime.store.settings().sources.github?.config.pollSeconds).toBe(150)
  expect(await save({ block: 'pause', value: { paused: true }, revision: 0 })).toEqual({ paused: true })
})

it('previews a prompt configuration without saving it, and saves one only against the revision it edits', async () => {
  const save = (args: Record<string, unknown>) => h.runTool(h.runtime.masterId, 'orchestrator_prompts_save', args)
  const config = { ...h.runtime.prompts.current().config, scope: 'Finish what was asked.' }
  const preview = await save({ config, preview: true }) as { previews: { role: string; read: string }[] }
  expect(preview.previews.map(item => item.role)).toEqual(['orchestrator', 'worker'])
  let text = '', offset: number | null = 0
  while (offset !== null) {
    const page = await read(preview.previews[1]!.read, { offset, limit: 8000 }) as { text: string; next_offset: number | null }
    text += page.text; offset = page.next_offset
  }
  expect(text).toContain('## Ticket scope\nFinish what was asked.')
  expect(h.runtime.prompts.current().revision).toBe(0)
  await expect(save({ config })).rejects.toThrow('baseRevision')
  expect(await save({ config, baseRevision: 0 })).toMatchObject({ revision: 1 })
})

it('releases the tools it registered for a Session once its agent is disposed, and leaves the other Sessions\' tools', async () => {
  const { ticket } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const worker = `worker-${ticket.id}`
  expect(h.tools.get(worker)!.size).toBeGreaterThan(0)
  h.ctx.emit('agent/disposed', { agent: h.agents.get(worker) } as never)
  expect([h.tools.get(worker)!.size, h.tools.get(h.runtime.masterId)!.size > 0]).toEqual([0, true])
  // Releasing again, as at shutdown, finds nothing left of it.
  h.ctx.emit('agent/disposed', { agent: h.agents.get(worker) } as never)
  expect(h.tools.get(worker)!.size).toBe(0)
})

it('reads a thread by the key cards show: its label, tickets, latest decisions and triggers, newest first, also for its own worker', async () => {
  const { ticket, trigger, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const key = `feishu:${CHAT}:om_1`
  const threads = await read('threads') as { items: { thread: string; label: string; read: string }[] }
  expect(threads.items[0]).toMatchObject({ thread: key, label: '@bot 修一下回归', read: `thread/${key}` })
  const thread = await read(`thread/${key}`)
  expect(thread).toMatchObject({ thread: key, label: '@bot 修一下回归', tickets: [expect.objectContaining({ ticket_id: ticket.id })],
    decisions: [expect.objectContaining({ kind: 'accept', ticket_id: ticket.id })], items: [expect.objectContaining({ trigger_id: trigger.id, read: `trigger/${trigger.id}` })],
    next_offset: null })
  expect(await h.runTool(sessionId, 'orchestrator_read', { resource: `thread/${key}` })).toMatchObject({ thread: key })
  const elsewhere = feishu('5', '@bot 别的事', { chat_id: 'oc_other' })
  h.runtime.store.triggers.save(elsewhere)
  h.runtime.store.threads.save({ key: `feishu:oc_other:om_5`, ref: { source: 'feishu', id: 'oc_other:om_5' }, createdAt: '', subscriptions: [], correlated: [], pending: [], meta: {} })
  await expect(h.runTool(sessionId, 'orchestrator_read', { resource: 'thread/feishu:oc_other:om_5' })).rejects.toThrow('Unknown or inaccessible thread')
})

it('reads a ticket with the ids it is tied to, its reports by assignment, and its assignments and inputs a page at a time, each by the name its line gives or by its id', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const stored = h.runtime.store.tickets.get(ticket.id)!
  const at = (n: number) => `2026-10-05T00:${String(n).padStart(2, '0')}:00.000Z`
  const report = (n: number) => ({ state: 'progress' as const, summary: `Report ${n}: ${'checked the config and the build. '.repeat(46)}`.slice(0, 1500), at: at(n) })
  const assignments = [1, 2, 3, 4, 5, 6, 7].map(n => ({ ...stored.assignments[0]!, id: `a${n}`, state: n < 7 ? 'ended' as const : 'running' as const, report: report(n), createdAt: at(n) }))
  const inputs = Array.from({ length: 24 }, (_, n) => n === 23 ? { id: 'text:long', kind: 'text' as const, text: `Note: ${'check the margin on mobile as well. '.repeat(4)}`, at: at(n) }
    : n % 2 ? { id: `text:${n}`, kind: 'text' as const, text: `Note ${n}: check the margin.`, at: at(n) }
    : { id: `trigger:${n}`, kind: 'trigger' as const, triggerId: `trigger-${n}`, at: at(n) })
  h.runtime.store.tickets.save({ ...stored, assignments, inputs: [...stored.inputs, ...inputs] })
  type Page = { items: { read?: string; report: { read: string } }[]; next_resource?: string; next_offset?: number }
  const details = await read(`ticket/${ticket.id}`) as { inputs: Page; assignments: Page }
  expect(details).toMatchObject({ trigger_id: ticket.origin.triggerId, decision_id: ticket.decisionId, threads: [{ thread: `feishu:${CHAT}:om_1` }],
    inputs: { next_resource: `ticket/${ticket.id}/inputs`, next_offset: 10 }, assignments: { next_resource: `ticket/${ticket.id}/assignments`, next_offset: 3 } })
  expect([details.inputs.items.length, details.assignments.items.length]).toEqual([10, 3])
  // The earlier assignments read on, so a worker reaches every report it continues from.
  const earlier = await read(details.assignments.next_resource!, { offset: details.assignments.next_offset! }) as Page
  expect([earlier.items.map(item => (item as { id?: string }).id), earlier.next_offset]).toEqual([['a4', 'a3', 'a2'], 6])
  expect(await read(details.assignments.next_resource!, { offset: 6 })).toEqual({ next_offset: null,
    items: [expect.objectContaining({ id: 'a1', report: expect.objectContaining({ read: `ticket/${ticket.id}/report/a1` }) })] })
  expect(await h.runTool(sessionId, 'orchestrator_read', { resource: `ticket/${ticket.id}/report/a1` })).toMatchObject({ text: report(1).summary })
  expect(JSON.stringify(details).length).toBeLessThan(3000)
  const page = await read(details.inputs.items[0]!.read!) as { text: string }
  expect(page.text).toContain('check the margin on mobile as well.')
  // An Input also reads by the id it has on the ticket.
  expect(await read(`ticket/${ticket.id}/input/text:long`)).toMatchObject({ text: page.text })
  expect(await read(`ticket/${ticket.id}/inputs`, { offset: 20 })).toMatchObject({ items: expect.objectContaining({ length: 4 }), next_offset: null })
  expect(await read(details.assignments.items[0]!.report.read)).toMatchObject({ text: report(7).summary.slice(0, 4000) })
  vi.mocked(h.controller.events).mockResolvedValueOnce({ cursor: 0, hasMore: false, records: [{ type: 'event', event: { seq: 0, time: 0, type: 'assistant/message', data: { message: { role: 'assistant',
    content: [{ type: 'text', text: `I fixed the margin. ${'Details. '.repeat(20)}` }] } } } }] } as never)
  const transcript = JSON.parse((await read(`ticket/${ticket.id}/transcript`) as { text: string }).text) as { preview: string; read: string }
  expect(transcript).toMatchObject({ preview: expect.stringMatching(/^I fixed the margin\./), read: `ticket/${ticket.id}/message/0` })
  expect(transcript.preview.length).toBeLessThanOrEqual(80)
})

it('reads a trigger once with the message it replies to and the messages around it on its thread, without the CI runs', async () => {
  const at = (minute: number) => `2026-10-06T00:0${minute}:00.000Z`
  const message = (id: string, minute: number, overrides: Record<string, unknown> = {}) => ({ ...feishu(id, `message ${id}`, { root_id: 'om_root', ...overrides }), at: at(minute) })
  const ci = (id: string, minute: number) => ({ ...message(id, minute), source: 'github', human: false, text: '{"check":"build"}', meta: { ci: true } })
  const asked = message('asked', 1), replying = message('reply', 3, { parent_id: 'om_asked' })
  for (const item of [message('root', 0, { root_id: undefined }), asked, ci('ci-1', 2), replying, ci('ci-2', 4), message('later', 5)]) h.runtime.store.triggers.save(item)
  const page = await read(`trigger/${replying.id}`)
  expect(page).toMatchObject({ trigger_id: replying.id, replied_to: { trigger_id: asked.id, read: `trigger/${asked.id}` },
    around: { before: { trigger_id: asked.id }, after: { trigger_id: feishu('later', '').id } }, text: 'message reply' })
  // The page holds the text once, and no pointer to itself.
  expect(page).not.toHaveProperty('preview')
  expect(page).not.toHaveProperty('read')
})

const relaysOf = (kind: string) => h.relays(h.runtime.masterId).filter(item => item.kind === kind)
const notices = () => h.agents.get(h.runtime.masterId)!.inject.mock.calls
  .map(([message]) => JSON.parse(message.content.map(block => block.type === 'text' ? block.text : '').join('')) as Record<string, unknown>)

it('shows a candidate with its thread\'s tickets open first, the tickets it reached, those its text names, and a short next step', async () => {
  const first = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const a = first.ticket
  // Requests on its thread reach its worker, which hands back what is not its own; the main Session then routes them.
  const handBack = async (id: string) => {
    await h.runTool(first.sessionId, 'orchestrator_trigger_handback', { trigger_id: id, reason: 'Another change.' })
    await h.runtime.pump(); await h.runtime.idle()
  }
  const second = feishu('2', '@bot 另一个问题', { root_id: 'om_1' })
  h.runtime.receive(second); await h.runtime.idle()
  await handBack(second.id)
  const b = (await h.route({ kind: 'accept', trigger_id: second.id, title: 'Other', worktree_name: 'fix-other', acknowledgement: '收到。' })).ticket as
    { ticket_id: string }
  h.runtime.engine.stopTicket(b.ticket_id)
  // A follow-up reaches the live ticket without an Eval; handed back, its candidate shows where it went.
  const more = feishu('3', '@bot 还有按钮', { root_id: 'om_1' })
  h.runtime.receive(more); await h.runtime.idle()
  await handBack(more.id)
  const followup = relaysOf('candidate').at(-1)!
  expect((followup.related_tickets as { ticket_id: string }[]).map(card => card.ticket_id)).toEqual([a.id, b.ticket_id])
  expect(followup).toMatchObject({ tickets_total: 2, delivered_to: [a.id], thread: `feishu:${CHAT}:om_1` })
  expect(String(followup.next_action).length).toBeLessThanOrEqual(100)
  // A message elsewhere that names a pull request reads the tickets that follow it.
  const thread = { key: 'github:123', ref: { source: 'github', id: '123' }, createdAt: '', subscriptions: [a.id], correlated: [], pending: [], meta: {} }
  h.runtime.store.threads.save(thread)
  h.runtime.receive(feishu('4', '@bot 看看 #123 的进展')); await h.runtime.idle()
  expect(relaysOf('candidate').at(-1)).toMatchObject({ related_tickets: [], tickets_total: 0, referenced_tickets: [{ ticket_id: a.id }] })
})

it('relays a worker\'s report with its ticket card and the start of its summary, and a question with the card alone', async () => {
  const { ticket, trigger, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  await h.runTool(sessionId, 'orchestrator_report', { state: 'progress', summary: 'Needs a decision.', human_action: 'Desktop too?' })
  await h.runtime.idle()
  expect(relaysOf('worker_attention').at(-1)).toEqual({ kind: 'worker_attention', state: 'progress', read: `ticket/${ticket.id}/result`,
    ticket: expect.objectContaining({ ticket_id: ticket.id, state: 'person/answer', attention: expect.objectContaining({ question: 'Desktop too?' }) }) })
  const summary = 'Done. ' + 'Evidence. '.repeat(100)
  await h.runTool(sessionId, 'orchestrator_report', { state: 'ready', summary, human_action: null })
  await h.runtime.idle()
  const report = relaysOf('worker_report').at(-1)!
  expect(report).toMatchObject({ ticket: { ticket_id: ticket.id, title: ticket.title }, trigger_id: trigger.id, state: 'ready', chars: summary.length,
    read: `ticket/${ticket.id}/result` })
  expect(String(report.summary)).toBe(summary.slice(0, 600))
  expect(report.ticket).not.toHaveProperty('preview')
  // The end of the ticket, which the ready report brought, comes with its card.
  expect(notices().at(-1)).toMatchObject({ ticket_ended: { ticket_id: ticket.id, state: 'completed' } })
})

it('tells the main Session of the settings, prompts, requeues and unsubscriptions others made, never of its own', async () => {
  const save = (args: Record<string, unknown>) => h.runTool(h.runtime.masterId, 'orchestrator_settings_save', args)
  const evaluation = h.runtime.store.settings().eval
  await h.runtime.settings.save('eval', { ...evaluation, mode: 'observe' }, h.runtime.store.blockRevision('eval'), 'panel')
  await h.runtime.idle()
  expect(notices().at(-1)).toEqual({ settings_saved: 'eval', changed: ['eval.mode'], read: 'settings/eval' })
  const before = notices().length
  expect(await save({ block: 'eval', value: { ...evaluation, mode: 'auto' }, revision: h.runtime.store.blockRevision('eval') })).not.toHaveProperty('context_delivery')
  const config = { ...h.runtime.prompts.current().config, scope: 'Finish what was asked.' }
  expect(await h.runTool(h.runtime.masterId, 'orchestrator_prompts_save', { config, baseRevision: 0 })).not.toHaveProperty('context_delivery')
  await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const thanks = feishu('5', '@bot 谢谢')
  h.runtime.receive(thanks); await h.runtime.idle()
  await h.route({ kind: 'ignore', trigger_id: thanks.id, reason: 'thanks' })
  expect(await h.runTool(h.runtime.masterId, 'orchestrator_trigger_requeue', { trigger_id: thanks.id })).toEqual({ queued: true })
  expect(await h.runTool(h.runtime.masterId, 'orchestrator_thread_unsubscribe', { thread: `feishu:${CHAT}:om_1` })).toEqual({ removed: true, thread: `feishu:${CHAT}:om_1` })
  await h.runtime.idle()
  expect(notices().slice(before).filter(notice => !('ticket_ended' in notice))).toEqual([])
})

it('answers a policy sync with the counts and what changed, not the whole list', async () => {
  vi.mocked(Commands.prototype.lark).mockResolvedValue({ users: [{ member_id: 'ou_alice', name: 'Alice' }, { member_id: 'ou_bob', name: 'Bob' }], has_more: false })
  expect(await h.runTool(h.runtime.masterId, 'orchestrator_policy_sync', { source: 'feishu' })).toEqual({ source: 'feishu', allowed: 2, added: ['Bob'], removed: [] })
})

it('shows an Executor Session no id it cannot read: no Decision, no other ticket, no Trigger its ticket did not reach', async () => {
  const { ticket, trigger, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  const another = feishu('2', '@bot 再修一个', { root_id: 'om_1' })
  h.runtime.receive(another); await h.runtime.idle()
  await h.runTool(sessionId, 'orchestrator_trigger_handback', { trigger_id: another.id, reason: 'Another fix.' })
  const other = await h.acceptedTicket(another)
  const worker = (resource: string) => h.runTool(sessionId, 'orchestrator_read', { resource })
  const thread = await worker(`thread/feishu:${CHAT}:om_1`)
  expect(thread).not.toHaveProperty('tickets')
  expect(thread).not.toHaveProperty('decisions')
  for (const page of [thread, await worker(`ticket/${ticket.id}`), await worker(`trigger/${trigger.id}`)]) {
    const shown = JSON.stringify(page)
    expect(shown).not.toContain(ticket.decisionId)
    expect(shown).not.toContain(other.ticket.id)
  }
  expect(await read(`thread/feishu:${CHAT}:om_1`)).toMatchObject({ tickets: expect.arrayContaining([expect.objectContaining({ ticket_id: other.ticket.id })]),
    decisions: expect.arrayContaining([expect.objectContaining({ decision_id: ticket.decisionId })]) })
  expect(await read(`ticket/${ticket.id}`)).toMatchObject({ decision_id: ticket.decisionId })
})

it('marks the threads a worker follows for context apart from those a Source bound its ticket to', async () => {
  const { ticket, sessionId } = await h.acceptedTicket(feishu('1', '@bot 修一下回归'))
  h.runtime.engine.bindThread(ticket.id, { source: 'github', id: '12' }, true)
  await h.runTool(sessionId, 'orchestrator_thread_follow', { thread: 'github:9', reason: 'The Issue it fixes.' })
  const { threads } = await read(`ticket/${ticket.id}`) as { threads: { thread: string }[] }
  expect(threads).toEqual(expect.arrayContaining([{ thread: `feishu:${CHAT}:om_1` }, { thread: 'github:12', bound: true }, { thread: 'github:9', context: true }]))
  expect(threads).toHaveLength(3)
})

it('gives a worker the other messages of the request its ticket was accepted from, in its first message and on its ticket', async () => {
  // Pause while receiving two messages so they are evaluated as a single batch.
  await h.runtime.settings.pause(true, 'panel')
  const first = feishu('1', '@bot 首页的标题'), second = feishu('2', '@bot 改成“浏览网页”', { root_id: 'om_1' })
  await h.runtime.receive(first); await h.runtime.receive(second)
  await h.runtime.settings.pause(false, 'panel')
  await h.runtime.pump(); await h.runtime.idle()
  const accepted = await h.route({ kind: 'accept', trigger_id: second.id, title: 'Retitle', worktree_name: 'retitle', acknowledgement: '收到。' })
  await h.runtime.idle()
  const ticket = h.runtime.store.tickets.get((accepted.ticket as { ticket_id: string }).ticket_id)!
  const other = ticket.origin.triggerIds.find(id => id !== ticket.origin.triggerId)!
  expect(ticket.origin.triggerIds).toHaveLength(2)
  const message = h.relays(`worker-${ticket.id}`)[0]!
  expect(message.batch).toEqual([expect.objectContaining({ trigger_id: other, preview: expect.any(String), read: `trigger/${other}` })])
  const page = await h.runTool(`worker-${ticket.id}`, 'orchestrator_read', { resource: `ticket/${ticket.id}` })
  expect(page).toMatchObject({ batch: [{ trigger_id: other, read: `trigger/${other}` }] })
  expect(await h.runTool(`worker-${ticket.id}`, 'orchestrator_read', { resource: `trigger/${other}` })).toMatchObject({ trigger_id: other })
})
