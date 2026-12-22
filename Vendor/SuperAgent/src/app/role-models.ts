/** Resolves and seeds per-role default models on newly created sessions without mutating the global DSH default. */
import type { Context } from '@deepseek-ai/cordis'
import type { Agent, ModelSelection } from '@deepseek-ai/dsh-agent'
import { ReasoningEffortId, type ContentBlock, type GenerateOptions, type RequestMessage, type StreamChunk } from '@deepseek-ai/dsh-llm'
import type { RoleModel } from '../policy.ts'

/** Failure codes that indicate a compaction call targeted a removed, unconfigured, or unusable prior model. */
const COMPACTION_MODEL_FALLBACK_CODES = new Set([
  'UNKNOWN_MODEL',
  'NO_ADAPTER',
  'INVALID_CONFIG',
  'MISSING_CREDENTIAL',
  'INVALID_CREDENTIAL',
  'MODEL_UNSUPPORTED',
  'AUTH',
  'QUOTA',
  'ACCOUNT_QUOTA',
  'ACCOUNT_SIGN_IN_REQUIRED',
  'ACCOUNT_TOKEN_INVALID',
])
const MAX_COMPACTION_OVERFLOW_TRIMS = 3
const MIN_COMPACTION_RETRY_MAX_TOKENS = 16_384
const COMPACTION_OMISSION_NOTE = '[Earlier conversation messages were omitted to fit the compaction model context window.]'
const MIN_TRUNCATED_BLOCK_CHARS = 512

/** Resolve a configured route through the live provider; catalog membership is not a restriction. */
export async function resolveRoleModel(ctx: Context, model: RoleModel): Promise<ModelSelection> {
  const value = await ctx.llm.resolveCallConfig({ provider: model.provider, model: model.model,
    ...(model.reasoningEffort ? { reasoningEffort: ReasoningEffortId(model.reasoningEffort) } : {}) })
  return { provider: value.provider, model: value.model, ...(value.reasoningEffort ? { reasoningEffort: value.reasoningEffort } : {}) }
}

function sameSelection(left: ModelSelection | undefined, right: ModelSelection): boolean {
  return left !== undefined
    && left.provider === right.provider
    && left.model === right.model
    && (left.reasoningEffort ?? undefined) === (right.reasoningEffort ?? undefined)
}

function currentSessionSelection(agent: Agent): ModelSelection | undefined {
  const events = agent.session.snapshotEvents()
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i]!
    if (event.type === 'model/selection' && event.data && typeof event.data === 'object') {
      const sel = event.data as ModelSelection
      if (sel.provider && sel.model) return sel
    }
    if (event.type === 'request/header' && event.data && typeof event.data === 'object') {
      const cfg = (event.data as { header?: { config?: ModelSelection } }).header?.config
      if (cfg?.provider && cfg?.model) return cfg
    }
  }
  const header = agent.session.requestHeader()?.config
  return header?.provider && header?.model ? header : undefined
}

const activeOverrides = new WeakMap<Agent, { update(selection: ModelSelection): void; current(): ModelSelection | undefined }>()

/** Returns the pending or assembled role-model override installed on `agent`, if any. */
export function activeRoleSelection(agent: Agent): ModelSelection | undefined {
  return activeOverrides.get(agent)?.current()
}

function installSelectionOverride(ctx: Context, agent: Agent, initialSelection: ModelSelection): void {
  const existing = activeOverrides.get(agent)
  if (existing) {
    existing.update(initialSelection)
    return
  }
  let pending: ModelSelection | undefined = initialSelection
  let assembled: ModelSelection | undefined
  const controller = {
    update(selection: ModelSelection) {
      pending = selection
    },
    current() {
      return pending ?? assembled
    },
  }
  activeOverrides.set(agent, controller)
  agent.ctx.effect(() => {
    const disposers = [
      agent.ctx.on('system-prompt/assemble', async (_assembly, _context, next) => {
        const selection = pending
        const result = await next()
        assembled = selection
        return selection ? { ...result, variables: { ...result.variables, provider: selection.provider, model: selection.model } } : result
      }, { prepend: true }),
      agent.ctx.on('agent/request', async (_payload, next) => {
        const result = await next()
        if (!assembled) return result
        const { reasoningEffort: _inherited, ...rest } = result
        return { ...rest, ...assembled }
      }, { prepend: true }),
      ctx.on('session/event', (session, event) => {
        if (session !== agent.session || !pending) return
        if (event.type === 'model/selection') {
          const nextSel = event.data as ModelSelection | undefined
          if (nextSel && !sameSelection(pending, nextSel)) pending = undefined
        } else if (event.type === 'request/header') {
          const cfg = (event.data as { header?: { config?: ModelSelection } } | undefined)?.header?.config
          if (!cfg || sameSelection(pending, cfg)) pending = undefined
        }
      }),
    ]
    return () => {
      activeOverrides.delete(agent)
      disposers.forEach(dispose => dispose())
    }
  })
}

