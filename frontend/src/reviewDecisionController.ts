import { invalidateBackgroundQueries } from './queryWork'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { DraftContext } from './sessionDraft'

import {
  AmbiguousMutationError,
  ApiError,
  CsrfRenewedError,
  PRE_CALL_SERVER_CODES,
  isClear,
  refusalCopy,
} from './api/http'
import type { CaseDetailView, DecisionCommand, DecisionOutcome } from './api/http'
import {
  authoredOwnerRecorded,
  contextualEditable,
  formattedNoWayBackSentence,
  sameSelectedValue,
} from './fieldDecision'
import { STILL_PINNED } from './fieldPin'
import { destinationPhrase } from './labels'
import { asksWithoutChoices } from './reviewChoiceCounts'
import {
  beginDecisionEcho,
  confirmDecisionCase,
  endDecisionEcho,
  settleDecisionEcho,
  submitDecisionCase,
} from './decisionEcho'
import { detailQuery, useReviewContext } from './router'

export const actionable = (field: CaseDetailView['fields'][number]) =>
  asksWithoutChoices(field) ||
  (field.needsAttention &&
    (field.decisionActions.length > 0 ||
      (field.destination === 'cover' &&
        field.editable &&
        field.coverConsideration?.current !== true)))
export const choiceAvailable = (field: CaseDetailView['fields'][number]) =>
  field.editable &&
  (field.decisionActions.length > 0 ||
    Boolean(field.descriptionAdvice?.current && field.descriptionAdvice.candidate))
export const reconciliationKey = (id: string) => ['decision-reconciliation', id] as const
// F59's owner commands settle the field in place: the owner stays on it to see
// what was recorded, and only a choice among offered values advances (ADR-0085).
const ownerOutcomes: Readonly<Record<string, string>> = {
  owner_entered: 'Your value is recorded.',
  withdraw: 'Withdrawn. This field needs your choice again.',
  pin: 'Pinned.',
  unpin: 'Unpinned.',
}
// A withdrawn field that nothing asks about again, one Automatic handles, is
// not said to need a decision.
const settledInPlace = (
  command: DecisionCommand,
  field: CaseDetailView['fields'][number] | undefined,
) =>
  command.outcome === 'withdraw' && field?.needsAttention === false
    ? 'Withdrawn.'
    : ownerOutcomes[command.outcome]
// A clear's recorded line says it once, beside its pin (#1523).
const recordedCopy = (
  command: DecisionCommand,
  field: CaseDetailView['fields'][number] | undefined,
) =>
  isClear(command.selectedValue)
    ? ''
    : (settledInPlace(command, field) ?? 'Your choice is recorded.')
// Whether the refreshed field shows the value command that was sent.
const choiceStands = (command: DecisionCommand, field: CaseDetailView['fields'][number]) =>
  command.outcome === 'withdraw'
    ? field.humanDecision === null
    : command.authoredDescription
      ? authoredOwnerRecorded(field) &&
        field.descriptionAdvice?.selection?.candidate_id === command.authoredDescription.candidateId
      : field.humanDecision?.outcome === command.outcome &&
        sameSelectedValue(field.humanDecision.selected_value, command.selectedValue)
const alreadyDecided = 'This field was already decided. The page shows that choice.'
const outcomeWords = (outcome: DecisionOutcome) =>
  (
    ({
      accept: 'your choice',
      keep_current: 'your choice',
      reject: 'your choice',
      owner_entered: 'your value',
      withdraw: 'the withdrawal',
      pin: 'the pin',
      unpin: 'the unpin',
    }) satisfies Record<DecisionOutcome, string>
  )[outcome]
const progressWords = (outcome: DecisionOutcome) =>
  outcome === 'pin'
    ? 'Pinning…'
    : outcome === 'unpin'
      ? 'Unpinning…'
      : `Recording ${outcomeWords(outcome)}…`
// One press of a value's pin sends the value command, then the pin (ADR-0085,
// Amendment 2). The pin binds the same case, proposal and offer under a key of
// its own, and the value command's own decision once that is recorded, so it
// never pins a choice made since in another tab (#3017).
const pinFollowing = (command: DecisionCommand): DecisionCommand => ({
  destination: command.destination,
  outcome: 'pin',
  proposalId: command.proposalId,
  selectedValue: null,
  targetFingerprint: command.targetFingerprint,
  offerDigest: command.offerDigest,
  idempotencyKey: requestKey(),
})
// When a choice is recorded and its pin is not, the page says so: the choice
// stands, and the pin is never dropped silently.
const pinNotRecorded = (field: CaseDetailView['fields'][number] | undefined) =>
  field?.pinControl?.pin === 'available'
    ? 'Your choice is recorded, but the pin was not. Press the pin again.'
    : 'Your choice is recorded, but the pin was not.'
