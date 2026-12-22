/** Projects active model budget retry waits and terminal turn errors from session event streams without modifying retry policy or logs. */
export interface RetryHealthEvent { readonly type: string; readonly seq: number; readonly time: number; readonly data: unknown }
export interface BudgetRetryStatus { sessionId: string; provider: string; attempts: number; since: string; lastAt: string }
export interface TurnErrorStatus {
  sessionId: string
  turn: number
  seq: number
  at: string
  code: string
  message: string
  status?: number
  provider?: string
  triggerIds?: string[]
}
export interface SessionTurnSummary {
  lastTurnEndReason?: string
  consecutiveMaxTokensTurns: number
}
type Chain = { id: string; provider: string; status: BudgetRetryStatus }
type State = {
  seq: number
  turn: number
  step: number
  ended: boolean
  settled: boolean
  active?: Chain
  provider?: string
  turnClaimedMessage: boolean
  turnTriggers: string[]
  turnError?: TurnErrorStatus
  lastTurnEndReason?: string
  consecutiveMaxTokensTurns: number
}
const PROVIDER_NAME = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$/
const MAX_TURN_TRIGGERS = 32
const MAX_RELAY_PARSE_CHARS = 65_536
const MAX_ERROR_MESSAGE_CHARS = 500
const record = (value: unknown): Record<string, unknown> | undefined => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined
const ordinal = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const safeProvider = (value: unknown): string | undefined => typeof value === 'string' && PROVIDER_NAME.test(value) ? value : undefined

function safeCode(value: unknown): string {
  if (typeof value !== 'string') return 'UNKNOWN'
  const cleaned = value.replace(/[\r\n\t\x00-\x1f\x7f]+/g, ' ').trim().slice(0, 80)
  return cleaned || 'UNKNOWN'
}

function httpStatus(value: unknown, code: string): number | undefined {
  if (typeof value === 'number' && Number.isInteger(value) && value >= 100 && value <= 599) return value
  const fromCode = /^HTTP_([1-5]\d\d)$/.exec(code)
  return fromCode ? Number(fromCode[1]) : undefined
}

