/** Active session board, live worker inspection, and safe main-Session rotation for dsh-superagent. */
import { statSync } from 'node:fs'
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionEvent, SessionId } from '@deepseek-ai/dsh-session'
import { key, latestAssignment, latestReport, runningAssignment, ticketStage, UserError, type Ticket } from '../core/index.ts'
import { runningJobs } from '../executor/background.ts'
import { workerSessionId } from '../executor/dsh.ts'
import { ticketCard, preview } from './cards.ts'
import type { TurnErrorStatus } from './retry-health.ts'
import type { MasterSessionTelemetry } from './sessions.ts'
import type { Store } from './store.ts'

const DEFAULT_ROTATE_BYTES = 24 * 1024 * 1024
const DEFAULT_ROTATE_EVENTS = 20_000
const MIN_ROTATE_BYTES = 2 * 1024 * 1024
const MIN_ROTATE_EVENTS = 500
const DEFAULT_AUTO_RECOVERY_COOLDOWN_MS = 10 * 60 * 1000
const BOARD_MAX_OPEN = 20
const BOARD_MAX_RECENT_ENDED = 5
const RECENT_ENDED_WINDOW_MS = 24 * 60 * 60 * 1000

export interface SessionPersistenceStat {
  sizeBytes?: number
  eventCount?: number
}

export interface SessionManagerHost {
  readonly context: Context
  readonly store: Pick<Store, 'tickets' | 'settings' | 'read'>
  readonly stateDir: string
  masterId(): string
  setMasterId(nextId: string): void
  closing(): boolean
  paused(): boolean
  activeWorkerCount(): number
  hasInFlightMasterDelivery(): boolean
  ensureOrchestrator(sessionId: string): Promise<Agent>
  injectOrchestrator(sessionId: string, requestId: string, text: string, summary: string): Promise<void>
  releaseAgent(agent: Agent): void
  compactMain(signal?: AbortSignal): Promise<{ compacted: boolean; before_tokens?: number; after_tokens?: number; detail: string }>
  modelRetry(sessionId: string | undefined): { model_retry?: unknown }
  turnError(sessionId: string | undefined): TurnErrorStatus | undefined
  onRotated?: (previousId: string, nextId: string, reason: string) => void
  masterTelemetry?: (sessionId: string, stat?: SessionPersistenceStat) => MasterSessionTelemetry
  checkMasterContextHealth?: (sessionId: string) => Promise<{
    saturated: boolean
    lastTurnEndReason?: string
    consecutiveMaxTokensTurns: number
    estimatedTokens?: number
    contextWindow?: number
  }>
  resetMasterHealth?: () => void
}

function autoRecoveryCooldownMs(env: NodeJS.ProcessEnv = process.env): number {
  const raw = env.MOMO_AUTO_RECOVERY_ROTATE_COOLDOWN_MS?.trim()
  if (!raw || !/^\d+$/.test(raw)) return DEFAULT_AUTO_RECOVERY_COOLDOWN_MS
  const value = Number(raw)
  return Number.isSafeInteger(value) && value >= 0 ? value : DEFAULT_AUTO_RECOVERY_COOLDOWN_MS
}

export function rotationThresholds(env: NodeJS.ProcessEnv = process.env): { maxBytes: number; maxEvents: number } {
  const parsePositive = (raw: string | undefined, fallback: number, floor: number) => {
    const trimmed = raw?.trim()
    if (!trimmed || !/^\d+$/.test(trimmed)) return fallback
    const value = Number(trimmed)
    return Number.isSafeInteger(value) && value >= floor ? value : fallback
  }
  return {
    maxBytes: parsePositive(env.MOMO_ORCHESTRATOR_ROTATE_BYTES, DEFAULT_ROTATE_BYTES, MIN_ROTATE_BYTES),
    maxEvents: parsePositive(env.MOMO_ORCHESTRATOR_ROTATE_EVENTS, DEFAULT_ROTATE_EVENTS, MIN_ROTATE_EVENTS),
  }
}