// After a pin or an unpin fails, the refreshed case says whether it stands:
// a repeat the store refused as already done reads as done.
const pinStands = (
  outcome: DecisionOutcome,
  field: CaseDetailView['fields'][number] | undefined,
) => {
  if (!field) return false
  return outcome === 'pin'
    ? field.pin !== null && field.pin.state !== 'changed'
    : field.pin === null
}
// A pin refused because the owner's choice is not the one it was pressed on.
export const answerChangedNotice =
  'The pin was not recorded. Your choice for this field has changed.'
const answerChanged = (error: unknown) =>
  error instanceof ApiError && error.code === 'answer_changed'
const pinFailureCopy = (
  command: DecisionCommand,
  field: CaseDetailView['fields'][number] | undefined,
  followed: boolean,
) =>
  command.outcome === 'unpin'
    ? STILL_PINNED
    : followed
      ? pinNotRecorded(field)
      : field?.pinControl?.pin === 'available'
        ? 'The pin was not recorded. Press the pin again.'
        : 'The pin was not recorded.'
// One sentence for a written decision, shared by the refusal and the note.
export const writtenRefusal =
  'This choice has been written to your library, so it cannot be withdrawn.'
// A choice refused because the work's book link changed since its case was
// prepared (#1477, Q6): nothing is recorded until a preparation uses the link.
// While one could not finish, the work's own line says why and what to do
// instead (`unusedLinkNotice`, #1941).
export const linkChangedNotice =
  'Not recorded. The book link changed. Choose again when preparation has used the link.'
export const unusedLinkNotice = (line: string) => `Not recorded. ${line}`
export const linkChanged = (error: unknown) =>
  error instanceof ApiError && error.code === 'link_changed'
// A genres answer refused because the library's genre list reads the work
// differently since its case was prepared (#1347): nothing is recorded until
// the work is prepared again under the list as it is now.
export const genreListChangedNotice =
  'Not recorded. The genre list changed. Choose again when this work has been prepared again.'
export const genreListChanged = (error: unknown) =>
  error instanceof ApiError && error.code === 'genre_list_changed'
// The store's refusal for an owner command, in the words the owner acts on.
export const ownerRefusalCopy = (
  error: unknown,
  field: CaseDetailView['fields'][number] | undefined,
  command?: DecisionCommand,
): string | undefined => {
  if (!(error instanceof ApiError)) return undefined
  const names = field?.destination === 'authors' || field?.destination === 'narrators'
  return {
    // Keep current on the case that wrote a field it read empty would empty
    // a field that can't be (#1523).
    owner_value_required:
      command?.outcome === 'keep_current' && field
        ? `The ${destinationPhrase(field.destination)} cannot be emptied. Choose a new value.`
        : field?.destination === 'authors'
          ? 'Enter at least one author.'
          : field?.destination === 'series'
            ? 'Enter at least one series.'
            : 'Enter a title.',
    owner_value_invalid:
      field?.destination === 'genres'
        ? 'These genres cannot be recorded. Choose up to 32 from the list.'
        : names
          ? 'These names cannot be recorded. Enter up to 32 different names, one per line, with no links or file paths.'
          : field?.destination === 'series'
            ? 'These series cannot be recorded. Enter up to 16 different series, with no links or file paths.'
            : 'This value cannot be recorded. Use plain text of up to 512 characters, with no links or file paths.',
    owner_value_unchanged: isClear(command?.selectedValue)
      ? 'This field is already empty.'
      : names
        ? 'Those are already the current names.'
        : field?.destination === 'genres'
          ? 'Those are already the current genres.'
          : field?.destination === 'series'
            ? 'Those are already the current series.'
            : 'That is already the current value.',
    nothing_to_withdraw: 'No choice is recorded for this field.',
    automatic_hold:
      'You asked to resume automatic handling for this field, so this choice cannot be withdrawn.',
    decision_written: writtenRefusal,
    pinned: 'This field is pinned. Unpin it to withdraw your choice.',
    link_changed: linkChangedNotice,
    genre_list_changed: genreListChangedNotice,
    // A keep of a description whose formatting can't be written back (#1424).
    restore_unavailable: formattedNoWayBackSentence,
  }[error.code]
}
// A choice refused because Book matching changed (#1355): the field's offer
// changed since the page showed it, so it asks again in place; or the work
// waits for its check, which its case line says, so the field adds nothing.
export const offerChangedNotice =
  'Not recorded. Book matching changed what this field offers. Choose again.'
