import type {
  CaseDetailView,
  CoverCandidateView,
  DecisionCommand,
  TargetDestination,
} from './api/http'
import { CLEARED_TEXT, displayValue, isClear } from './api/http'
import {
  coverSourceLabels,
  destinationIsPlural,
  destinationPhrase,
  languageName,
  writeHoldReasons,
} from './labels'
import { automaticChoiceSelected, humanChoiceSelected } from './reviewAutomaticSelection'
import { isFormatted } from './descriptionFormatting'
import { sameSeries, seriesList, storedSeries } from './seriesEntry'
import { storedAuthors } from './ownerText'

export type ReviewField = CaseDetailView['fields'][number]
// A carried hold pauses an automatic authored choice as it pauses a title's
// automatic decision, so nothing reads as chosen until Resume (ADR-0085).
export const shownAdvice = (field: ReviewField) =>
  field.manualHold &&
  field.humanDecision === null &&
  field.descriptionAdvice?.selection?.origin === 'automatic_policy'
    ? { ...field.descriptionAdvice, selection: null, selected_advice: null }
    : field.descriptionAdvice
// What the owner has chosen for one field and how far that choice has got.
// `null` means this field carries no choice of theirs in this session.
export type ChoiceProgress = {
  command: DecisionCommand
  phase: 'recording' | 'confirmed' | 'failed'
} | null
// A proposed cover is named by its sources, never "Alternative N" (#1519).
// Two covers from the same sources are told apart by their size, then by
// their place in the comparison, so every name stays unique.
export const coverNames = (
  candidates: readonly Pick<
    CoverCandidateView,
    'reference' | 'incumbent' | 'sourceKinds' | 'width' | 'height'
  >[],
) => {
  const proposed = candidates.filter((item) => !item.incumbent)
  // The original a switch replaced is named for what it is, not a source (#1363).
  const base = (item: (typeof proposed)[number]) =>
    item.sourceKinds.includes('retained')
      ? coverSourceLabels.retained
      : `${item.sourceKinds.map((kind) => coverSourceLabels[kind]).join(' and ') || 'Proposed'} cover`
  const sized = (item: (typeof proposed)[number]) =>
    `${base(item)}, ${String(item.width)} × ${String(item.height)} px`
  const count = (name: (item: (typeof proposed)[number]) => string, value: string) =>
    proposed.filter((item) => name(item) === value).length
  return new Map(
    proposed.map((item, index) => [
      item.reference,
      count(base, base(item)) === 1
        ? base(item)
        : count(sized, sized(item)) === 1
          ? sized(item)
          : `${sized(item)} (${String(index + 1)})`,
    ]),
  )
}
export const effectSummary = (field: ReviewField) => {
  if (field.noChangeRequired)
    return {
      state: 'No change needed',
      detail: 'Activity lists it.',
    }
  const advice = field.destination === 'description' ? shownAdvice(field) : null
  if (advice?.selection) {
    if (advice.application_outcome === 'verified')
      return {
        state: 'Written and checked',
        detail: 'Activity lists it.',
      }
    if (advice.application_outcome === 'no_change_required')
      return {
        state: 'No change needed',
        detail: 'Activity lists it.',
      }
    if (!advice.selected_advice?.current)
      return {
        state: 'Earlier choice',
        detail: 'Activity shows whether it was written.',
      }
    // The advice card already says Activity shows whether the library was
    // changed, so the box adds nothing while writing is on (L5).
    return field.effectCapability === 'allowed'
      ? { state: 'Choice recorded', detail: null }
      : field.effectCapability === 'unavailable'
        ? {
            state: 'Choice recorded · Not written',
            detail: 'No library connection is set up to write it.',
          }
        : {
            state: 'Choice recorded · Paused',
            detail: `Writing is paused because ${writeHoldReasons[field.effectCapability]}.`,
          }
  }
  // Only a change the owner recorded for the library has an effect to report;
  // a field that is merely eligible, unavailable or guarded has none (#1519).
  const decision = field.humanDecision
  if (
    decision?.application !== 'apply' ||
    (decision.outcome !== 'accept' && decision.outcome !== 'owner_entered')
  )
    return undefined
  return field.effectCapability === 'allowed'
    ? { state: 'Change recorded', detail: "Activity shows this change's progress." }
    : field.effectCapability === 'unavailable'
      ? {
          state: 'Change recorded · Not written',
          detail: 'No library connection is set up to write it.',
        }
      : {
          state: 'Change recorded · Paused',
          detail: `Writing is paused because ${writeHoldReasons[field.effectCapability]}.`,
        }
}
export const sameSelectedValue = (
  left: DecisionCommand['selectedValue'],
  right: DecisionCommand['selectedValue'],
) =>
  left == null || right == null
    ? left === right
    : left.kind === right.kind && JSON.stringify(left.value) === JSON.stringify(right.value)