function formatAge(iso: string | undefined, nowMs: number): string {
  if (!iso) return '?'
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return '?'
  const secs = Math.max(0, Math.floor((nowMs - parsed) / 1000))
  if (secs < 60) return `${secs}s`
  if (secs < 3600) return `${Math.floor(secs / 60)}m`
  if (secs < 86_400) return `${(secs / 3600).toFixed(1)}h`
  return `${(secs / 86_400).toFixed(1)}d`
}

/** Compact UTC timestamp (`MM-DD HH:MMZ`) that stays byte-stable across steps until the ticket actually mutates. */
function formatStamp(iso: string | undefined): string {
  if (!iso) return '?'
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return '?'
  return `${new Date(parsed).toISOString().slice(5, 16).replace('T', ' ')}Z`
}

function boardPriority(ticket: Ticket): number {
  const stage = ticketStage(ticket)
  if (ticket.attention) return 0
  if (stage.stage === 'person' && (stage.action === 'failed' || stage.action === 'blocked' || stage.action === 'delivery')) return 1
  if (stage.stage === 'idle') return 2
  if (stage.stage === 'working') return 3
  return 4
}

function isAgentBusy(agent: Agent | undefined): boolean {
  if (!agent) return false
  if (agent.status === 'running') return true
  const inbox = (agent as unknown as { inbox?: { nextTurn?: readonly unknown[]; nextStep?: readonly unknown[] } }).inbox
  return Boolean((inbox?.nextTurn?.length ?? 0) > 0 || (inbox?.nextStep?.length ?? 0) > 0)
}

function isOversized(stat: SessionPersistenceStat, thresholds: { maxBytes: number; maxEvents: number }): boolean {
  return Boolean(
    (stat.sizeBytes !== undefined && stat.sizeBytes >= thresholds.maxBytes)
    || (stat.eventCount !== undefined && stat.eventCount >= thresholds.maxEvents),
  )
}

function summarizeEvent(event: SessionEvent): { at?: string; type: string; summary: string } | undefined {
  const raw = event as unknown as { type?: string; time?: number; data?: Record<string, unknown> }
  const type = raw.type ?? ''
  const at = typeof raw.time === 'number' && Number.isFinite(raw.time) ? new Date(raw.time).toISOString() : undefined
  const data = raw.data ?? {}
  if (type === 'tool/call') {
    const name = String(data.name ?? '?')
    return { ...(at ? { at } : {}), type, summary: `${name}(${preview(JSON.stringify(data.arguments ?? data.input ?? '')).slice(0, 100)})` }
  }
  if (type === 'tool/result') {
    const msg = (data.message ?? {}) as { isError?: boolean; content?: unknown }
    const isError = Boolean(data.isError ?? msg.isError)
    const content = Array.isArray(msg.content)
      ? msg.content.map(item => (item && typeof item === 'object' && 'text' in item ? String((item as { text?: unknown }).text ?? '') : '')).join(' ')
      : String(msg.content ?? data.output ?? data.result ?? '')
    return { ...(at ? { at } : {}), type, summary: `${isError ? 'ERROR ' : ''}${preview(content).slice(0, 120)}` }
  }
  if (type === 'assistant/message') {
    const msg = (data.message ?? data) as { content?: unknown }
    const text = Array.isArray(msg.content)
      ? msg.content.filter(b => b && typeof b === 'object' && (b as { type?: unknown }).type === 'text')
        .map(b => String((b as { text?: unknown }).text ?? '')).join(' ')
      : ''
    if (!text.trim()) return undefined
    return { ...(at ? { at } : {}), type, summary: preview(text).slice(0, 140) }
  }
  if (type === 'turn/end') {
    return { ...(at ? { at } : {}), type, summary: preview(JSON.stringify(data.reason ?? data)).slice(0, 120) }
  }
  if (type === 'job/registered' || type === 'job/settled') {
    return { ...(at ? { at } : {}), type, summary: `${String(data.jobId ?? '')} ${preview(String(data.label ?? data.status ?? '')).slice(0, 100)}`.trim() }
  }
  return undefined
}

