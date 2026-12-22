import { createAssistantMessage } from '@deepseek-ai/dsh-llm'
import { SessionSeq, type SessionEvent } from '@deepseek-ai/dsh-session'
import { expect, it } from 'vitest'
import { RetryHealth, type RetryHealthEvent } from '../src/app/retry-health.ts'

const epoch = Date.parse('2026-09-21T08:00:00Z')
const event = (type: string, seq: number, data: unknown): RetryHealthEvent => ({ type, seq, time: epoch + seq * 1000, data })
const retry = (seq: number, data: Record<string, unknown> = {}) => event('llm/retry', seq, {
  retryId: 'chain-a', turn: 1, step: 2, provider: 'provider-a', mode: 'always', retry: 1, policyKey: 'opaque', delayMs: 10000,
  failure: { code: 'INVALID_REQUEST', message: 'OpenAI API error (400): {"type":"budget_exceeded","message":"Budget has been exceeded! Current cost: 100, Max budget: 99","secret":"never disclose"}' }, ...data,
})
const success = (seq: number, turn = 1, step = 2, provider = 'provider-a'): SessionEvent<'assistant/message'> => ({
  type: 'assistant/message', seq: SessionSeq(seq), time: epoch + seq * 1000, surfaceOp: 'append',
  data: { turn, step, stream: [], message: createAssistantMessage({ content: [], source: { provider, model: 'test-model' } }) },
})

it('projects native retry schedules without exposing failure text or policy data', () => {
  const health = new RetryHealth()
  health.observe('worker-a', retry(1))
  health.observe('worker-a', event('llm/retry-started', 2, { retryId: 'chain-a', turn: 1, step: 2, retry: 1 }))
  expect(health.get('worker-a')).toEqual({ sessionId: 'worker-a', provider: 'provider-a', attempts: 1, since: '2026-09-21T08:00:01.000Z', lastAt: '2026-09-21T08:00:01.000Z' })
  health.observe('worker-a', retry(3, { retry: 345 }))
  expect(health.get('worker-a')).toEqual({ sessionId: 'worker-a', provider: 'provider-a', attempts: 345, since: '2026-09-21T08:00:01.000Z', lastAt: '2026-09-21T08:00:03.000Z' })
  expect(JSON.stringify(health.list())).not.toMatch(/secret|Current cost|Max budget|policyKey|failure|chain-a/)
})

it.each([
  { type: 'budget_exceeded', message: 'provider omitted body', code: 'INVALID_REQUEST' },
  { code: 'budget_exceeded', message: 'provider omitted body' },
  { code: 'INVALID_REQUEST', message: '{"error":{"type":"budget_exceeded"}}' },
  { code: 'INVALID_REQUEST', message: 'Budget has been exceeded! Current cost: redacted' },
])('recognizes budget failure metadata or a known provider message: %j', failure => {
  const health = new RetryHealth(); health.observe('master', retry(1, { failure }))
  expect(health.get('master')?.attempts).toBe(1)
})

it.each([
  { code: 'RATE_LIMIT', status: 429, message: 'Too many requests' },
  { code: 'INVALID_REQUEST', status: 429, message: 'Budget has been exceeded!' },
  { code: 'AUTHENTICATION_ERROR', message: 'Budget has been exceeded!' },
  { code: 'INVALID_REQUEST', status: 401, message: 'Budget has been exceeded!' },
  { code: 'CONTEXT_LENGTH_EXCEEDED', message: 'Context budget has been exceeded!' },
  { code: 'INVALID_REQUEST', message: 'maximum context length exceeded' },
  { code: 'INVALID_REQUEST', message: 'a budget was mentioned in this error but was not exceeded' },
  null,
])('does not classify another failure as a budget wait: %j', failure => {
  const health = new RetryHealth(); health.observe('worker', retry(1, { failure }))
  expect(health.list()).toEqual([])
})

