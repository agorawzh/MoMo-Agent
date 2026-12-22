import { afterEach, expect, it, vi } from 'vitest'
import { Context } from '@deepseek-ai/cordis'
import SystemPrompt from '@deepseek-ai/dsh-system-prompt'
import { agentEvents, installModelSelection, type Agent, type ModelSelection } from '@deepseek-ai/dsh-agent'
import { Session, SessionId } from '@deepseek-ai/dsh-session'
import LlmRuntime, { LlmAdapter, LlmError, ReasoningEffortId, type GenerateOptions, type RequestMessage, type StreamChunk } from '@deepseek-ai/dsh-llm'
import { activeRoleSelection, initializeRoleModel, installCompactionModelFallback, syncRoleModel, trimCompactionMessagesForOverflow } from '../src/app/role-models.ts'
const contexts: Context[] = []
afterEach(async () => { await Promise.all(contexts.splice(0).map(ctx => ctx.fiber.dispose())); vi.restoreAllMocks() })
async function fixture() {
  const ctx = new Context(); contexts.push(ctx); await ctx.plugin(SystemPrompt)
  const resolve = vi.fn(async value => value)
  const flush = vi.fn(async () => {})
  ctx.reflect.provide('llm', { resolveCallConfig: resolve })
  ctx.reflect.provide('sessionPersistence', { flush })
  const session = Session.create(SessionId('role-model'))
  const agent = { ctx, session } as Agent
  const host: { current: ModelSelection; assembled: ModelSelection | undefined } = {
    get current() { return session.requestHeader()?.config ?? { provider: 'host', model: 'default', reasoningEffort: ReasoningEffortId('high') } },
    assembled: undefined,
  }
  ctx.on('system-prompt/assemble', async (_assembly, _context, next) => {
    const result = await next()
    host.assembled = host.current
    return { ...result, variables: { ...result.variables, provider: host.assembled.provider, model: host.assembled.model } }
  })
  ctx.on('agent/request', async (_payload, next) => {
    const base = await next()
    return { ...base, ...(host.assembled ?? host.current) }
  })
  installModelSelection(ctx)
  const request = () => agentEvents(ctx, agent).waterfall('agent/request', { turn: 1, step: 1, signal: new AbortController().signal }, async () => ({ provider: 'seed', model: 'seed' }))
  const record = (selection: ModelSelection) => { const event = session.append('request/header', { header: { config: selection }, reason: 'initial' }); ctx.emit('session/event', session, event) }
  return { ctx, agent, host, resolve, flush, request, record }
}
it('keeps prompt variables and initial routing on the role model without saving the host default', async () => {
  const { ctx, agent, request, record, flush } = await fixture()
  await initializeRoleModel(ctx, agent, { provider: 'worker-provider', model: 'worker-model' })
  expect((await ctx.systemPrompt.assemble()).variables).toMatchObject({ provider: 'worker-provider', model: 'worker-model' })
  const selected = await request()
  expect(selected).toEqual({ provider: 'worker-provider', model: 'worker-model' })
  expect(agent.session.snapshotEvents().some(event => event.type === 'model/selection')).toBe(true)
  expect(flush).toHaveBeenCalledOnce()
  record(selected)
  // A retry of the same assembled step keeps the same model even after the header is persisted.
  expect(await request()).toEqual(selected)
  await ctx.systemPrompt.assemble()
  expect(await request()).toEqual(selected)
})
it('lets a later explicit selection win without changing the in-flight assembled step', async () => {
  const { ctx, agent, host, request } = await fixture()
  await initializeRoleModel(ctx, agent, { provider: 'worker', model: 'one' })
  await ctx.systemPrompt.assemble()
  const manual = { provider: 'manual', model: 'two', reasoningEffort: ReasoningEffortId('low') }
  Object.defineProperty(host, 'current', { value: manual, configurable: true })
  const event = agent.session.append('model/selection', manual); ctx.emit('session/event', agent.session, event)
  expect(await request()).toEqual({ provider: 'worker', model: 'one' })
  await ctx.systemPrompt.assemble()
  expect(await request()).toEqual(manual)
})
it.each(['header', 'selection'])('preserves a resumed Session with existing %s', async kind => {
  const { ctx, agent, resolve } = await fixture()
  const existing = { provider: 'existing', model: 'keep' }
  if (kind === 'header') agent.session.append('request/header', { header: { config: existing }, reason: 'initial' })
  else agent.session.append('model/selection', existing)
  await initializeRoleModel(ctx, agent, { provider: 'worker', model: 'new' })
  expect(resolve).not.toHaveBeenCalled()
})
it('inherits the host when unset and fails unavailable routes before recording a selection', async () => {
  const { ctx, agent, resolve, request } = await fixture()
  await initializeRoleModel(ctx, agent, null)
  await ctx.systemPrompt.assemble()
  expect(await request()).toMatchObject({ provider: 'host', model: 'default' })
  resolve.mockRejectedValueOnce(new Error('unknown provider'))
  await expect(initializeRoleModel(ctx, agent, { provider: 'unknown', model: 'x' })).rejects.toThrow('unknown provider')
  expect(agent.session.snapshotEvents().some(event => event.type === 'model/selection')).toBe(false)
})
it('switches a resumed persistent Session onto a newly configured provider via syncRoleModel or MOMO_DATA_DIR', async () => {
  const { ctx, agent, request, record } = await fixture()
  record({ provider: 'openai-codex', model: 'gpt-6.1-sol' })
  await syncRoleModel(ctx, agent, { provider: 'antigravity', model: 'gemini-4-carbon-low' })
  expect((await ctx.systemPrompt.assemble()).variables).toMatchObject({ provider: 'antigravity', model: 'gemini-4-carbon-low' })
  expect(await request()).toEqual({ provider: 'antigravity', model: 'gemini-4-carbon-low' })
  record({ provider: 'antigravity', model: 'gemini-4-carbon-low' })
  const prevDir = process.env.MOMO_DATA_DIR
  process.env.MOMO_DATA_DIR = '/tmp/momo-test-data'
  try {
    await initializeRoleModel(ctx, agent, { provider: 'anthropic', model: 'claude-sonnet-4-6' })
    expect((await ctx.systemPrompt.assemble()).variables).toMatchObject({ provider: 'anthropic', model: 'claude-sonnet-4-6' })
    expect(await request()).toEqual({ provider: 'anthropic', model: 'claude-sonnet-4-6' })
  } finally {
    if (prevDir === undefined) delete process.env.MOMO_DATA_DIR
    else process.env.MOMO_DATA_DIR = prevDir
  }
})