function sanitizeErrorMessage(value: unknown): string {
  if (typeof value !== 'string') return ''
  return value
    .slice(0, 4096)
    .replace(/[\r\n\t\x00-\x1f\x7f]+/g, ' ')
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi, 'Bearer [REDACTED]')
    .replace(/([?&](?:api[_-]?key|key|token|access_token)=)[^&\s"'<>]+/gi, '$1[REDACTED]')
    .replace(/((?:authorization|x-api-key|api[_-]?key|secret|token)["']?\s*[:=]\s*["']?)[^\s,;}"']+/gi, '$1[REDACTED]')
    .replace(/\bsk-[A-Za-z0-9_-]{12,}\b/g, '[REDACTED]')
    .replace(/\bAIza[0-9A-Za-z_-]{20,}\b/g, '[REDACTED]')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, MAX_ERROR_MESSAGE_CHARS)
}

function extractTurnError(raw: unknown): { code: string; message: string; status?: number } {
  if (typeof raw === 'string') return { code: 'UNKNOWN', message: sanitizeErrorMessage(raw) }
  const failure = record(raw)
  if (!failure) return { code: 'UNKNOWN', message: '' }
  const code = safeCode(failure.code ?? failure.type)
  const status = httpStatus(failure.status, code)
  const message = sanitizeErrorMessage(failure.message)
  return { code, message, ...(status !== undefined ? { status } : {}) }
}

function pushTriggerId(target: string[], value: unknown): void {
  if (typeof value !== 'string') return
  const trimmed = value.trim()
  if (!trimmed || trimmed.length > 256 || target.includes(trimmed)) return
  target.push(trimmed)
  if (target.length > MAX_TURN_TRIGGERS) target.splice(0, target.length - MAX_TURN_TRIGGERS)
}

/** Collect trigger IDs from trusted `dsh-superagent` relay messages claimed in the current open turn. */
function extractRelayTriggerIds(data: Record<string, unknown>, target: string[]): void {
  const source = record(data.source)
  if (source?.kind !== 'dsh-superagent' || source.form !== 'relay') return
  if (!Array.isArray(data.content)) return
  for (const item of data.content) {
    const block = record(item)
    if (block?.type !== 'text' || typeof block.text !== 'string') continue
    if (block.text.length === 0 || block.text.length > MAX_RELAY_PARSE_CHARS || block.text[0] !== '{') continue
    try {
      const parsed = record(JSON.parse(block.text))
      if (!parsed || (parsed.kind !== 'candidate' && parsed.kind !== 'follow_up')) continue
      pushTriggerId(target, parsed.trigger_id)
      if (Array.isArray(parsed.batch)) {
        for (const entry of parsed.batch) pushTriggerId(target, record(entry)?.trigger_id)
      }
    } catch { /* Ignore non-JSON relay payloads. */ }
  }
}

/** Identify model budget exhaustion from structured failure metadata without inspecting assistant message content. */
function budgetFailure(value: unknown): boolean {
  const failure = record(value)
  if (!failure) return false
  if ([401, 403, 429].includes(Number(failure.status)) || typeof failure.code === 'string' && /AUTH|RATE_LIMIT|CONTEXT|TOKEN_LIMIT/i.test(failure.code)) return false
  if (failure.type === 'budget_exceeded' || failure.code === 'budget_exceeded') return true
  if (typeof failure.message !== 'string') return false
  const message = failure.message.slice(0, 8192)
  try {
    const body = record(JSON.parse(message.slice(message.indexOf('{'))))
    const error = record(body?.error) ?? body
    if (error?.type === 'budget_exceeded' || error?.code === 'budget_exceeded') return true
  } catch { /* Some providers expose only the known plain-text budget error. */ }
  return /\bBudget has been exceeded(?:!|[.:]|$)/i.test(message)
}

/**
 * Tracks which managed sessions are currently blocked on model budget retries and records the latest terminal `turn/end` error per session.
 * `Sessions` feeds session events into it and mirrors the aggregated retry state into the `models` health entry, while `http` exposes the master session's terminal turn error on `/orchestrator/api/state` and `resources` attaches per-session retry status to ticket cards.
 */
export class RetryHealth {
  private readonly sessions = new Map<string, State>()

  /** Replay an ordered native event snapshot; the caller must clear idle or disposed agents afterwards. */
  restore(sessionId: string, events: readonly RetryHealthEvent[]): void {
    this.sessions.delete(sessionId)
    for (const event of events) this.observe(sessionId, event)
  }

  /** Clear active retry status while preserving the sequence watermark and any terminal turn error. */
  clear(sessionId: string): void {
    const state = this.sessions.get(sessionId)
    if (state) { state.active = undefined; state.settled = true }
  }

  /** Clear any recorded terminal turn error (such as when a session is disposed) while preserving the sequence watermark. */
  clearTurnError(sessionId: string): void {
    const state = this.sessions.get(sessionId)
    if (state) {
      state.turnError = undefined
      state.turnClaimedMessage = false
      state.turnTriggers = []
      state.consecutiveMaxTokensTurns = 0
    }
  }

  /** Returns detached summary of the latest terminal turn reason and consecutive `max-tokens` truncation streak. */
  turnSummary(sessionId: string): SessionTurnSummary {
    const state = this.sessions.get(sessionId)
    if (!state) return { consecutiveMaxTokensTurns: 0 }
    return {
      ...(state.lastTurnEndReason ? { lastTurnEndReason: state.lastTurnEndReason } : {}),
      consecutiveMaxTokensTurns: state.consecutiveMaxTokensTurns,
    }
  }

  get(sessionId: string): BudgetRetryStatus | undefined {
    const status = this.sessions.get(sessionId)?.active?.status
    return status ? { ...status } : undefined
  }

  /** Returns a detached copy of `sessionId`'s latest terminal turn error when its last closed turn ended with an error. */
  turnError(sessionId: string): TurnErrorStatus | undefined {
    const error = this.sessions.get(sessionId)?.turnError
    return error ? { ...error, ...(error.triggerIds !== undefined ? { triggerIds: [...error.triggerIds] } : {}) } : undefined
  }

  list(): BudgetRetryStatus[] {
    return [...this.sessions.values()].flatMap(state => state.active ? [{ ...state.active.status }] : [])
  }

  observe(sessionId: string, event: RetryHealthEvent): void {
    if (!ordinal(event.seq) || !Number.isFinite(event.time) || event.time < 0 || event.time > 8.64e15) return
    let state = this.sessions.get(sessionId)
    if (!state) { state = { seq: -1, turn: -1, step: -1, ended: false, settled: false, turnClaimedMessage: false, turnTriggers: [], consecutiveMaxTokensTurns: 0 }; this.sessions.set(sessionId, state) }
    if (event.seq <= state.seq) return
    state.seq = event.seq
    const data = record(event.data)
    if (!data) return
    if (event.type === 'request/context' || event.type === 'model/selection') {
      state.provider = safeProvider(data.provider) ?? state.provider
      return
    }
    if (event.type === 'request/header') {
      const cfg = record(record(data.header)?.config)
      state.provider = safeProvider(cfg?.provider) ?? state.provider
      return
    }
    if (event.type === 'user/message') {
      if (state.turn >= 0 && !state.ended) {
        state.turnClaimedMessage = true
        extractRelayTriggerIds(data, state.turnTriggers)
      }
      return
    }
    if (event.type === 'turn/start' || event.type === 'turn/end') {
      if (!ordinal(data.turn) || data.turn < state.turn) return
      if (data.turn === state.turn && (event.type === 'turn/start' || state.ended)) return
      if (data.turn > state.turn) Object.assign(state, { turn: data.turn, step: -1, ended: false, settled: false, active: undefined, turnClaimedMessage: false, turnTriggers: [] })
      if (event.type === 'turn/end') {
        state.active = undefined
        state.ended = true
        const reason = record(data.reason)
        const reasonKind = typeof reason?.kind === 'string' ? reason.kind.trim().slice(0, 40) : undefined
        if (reasonKind) state.lastTurnEndReason = reasonKind
        if (reasonKind === 'error' || reasonKind === 'max-tokens') {
          const parsed = reasonKind === 'error'
            ? extractTurnError(reason?.error)
            : { code: 'MAX_TOKENS', message: 'Model output was truncated at the token limit before completing the turn' }
          if (reasonKind === 'max-tokens') state.consecutiveMaxTokensTurns += 1
          else state.consecutiveMaxTokensTurns = 0
          // Preserve triggerIds from prior consecutive failing turns so a queued ambient turn failing within the poll window cannot hide an earlier failed chat trigger.
          const priorTriggers = state.turnError?.triggerIds
          let triggerIds: string[] | undefined
          if (state.turnClaimedMessage || priorTriggers !== undefined) {
            triggerIds = priorTriggers ? [...priorTriggers] : []
            for (const id of state.turnTriggers) pushTriggerId(triggerIds, id)
          }
          state.turnError = {
            sessionId,
            turn: data.turn,
            seq: event.seq,
            at: new Date(event.time).toISOString(),
            ...parsed,
            ...(state.provider ? { provider: state.provider } : {}),
            ...(triggerIds !== undefined ? { triggerIds } : {}),
          }
        } else {
          state.turnError = undefined
          state.consecutiveMaxTokensTurns = 0
        }
        state.turnClaimedMessage = false
        state.turnTriggers = []
      }
      return
    }
    if (event.type === 'llm/retry-started') return // A retry attempt starting does not mean the budget failure has recovered.
    if (!['step/start', 'llm/retry', 'assistant/message'].includes(event.type)) return
    if (!ordinal(data.turn) || !ordinal(data.step)) return
    if (data.turn < state.turn || data.turn === state.turn && (state.ended || data.step < state.step)) return
    if (event.type === 'assistant/message') {
      const source = record(record(data.message)?.source)
      if (data.interrupted !== true && source?.kind === 'model') {
        state.provider = safeProvider(source.provider) ?? state.provider
        state.turnError = undefined
        if (state.active && data.turn === state.turn && data.step === state.step && source.provider === state.active.provider) {
          state.active = undefined; state.settled = true
        }
      }
      return
    }
    if (data.turn > state.turn || data.step > state.step) Object.assign(state, { turn: data.turn, step: data.step, ended: false, settled: false, active: undefined })
    if (event.type === 'step/start' || state.settled) return
    if (typeof data.retryId !== 'string' || !data.retryId || typeof data.provider !== 'string' || typeof data.retry !== 'number' || !Number.isInteger(data.retry) || data.retry < 1) return
    state.provider = safeProvider(data.provider) ?? state.provider
    if (!budgetFailure(data.failure)) { state.active = undefined; return }
    const attempts = Math.min(data.retry, Number.MAX_SAFE_INTEGER)
    const previous = state.active?.id === data.retryId && state.active.provider === data.provider ? state.active.status : undefined
    if (previous && attempts <= previous.attempts) return
    const at = new Date(event.time).toISOString()
    state.active = { id: data.retryId, provider: data.provider, status: {
      sessionId, provider: safeProvider(data.provider) ?? 'unknown', attempts,
      since: previous?.since ?? at, lastAt: at,
    } }
  }
}