/**
 * Provides live active-session awareness, deep worker session inspection, and automatic/on-demand main-Session rotation.
 */
export class SessionManager {
  private readonly disposers: (() => void)[] = []
  private lastMainStat: SessionPersistenceStat = {}
  private pendingRotation?: { reason: string; requestedAt: string; autoRecovery?: boolean }
  private rotating?: Promise<{ rotated: boolean; previous_session_id: string; session_id: string; reason: string }>
  private rotationCounter = 0
  private consecutiveMaxTokensTurns = 0
  private consecutiveCompactionFailures = 0
  private consecutiveEvalTimeouts = 0
  private lastAutoRecoveryAt = 0

  constructor(private readonly host: SessionManagerHost) {}

  install(): void {
    const ctx = this.host.context
    this.disposers.push(ctx.on('agent/status', ({ agent, status }) => {
      if (status !== 'idle' || this.host.closing() || agent.id !== this.host.masterId()) return
      void this.onMainIdle(agent)
    }))
  }

  dispose(): void {
    for (const dispose of this.disposers.splice(0)) dispose()
  }

  /** Cold-checks session size/events via persistence metadata (falling back to local artifact stat when `sizeBytes` is absent). */
  async statSession(sessionId: string): Promise<SessionPersistenceStat> {
    const persistence = (this.host.context as unknown as {
      sessionPersistence?: {
        stat?: (id: SessionId) => Promise<{ sizeBytes?: number; eventCount?: number; location?: { path?: string } } | undefined>
      }
    }).sessionPersistence
    let sizeBytes: number | undefined
    let eventCount: number | undefined
    if (typeof persistence?.stat === 'function') {
      try {
        const snap = await persistence.stat(sessionId as SessionId)
        if (snap) {
          if (typeof snap.sizeBytes === 'number' && Number.isFinite(snap.sizeBytes)) sizeBytes = snap.sizeBytes
          else if (typeof snap.location?.path === 'string' && snap.location.path) {
            try { sizeBytes = statSync(snap.location.path).size } catch (err) {
              this.host.context.logger.debug('dsh-superagent could not stat session artifact %s: %s', snap.location.path, String(err))
            }
          }
          if (typeof snap.eventCount === 'number' && Number.isFinite(snap.eventCount)) eventCount = snap.eventCount
        }
      } catch (error) {
        this.host.context.logger.debug('dsh-superagent sessionPersistence.stat(%s) unavailable: %s', sessionId, String(error))
      }
    }
    const loaded = this.host.context.agents.get(sessionId as SessionId)
    if (loaded) {
      const liveCount = loaded.session.snapshotEvents().length
      eventCount = Math.max(eventCount ?? 0, liveCount)
    }
    return { ...(sizeBytes !== undefined ? { sizeBytes } : {}), ...(eventCount !== undefined ? { eventCount } : {}) }
  }

  /**
   * Called during Runtime.initialize() BEFORE loading the existing main Session, so an oversized persisted session
   * (e.g. > 24 MiB compressed or > 20k events) rotates immediately without blocking startup replay.
   */
  async rotateMainIfOversizedOnStartup(): Promise<boolean> {
    const currentId = this.host.masterId()
    const stat = await this.statSession(currentId)
    this.lastMainStat = stat
    const thresholds = rotationThresholds()
    if (!isOversized(stat, thresholds)) return false
    const detail = stat.sizeBytes !== undefined && stat.sizeBytes >= thresholds.maxBytes
      ? `startup size ${(stat.sizeBytes / (1024 * 1024)).toFixed(1)} MiB >= ${(thresholds.maxBytes / (1024 * 1024)).toFixed(1)} MiB`
      : `startup events ${stat.eventCount} >= ${thresholds.maxEvents}`
    const result = await this.rotateMainNow(`automatic startup rotation (${detail})`)
    return result.rotated
  }