it('ignores quoted assistant/user text and failed attempts without a scheduled retry', () => {
  const health = new RetryHealth()
  health.observe('worker', event('user/message', 1, { content: [{ type: 'text', text: 'Budget has been exceeded!' }] }))
  health.observe('worker', event('assistant/message', 2, { turn: 1, step: 2, message: { content: [{ type: 'text', text: '{"type":"budget_exceeded"}' }] } }))
  health.observe('worker', event('assistant/attempt', 3, { turn: 1, step: 2, failure: { type: 'budget_exceeded' } }))
  expect(health.list()).toEqual([])
})

it('keeps independent sessions and starts a fresh status for a new provider or chain', () => {
  const health = new RetryHealth()
  health.observe('a', retry(1, { retry: 12 })); health.observe('b', retry(1, { provider: 'provider-b' }))
  health.observe('a', retry(2, { provider: 'fallback', retry: 1 }))
  expect(health.get('a')).toMatchObject({ provider: 'fallback', attempts: 1, since: '2026-09-21T08:00:02.000Z' })
  health.observe('a', success(3)) // An old provider output must not clear the current chain.
  expect(health.get('a')?.provider).toBe('fallback')
  health.observe('a', retry(4, { provider: 'fallback', retryId: 'chain-b', retry: 1 }))
  expect(health.get('a')?.since).toBe('2026-09-21T08:00:04.000Z')
  health.observe('a', success(5, 1, 2, 'fallback'))
  expect(health.get('a')).toBeUndefined()
  expect(health.get('b')?.provider).toBe('provider-b')
})

it('does not let duplicate, out-of-order or previous-step events replace or clear the active wait', () => {
  const health = new RetryHealth()
  health.observe('worker', retry(5, { step: 3, retry: 2 }))
  health.observe('worker', retry(5, { step: 3, retry: 99 }))
  health.observe('worker', success(4, 1, 3))
  health.observe('worker', success(6, 1, 2))
  health.observe('worker', retry(7, { step: 2, retry: 100 }))
  health.observe('worker', event('turn/end', 8, { turn: 0 }))
  health.observe('worker', retry(9, { step: 3, retry: 1 }))
  expect(health.get('worker')).toMatchObject({ attempts: 2, since: '2026-09-21T08:00:05.000Z', lastAt: '2026-09-21T08:00:05.000Z' })
  health.observe('worker', success(10, 1, 3))
  expect(health.get('worker')).toBeUndefined()
  health.observe('worker', retry(11, { step: 3, retry: 3 }))
  expect(health.get('worker')).toBeUndefined()
})

it('does not treat interrupted assistant output as success', () => {
  const health = new RetryHealth(); health.observe('worker', retry(1))
  const interrupted = success(2)
  health.observe('worker', { ...interrupted, data: { ...interrupted.data, interrupted: true } })
  expect(health.get('worker')).toBeDefined()
  health.observe('worker', success(3))
  expect(health.get('worker')).toBeUndefined()
})

it('clears when the active request now retries a different failure, not when the retry starts', () => {
  const health = new RetryHealth(); health.observe('worker', retry(1))
  health.observe('worker', event('llm/retry-started', 2, { retryId: 'chain-a', turn: 1, step: 2, retry: 1 }))
  expect(health.get('worker')).toBeDefined()
  health.observe('worker', retry(3, { retry: 2, failure: { code: 'RATE_LIMIT', status: 429, message: 'Try later' } }))
  expect(health.get('worker')).toBeUndefined()
  health.observe('worker', retry(4, { retry: 3 }))
  expect(health.get('worker')?.since).toBe('2026-09-21T08:00:04.000Z')
})

it.each(['turn/end', 'turn/start', 'step/start', 'idle', 'disposed'])('clears active status at %s without reviving on late events', boundary => {
  const health = new RetryHealth(); health.observe('worker', retry(1))
  if (boundary === 'idle' || boundary === 'disposed') health.clear('worker')
  else health.observe('worker', event(boundary, 2, boundary === 'turn/start' ? { turn: 2 } : boundary === 'step/start' ? { turn: 1, step: 3 } : { turn: 1 }))
  expect(health.get('worker')).toBeUndefined()
  health.observe('worker', retry(3, { retry: 2 }))
  expect(health.get('worker')).toBeUndefined()
  health.observe('worker', retry(4, { turn: 3, step: 1 }))
  expect(health.get('worker')?.attempts).toBe(1)
})