export const commandSelected = (
  command: DecisionCommand | null,
  destination: string,
  outcome: DecisionCommand['outcome'],
  selectedValue: DecisionCommand['selectedValue'] = null,
) =>
  command?.destination === destination &&
  !command.authoredDescription &&
  command.outcome === outcome &&
  sameSelectedValue(command.selectedValue, selectedValue)
// A recorded field is revisited with every option still shown, so which one
// is the recorded answer has to be readable. The owner's own decision is the
// answer whenever there is one; an automatic decision only speaks for a field
// they have not decided themselves.
export const recordedSelected = (
  field: ReviewField,
  outcome: 'accept' | 'keep_current',
  selectedValue: DecisionCommand['selectedValue'] = null,
) =>
  field.descriptionAdvice &&
  (field.descriptionAdvice.selected_advice?.current === true ||
    field.descriptionAdvice.application_outcome !== null) &&
  field.descriptionAdvice.selection
    ? false
    : field.humanDecision !== null
      ? humanChoiceSelected(field.humanDecision, outcome, selectedValue)
      : // A carried hold pauses the automatic decision, so it chose nothing.
        !field.manualHold &&
        field.automaticDecision !== null &&
        automaticChoiceSelected(field.automaticDecision, outcome, selectedValue)
// A recorded pick is Automatic's while the owner has not decided, no carried
// hold pauses it and no press of theirs is pending, so its card says so (#1765).
export const automaticallySelected = (field: ReviewField, progress: ChoiceProgress) =>
  (progress === null || progress.phase === 'failed') &&
  field.humanDecision === null &&
  !field.manualHold &&
  field.automaticDecision !== null
export const choiceSelected = (
  field: ReviewField,
  progress: ChoiceProgress,
  outcome: 'accept' | 'keep_current',
  selectedValue: DecisionCommand['selectedValue'] = null,
) =>
  (progress?.phase !== 'failed' &&
    commandSelected(progress?.command ?? null, field.destination, outcome, selectedValue)) ||
  ((progress === null || progress.phase === 'failed') &&
    recordedSelected(field, outcome, selectedValue))
// Fields an owner may leave empty (ADR-0105); the store's own list.
const CLEARABLE: readonly TargetDestination[] = ['subtitle', 'publisher', 'genres', 'narrators']
const emptyRaw = (value: unknown) =>
  value === null ||
  value === undefined ||
  value === '' ||
  (Array.isArray(value) && value.length === 0)
const sameInOrder = (left: readonly string[], right: unknown) =>
  Array.isArray(right) &&
  left.length === right.length &&
  left.every((name, index) => name === right[index])
const sameGenres = (left: readonly string[], right: unknown) =>
  Array.isArray(right) &&
  left.length === right.length &&
  left.every((genre) => right.includes(genre))
// Whether owner entry already offers the way back to the value the case read
// before its write: Clear for an empty one, or that value as the previous
// value, names or genres (#1523).
const wayBackInEntry = (field: ReviewField) => {
  const control = field.ownerControl
  const before = field.currentRaw
  if (!control) return false
  if (emptyRaw(before)) return control.clear
  if (control.entry?.suggestions.some(({ rule, value }) => rule === 'previous' && value === before))
    return true
  if (control.names?.previous && sameInOrder(control.names.previous, before)) return true
  if (control.series?.previous && sameSeries(control.series.previous, before)) return true
  const previousGenres =
    control.subset?.options.filter((option) => option.previous).map((option) => option.value) ?? []
  return previousGenres.length > 0 && sameGenres(previousGenres, before)
}
// Whether a field this case wrote had nothing before the write and can't be
// emptied, so there is no way back to that value (#1523).
export const noWayBack = (field: ReviewField) =>
  field.writtenByCase === true &&
  field.decisionActions.includes('keep_current') &&
  emptyRaw(field.currentRaw) &&
  !CLEARABLE.includes(field.destination)