  /**
   * Called during Runtime.initialize() AFTER loading the persisted main Session so a session left saturated or
   * stuck in a `max-tokens` truncation loop on disk self-heals via compaction or rotation before serving new traffic.
   */
  async recoverMainOnStartup(): Promise<boolean> {
    if (!this.host.checkMasterContextHealth) return false
    const currentId = this.host.masterId()
    let health = await this.host.checkMasterContextHealth(currentId)
    const truncated = health.lastTurnEndReason === 'max-tokens' || health.consecutiveMaxTokensTurns >= 1
    if (!truncated && !health.saturated) return false

    if (health.saturated && !truncated) {
      try {
        const compacted = await this.host.compactMain()
        if (compacted.compacted) {
          health = await this.host.checkMasterContextHealth(currentId)
          if (!health.saturated) return false
        }
      } catch (error) {
        this.host.context.logger.warn('dsh-superagent startup main compaction failed: %s', String(error))
      }
    }

    const detail = truncated
      ? `startup last turn ended with max-tokens (streak=${health.consecutiveMaxTokensTurns})`
      : `startup context saturated (${health.estimatedTokens ?? '?'}/${health.contextWindow ?? '?'} tokens)`
    const result = await this.rotateMainNow(`automatic recovery: ${detail}`)
    return result.rotated
  }

  /** Tracks terminal main-Session turn outcomes to auto-recover from repeated `max-tokens` truncation deadlocks. */
  observeMasterTurnEnd(sessionId: string, reasonKind: string): void {
    if (sessionId !== this.host.masterId() || this.host.closing()) return
    if (reasonKind === 'max-tokens') {
      this.consecutiveMaxTokensTurns += 1
      if (this.consecutiveMaxTokensTurns >= 2 || (this.consecutiveMaxTokensTurns >= 1 && this.consecutiveCompactionFailures >= 2)) {
        this.scheduleAutoRecoveryRotation(`repeated max-tokens truncation (streak=${this.consecutiveMaxTokensTurns})`)
      }
      return
    }
    if (reasonKind === 'completed') {
      this.consecutiveMaxTokensTurns = 0
      this.consecutiveEvalTimeouts = 0
    }
  }

  /** Tracks orchestrator context-cap compaction failures and schedules recovery rotation when pinned near window limits. */
  observeMasterCompactionFailure(consecutiveFailures: number, nearWindowLimit: boolean): void {
    this.consecutiveCompactionFailures = consecutiveFailures
    if (this.host.closing()) return
    if (consecutiveFailures >= 3 && nearWindowLimit) {
      this.scheduleAutoRecoveryRotation(`repeated compaction failures near context window (failures=${consecutiveFailures})`)
    }
  }

  /** Tracks Engine evaluation decisions so consecutive timeout storms trigger automatic main-Session recovery rotation. */
  observeDecision(kind: string, reasonCodes: readonly string[]): void {
    if (this.host.closing()) return
    if (kind === 'unavailable' && reasonCodes.includes('timeout')) {
      this.consecutiveEvalTimeouts += 1
      if (this.consecutiveEvalTimeouts >= 2) {
        this.scheduleAutoRecoveryRotation(`consecutive evaluation timeouts (streak=${this.consecutiveEvalTimeouts})`)
      }
      return
    }
    if (kind !== 'unavailable') {
      this.consecutiveEvalTimeouts = 0
    }
  }

  /** Returns privacy-safe runtime telemetry for the current main Orchestrator session, when supported by the host. */
  masterTelemetry(): MasterSessionTelemetry | null {
    return this.host.masterTelemetry ? this.host.masterTelemetry(this.host.masterId(), this.lastMainStat) : null
  }

  private scheduleAutoRecoveryRotation(cause: string): void {
    const cooldown = autoRecoveryCooldownMs()
    if (this.lastAutoRecoveryAt > 0 && cooldown > 0 && (Date.now() - this.lastAutoRecoveryAt) < cooldown) {
      return
    }
    const reason = `automatic recovery: ${cause}`
    if (!this.pendingRotation) {
      this.host.context.logger.warn('dsh-superagent scheduling main session rotation (%s)', reason)
    }
    this.pendingRotation = { reason, requestedAt: new Date().toISOString(), autoRecovery: true }
    const masterAgent = this.host.context.agents.get(this.host.masterId() as SessionId)
    if (masterAgent && !isAgentBusy(masterAgent) && !this.host.hasInFlightMasterDelivery()) {
      void this.onMainIdle(masterAgent)
    }
  }