function messageCharWeight(message: RequestMessage): number {
  if (!Array.isArray(message.content)) return 0
  let total = 0
  for (const block of message.content) {
    if (block.type === 'text' || block.type === 'reasoning') total += block.text.length
    else if (block.type === 'tool-call') total += block.name.length + block.arguments.length
    else total += 64
  }
  return total
}

function prependOmissionNotice(message: RequestMessage): RequestMessage {
  const noticeBlock: ContentBlock = { type: 'text', text: COMPACTION_OMISSION_NOTE }
  const content = message.content
  if (Array.isArray(content)) {
    const first = content[0]
    if (first && first.type === 'text' && first.text === COMPACTION_OMISSION_NOTE) return message
    return { ...message, content: [noticeBlock, ...content] } as RequestMessage
  }
  return message
}

function shrinkOversizedMessageBlocks(messages: readonly RequestMessage[]): RequestMessage[] | null {
  let shrunk = false
  const next = messages.map(message => {
    if (!Array.isArray(message.content)) return message
    let changed = false
    const content = message.content.map(block => {
      if ((block.type === 'text' || block.type === 'reasoning') && block.text.length > MIN_TRUNCATED_BLOCK_CHARS * 2) {
        const keep = Math.max(MIN_TRUNCATED_BLOCK_CHARS, Math.floor(block.text.length / 2))
        const head = Math.floor(keep * 0.65)
        const tail = keep - head
        changed = true
        shrunk = true
        return {
          ...block,
          text: `${block.text.slice(0, head)}\n...[truncated to fit compaction context window]...\n${block.text.slice(block.text.length - tail)}`,
        }
      }
      return block
    })
    return changed ? ({ ...message, content } as RequestMessage) : message
  })
  return shrunk ? next : null
}

/**
 * Progressively trims the oldest middle messages of a compaction summarization request when the target
 * model's context window is smaller than the history accumulated under a previous wider-window model.
 * Preserves leading system messages, tool-call/result pairing by cutting on `user` turns, and the final
 * compaction instruction message. Returns `null` when no further reduction is possible.
 */
export function trimCompactionMessagesForOverflow(messages: readonly RequestMessage[]): RequestMessage[] | null {
  if (messages.length < 3) return null
  let headEnd = 0
  while (headEnd < messages.length - 1 && messages[headEnd]!.role === 'system') headEnd += 1
  const tailIdx = messages.length - 1
  const middle = messages.slice(headEnd, tailIdx)
  if (middle.length === 0) return null

  const head = messages.slice(0, headEnd)
  const tail = messages[tailIdx]!

  if (middle.length >= 2) {
    const weights = middle.map(messageCharWeight)
    const totalWeight = weights.reduce((sum, w) => sum + w, 0)
    const targetDrop = Math.max(1, Math.floor(totalWeight * 0.45))

    let dropped = 0
    let cutIdx = -1
    for (let i = 0; i < middle.length; i++) {
      if (i > 0 && dropped >= targetDrop && middle[i]!.role === 'user') {
        cutIdx = i
        break
      }
      dropped += weights[i]!
    }
    if (cutIdx === -1) {
      for (let i = middle.length - 1; i >= 1; i--) {
        if (middle[i]!.role === 'user') {
          cutIdx = i
          break
        }
      }
    }
    if (cutIdx > 0 && cutIdx < middle.length) {
      const kept = middle.slice(cutIdx)
      kept[0] = prependOmissionNotice(kept[0]!)
      return [...head, ...kept, tail]
    }
  }

  const shrunk = shrinkOversizedMessageBlocks(middle)
  return shrunk ? [...head, ...shrunk, tail] : null
}

/**
 * Guards `purpose === 'compaction'` LLM stream calls against stale/removed previous models during model switches,
 * context-window overflow when switching from a wider-window model to a narrower one, and reasoning-model
 * `max-tokens` / no-text exhaustion where thinking tokens consume the summary budget before emitting text.
 * Buffers each attempt's stream chunks so failed or truncated attempts can be discarded and retried cleanly.
 */