// Whether the field's recorded owner entry or clear holds the value the case
// read: the field is back at it, and the recorded outcome already says so.
// Lists compare in order, as the store does, so genres back in another order
// still count as written (#1523).
const enteredBack = (field: ReviewField) => {
  const decision = field.humanDecision
  const selected = decision?.outcome === 'owner_entered' ? decision.selected_value : null
  if (!selected) return false
  const before = field.currentRaw
  if (selected.kind === 'empty') return emptyRaw(before)
  // Audiobookshelf keeps its own order of series, so the same ones are back in
  // whatever order it left them (#2110).
  if (selected.kind === 'series')
    return sameSeries(storedSeries(seriesList(before), selected.value), selected.value)
  return Array.isArray(selected.value)
    ? sameInOrder(selected.value as string[], before)
    : selected.value === before
}
// The card that keeps the value the case read. Elsewhere it is Keep current
// value. On the case that wrote the field that value is no longer the
// library's, so it reads Before your change, and pressing it writes that value
// back. It is left out where owner entry already offers the same way back, and
// where there is none: nothing to restore and a field that can't be emptied,
// or a description whose formatting a restore would lose. It is left out too
// where the owner's recorded entry or clear already holds that value (#1523,
// ADR-0105, #1424).
export const keepCard = (field: ReviewField): 'keep' | 'before' | null =>
  !field.decisionActions.includes('keep_current') || enteredBack(field)
    ? null
    : field.writtenByCase !== true
      ? 'keep'
      : wayBackInEntry(field) ||
          noWayBack(field) ||
          formattedNoWayBack(field) ||
          restoredElseHow(field)
        ? null
        : 'before'
// Whether writing back the series or authors the case read would leave them in
// another order or spelling: Audiobookshelf keeps the ones the book has now
// first, so the write would not read back as sent (#2110, #2884).
const restoredElseHow = (field: ReviewField) => {
  if (field.destination === 'authors') return authorsElseHow(field, field.currentRaw)
  const before = seriesList(field.currentRaw)
  return (
    field.destination === 'series' &&
    field.ownerControl?.series != null &&
    !sameSeries(storedSeries(before, field.ownerControl.current), before)
  )
}
// Whether these authors, written on the case that already wrote the field,
// would be stored in another order or spelling beside what that write left
// (#2884).
export const authorsElseHow = (field: ReviewField, value: unknown) =>
  field.destination === 'authors' &&
  field.writtenByCase === true &&
  field.ownerControl != null &&
  Array.isArray(value) &&
  value.every((name) => typeof name === 'string') &&
  !sameInOrder(storedAuthors(field.ownerControl.current, value), value)
// Whether the description this case wrote over has a link or formatting a
// restore from here would lose, so there is no way back to it here (#1424,
// #1995).
export const formattedNoWayBack = (field: ReviewField) =>
  field.writtenByCase === true &&
  field.decisionActions.includes('keep_current') &&
  field.restoreUnavailable === true
// Said under the question, and when the store refuses a keep of it (#1424).
export const formattedNoWayBackSentence =
  'The earlier description has a link or formatting Mechanical Librarian cannot write, so restore it in Audiobookshelf.'
// Why a field this case wrote offers no way back to the value it read, said
// under the question (#1523, #1424).
export const noWayBackSentence = (field: ReviewField) =>
  noWayBack(field)
    ? `The ${destinationPhrase(field.destination)} ${destinationIsPlural(field.destination) ? 'were' : 'was'} empty before your change, and ${destinationIsPlural(field.destination) ? 'they' : 'it'} cannot be emptied.`
    : formattedNoWayBack(field)
      ? formattedNoWayBackSentence
      : null
export const keepOffered = (field: ReviewField) => keepCard(field) !== null
// A description that carries formatting reads as body text, as a long one does.
export const isLongDescription = (destination: string, value: string) =>
  destination === 'description' && (value.length > 280 || isFormatted(value))
export const decisionQuestion = (destination: TargetDestination) =>
  `Which ${destinationPhrase(destination)} should this work use?`
export const audioFileFormat = (format: string) => ['m4b', 'm4a', 'mp3'].includes(format)
export const authoredOwnerRecorded = (field: ReviewField) =>
  field.descriptionAdvice?.selection?.origin === 'human' &&
  Boolean(
    field.descriptionAdvice.selected_advice?.current === true ||
    field.descriptionAdvice.application_outcome,
  )
// A language value reads by its name beside its code, `English (en)` (#1286).
export const valueText = (destination: TargetDestination, value: string) =>
  destination === 'language' ? languageName(value) : value