it('redirects compaction calls from a removed previous model to the active switched model and trims on cross-window overflow', async () => {
  const ctx = new Context(); contexts.push(ctx)
  await ctx.plugin(LlmRuntime)
  const seenCalls: Array<{ provider: string; model: string; messageCount: number; reasoningEffort?: string }> = []

  class SingleModelAdapter extends LlmAdapter {
    override async resolveModel(provider: string, model: string) {
      if (provider !== 'momo-custom' || model !== 'deepseek-v4-flash') {
        throw new LlmError(`pi-ai provider "${provider}" has no configured model "${model}"`, 'UNKNOWN_MODEL')
      }
      return { provider, id: model, name: model, context: { contextWindow: 128_000 } }
    }
    override async * stream(options: GenerateOptions): AsyncIterable<StreamChunk> {
      seenCalls.push({
        provider: options.provider,
        model: options.model,
        messageCount: options.messages.length,
        ...(options.reasoningEffort ? { reasoningEffort: options.reasoningEffort } : {}),
      })
      if (options.provider !== 'momo-custom' || options.model !== 'deepseek-v4-flash') {
        throw new LlmError(`pi-ai provider "${options.provider}" has no configured model "${options.model}"`, 'UNKNOWN_MODEL')
      }
      if (options.messages.length > 5) {
        throw new LlmError('context length exceeded for 128k model', 'CONTEXT_WINDOW_EXCEEDED', { status: 400 })
      }
      yield { type: 'text-delta', index: 0, text: '## Primary Request and Intent\n- condensed checkpoint' }
      yield { type: 'finish', reason: { kind: 'stop' } }
    }
  }

  ctx.llm.registerAdapter(['momo-custom'], new SingleModelAdapter())
  installCompactionModelFallback(ctx, sessionId => sessionId === 'master'
    ? { provider: 'momo-custom', model: 'deepseek-v4-flash' }
    : undefined)

  const oldSource = { kind: 'model' as const, provider: 'momo-custom', model: 'MiniMax-M3.1-Flash' }
  const msg = (value: Record<string, unknown>) => value as unknown as RequestMessage
  const compactionPurpose = 'compaction' as unknown as GenerateOptions['purpose']
  const masterId = SessionId('master')
  const messages: RequestMessage[] = [
    msg({ role: 'system', content: [{ type: 'text', text: 'System prompt' }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 1: ' + 'a'.repeat(400) }] }),
    msg({ role: 'assistant', source: oldSource, content: [{ type: 'text', text: 'Reply 1: ' + 'b'.repeat(400) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 2: ' + 'c'.repeat(400) }] }),
    msg({ role: 'assistant', source: oldSource, content: [{ type: 'text', text: 'Reply 2: ' + 'd'.repeat(400) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 3: ' + 'e'.repeat(200) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Condense the conversation ABOVE.' }] }),
  ]

  // 1. Compaction targeting the removed old model redirects to deepseek-v4-flash, drops stale reasoningEffort,
  //    and trims oldest turns once when switching from a wider-window model hits CONTEXT_WINDOW_EXCEEDED.
  const chunks: StreamChunk[] = []
  for await (const chunk of ctx.llm.stream({
    provider: 'momo-custom',
    model: 'MiniMax-M3.1-Flash',
    reasoningEffort: ReasoningEffortId('high'),
    messages,
    sessionId: masterId,
    purpose: compactionPurpose,
  })) {
    chunks.push(chunk)
  }
  expect(chunks.some(c => c.type === 'text-delta' && c.text.includes('condensed checkpoint'))).toBe(true)
  expect(chunks.at(-1)).toEqual({ type: 'finish', reason: { kind: 'stop' } })
  expect(seenCalls.map(c => `${c.provider}/${c.model}:${c.messageCount}`)).toEqual([
    'momo-custom/deepseek-v4-flash:7',
    'momo-custom/deepseek-v4-flash:3',
  ])
  expect(seenCalls.every(c => c.reasoningEffort === undefined)).toBe(true)

  // 2. Cross-provider switch where old provider is no longer mounted (NO_ADAPTER) also redirects cleanly.
  const crossChunks: StreamChunk[] = []
  for await (const chunk of ctx.llm.stream({
    provider: 'anthropic',
    model: 'claude-opus-4-6',
    messages: messages.slice(0, 3),
    sessionId: masterId,
    purpose: compactionPurpose,
  })) {
    crossChunks.push(chunk)
  }
  expect(crossChunks.some(c => c.type === 'text-delta' && c.text.includes('condensed checkpoint'))).toBe(true)
  expect(crossChunks.at(-1)).toEqual({ type: 'finish', reason: { kind: 'stop' } })

  // 3. Non-compaction calls targeting an unknown model are NOT silently redirected.
  const regularChunks: StreamChunk[] = []
  for await (const chunk of ctx.llm.stream({
    provider: 'momo-custom',
    model: 'MiniMax-M3.1-Flash',
    messages: [msg({ role: 'user', content: [{ type: 'text', text: 'hello' }] })],
    sessionId: masterId,
  })) {
    regularChunks.push(chunk)
  }
  const lastRegular = regularChunks.at(-1)
  expect(lastRegular?.type).toBe('finish')
  if (lastRegular?.type === 'finish') {
    expect(lastRegular.reason.kind).toBe('error')
    if (lastRegular.reason.kind === 'error') expect(lastRegular.reason.failure.code).toBe('UNKNOWN_MODEL')
  }
})

it('exposes activeRoleSelection and preserves system head, tool-call pairing, and compaction tail when trimming overflow', async () => {
  const { agent, ctx } = await fixture()
  await syncRoleModel(ctx, agent, { provider: 'momo-custom', model: 'deepseek-v4-flash' })
  expect(activeRoleSelection(agent)).toEqual({ provider: 'momo-custom', model: 'deepseek-v4-flash' })

  const msg = (value: Record<string, unknown>) => value as unknown as RequestMessage
  const messages: RequestMessage[] = [
    msg({ role: 'system', content: [{ type: 'text', text: 'System' }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'u1 ' + 'x'.repeat(300) }] }),
    msg({ role: 'assistant', content: [{ type: 'tool-call', id: 'tc1', name: 'read', arguments: '{}' }] }),
    msg({ role: 'tool', content: [{ type: 'text', text: 'tool output ' + 'y'.repeat(300) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'u2 recent question' }] }),
    msg({ role: 'assistant', content: [{ type: 'text', text: 'a2 recent answer' }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'COMPACTION_INSTRUCTION' }] }),
  ]
  const trimmed = trimCompactionMessagesForOverflow(messages)
  expect(trimmed).not.toBeNull()
  // Keeps system head, cuts cleanly on u2 (never leaving an orphaned tool message), and keeps final instruction.
  expect(trimmed!.map(m => m.role)).toEqual(['system', 'user', 'assistant', 'user'])
  expect(trimmed![0]!.content).toEqual([{ type: 'text', text: 'System' }])
  expect(trimmed!.at(-1)!.content).toEqual([{ type: 'text', text: 'COMPACTION_INSTRUCTION' }])
  expect(trimmed![1]!.content[0]).toEqual({
    type: 'text',
    text: '[Earlier conversation messages were omitted to fit the compaction model context window.]',
  })
})

it('recovers compaction from reasoning-only max-tokens truncation and empty-text stops by trimming, dropping reasoningEffort, and raising maxTokens', async () => {
  const ctx = new Context(); contexts.push(ctx)
  await ctx.plugin(LlmRuntime)
  const calls: Array<{ messageCount: number; maxTokens?: number; reasoningEffort?: string }> = []

  class ReasoningTruncationAdapter extends LlmAdapter {
    override async resolveModel(provider: string, model: string) {
      return {
        provider,
        id: model,
        name: model,
        context: { contextWindow: 128_000 },
        reasoning: { efforts: [{ id: ReasoningEffortId('high'), name: 'High' }] },
      }
    }
    override async * stream(options: GenerateOptions): AsyncIterable<StreamChunk> {
      calls.push({
        messageCount: options.messages.length,
        ...(options.maxTokens !== undefined ? { maxTokens: options.maxTokens } : {}),
        ...(options.reasoningEffort !== undefined ? { reasoningEffort: options.reasoningEffort } : {}),
      })
      if (calls.length === 1) {
        // Attempt 1: reasoning tokens exhaust maxTokens=4096 before emitting any text summary.
        yield { type: 'reasoning-delta', index: 0, text: 'thinking about everything...' }
        yield { type: 'finish', reason: { kind: 'max-tokens' } }
        return
      }
      if (calls.length === 2) {
        // Attempt 2: finishes stop with reasoning only and zero text blocks.
        yield { type: 'reasoning-delta', index: 0, text: 'still thinking only' }
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
      yield { type: 'text-delta', index: 0, text: '## Primary Request and Intent\n- recovered summary' }
      yield { type: 'finish', reason: { kind: 'stop' } }
    }
  }

  ctx.llm.registerAdapter(['momo-custom'], new ReasoningTruncationAdapter())
  installCompactionModelFallback(ctx, () => ({ provider: 'momo-custom', model: 'MiniMax-M3.1-Flash' }))

  const modelSource = { kind: 'model' as const, provider: 'momo-custom', model: 'MiniMax-M3.1-Flash' }
  const msg = (value: Record<string, unknown>) => value as unknown as RequestMessage
  const compactionPurpose = 'compaction' as unknown as GenerateOptions['purpose']
  const messages: RequestMessage[] = [
    msg({ role: 'system', content: [{ type: 'text', text: 'System' }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 1 ' + 'a'.repeat(400) }] }),
    msg({ role: 'assistant', source: modelSource, content: [{ type: 'text', text: 'Ans 1 ' + 'b'.repeat(400) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 2 ' + 'c'.repeat(400) }] }),
    msg({ role: 'assistant', source: modelSource, content: [{ type: 'text', text: 'Ans 2 ' + 'd'.repeat(400) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Turn 3 ' + 'e'.repeat(1200) }] }),
    msg({ role: 'user', content: [{ type: 'text', text: 'Condense ABOVE.' }] }),
  ]

  const chunks: StreamChunk[] = []
  for await (const chunk of ctx.llm.stream({
    provider: 'momo-custom',
    model: 'MiniMax-M3.1-Flash',
    maxTokens: 4096,
    reasoningEffort: ReasoningEffortId('high'),
    messages,
    sessionId: SessionId('master'),
    purpose: compactionPurpose,
  })) {
    chunks.push(chunk)
  }

  // Discards failed attempts' reasoning-only chunks and yields only the recovered summary stream.
  expect(calls).toHaveLength(3)
  expect(calls[0]).toMatchObject({ messageCount: 7, maxTokens: 4096, reasoningEffort: 'high' })
  expect(calls[1]).toMatchObject({ maxTokens: 16_384 })
  expect(calls[1]!.reasoningEffort).toBeUndefined()
  expect(calls[1]!.messageCount).toBeLessThan(calls[0]!.messageCount)
  expect(calls[2]!.messageCount).toBeLessThanOrEqual(calls[1]!.messageCount)
  expect(chunks.some(c => c.type === 'reasoning-delta')).toBe(false)
  expect(chunks.some(c => c.type === 'text-delta' && c.text.includes('recovered summary'))).toBe(true)
  expect(chunks.at(-1)).toEqual({ type: 'finish', reason: { kind: 'stop' } })
})