it('reconstructs only the active wait from a restored snapshot and permits idle cleanup', () => {
  const health = new RetryHealth()
  const history = [retry(1), success(2), event('step/start', 3, { turn: 1, step: 3 }), retry(4, { step: 3, retryId: 'chain-b' }), event('llm/retry-started', 5, { turn: 1, step: 3, retryId: 'chain-b', retry: 1 })]
  health.restore('worker', history)
  expect(health.get('worker')).toEqual({ sessionId: 'worker', provider: 'provider-a', attempts: 1, since: '2026-09-21T08:00:04.000Z', lastAt: '2026-09-21T08:00:04.000Z' })
  health.restore('worker', history)
  expect(health.list()).toHaveLength(1)
  health.restore('worker', [...history, event('turn/end', 6, { turn: 1 })])
  expect(health.list()).toEqual([])
  health.restore('worker', history); health.clear('worker')
  expect(health.list()).toEqual([])
})

it('bounds counters and provider labels and exposes detached status values only', () => {
  const health = new RetryHealth()
  health.observe('worker', retry(1, { retry: Number.MAX_VALUE, provider: 'provider-a\nAuthorization: Bearer secret' }))
  expect(health.get('worker')).toMatchObject({ attempts: Number.MAX_SAFE_INTEGER, provider: 'unknown' })
  expect(JSON.stringify(health.list())).not.toContain('secret')
  const status = health.get('worker')!; status.provider = 'mutated'
  health.list()[0]!.attempts = 0
  expect(health.get('worker')).toMatchObject({ attempts: Number.MAX_SAFE_INTEGER, provider: 'unknown' })
})

it.each([NaN, Infinity, -1, 1.5])('ignores malformed retry count %s', attempts => {
  const health = new RetryHealth(); health.observe('worker', retry(1, { retry: attempts }))
  expect(health.list()).toEqual([])
})

it('projects terminal turn/end errors with turn, seq, timestamp, provider and relay triggerIds without polluting budget retries', () => {
  const health = new RetryHealth()
  health.observe('master', event('turn/start', 1, { turn: 1 }))
  health.observe('master', event('user/message', 2, {
    id: 'dsh-superagent:req-1', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:user-1', batch: [{ trigger_id: 'momo:user-0' }] }) }],
  }))
  // Untrusted direct user text must never spoof triggerIds.
  health.observe('master', event('user/message', 3, {
    id: 'user-msg', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:spoofed' }) }],
  }))
  health.observe('master', event('request/context', 4, { provider: 'google', model: 'gemini-bad' }))
  health.observe('master', event('step/start', 5, { turn: 1, step: 0 }))
  health.observe('master', event('turn/end', 6, {
    turn: 1,
    reason: {
      kind: 'error',
      error: {
        code: 'INVALID_REQUEST',
        status: 400,
        message: '400 INVALID_ARGUMENT: {"api_key": "json-secret-val", "token": "json-tok-9"} Authorization: Bearer secret-jwt https://example.test/v1?key=AIzaSy1234567890123456789012 sk-proj-secret1234567890',
      },
    },
  }))

  expect(health.list()).toEqual([])
  const turnError = health.turnError('master')
  expect(turnError).toEqual({
    sessionId: 'master',
    turn: 1,
    seq: 6,
    at: '2026-09-21T08:00:06.000Z',
    code: 'INVALID_REQUEST',
    status: 400,
    provider: 'google',
    triggerIds: ['momo:user-1', 'momo:user-0'],
    message: expect.stringContaining('400 INVALID_ARGUMENT'),
  })
  expect(turnError!.message).not.toMatch(/json-secret-val|json-tok-9|secret-jwt|AIzaSy1234567890123456789012|sk-proj-secret1234567890/)

  // Going idle after turn/end clears active retry waits only, keeping the terminal turn error observable.
  health.clear('master')
  expect(health.turnError('master')).toEqual(turnError)

  // Returned copies are detached.
  turnError!.triggerIds!.push('mutated')
  expect(health.turnError('master')?.triggerIds).toEqual(['momo:user-1', 'momo:user-0'])
})