export const offerChangedCopy = (error: unknown): string | undefined => {
  if (!(error instanceof ApiError) || error.code !== 'offer_changed') return undefined
  return error.reason === 'digest_mismatch' ? offerChangedNotice : ''
}
const decisionStatusKey = (id: string) => ['decision-status', id] as const
export type DecisionFailure = 'permanent' | 'retryable' | 'stale' | 'uncertain'
export const classifyDecisionFailure = (error: unknown): DecisionFailure => {
  if (error instanceof AmbiguousMutationError) return 'uncertain'
  if (error instanceof ApiError && error.code === 'stale') return 'stale'
  if (error instanceof CsrfRenewedError) return 'retryable'
  // A server failure may follow the commit; only a code proven to precede the
  // handler changed nothing. The same-key retry is a safe replay either way.
  if (error instanceof ApiError && error.status >= 500 && !PRE_CALL_SERVER_CODES.has(error.code))
    return 'retryable'
  return 'permanent'
}
export const retryableDecisionFailure = (error: unknown) =>
  classifyDecisionFailure(error) === 'retryable'
export interface ReconciliationLock {
  destination: string
  message: string
  detailUpdatedAt: number
}
interface DecisionStatus {
  destination: string
  text: string | null
}
const nextUnresolved = (
  order: readonly string[],
  fields: CaseDetailView['fields'],
  destination: string,
  settled: ReadonlySet<string>,
) => {
  const index = order.indexOf(destination)
  const ordered = index < 0 ? order : [...order.slice(index + 1), ...order.slice(0, index)]
  return ordered
    .filter((name) => !settled.has(name))
    .map((name) => fields.find((field) => field.destination === name))
    .find(
      (field): field is CaseDetailView['fields'][number] =>
        field !== undefined && actionable(field),
    )
}
// One idempotency key per decision attempt, so a retry of the same command is
// recognised as the same command rather than recorded twice. Lives beside the
// controller that puts it on a `DecisionCommand`; both routes import it.
export const requestKey = () =>
  typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `decision-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
type Phase = 'recording' | 'confirmed' | 'failed'
interface Entry {
  command: DecisionCommand
  phase: Phase
  // When confirmed, the time of the case read that confirmed it.
  readAt?: number | undefined
}
// A command stays with the work it was made on: the owner may open another
// before its answer arrives (#2527).
interface Sent {
  draftToken: string | undefined
  caseId: string
  command: DecisionCommand
  // The work's fields as the owner saw them, for the next one to open.
  order: readonly string[]
}
interface ControllerPage {
  reviewCaseId: string
  fields: CaseDetailView['fields']
  // The case waits for its Book matching check; no choice is sent meanwhile.
  checking?: boolean
  // No preparation has read the work's current book link (#2219); no choice is
  // sent meanwhile, and unlike a check it leaves moving between works alone.
  linkPending?: boolean
  active: (destination: string) => boolean
  onAdvance: (field: string) => Promise<void> | void
  onConfirmed?: (caseId: string, command: DecisionCommand) => void
  onAnswered?: (destination: string, fields: CaseDetailView['fields']) => Promise<boolean>
  onComplete?: (fields: CaseDetailView['fields']) => Promise<void> | void
  onRecorded?: (
    caseId: string,
    destination: string,
    draftToken: string | undefined,
  ) => Promise<void> | void
  onStale: (command: DecisionCommand) => Promise<void> | void
  // What a choice refused because the book link changed says, for this work.
  linkNotice?: string
}
const sameCommand = (left: DecisionCommand, right: DecisionCommand) =>
  left.idempotencyKey === right.idempotencyKey

export const useReviewDecisionController = (page: ControllerPage) => {
  const { reviewCaseId, fields, checking = false, linkPending = false } = page
  const { http, queryClient } = useReviewContext()
  const drafts = useContext(DraftContext)
  // What each case last said here, and whether it says a refusal.
  const [statuses, setStatuses] = useState<
    Readonly<Record<string, DecisionStatus & { alert: boolean }>>
  >({})
  // The last command sent on each case, and whether it failed.
  const [last, setLast] = useState<Readonly<Record<string, { key: string; failed: boolean }>>>({})
  // Every choice the owner has made on each case that the server has not yet
  // confirmed or refused. It is what makes a choice readable in place the
  // instant it is made, and what a later field's arrival must not erase.
  const [acknowledged, setAcknowledged] = useState<Readonly<Record<string, readonly Entry[]>>>({})
  const reconciliation = useQuery<ReconciliationLock | null>({
    queryKey: reconciliationKey(reviewCaseId),
    queryFn: () => Promise.resolve(null),
    enabled: false,
    initialData: null,
    staleTime: Infinity,
    gcTime: Infinity,
  })
  const durableStatus = useQuery<DecisionStatus | null>({
    queryKey: decisionStatusKey(reviewCaseId),
    queryFn: () => Promise.resolve(null),
    enabled: false,
    initialData: null,
    staleTime: Infinity,
    gcTime: Infinity,
  })
  const detailKey = detailQuery(http, reviewCaseId).queryKey
  const detailState = queryClient.getQueryState(detailKey)
  // The page as last shown, read when an answer arrives. Its callbacks and its
  // navigation are for the work now open, so an answer to a choice made on
  // another work uses neither: that work's own state and status hold it.
  const shown = useRef<(ControllerPage & { submit: (command: DecisionCommand) => boolean }) | null>(
    null,
  )
  const pageOf = (caseId: string) => (shown.current?.reviewCaseId === caseId ? shown.current : null)
  // Destinations with an in-flight command, by case. Durable authority belongs
  // to the refreshed case; retaining it here would incorrectly block a
  // voluntary later replacement on the same exact current field.
  const decided = useRef(new Map<string, Set<string>>())
  const settledFor = (caseId: string) => decided.current.get(caseId) ?? new Set<string>()
  const guard = (caseId: string, destination: string) =>
    decided.current.set(caseId, new Set([...settledFor(caseId), destination]))
  // The exact case, and only the exact case. Next-field authority comes from
  // here; Library counts and the case's own history converge behind it.
  const refreshCase = async (caseId: string) => {
    try {
      return await confirmDecisionCase(queryClient, caseId, () =>
        queryClient.query({ ...detailQuery(http, caseId), staleTime: 0 }),
      )
    } catch {
      return undefined
    }
  }
  // The exact case establishes what recorded. Its Library and Attention
  // aggregates must then immediately agree with that authoritative case,
  // rather than retaining an outdated badge until the owner leaves the page.
  const converge = (caseId: string) => {
    void invalidateBackgroundQueries(queryClient, {
      queryKey: ['review-case', caseId, 'history'],
      exact: true,
    })
  }
  const refreshAggregates = () =>
    Promise.all([
      invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
      invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
    ])
  const refreshAggregatesInBackground = () => {
    void refreshAggregates().catch(() => undefined)
  }
  // The field whose choice was recorded on a case that could not be reloaded,
  // so the pin that was to follow it was never sent. It is named once, on
  // that case, when the case is next read, and not after a later command.
  const unsent = useRef<{ caseId: string; destination: string } | null>(null)
  const nameUnsent = (refreshed: CaseDetailView | undefined) => {
    const pin = unsent.current
    if (!refreshed || pin?.caseId !== reviewCaseId) return
    unsent.current = null
    const { destination } = pin
    const field = refreshed.fields.find((item) => item.destination === destination)
    if (field?.pin == null) announce(reviewCaseId, destination, pinNotRecorded(field), true)
  }
  const settle = async () => {
    converge(reviewCaseId)
    const refreshed = await refreshCase(reviewCaseId)
    nameUnsent(refreshed)
    return refreshed
  }
  // Nobody is moved for a work they have left, and a field in the No change
  // panel has no tab of its own to return to.
  const returnTo = (caseId: string, destination: string) => {
    const open = pageOf(caseId)
    return open?.fields.find((field) => field.destination === destination)?.inventoryRole ===
      'contextual'
      ? undefined
      : open?.onAdvance(destination)
  }
  const returnUnlessActive = async (caseId: string, destination: string) => {
    if (pageOf(caseId)?.active(destination) === false) await returnTo(caseId, destination)
  }
  const lock = (caseId: string, destination: string, message: string) =>
    queryClient.setQueryData(reconciliationKey(caseId), {
      destination,
      message,
      detailUpdatedAt:
        queryClient.getQueryState(detailQuery(http, caseId).queryKey)?.dataUpdatedAt ?? 0,
    })
  const announce = (caseId: string, destination: string, text: string, alert = false) => {
    queryClient.setQueryData(decisionStatusKey(caseId), { destination, text })
    setStatuses((current) => ({ ...current, [caseId]: { destination, text, alert } }))
  }
  // The pin that follows a value command, by the value command's key. It
  // stays with that command through a retry and goes when the command does.
  const following = useRef(new Map<string, DecisionCommand>())
  const followed = useRef(new Set<string>())
  const taken = useRef<DecisionCommand | null>(null)
  // Commands answered with an error that the refreshed field shows recorded.
  const stood = useRef(new Set<string>())
  const changeEntries = (caseId: string, change: (entries: readonly Entry[]) => readonly Entry[]) =>
    setAcknowledged((current) => ({ ...current, [caseId]: change(current[caseId] ?? []) }))
  const forget = (caseId: string, command: DecisionCommand) => {
    following.current.delete(command.idempotencyKey)
    followed.current.delete(command.idempotencyKey)
    changeEntries(caseId, (entries) =>
      entries.filter((entry) => !sameCommand(entry.command, command)),
    )
  }
  const mark = (caseId: string, command: DecisionCommand, phase: Phase) => {
    const readAt =
      phase === 'confirmed'
        ? (queryClient.getQueryState(detailQuery(http, caseId).queryKey)?.dataUpdatedAt ?? 0)
        : undefined
    changeEntries(caseId, (entries) =>
      entries.map((entry) =>
        sameCommand(entry.command, command) ? { command, phase, readAt } : entry,
      ),
    )
  }
  // A refusal stops its case advancing any further on its own. Queued choices
  // are dropped rather than resent blindly, and the owner is left with one
  // focused action over an authoritative case.
  const halt = (caseId: string) => decided.current.delete(caseId)
  const release = (caseId: string, destination: string) =>
    decided.current.get(caseId)?.delete(destination)
  const decision = useMutation({
    mutationFn: ({ caseId, command }: Sent) =>
      submitDecisionCase(queryClient, caseId, () => http.recordDecision(caseId, command)),
    retry: false,
    onSuccess: async (
      { acknowledgement, confirmed: refreshed },
      { caseId, command, order, draftToken },
    ) => {
      // What this decision caused, straight from its own response, before
      // anything waits. The echo is published before this response is written,
      // so it may already have arrived and be waiting on exactly this token
      // (#635, #641).
      endDecisionEcho(queryClient, caseId, acknowledgement.invalidation_sequences)
      converge(caseId)
      await page.onRecorded?.(caseId, command.destination, draftToken)
      const pin = following.current.get(command.idempotencyKey)
      if (!refreshed) {
        halt(caseId)
        forget(caseId, command)
        // The pin that was to follow is named once the case can be read again.
        if (pin) unsent.current = { caseId, destination: command.destination }
        lock(
          caseId,
          command.destination,
          'Your choice was recorded, but this work could not be reloaded. Choose Reload this work before choosing again.',
        )
        announce(caseId, command.destination, '')
        // The optimistic advance is withdrawn: the owner is returned to the
        // field whose outcome is in doubt rather than left on the next one.
        await returnTo(caseId, command.destination)
        return
      }
      release(caseId, command.destination)
      if (!refreshed.current) {
        forget(caseId, command)
        announce(caseId, command.destination, '')
        // The pin that was to follow is what the owner is told was not recorded.
        await pageOf(caseId)?.onStale(pin ?? command)
        return
      }
      mark(caseId, command, 'confirmed')
      page.onConfirmed?.(caseId, command)
      if (pin) {
        following.current.delete(command.idempotencyKey)
        const field = refreshed.fields.find((item) => item.destination === command.destination)
        // The pin is sent only on the case the owner is still on, and only
        // where the refreshed field still offers one.
        const sent =
          field?.pinControl?.pin === 'available' &&
          pageOf(caseId)?.submit({ ...pin, expectedDecisionId: acknowledgement.decision_id }) ===
            true
        if (sent) followed.current.add(pin.idempotencyKey)
        else announce(caseId, command.destination, pinNotRecorded(field), true)
        refreshAggregatesInBackground()
        return
      }
      const field = refreshed.fields.find((item) => item.destination === command.destination)
      announce(caseId, command.destination, recordedCopy(command, field))
      followed.current.delete(command.idempotencyKey)
      if (settledInPlace(command, field)) {
        refreshAggregatesInBackground()
        return
      }
      const next = nextUnresolved(order, refreshed.fields, command.destination, settledFor(caseId))
      const open = pageOf(caseId)
      if (
        open?.active(command.destination) &&
        (await open.onAnswered?.(command.destination, refreshed.fields))
      ) {
        refreshAggregatesInBackground()
        return
      }
      if (!next) {
        await open?.onComplete?.(refreshed.fields)
        refreshAggregatesInBackground()
        return
      }
      // The acknowledgement and exact-case refresh are the only authority to
      // move the owner. A pending request never changes their field.
      if (open?.active(command.destination)) await open.onAdvance(next.destination)
      refreshAggregatesInBackground()
    },
    onError: async (error, { caseId, command }) => {
      // Release only this failed field. Another field may still be recording;
      // clearing the whole case would let its repeated click escape its guard.
      endDecisionEcho(queryClient, caseId, [])
      release(caseId, command.destination)
      converge(caseId)
      const pin = following.current.get(command.idempotencyKey)
      // Read before anything forgets the command: a pin that followed a
      // recorded choice says so when it fails.
      const wasFollowing = followed.current.has(command.idempotencyKey)
      const refreshed = await refreshCase(caseId)
      const refreshedField = refreshed?.fields.find(
        (field) => field.destination === command.destination,
      )
      const contextualEntry =
        command.outcome === 'owner_entered' &&
        refreshedField !== undefined &&
        contextualEditable(refreshedField)
      if (refreshedField && !choiceAvailable(refreshedField) && !contextualEntry)
        forget(caseId, command)
      if (classifyDecisionFailure(error) === 'stale') {
        // Stale authority has no local outcome. Drop this attempt before
        // returning to Library so reopening a current replacement cannot
        // inherit its pressed/recording presentation or destination guard.
        forget(caseId, command)
        announce(caseId, command.destination, '')
        await pageOf(caseId)?.onStale(pin ?? command)
        return
      }
      if (!refreshed) {
        // The reloaded case is what says whether it was recorded; left
        // recording, the command would keep every pin busy after Reload.
        forget(caseId, command)
        await returnTo(caseId, command.destination)
        lock(
          caseId,
          command.destination,
          classifyDecisionFailure(error) === 'uncertain'
            ? 'No answer came back. Choose Reload this work, then check whether your choice was recorded before choosing again.'
            : 'This work could not be reloaded after your choice. Choose Reload this work before choosing again.',
        )
        announce(caseId, command.destination, '')
        return
      }
      const offerChanged = offerChangedCopy(error)
      if (offerChanged !== undefined) {
        // The case above is already the refreshed one: the field shows what it
        // offers now, or the case shows it is being checked. Nothing to retry.
        forget(caseId, command)
        announce(caseId, command.destination, offerChanged, offerChanged !== '')
        await returnUnlessActive(caseId, command.destination)
        return
      }
      if (linkChanged(error)) {
        // Not retried: the case is prepared again with the new link.
        forget(caseId, command)
        announce(caseId, command.destination, pageOf(caseId)?.linkNotice ?? linkChangedNotice, true)
        await returnUnlessActive(caseId, command.destination)
        return
      }
      if (command.outcome === 'pin' || command.outcome === 'unpin') {
        // Never retried: the refreshed case says whether the pin stands.
        forget(caseId, command)
        if (answerChanged(error))
          // A pin that stands now is on the newer choice, not on this one.
          announce(caseId, command.destination, answerChangedNotice, true)
        else if (pinStands(command.outcome, refreshedField)) {
          stood.current.add(command.idempotencyKey)
          announce(caseId, command.destination, ownerOutcomes[command.outcome] ?? '')
        } else
          announce(
            caseId,
            command.destination,
            // A changed genre list refuses every press until the work is
            // prepared again, so no sentence asks for the pin again.
            genreListChanged(error)
              ? command.outcome === 'unpin'
                ? 'This field is still pinned.'
                : wasFollowing
                  ? pinNotRecorded(undefined)
                  : 'The pin was not recorded.'
              : pinFailureCopy(command, refreshedField, wasFollowing),
            true,
          )
        await returnUnlessActive(caseId, command.destination)
        return
      }
      if (genreListChanged(error)) {
        // Not retried: the work is prepared again under the list as it is now,
        // and the owner stays on the field until then.
        forget(caseId, command)
        announce(caseId, command.destination, genreListChangedNotice, true)
        await returnUnlessActive(caseId, command.destination)
        return
      }
      if (error instanceof ApiError && error.code === 'already_decided') {
        forget(caseId, command)
        await returnTo(caseId, command.destination)
        announce(caseId, command.destination, alreadyDecided, true)
        return
      }
      if (
        refreshedField &&
        !choiceAvailable(refreshedField) &&
        !contextualEntry &&
        retryableDecisionFailure(error) &&
        !(error instanceof CsrfRenewedError)
      ) {
        // Nothing can be sent again, so the refreshed field is the answer: the
        // error may have followed the commit, and the write then began (#2755).
        const stands = choiceStands(command, refreshedField)
        const words = !stands
          ? refreshedField.humanDecision || authoredOwnerRecorded(refreshedField)
            ? alreadyDecided
            : 'Your choice could not be confirmed.'
          : pin
            ? pinNotRecorded(refreshedField)
            : recordedCopy(command, refreshedField)
        if (stands) refreshAggregatesInBackground()
        if (stands && !pin) stood.current.add(command.idempotencyKey)
        announce(caseId, command.destination, words, !stands || pin !== undefined)
        await returnUnlessActive(caseId, command.destination)
        return
      }
      if (retryableDecisionFailure(error)) mark(caseId, command, 'failed')
      else forget(caseId, command)
      announce(
        caseId,
        command.destination,
        classifyDecisionFailure(error) === 'uncertain'
          ? 'No answer came back. Check whether your choice was recorded before choosing again.'
          : retryableDecisionFailure(error) && !(error instanceof CsrfRenewedError)
            ? 'Your choice could not be confirmed. Choose Try the same choice again to send it once more.'
            : refusalCopy(
                error,
                ownerRefusalCopy(error, refreshedField, command) ??
                  'Your choice was not recorded. Choose again.',
              ),
        true,
      )
      // The current field is already authoritative after reconciliation. Do
      // not make truthful failure feedback wait on a no-op same-field route
      // transition; only return from another field when the owner moved away.
      await returnUnlessActive(caseId, command.destination)
    },
    onSettled: (_result, error, { caseId, command }) => {
      if (error && !stood.current.delete(command.idempotencyKey))
        setLast((current) =>
          current[caseId]?.key === command.idempotencyKey
            ? { ...current, [caseId]: { key: command.idempotencyKey, failed: true } }
            : current,
        )
    },
  })
  // Leaving the case -- for another case, for the Library, or for another route
  // entirely -- is when the echoes recognised inside it are paid, which is what
  // makes the row behind the owner correct when they return to it.
  useEffect(() => () => settleDecisionEcho(queryClient), [queryClient, reviewCaseId])
  useEffect(() => {
    if (
      reconciliation.data &&
      (detailState?.dataUpdatedAt ?? 0) > reconciliation.data.detailUpdatedAt
    ) {
      queryClient.setQueryData(reconciliationKey(reviewCaseId), null)
      // A read that lifts the lock without Reload names the pin as well.
      nameUnsent(queryClient.getQueryData(detailKey))
    }
  })
  // A read newer than the lock lifts it at once, before the effect above
  // clears it, so no render says the work could not be reloaded after it was.
  const held =
    reconciliation.data && (detailState?.dataUpdatedAt ?? 0) <= reconciliation.data.detailUpdatedAt
      ? reconciliation.data
      : null
  // A confirmed choice stands until a later read of its case shows another
  // answer, as one made in another tab does (#2680). Pending and failed
  // commands stay: no read can answer for them.
  const read = queryClient.getQueryData<CaseDetailView>(detailKey)
  const superseded = (entry: Entry) => {
    if (entry.phase !== 'confirmed' || ['pin', 'unpin'].includes(entry.command.outcome))
      return false
    if ((detailState?.dataUpdatedAt ?? 0) <= (entry.readAt ?? 0)) return false
    const field = read?.fields.find((item) => item.destination === entry.command.destination)
    // A read with no answer of its own leaves the choice as it was.
    return (
      field !== undefined &&
      (field.humanDecision !== null || authoredOwnerRecorded(field)) &&
      !choiceStands(entry.command, field)
    )
  }
  const entries = (acknowledged[reviewCaseId] ?? []).filter((entry) => !superseded(entry))
  const failed = [...entries].reverse().find((entry) => entry.phase === 'failed') ?? null
  const outstanding = entries.filter((entry) => entry.phase === 'recording')
  const chosen = (destination: string) =>
    [...entries].reverse().find((entry) => entry.command.destination === destination) ?? null
  // The named field's failed command: another field's may have failed since.
  const retry = (destination: string) => {
    const failed = entries.find(
      (entry) => entry.phase === 'failed' && entry.command.destination === destination,
    )
    if (!failed || held !== null || linkPending) return
    announce(
      reviewCaseId,
      failed.command.destination,
      `Retrying ${outcomeWords(failed.command.outcome)}…`,
    )
    mark(reviewCaseId, failed.command, 'recording')
    send(failed.command)
  }
  const send = (command: DecisionCommand) => {
    guard(reviewCaseId, command.destination)
    setLast((current) => ({
      ...current,
      [reviewCaseId]: { key: command.idempotencyKey, failed: false },
    }))
    void decision
      .mutateAsync({
        caseId: reviewCaseId,
        command,
        draftToken: drafts?.fieldDraftToken(reviewCaseId, command.destination),
        order: fields.map((field) => field.destination),
      })
      .catch(() => undefined)
  }
  const submit = (command: DecisionCommand) => {
    if (held !== null || checking || linkPending) return false
    // Two presses of the same choice, or a second choice for a field whose
    // first is still in flight, are the same decision. Neither becomes a
    // second command.
    if (settledFor(reviewCaseId).has(command.destination)) return false
    unsent.current = null
    // From here a Library frame naming this case might be this decision's own
    // echo, and the response that would say so is still in transit. Marked
    // before the request leaves, so no ordering between the two can be raced.
    beginDecisionEcho(queryClient, reviewCaseId)
    changeEntries(reviewCaseId, (current) => [
      ...current.filter((entry) => entry.command.destination !== command.destination),
      { command, phase: 'recording' },
    ])
    announce(reviewCaseId, command.destination, progressWords(command.outcome))
    taken.current = command
    send(command)
    return true
  }
  useLayoutEffect(() => {
    shown.current = { ...page, submit }
  })
  useEffect(
    () => () => {
      shown.current = null
    },
    [],
  )
  // The pin to send once the value command with this key is recorded. Nothing
  // is registered for a command the controller did not take.
  const pinAfter = (idempotencyKey: string) => {
    const value = taken.current
    if (value?.idempotencyKey !== idempotencyKey) return
    following.current.set(idempotencyKey, pinFollowing(value))
    announce(reviewCaseId, value.destination, progressWords('pin'))
  }
  const status = statuses[reviewCaseId]
  const statusFor = (destination: string) => {
    const local = status?.destination === destination ? status.text : null
    const durable = durableStatus.data?.destination === destination ? durableStatus.data.text : null
    return local ?? durable ?? ''
  }
  const alertFor = (destination: string) => status?.destination === destination && status.alert
  const messageFor = (destination: string) =>
    held?.destination === destination ? held.message : undefined
  return {
    statusFor,
    // A choice field's status line, where the field shows one, and whether it
    // says a choice was refused because Book matching changed the offer: that
    // line is said right under the choice cards (#1355).
    choiceStatusFor: (destination: string | undefined, shown: boolean) => {
      const text =
        destination !== undefined && shown
          ? statusFor(destination) || (messageFor(destination) ?? '')
          : ''
      return { text, offerChanged: text === offerChangedNotice }
    },
    pending: failed?.command ?? outstanding[0]?.command ?? entries[0]?.command ?? null,
    phase: chosen,
    // Choices remain readable while the exact field records in place. Submit
    // itself rejects any repeated or alternate command for that field.
    recording: outstanding.length > 0,
    canRetry: failed !== null && held === null && !linkPending,
    retry,
    reloadRequired: held !== null,
    // Every decision control of the case is disabled while it is checked.
    checking,
    messageFor,
    // Whether the last command sent on this case failed.
    failed: last[reviewCaseId]?.failed === true,
    settle,
    // A notice for this case, or for the case the owner is being moved to.
    announce: (destination: string, text: string, caseId = reviewCaseId) =>
      announce(caseId, destination, text),
    submit,
    pinAfter,
    alertFor,
  }
}
