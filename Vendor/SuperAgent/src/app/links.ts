/** Source message link resolution and candidate card assembly for the main Session. */
import type { Candidate, Ticket, Trigger } from '../core/index.ts'
import type { Commands } from '../infra/commands.ts'
import { readFeishuLink } from '../sources/feishu-read.ts'
import { feishuRef, feishuSettings } from '../sources/feishu.ts'
import type { SourceRegistry } from '../sources/registry.ts'
import { isCreatorRequest, MOMO_TRANSCRIPT_CARD_CHARS, triggerMessage } from '../executor/dsh.ts'
import { relatedTickets, ticketCard, triggerCard } from './cards.ts'
import type { Store } from './store.ts'
import type { TextCache } from './cache.ts'

export interface LinkHost {
  readonly store: Pick<Store, 'settings' | 'triggers' | 'threads' | 'tickets'>
  readonly links: TextCache
  readonly commands: Commands
  readonly sources: SourceRegistry
  readonly lifetime: AbortSignal
}

/** Resolves and caches a trigger's external message URL, falling back to a readable resource path when lookup fails. */
export async function sourceLink(host: LinkHost, trigger: Trigger, signal?: AbortSignal): Promise<{ source_url?: string; source_url_read?: string }> {
  if (trigger.url) return { source_url: trigger.url }
  const ref = feishuRef(trigger)
  if (!ref) return {}
  const cacheKey = `${ref.chatId}:${ref.messageId}`
  const cached = host.links.get(cacheKey)
  if (cached) return { source_url: cached }
  let url: string
  try {
    const timeout = AbortSignal.timeout(feishuSettings(host.sources).linkTimeoutMs)
    url = await readFeishuLink(host.commands.withSignal(AbortSignal.any([signal ?? host.lifetime, timeout])), ref)
  } catch {
    host.lifetime.throwIfAborted()
    signal?.throwIfAborted()
    // Optional link enrichment may fail independently of the retained source message.
    return { source_url_read: `feishu/${trigger.id}/message` }
  }
  host.links.set(cacheKey, url)
  return { source_url: url }
}

export function repliedTo({ store, sources }: { store: Pick<Store, 'triggers'>; sources: Pick<SourceRegistry, 'repliesTo'> },
  trigger: Trigger): Trigger | undefined {
  const parent = sources.repliesTo(trigger)
  return parent === undefined ? undefined : store.triggers.get(parent)
}
/** Finds tickets subscribed to threads referenced in `trigger.text` (such as `#12` or URLs) that are not already in `known`. */
function referencedTickets(host: LinkHost, trigger: Trigger, known: readonly Ticket[]): Ticket[] {
  const threads = (trigger.text.match(/#\d+|https?:\/\/[^\s)>\]]+/g) ?? []).flatMap(reference => host.sources.find(reference).threads)
  const ids = new Set(threads.flatMap(thread => host.store.threads.get(thread)?.subscriptions ?? []))
  for (const ticket of known) ids.delete(ticket.id)
  return [...ids].flatMap(id => host.store.tickets.get(id) ?? []).slice(0, 4)
}
const CREATOR_NEXT_ACTION = "The owner selected Creator mode. Feedback about MoMo's future behavior can request a lasting change, including which sources it watches. "
  + "Use existing settings for a requested rule or source change when they suffice. For a missing capability, accept a fresh ticket with orchestrator_route "
  + "so the Creator worker can build and verify it. Answer a one-off question normally."

/** Builds the main Session's candidate card with routing metadata, handback history, and related or referenced tickets. */
export async function candidateCard(host: LinkHost, candidate: Candidate) {
  const primary = candidate.triggers.at(-1)!
  const settings = host.store.settings()
  const delivered = host.store.triggers.disposition(primary.id)?.fanout ?? []
  const referenced = referencedTickets(host, primary, candidate.tickets)
  // Triggers that a worker Session handed back as outside its ticket's scope, with the worker's reason.
  const handedBack = candidate.triggers.flatMap(trigger => (host.store.triggers.disposition(trigger.id)?.handbacks ?? [])
    .map(item => ({ trigger_id: trigger.id, ticket_id: item.ticketId, reason: item.reason })))
  // Format the primary trigger like a worker input (including the message it replies to) and summarize earlier batch triggers as cards.
  // Single-trigger MoMo transcript cards use a higher inline cap so coalesced ambient speech fits untruncated for single-step ignore.
  const others = candidate.triggers.filter(trigger => trigger.id !== primary.id)
  const isSingleMomoTranscript = others.length === 0 && primary.source === 'momo' && primary.meta.stream === 'transcripts'
  // Keep every word, speaker and clock. Repeating the same date on every ASR line
  // can alone force an extra assessment round. The stored trigger stays verbatim.
  let previousDate = ''
  const compact = isSingleMomoTranscript && primary.text.startsWith('[MoMo 同步录音转写 |')
    ? primary.text.replace(/^\[(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)\] /gm, (stamp, date, clock) => {
      if (previousDate === date) return `[${clock}] `
      previousDate = date
      return stamp
    }) : primary.text
  const message = triggerMessage(
    compact.length <= MOMO_TRANSCRIPT_CARD_CHARS ? { ...primary, text: compact } : primary,
    await sourceLink(host, primary),
    undefined,
    repliedTo(host, primary),
    isSingleMomoTranscript ? MOMO_TRANSCRIPT_CARD_CHARS : undefined,
  )
  const truncated = 'chars' in message || 'read' in message
  const cardComplete = !truncated && others.length === 0
  return { ...message, strength: candidate.strength,
    mode: settings.eval.mode, ...others.length ? { batch: others.map(trigger => triggerCard(trigger)) } : {},
    ...handedBack.length ? { handed_back: handedBack } : {}, ...relatedTickets(candidate.tickets),
    ...(delivered.length ? { delivered_to: delivered } : {}), ...(referenced.length ? { referenced_tickets: referenced.map(ticketCard) } : {}),
    next_action: isCreatorRequest(primary) ? CREATOR_NEXT_ACTION
      : candidate.strength === 'explicit' ? 'Route it with orchestrator_route as dispatch says: accept, attach, stop or ignore.'
      : primary.source === 'momo' && primary.meta.stream === 'transcripts'
        ? (cardComplete
          ? 'This single-trigger transcript card is untruncated: ignore obvious ambient chatter, noise, or already-covered discussions with orchestrator_route(ignore); otherwise assess with orchestrator_eval, orchestrator_eval_read as needed, and orchestrator_eval_decide.'
          : 'Card text is truncated or has batched triggers; call orchestrator_eval (and orchestrator_eval_read as needed) before deciding with orchestrator_eval_decide—do not ignore from the card alone.')
      : 'Ignore it with orchestrator_route if the card shows it touches no enabled rule; else assess it with orchestrator_eval, orchestrator_eval_read, then orchestrator_eval_decide.' }
}