  private async onMainIdle(agent: Agent): Promise<void> {
    const currentId = this.host.masterId()
    if (agent.id !== currentId || this.host.closing() || isAgentBusy(agent)) return
    const stat = await this.statSession(currentId)
    this.lastMainStat = stat
    if (isAgentBusy(agent) || this.host.closing() || agent.id !== this.host.masterId()) return
    if (this.pendingRotation) {
      const requested = this.pendingRotation
      this.pendingRotation = undefined
      await this.rotateMainNow(requested.reason).catch(error => {
        this.host.context.logger.warn('dsh-superagent scheduled main session rotation failed: %s', String(error))
      })
      return
    }
    const thresholds = rotationThresholds()
    if (isOversized(stat, thresholds)) {
      const reason = stat.sizeBytes !== undefined && stat.sizeBytes >= thresholds.maxBytes
        ? `automatic idle rotation (${(stat.sizeBytes / (1024 * 1024)).toFixed(1)} MiB)`
        : `automatic idle rotation (${stat.eventCount} events)`
      await this.rotateMainNow(reason).catch(error => {
        this.host.context.logger.warn('dsh-superagent automatic main session rotation failed: %s', String(error))
      })
    }
  }

  private sortedOpenTickets(): Ticket[] {
    return [...this.host.store.tickets.open()].sort((a, b) => {
      const prio = boardPriority(a) - boardPriority(b)
      return prio !== 0 ? prio : a.updatedAt.localeCompare(b.updatedAt)
    })
  }

  private recentEndedTickets(limit: number, withinMs?: number): Ticket[] {
    const since = withinMs !== undefined ? new Date(Date.now() - withinMs).toISOString() : undefined
    return this.host.store.read.recentEndedTickets(limit, since)
  }

  /**
   * Renders a compact, turn-stable live session board for tail `systemPrompt.context(...)` injection on the main Session.
   * Uses immutable ticket timestamps and coarse file size so repeated steps inside one turn do not churn context snapshots.
   */
  sessionBoardPrompt(): string {
    const masterId = this.host.masterId()
    const thresholds = rotationThresholds()
    const sizeMb = this.lastMainStat.sizeBytes !== undefined ? Math.round(this.lastMainStat.sizeBytes / (1024 * 1024)) : undefined
    const maxMb = Math.round(thresholds.maxBytes / (1024 * 1024))
    const needsRotation = Boolean(this.pendingRotation || isOversized(this.lastMainStat, thresholds))

    const settings = this.host.store.settings()
    const openTickets = this.sortedOpenTickets()

    const lines: string[] = [
      '## Active Sessions & Tickets Board (Live Runtime Ground Truth)',
      `- Main session: \`${masterId}\` | health=${needsRotation ? 'oversized' : 'ok'}${sizeMb !== undefined ? ` | file=~${sizeMb}MiB (rotate>=${maxMb}MiB)` : ''}${needsRotation ? ' | WARNING: rotation recommended (`orchestrator_session` op=rotate_main)' : ''}`,
      `- Worker slots: ${this.host.activeWorkerCount()}/${settings.executor.maxWorkers}${this.host.paused() ? ' (PAUSED)' : ''} | open_tickets=${openTickets.length}`,
    ]

    if (openTickets.length) {
      lines.push('### Open Tickets / Worker Sessions')
      for (const ticket of openTickets.slice(0, BOARD_MAX_OPEN)) {
        const card = ticketCard(ticket)
        const sessionId = workerSessionId(ticket.id)
        const worker = this.host.context.agents.get(sessionId as SessionId)
        const workerStatus = worker ? worker.status : 'unloaded'
        const jobs = worker ? runningJobs(this.host.context, sessionId).length : 0
        const latest = latestAssignment(ticket)
        const idleStr = latest?.idleAt ? ` idle_since=${formatStamp(latest.idleAt)}` : ''
        const follows = ticket.follows?.filter(f => !f.closed).map(f => f.thread) ?? []
        const followsStr = follows.length ? ` follows=[${follows.join(',')}]` : ''
        const attStr = ticket.attention ? ` attention="${preview(ticket.attention.question).slice(0, 80)}"` : ''
        const err = this.host.turnError(sessionId)
        const errStr = err ? ` last_error="${preview(err.message).slice(0, 70)}"` : ''
        lines.push(
          `- \`${ticket.id}\` [${card.state}] worker=${workerStatus}${jobs ? ` jobs=${jobs}` : ''} created=${formatStamp(ticket.createdAt)} upd=${formatStamp(ticket.updatedAt)}${idleStr}${followsStr} | ${preview(ticket.title).slice(0, 70)}${attStr}${errStr}`,
        )
      }
      if (openTickets.length > BOARD_MAX_OPEN) {
        lines.push(`- ... and ${openTickets.length - BOARD_MAX_OPEN} more open ticket(s); call \`orchestrator_session(op="inspect")\` (top 50) or \`orchestrator_read("tickets")\` to page through all.`)
      }
    }

    const recentEnded = this.recentEndedTickets(BOARD_MAX_RECENT_ENDED, RECENT_ENDED_WINDOW_MS)
    if (recentEnded.length) {
      lines.push('### Recently Ended (Last 24h)')
      for (const ticket of recentEnded) {
        lines.push(
          `- \`${ticket.id}\` [ended:${ticket.ended!.outcome}] at=${formatStamp(ticket.ended!.at)} | ${preview(ticket.title).slice(0, 70)}${ticket.ended!.reason ? ` (${preview(ticket.ended!.reason).slice(0, 60)})` : ''}`,
        )
      }
    }
    return lines.join('\n')
  }