export function installCompactionModelFallback(
  ctx: Context,
  resolveFallback: (sessionId: string | undefined) => { provider: string; model: string } | undefined,
): () => void {
  const internalCalls = new WeakSet<GenerateOptions>()

  return ctx.on('llm/stream', (options, next) => {
    if ((options.purpose as string | undefined) !== 'compaction' || internalCalls.has(options)) return next()

    return (async function* (): AsyncGenerator<StreamChunk> {
      let currentOptions = options
      let currentStream: AsyncIterable<StreamChunk> = next()
      let switchedModel = false
      let overflowTrims = 0
      let relaxedBudgetOnce = false

      while (true) {
        const buffered: StreamChunk[] = []
        let hasText = false
        let finishChunk: Extract<StreamChunk, { type: 'finish' }> | undefined

        for await (const chunk of currentStream) {
          buffered.push(chunk)
          if (chunk.type === 'text-delta' && chunk.text.trim().length > 0) {
            hasText = true
          } else if (chunk.type === 'finish') {
            finishChunk = chunk
          }
        }

        if (currentOptions.signal?.aborted || !finishChunk) {
          for (const chunk of buffered) yield chunk
          return
        }

        if (finishChunk.reason.kind === 'stop' && hasText) {
          for (const chunk of buffered) yield chunk
          return
        }

        const failureCode = finishChunk.reason.kind === 'error'
          ? String(finishChunk.reason.failure.code || '').trim().toUpperCase()
          : ''

        if (!switchedModel && finishChunk.reason.kind === 'error' && COMPACTION_MODEL_FALLBACK_CODES.has(failureCode)) {
          const fallback = resolveFallback(currentOptions.sessionId)
          if (fallback && (fallback.provider !== currentOptions.provider || fallback.model !== currentOptions.model)) {
            switchedModel = true
            ctx.logger.warn(
              'dsh-superagent compaction model %s/%s failed (%s); retrying with %s/%s',
              currentOptions.provider,
              currentOptions.model,
              failureCode,
              fallback.provider,
              fallback.model,
            )
            const { reasoningEffort: _staleEffort, ...rest } = currentOptions
            const nextOptions: GenerateOptions = {
              ...rest,
              provider: fallback.provider,
              model: fallback.model,
            }
            internalCalls.add(nextOptions)
            currentOptions = nextOptions
            currentStream = ctx.llm.stream(nextOptions)
            continue
          }
        }

        const isTruncationOrEmpty = finishChunk.reason.kind === 'max-tokens'
          || failureCode === 'MAX_TOKENS'
          || (finishChunk.reason.kind === 'stop' && !hasText)
        const isOverflow = failureCode === 'CONTEXT_WINDOW_EXCEEDED'

        if ((isOverflow || isTruncationOrEmpty) && overflowTrims < MAX_COMPACTION_OVERFLOW_TRIMS) {
          const trimmed = trimCompactionMessagesForOverflow(currentOptions.messages)
          const currentMaxTokens = typeof currentOptions.maxTokens === 'number' && Number.isFinite(currentOptions.maxTokens)
            ? currentOptions.maxTokens
            : undefined
          const bumpedMaxTokens = isTruncationOrEmpty && (currentMaxTokens === undefined || currentMaxTokens < MIN_COMPACTION_RETRY_MAX_TOKENS)
            ? MIN_COMPACTION_RETRY_MAX_TOKENS
            : currentMaxTokens
          const canRelaxWithoutTrim = !trimmed
            && isTruncationOrEmpty
            && !relaxedBudgetOnce
            && (currentOptions.reasoningEffort !== undefined || bumpedMaxTokens !== currentMaxTokens)

          if (trimmed || canRelaxWithoutTrim) {
            if (trimmed) overflowTrims += 1
            else relaxedBudgetOnce = true
            const cause = isOverflow ? 'context window exceeded'
              : finishChunk.reason.kind === 'max-tokens' || failureCode === 'MAX_TOKENS' ? 'max-tokens truncation'
                : 'empty summary text'
            ctx.logger.warn(
              'dsh-superagent compaction for %s/%s hit %s; retrying (%d -> %d messages, pass %d)',
              currentOptions.provider,
              currentOptions.model,
              cause,
              currentOptions.messages.length,
              trimmed ? trimmed.length : currentOptions.messages.length,
              overflowTrims,
            )
            const { reasoningEffort: _dropEffort, ...rest } = currentOptions
            const nextOptions: GenerateOptions = {
              ...rest,
              messages: trimmed ?? currentOptions.messages,
              ...(bumpedMaxTokens !== undefined ? { maxTokens: bumpedMaxTokens } : {}),
            }
            internalCalls.add(nextOptions)
            currentOptions = nextOptions
            currentStream = ctx.llm.stream(nextOptions)
            continue
          }
        }

        for (const chunk of buffered) yield chunk
        return
      }
    })()
  })
}

/** Actively align an existing or newly created session with its configured role model without mutating the global DSH default. */
export async function syncRoleModel(ctx: Context, agent: Agent, model: RoleModel | null): Promise<void> {
  if (!model) return
  const current = currentSessionSelection(agent)
  if (current && current.provider === model.provider && current.model === model.model
    && (current.reasoningEffort ?? undefined) === (model.reasoningEffort ?? undefined)) return
  const selected = await resolveRoleModel(ctx, model)
  if (sameSelection(current, selected)) return
  installSelectionOverride(ctx, agent, selected)
  agent.session.append('model/selection', selected)
  await ctx.sessionPersistence.flush()
}

/** Seed a role's configured model onto a brand-new session before its first request, or sync resumed sessions in MoMo desktop mode. */
export async function initializeRoleModel(ctx: Context, agent: Agent, model: RoleModel | null): Promise<void> {
  if (!model) return
  const hasExisting = Boolean(agent.session.requestHeader() || agent.session.snapshotEvents().some(event => event.type === 'model/selection'))
  if (hasExisting && !process.env.MOMO_DATA_DIR?.trim()) return
  await syncRoleModel(ctx, agent, model)
}