it('clears terminal turn error on subsequent model output, non-error turn/end, or explicit disposal, and rejects stale events', () => {
  const health = new RetryHealth()
  health.observe('master', event('turn/start', 1, { turn: 1 }))
  health.observe('master', event('turn/end', 2, {
    turn: 1, reason: { kind: 'error', error: { code: 'HTTP_404', message: '404 model not found' } },
  }))
  expect(health.turnError('master')).toMatchObject({ turn: 1, seq: 2, code: 'HTTP_404', status: 404 })

  // Duplicate seq or older turn cannot overwrite it.
  health.observe('master', event('turn/end', 2, { turn: 1, reason: { kind: 'completed' } }))
  health.observe('master', event('turn/end', 3, { turn: 0, reason: { kind: 'completed' } }))
  expect(health.turnError('master')?.turn).toBe(1)

  // Starting turn 2 keeps turn 1's error until turn 2 produces model output or ends cleanly.
  health.observe('master', event('turn/start', 4, { turn: 2 }))
  expect(health.turnError('master')?.turn).toBe(1)

  // Interrupted assistant output does not clear the terminal error; real model output does.
  const interrupted = success(5, 2, 0, 'provider-a')
  health.observe('master', { ...interrupted, data: { ...interrupted.data, interrupted: true } })
  expect(health.turnError('master')?.turn).toBe(1)
  health.observe('master', success(6, 2, 0, 'provider-a'))
  expect(health.turnError('master')).toBeUndefined()

  // Another terminal error followed by non-error turn/end clears it.
  health.observe('master', event('turn/end', 7, { turn: 3, reason: { kind: 'error', error: { code: 'AUTH', status: 401, message: '401 Unauthorized' } } }))
  expect(health.turnError('master')).toMatchObject({ turn: 3, seq: 7, code: 'AUTH', status: 401 })
  health.observe('master', event('turn/end', 8, { turn: 4, reason: { kind: 'completed' } }))
  expect(health.turnError('master')).toBeUndefined()

  // Explicit disposal clears turn error and preserves seq watermark.
  health.observe('master', event('turn/end', 9, { turn: 5, reason: { kind: 'error', error: { code: 'UNKNOWN_MODEL', message: 'missing' } } }))
  health.clearTurnError('master')
  expect(health.turnError('master')).toBeUndefined()
  health.observe('master', event('turn/end', 9, { turn: 5, reason: { kind: 'error', error: { code: 'UNKNOWN_MODEL', message: 'late' } } }))
  expect(health.turnError('master')).toBeUndefined()
})

it('reconstructs terminal turn errors across restore snapshots only when the latest turn ended with an error', () => {
  const health = new RetryHealth()
  const failedHistory = [
    event('turn/start', 1, { turn: 1 }),
    event('request/context', 2, { provider: 'momo-custom', model: 'bad-model' }),
    event('turn/end', 3, { turn: 1, reason: { kind: 'error', error: { code: 'INVALID_REQUEST', message: '400 bad' } } }),
  ]
  health.restore('master', failedHistory)
  health.clear('master')
  expect(health.turnError('master')).toMatchObject({ turn: 1, seq: 3, provider: 'momo-custom', code: 'INVALID_REQUEST' })

  health.restore('master', [...failedHistory, event('turn/start', 4, { turn: 2 }), event('turn/end', 5, { turn: 2, reason: { kind: 'completed' } })])
  expect(health.turnError('master')).toBeUndefined()
})