  /** Deep live inspection of all active sessions (omitting `ticketId`) or one specific ticket's worker session. */
  async inspect(ticketId?: string) {
    const nowMs = Date.now()
    const masterId = this.host.masterId()
    const mainStat = await this.statSession(masterId)
    this.lastMainStat = mainStat
    const thresholds = rotationThresholds()

    if (ticketId) {
      const ticket = this.host.store.tickets.get(ticketId)
      if (!ticket) throw new UserError('unknownTicket')
      const sessionId = workerSessionId(ticket.id)
      const worker = this.host.context.agents.get(sessionId as SessionId)
      const stat = await this.statSession(sessionId)
      const jobs = runningJobs(this.host.context, sessionId).map(job => ({ id: job.id, name: job.name }))
      const recentActivity = worker
        ? worker.session.snapshotEvents().map(summarizeEvent).filter((item): item is NonNullable<typeof item> => Boolean(item)).slice(-10)
        : []
      const latest = latestAssignment(ticket)
      const stage = ticketStage(ticket)
      return {
        ticket: {
          ...ticketCard(ticket),
          stage: stage.stage,
          action: 'action' in stage ? stage.action : null,
          origin_trigger_id: ticket.origin.triggerId,
          created_at: ticket.createdAt,
          updated_at: ticket.updatedAt,
          age: formatAge(ticket.createdAt, nowMs),
          updated_age: formatAge(ticket.updatedAt, nowMs),
          undelivered_count: ticket.undelivered.length,
          pending_answers: ticket.answers ?? [],
          attention: ticket.attention ?? null,
          follows: ticket.follows ?? [],
          delivery_error: ticket.delivery ?? null,
          latest_assignment: latest ? {
            id: latest.id,
            state: latest.state,
            started_at: latest.startedAt ?? null,
            idle_at: latest.idleAt ?? null,
            report_state: latest.report?.state ?? null,
            report_at: latest.report?.at ?? null,
            report_preview: latest.report ? preview(latest.report.summary).slice(0, 200) : null,
          } : null,
        },
        worker_session: {
          session_id: sessionId,
          status: worker ? worker.status : 'unloaded',
          file_bytes: stat.sizeBytes ?? null,
          event_count: stat.eventCount ?? null,
          active_jobs: jobs,
          recent_activity: recentActivity,
          ...this.host.modelRetry(sessionId),
          ...(this.host.turnError(sessionId) ? { turn_error: this.host.turnError(sessionId) } : {}),
        },
      }
    }

    const settings = this.host.store.settings()
    const masterAgent = this.host.context.agents.get(masterId as SessionId)
    const openTickets = this.sortedOpenTickets()
      .slice(0, 50)
      .map(ticket => {
        const sessionId = workerSessionId(ticket.id)
        const worker = this.host.context.agents.get(sessionId as SessionId)
        const latest = latestAssignment(ticket)
        const stage = ticketStage(ticket)
        const report = latestReport(ticket)
        return {
          ticket_id: ticket.id,
          title: ticket.title,
          state: ticketCard(ticket).state,
          stage: stage.stage,
          action: 'action' in stage ? stage.action : null,
          created_at: ticket.createdAt,
          updated_at: ticket.updatedAt,
          age: formatAge(ticket.createdAt, nowMs),
          updated_age: formatAge(ticket.updatedAt, nowMs),
          idle_at: latest?.idleAt ?? null,
          worker_session_id: sessionId,
          worker_status: worker ? worker.status : 'unloaded',
          active_jobs: runningJobs(this.host.context, sessionId).length,
          undelivered_count: ticket.undelivered.length,
          pending_answers: ticket.answers ?? [],
          attention: ticket.attention ? { id: ticket.attention.id, preview: preview(ticket.attention.question).slice(0, 140) } : null,
          follows: ticket.follows?.filter(f => !f.closed).map(f => f.thread) ?? [],
          last_report: report ? { state: report.state, at: report.at, preview: preview(report.summary).slice(0, 140) } : null,
          ...this.host.modelRetry(sessionId),
          ...(this.host.turnError(sessionId) ? { turn_error: this.host.turnError(sessionId) } : {}),
        }
      })

    const recentEnded = this.recentEndedTickets(8).map(ticket => ({
      ticket_id: ticket.id,
      title: ticket.title,
      outcome: ticket.ended!.outcome,
      ended_at: ticket.ended!.at,
      reason: ticket.ended!.reason ?? null,
    }))

    return {
      main_session: {
        session_id: masterId,
        status: masterAgent ? masterAgent.status : 'unloaded',
        file_bytes: mainStat.sizeBytes ?? null,
        file_mb: mainStat.sizeBytes !== undefined ? Number((mainStat.sizeBytes / (1024 * 1024)).toFixed(2)) : null,
        event_count: mainStat.eventCount ?? null,
        rotate_threshold_mb: Number((thresholds.maxBytes / (1024 * 1024)).toFixed(1)),
        rotate_threshold_events: thresholds.maxEvents,
        rotation_recommended: isOversized(mainStat, thresholds),
        rotation_pending: this.pendingRotation ?? null,
        ...this.host.modelRetry(masterId),
        ...(this.host.turnError(masterId) ? { turn_error: this.host.turnError(masterId) } : {}),
      },
      executor: {
        paused: this.host.paused(),
        active_slots: this.host.activeWorkerCount(),
        max_workers: settings.executor.maxWorkers,
      },
      open_tickets: openTickets,
      recent_ended: recentEnded,
    }
  }