export const decisionValue = (field: ReviewField) => {
  if (authoredOwnerRecorded(field) && field.descriptionAdvice?.selected_advice)
    return (
      field.descriptionAdvice.selected_advice.visible_text ??
      field.descriptionAdvice.selected_advice.candidate.output.description
    )
  // A hold carried from an earlier case keeps the library's value (ADR-0085).
  const selected = (field.humanDecision ?? (field.manualHold ? null : field.automaticDecision))
    ?.selected_value
  if (field.destination === 'cover') {
    const candidates = field.coverConsideration?.candidates ?? []
    const candidate = candidates.find((item) => item.artifactId === selected?.value)
    return candidate?.incumbent || !selected
      ? 'Current cover'
      : candidate
        ? (coverNames(candidates).get(candidate.reference) ?? 'Selected cover')
        : 'Selected cover'
  }
  return valueText(
    field.destination,
    selected === null || selected === undefined
      ? field.currentValue
      : isClear(selected)
        ? CLEARED_TEXT
        : displayValue(selected.value),
  )
}

// What a recorded answer is called and its value: the recorded outcome's own
// reading, and all a field shows while its options are gone.
export const recordedAnswer = (field: ReviewField, pinShown: boolean) => {
  const authored = authoredOwnerRecorded(field)
  const decision = field.humanDecision ?? field.automaticDecision
  const pinned = pinShown && field.pin?.state === 'in_force' ? ' · Pinned' : ''
  // The owner's choice of the adviser's description stands over any decision
  // recorded before it, and may have none beside it.
  const accepted = authored || decision?.outcome === 'accept' || decision?.outcome === 'candidate'
  const proposed =
    decision && accepted
      ? field.proposedValues.findIndex((value) => sameSelectedValue(value, decision.selected_value))
      : -1
  // A recorded description shows the formatted copy it is written with, in
  // place of its visible text, which names and sentences keep (#1995).
  const formatted =
    field.destination !== 'description'
      ? null
      : authored && field.descriptionAdvice?.selected_advice
        ? field.descriptionAdvice.selected_advice.formatted
        : proposed >= 0
          ? field.proposedFormatted?.[proposed]
          : decision?.outcome === 'keep_current'
            ? field.currentFormatted
            : null
  return {
    label: accepted
      ? `Chosen value${pinned}`
      : decision?.outcome === 'keep_current'
        ? `Kept value${pinned}`
        : decision?.outcome === 'owner_entered'
          ? field.pin && field.pin.state !== 'changed'
            ? 'Your value · Pinned'
            : 'Your value'
          : `Current value${pinned}`,
    value: formatted ?? decisionValue(field),
  }
}

// What Review complete lists: the owner's decisions, and an adviser's
// description the owner chose, which is recorded as its selection and may
// have no decision beside it. One Automatic chose is not the owner's (#2227).
export const completionRecorded = (field: ReviewField) =>
  field.humanDecision !== null || authoredOwnerRecorded(field)

export const completionOutcome = (field: ReviewField) =>
  authoredOwnerRecorded(field)
    ? 'Adviser’s description chosen'
    : field.humanDecision?.outcome === 'reject'
      ? 'Change declined'
      : field.humanDecision?.outcome === 'keep_current'
        ? 'Current value kept'
        : field.humanDecision?.outcome === 'accept'
          ? 'Proposed value chosen'
          : 'Decided'

// Bind a press to the exact field shown, including its cover or pin guards.
export function fieldCommand(
  field: ReviewField,
  outcome: DecisionCommand['outcome'],
  selectedValue: DecisionCommand['selectedValue'],
  idempotencyKey: string,
  authoredDescription?: DecisionCommand['authoredDescription'],
): DecisionCommand {
  return {
    destination: field.destination,
    outcome,
    proposalId: field.proposalId,
    selectedValue: selectedValue ?? null,
    targetFingerprint: field.targetFingerprint,
    offerDigest: field.offerDigest,
    idempotencyKey,
    ...(field.coverConsideration
      ? {
          considerationId: field.coverConsideration.id,
          coverConfirmation: {
            expected_selection_id: field.currentCoverSelectionId ?? null,
            confirm_unverified_match:
              outcome === 'accept' &&
              field.coverConsideration.candidates.some(
                (candidate) =>
                  candidate.artifactId === selectedValue?.value &&
                  candidate.matchState === 'match_not_confirmed',
              ),
          },
        }
      : {}),
    ...(authoredDescription ? { authoredDescription } : {}),
    ...(outcome === 'pin' ? { expectedDecisionId: field.humanDecision?.decision_id ?? null } : {}),
  }
}

export const contextualEditable = (field: ReviewField) =>
  field.inventoryRole === 'contextual' &&
  (field.destination === 'subtitle' || field.destination === 'publisher') &&
  field.classificationCause === 'nothing_to_decide' &&
  !field.manualHold &&
  !field.pin &&
  !field.notices.includes('policy_ignored') &&
  field.proposedValues.length === 0 &&
  !!field.ownerControl?.entry &&
  typeof field.ownerControl.current === 'string' &&
  field.ownerControl.current.length > 0