it('scopes non-candidate turns to empty triggerIds, accumulates consecutive failed triggers, and updates provider on model/selection', () => {
  const health = new RetryHealth()
  health.observe('master', event('request/context', 1, { provider: 'anthropic', model: 'claude' }))
  health.observe('master', event('model/selection', 2, { provider: 'google', model: 'gemini-bad' }))
  // A worker_report turn claims a user/message with no candidate trigger -> explicit triggerIds: [].
  health.observe('master', event('turn/start', 3, { turn: 1 }))
  health.observe('master', event('user/message', 4, {
    id: 'dsh-superagent:rep-1', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'worker_report', trigger_id: 'momo:user-ticket' }) }],
  }))
  health.observe('master', event('turn/end', 5, {
    turn: 1, reason: { kind: 'error', error: { code: 'UNKNOWN_MODEL', status: 404, message: '404 missing' } },
  }))
  expect(health.turnError('master')).toMatchObject({ turn: 1, provider: 'google', triggerIds: [] })

  // Consecutive failing turns accumulate triggerIds until a turn succeeds.
  health.observe('master', event('turn/start', 6, { turn: 2 }))
  health.observe('master', event('user/message', 7, {
    id: 'dsh-superagent:cand-chat', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:user-chat-1' }) }],
  }))
  health.observe('master', event('turn/end', 8, {
    turn: 2, reason: { kind: 'error', error: { code: 'UNKNOWN_MODEL', status: 404, message: '404 missing' } },
  }))
  health.observe('master', event('turn/start', 9, { turn: 3 }))
  health.observe('master', event('user/message', 10, {
    id: 'dsh-superagent:cand-tr', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:transcript:s1' }) }],
  }))
  health.observe('master', event('turn/end', 11, {
    turn: 3, reason: { kind: 'error', error: { code: 'UNKNOWN_MODEL', status: 404, message: '404 missing' } },
  }))
  expect(health.turnError('master')).toMatchObject({
    turn: 3, seq: 11, provider: 'google', triggerIds: ['momo:user-chat-1', 'momo:transcript:s1'],
  })
})

it('surfaces terminal max-tokens truncation as MAX_TOKENS turnError with triggerIds and tracks consecutive streak', () => {
  const health = new RetryHealth()
  health.observe('master', event('request/context', 1, { provider: 'momo-custom', model: 'MiniMax-M3.1-Flash' }))
  health.observe('master', event('turn/start', 2, { turn: 1 }))
  health.observe('master', event('user/message', 3, {
    id: 'dsh-superagent:cand-1', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:user-1' }) }],
  }))
  health.observe('master', success(4, 1, 0, 'momo-custom'))
  health.observe('master', event('turn/end', 5, { turn: 1, reason: { kind: 'max-tokens' } }))

  expect(health.turnError('master')).toMatchObject({
    sessionId: 'master',
    turn: 1,
    seq: 5,
    code: 'MAX_TOKENS',
    provider: 'momo-custom',
    triggerIds: ['momo:user-1'],
  })
  expect(health.turnSummary('master')).toEqual({ lastTurnEndReason: 'max-tokens', consecutiveMaxTokensTurns: 1 })

  // Second consecutive max-tokens turn increments streak and preserves prior failed triggerIds.
  health.observe('master', event('turn/start', 6, { turn: 2 }))
  health.observe('master', event('user/message', 7, {
    id: 'dsh-superagent:cand-2', role: 'user', source: { kind: 'dsh-superagent', form: 'relay' },
    content: [{ type: 'text', text: JSON.stringify({ kind: 'candidate', trigger_id: 'momo:user-2' }) }],
  }))
  health.observe('master', event('turn/end', 8, { turn: 2, reason: { kind: 'max-tokens' } }))
  expect(health.turnError('master')).toMatchObject({
    turn: 2,
    code: 'MAX_TOKENS',
    triggerIds: ['momo:user-1', 'momo:user-2'],
  })
  expect(health.turnSummary('master')).toEqual({ lastTurnEndReason: 'max-tokens', consecutiveMaxTokensTurns: 2 })

  // Subsequent completed turn clears both turnError and consecutiveMaxTokensTurns.
  health.observe('master', event('turn/start', 9, { turn: 3 }))
  health.observe('master', event('turn/end', 10, { turn: 3, reason: { kind: 'completed' } }))
  expect(health.turnError('master')).toBeUndefined()
  expect(health.turnSummary('master')).toEqual({ lastTurnEndReason: 'completed', consecutiveMaxTokensTurns: 0 })
})