  /** Performs session maintenance requested by the main Orchestrator (`compact_main` or `rotate_main`). */
  async maintain(
    options: { action: 'compact_main' | 'rotate_main'; reason?: string },
    signal?: AbortSignal,
  ) {
    if (options.action === 'compact_main') {
      const result = await this.host.compactMain(signal)
      return { action: 'compact_main' as const, ...result }
    }
    const reason = options.reason?.trim() || 'requested by orchestrator'
    const masterId = this.host.masterId()
    const masterAgent = this.host.context.agents.get(masterId as SessionId)
    if (isAgentBusy(masterAgent) || this.host.hasInFlightMasterDelivery()) {
      this.pendingRotation = { reason, requestedAt: new Date().toISOString() }
      return {
        action: 'rotate_main' as const,
        status: 'scheduled' as const,
        current_session_id: masterId,
        reason,
        detail: 'Main session rotation scheduled; it will execute cleanly once the current turn and inbox drain.',
      }
    }
    const rotated = await this.rotateMainNow(reason)
    return {
      action: 'rotate_main' as const,
      status: rotated.rotated ? 'rotated' as const : 'scheduled' as const,
      ...rotated,
    }
  }

  /**
   * Creates and seeds a fresh main Orchestrator session BEFORE atomically switching `masterId` via `Runtime.setMasterId`,
   * preserving any concurrent in-flight turn or queued inbox messages on the old session.
   */
  async rotateMainNow(reason: string): Promise<{ rotated: boolean; previous_session_id: string; session_id: string; reason: string }> {
    if (this.rotating) return this.rotating
    const run = async () => {
      const previousId = this.host.masterId()
      const oldAgent = this.host.context.agents.get(previousId as SessionId)
      if (isAgentBusy(oldAgent) || this.host.hasInFlightMasterDelivery()) {
        this.pendingRotation = { reason, requestedAt: new Date().toISOString() }
        return { rotated: false, previous_session_id: previousId, session_id: previousId, reason }
      }
      const nextId = `orchestrator-${key(this.host.stateDir, String(Date.now()), String(++this.rotationCounter))}`
      const handoff = this.buildHandoffSummary(previousId, reason)
      const nextAgent = await this.host.ensureOrchestrator(nextId)
      await this.host.injectOrchestrator(nextId, `handoff:${nextId}`, handoff, 'Orchestrator session rotated')
      // Re-verify the old session stayed idle with an empty inbox and no async master delivery in flight.
      if (isAgentBusy(oldAgent) || this.host.hasInFlightMasterDelivery() || this.host.masterId() !== previousId || this.host.closing()) {
        this.host.releaseAgent(nextAgent)
        this.pendingRotation = { reason, requestedAt: new Date().toISOString() }
        return { rotated: false, previous_session_id: previousId, session_id: previousId, reason }
      }
      this.host.setMasterId(nextId)
      if (oldAgent) this.host.releaseAgent(oldAgent)
      this.lastMainStat = await this.statSession(nextId)
      const wasAutoRecovery = Boolean(this.pendingRotation?.autoRecovery || reason.startsWith('automatic recovery:'))
      this.pendingRotation = undefined
      this.consecutiveMaxTokensTurns = 0
      this.consecutiveCompactionFailures = 0
      this.consecutiveEvalTimeouts = 0
      if (wasAutoRecovery) this.lastAutoRecoveryAt = Date.now()
      this.host.resetMasterHealth?.()
      this.host.onRotated?.(previousId, nextId, reason)
      return { rotated: true, previous_session_id: previousId, session_id: nextId, reason }
    }
    this.rotating = run().finally(() => { this.rotating = undefined })
    return this.rotating
  }

  private buildHandoffSummary(previousId: string, reason: string): string {
    const open = this.sortedOpenTickets().map(ticket => {
      const report = latestReport(ticket)
      return {
        ticket_id: ticket.id,
        title: ticket.title,
        state: ticketCard(ticket).state,
        updated_at: ticket.updatedAt,
        attention: ticket.attention?.question ? preview(ticket.attention.question).slice(0, 200) : undefined,
        follows: ticket.follows?.filter(f => !f.closed).map(f => f.thread),
        last_report: report ? { state: report.state, at: report.at, preview: preview(report.summary).slice(0, 200) } : undefined,
      }
    })
    const recentEnded = this.recentEndedTickets(8).map(ticket => ({
      ticket_id: ticket.id,
      title: ticket.title,
      outcome: ticket.ended!.outcome,
      ended_at: ticket.ended!.at,
      reason: ticket.ended!.reason,
    }))
    return JSON.stringify({
      kind: 'orchestrator_session_handoff',
      previous_session_id: previousId,
      rotated_at: new Date().toISOString(),
      reason,
      open_tickets: open,
      recent_ended: recentEnded,
    })
  }
}
