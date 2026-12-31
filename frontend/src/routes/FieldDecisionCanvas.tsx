import { useEffect, useId, useRef, useState } from 'react'
import type { Ref } from 'react'

import { displayValue } from '../api/http'
import type { DecisionCommand, MediaKind } from '../api/http'
import type { useAutomaticHandling } from '../automaticHandling'
import { choiceRadios, moveChoiceFocus } from '../choiceGroup'
import { DescriptionAdvicePreparation } from '../components/DescriptionAdvice'
import type { useCoverPrepareFailure } from '../coverChoices'
import {
  authorsElseHow,
  authoredOwnerRecorded,
  automaticallySelected,
  choiceSelected,
  commandSelected,
  decisionQuestion,
  effectSummary,
  isLongDescription,
  keepCard,
  noWayBackSentence,
  recordedSelected,
  valueText,
} from '../fieldDecision'
import type { ReviewField } from '../fieldDecision'
import {
  choiceContext,
  combinedAutomaticTags,
  comparisonNotices,
  fieldReason,
  noticeText,
  askedAgainPicture,
  askedAgainExplanation,
  askedAgainNextAction,
  questionReason,
  selectedAutomaticLanguageForm,
  selectedAutomaticYear,
  automaticGenresOnNoCard,
} from '../fieldReasons'
import { destinationLabel } from '../labels'
import { seriesSetAsideLine, titleDropsSeries } from '../recordingMatch'
import type { SeriesSetAside } from '../recordingMatch'
import type { useReviewDecisionController } from '../reviewDecisionController'
import { AutomaticHandlingPanel, ResumeFailedLine } from './AutomaticHandling'
import { MetadataChoice, RecordedFieldObservations } from './FieldDecisionChoices'
import { LibraryCoverChoices } from './FieldDecisionCover'
import {
  AsinAutomaticStatement,
  DescriptionAutomaticStatement,
  NarratorsAutomaticStatement,
  ProviderConsensusAutomaticStatement,
  RecordedOutcome,
  SeriesAutomaticStatement,
  SettledFieldContext,
  VerifiedManifestationIsbnAutomaticStatement,
} from './FieldDecisionOutcome'
import { OwnerControls } from './FieldDecisionOwner'
import { ownerOutcome } from '../fieldDecisionMode'
import type { fieldDecisionMode } from '../fieldDecisionMode'
import { cardPin, cardPinned, pinControls, underPin, valuePin } from '../fieldPin'
import { FieldPinFoot } from './FieldDecisionPin'

// The Library page's decision canvas: one field of the selected work, its
// question, its choices and what recording one does. The page owns selection,
// the queue, the field rail and the completion summary.

type Choose = (
  field: ReviewField,
  outcome: DecisionCommand['outcome'],
  selectedValue?: DecisionCommand['selectedValue'],
  authoredDescription?: DecisionCommand['authoredDescription'],
) => string

// The Title card's line, with the series name isolated as on Evidence (#1300).
function SeriesSetAsideNote({ value }: { value: SeriesSetAside }) {
  const [before, after] = seriesSetAsideLine(value)
  return (
    <>
      {before}
      <bdi>{value.name}</bdi>
      {after}
    </>
  )
}

// Reads the case again after a choice whose reload did not come back; the
// page offers the same control where it shows no canvas.
export function ReloadCase({
  reloading,
  settle,
}: {
  reloading: boolean
  settle: () => Promise<unknown>
}) {
  return (
    <button type="button" disabled={reloading} onClick={() => void settle()}>
      {reloading ? 'Reloading this work…' : 'Reload this work'}
    </button>
  )
}

// Keyed by the returning question, so navigation and a changed offer close it.
function AskedAgainDisclosure({
  explanation,
  next,
}: {
  explanation: ReturnType<typeof askedAgainExplanation>
  next: string
}) {
  const [open, setOpen] = useState(false)
  const id = useId()
  return (
    <>
      <button
        type="button"
        className="asked-again-toggle"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen(!open)}
      >
        Why again?
      </button>
      <div id={id} className="asked-again-explanation" hidden={!open}>
        {open ? (
          <>
            <p>{explanation.earlier}</p>
            <p>{explanation.now}</p>
            <p>{next}</p>
          </>
        ) : null}
      </div>
    </>
  )
}

export function FieldDecisionCanvas({
  field,
  mode,
  reviewCaseId: selectedReviewCaseId,
  mediaKind,
  seriesSetAside = null,
  controller,
  inspectingCompletion,
  backToCompletion,
  expandedChoices,
  toggleChoiceEvidence,
  choose,
  coverPrepareFailure,
  ownerCommand,
  setOwnerCommand,
  ownerNotice,
  automaticHandling,
  retryButton,
  reloading,
}: {
  field: ReviewField
  mode: ReturnType<typeof fieldDecisionMode>
  reviewCaseId: string
  mediaKind: MediaKind
  /** The series name a title choice removes when no Series choice keeps it (#1300). */
  seriesSetAside?: SeriesSetAside | null
  controller: ReturnType<typeof useReviewDecisionController>
  /** The work is complete and the owner opened this field from its summary. */
  inspectingCompletion: boolean
  backToCompletion: () => void
  expandedChoices: { has: (key: string) => boolean }
  toggleChoiceEvidence: (key: string) => void
  choose: Choose
  coverPrepareFailure: ReturnType<typeof useCoverPrepareFailure>
  ownerCommand: string | null
  setOwnerCommand: (key: string | null) => void
  /** `choice` when it answers a press of a card, and is said under the cards. */
  ownerNotice: { caseId: string; destination: string; text: string; choice?: boolean } | null
  automaticHandling: ReturnType<typeof useAutomaticHandling>
  retryButton: Ref<HTMLButtonElement>
  reloading: boolean
}) {
  const {
    recorded: selectedRecorded,
    actionable: selectedActionable,
    revisitable: selectedRevisitable,
    ownerEntry: selectedOwnerEntry,
    optional: selectedOptional,
    advice: selectedAdvice,
    choiceMode: selectedChoiceMode,
  } = mode
  const selected = underPin(field)
  const ownerKey = `${selectedReviewCaseId}:${selected.destination}`
  const ownerStatusShown = ownerCommand === ownerKey
  // A pin's status is said at the foot of the field, beside what it did.
  const pinStatusShown = ownerCommand === `${ownerKey}:pin`
  const effect = effectSummary(selected)
  const choiceStatus = controller.choiceStatusFor(
    selected.destination,
    selectedChoiceMode && !ownerStatusShown && !pinStatusShown,
  )
  // A refused or failed choice, or a case that must be reloaded first.
  const choiceFailure =
    choiceStatus.text !== '' &&
    !choiceStatus.offerChanged &&
    (controller.failed || controller.reloadRequired)
  const failureLine = useRef<HTMLParagraphElement>(null)
  // A line that arrives below the window is brought just into view, so a
  // choice that changed nothing never looks as if nothing happened.
  // Focus is taken only by a line that arrives while the field is shown: a
  // canvas that mounts after the page's own Reload leaves focus to the page.
  // The flag resets on unmount, so StrictMode's second mount is a mount too.
  const shown = useRef(false)
  useEffect(
    () => () => {
      shown.current = false
    },
    [],
  )
  useEffect(() => {
    const line = failureLine.current
    const arrived = shown.current
    shown.current = true
    if (!choiceFailure || !line) return
    line.scrollIntoView({ block: 'nearest' })
    // A retry that fails without one to offer again takes its button away:
    // the line holds the focus it had, never the page body.
    if (arrived && (document.activeElement === null || document.activeElement === document.body))
      line.focus({ preventScroll: true })
  }, [choiceFailure, choiceStatus.text])
  const pinBusy = controller.recording || controller.checking || controller.reloadRequired
  const pinControl = pinControls({
    busy: pinBusy,
    choose: (outcome, value) => choose(selected, outcome, value),
    pinAfter: controller.pinAfter,
    shown: () => setOwnerCommand(`${ownerKey}:pin`),
  })
  const selectedCoverPreparation =
    selected.destination === 'cover' &&
    selected.coverConsideration?.current !== true &&
    // A kept cover asks for nothing but stays choosable (#1310).
    (selected.needsAttention || selected.classification === 'owner_choosable')
  const selectedCoverInspection =
    selected.destination === 'cover' &&
    (selected.coverConsideration !== null || selectedCoverPreparation)
  const selectedProgress = controller.phase(selected.destination)
  const recovery =
    controller.canRetry && selectedProgress?.phase === 'failed' ? (
      <button ref={retryButton} className="decision-retry" type="button" onClick={controller.retry}>
        Try the same choice again
      </button>
    ) : null
  const reload = controller.reloadRequired ? (
    <ReloadCase reloading={reloading} settle={controller.settle} />
  ) : null
  // A pin or an unpin chooses no card: the recorded choice stays marked.
  const cardProgress =
    selectedProgress?.command.outcome === 'pin' || selectedProgress?.command.outcome === 'unpin'
      ? null
      : selectedProgress
  const currentCard = {
    kind: 'current',
    advice: false,
    offered: selected.editable && !controller.checking,
  } as const
  // The line beside "Choose a new value" says what a tap is doing once there is
  // something to say. An owner command says what it did in its own status, once (S4).
  const choiceProgress =
    selectedProgress && ownerOutcome(selectedProgress.command.outcome) ? null : selectedProgress
  const teachingLine =
    choiceProgress?.phase === 'recording'
      ? 'Recording choice…'
      : choiceProgress?.phase === 'confirmed' ||
          (!selectedProgress && authoredOwnerRecorded(selected))
        ? 'Choice recorded.'
        : ''
  // The direct choices in reading order, so the radio group's one Tab stop and
  // each position come from a single list (#1290).
  type DirectChoice = Omit<Parameters<typeof MetadataChoice>[0], 'radio'>
  const keepKind = keepCard(selected)
  // A refused keep already says the same sentence under the choices.
  const wayBackSentence =
    choiceFailure && choiceStatus.text === noWayBackSentence(selected)
      ? null
      : noWayBackSentence(selected)
  // A cover asked again shows the earlier choice's picture beside its sentence;
  // a picture that fails to load is left out, so no broken image shows.
  const [failedPicture, setFailedPicture] = useState<string | null>(null)
  const returningExplanation = selected.askedAgain
    ? askedAgainExplanation(selected.askedAgain)
    : null
  const askedAgainPictureFound = askedAgainPicture(selected.askedAgain)
  const askedAgainPictureShown =
    askedAgainPictureFound && askedAgainPictureFound.url !== failedPicture
      ? askedAgainPictureFound
      : undefined
  // On the case that wrote the field the card holds what the case read before
  // its write, and never calls it current (#1523).
  const before = keepKind === 'before'
  const keptValue =
    before && (selected.currentRaw === null || selected.currentRaw === undefined)
      ? 'Not set'
      : valueText(selected.destination, selected.currentValue)
  const keptName = before ? 'value before your change' : 'Current value'
  // Its evidence leaves out the library record that says the value is current,
  // and any setting to keep it (#1523).
  const beforeChangeContext = (context: ReturnType<typeof choiceContext>) =>
    context && {
      ...context,
      evidence: context.evidence.filter((row) => row.role !== 'local_presence'),
      recommendation: 'no_recommendation' as const,
      recommendationReason: '',
    }
  // A description's card shows its formatted copy where it has one (#1995).
  const currentShown = selected.currentFormatted ?? selected.currentValue
  const currentChoice: DirectChoice | null = keepKind
    ? {
        automatic: automaticallySelected(selected, cardProgress),
        context: before
          ? beforeChangeContext(choiceContext(selected, null))
          : choiceContext(selected, null),
        current: true,
        disabled: controller.checking,
        // The column's header names this card, so the card carries no label
        // of its own and starts level with the first proposed value.
        beforeChange: before,
        evidenceName: isLongDescription(selected.destination, currentShown)
          ? `Evidence for ${keptName} description`
          : `Evidence for ${keptName}: ${keptValue}`,
        expanded: expandedChoices.has(`${selected.destination}:current`),
        label: '',
        longDescription: isLongDescription(selected.destination, currentShown),
        note: selected.currentNote ?? null,
        onChoose: () => choose(selected, 'keep_current'),
        pin: pinControl(cardPin(selected, currentCard)),
        pinned: cardPinned(selected, currentCard),
        recording:
          commandSelected(
            selectedProgress?.command ?? null,
            selected.destination,
            'keep_current',
          ) && selectedProgress?.phase === 'recording',
        selected: choiceSelected(selected, cardProgress, 'keep_current'),
        toggle: () => toggleChoiceEvidence(`${selected.destination}:current`),
        value: keptValue,
        formatted: selected.currentFormatted ?? null,
      }
    : null
  const sourcedChoices: (DirectChoice & { id: string })[] =
    selected.decisionActions.includes('accept') && !selected.preservationOnly
      ? selected.proposedValues.map((value, index) => {
          const context = choiceContext(
            selected,
            selected.choiceContexts.filter((item) => item.selection === 'proposed')[index]
              ?.alternativeId ?? null,
          )
          const key = `${selected.destination}:${context?.alternativeId ?? String(index)}`
          const formatted = selected.proposedFormatted?.[index] ?? null
          const shown = formatted ?? displayValue(value.value)
          const card = { ...currentCard, kind: 'proposed', value } as const
          const chosen = choiceSelected(selected, cardProgress, 'accept', value)
          // The owner's recorded accept whose own write has landed ("This
          // decision has been written…"), or that needed no write because
          // the case's latest write already holds its value, is the written
          // value: choosing it again would change nothing, so it sends
          // nothing. Once Resume automatic handling has released its hold
          // (the pin then waits), choosing it again holds the field anew.
          const written =
            chosen &&
            selected.humanDecision !== null &&
            recordedSelected(selected, 'accept', value) &&
            (selected.ownerControl?.withdraw === 'written' || selected.noChangeRequired === true) &&
            selected.pinControl?.pin !== 'change_waiting'
          return {
            id: key,
            automatic: automaticallySelected(selected, cardProgress),
            context,
            current: false,
            disabled: controller.checking,
            // A proposed card is named by its value, never "Alternative N" (#1519).
            evidenceName: isLongDescription(selected.destination, shown)
              ? `Evidence for proposed description ${String(index + 1)}`
              : `Evidence for proposed value: ${valueText(selected.destination, displayValue(value.value))}`,
            expanded: expandedChoices.has(key),
            label: '',
            longDescription: isLongDescription(selected.destination, shown),
            note:
              selected.destination === 'title' &&
              seriesSetAside !== null &&
              typeof value.value === 'string' &&
              titleDropsSeries(value.value, seriesSetAside.name) ? (
                <SeriesSetAsideNote value={seriesSetAside} />
              ) : undefined,
            onChoose: written ? () => undefined : () => choose(selected, 'accept', value),
            pin: pinControl(cardPin(selected, card), value),
            pinned: cardPinned(selected, card),
            recording:
              commandSelected(
                selectedProgress?.command ?? null,
                selected.destination,
                'accept',
                value,
              ) && selectedProgress?.phase === 'recording',
            selected: chosen,
            toggle: () => toggleChoiceEvidence(key),
            value: valueText(selected.destination, displayValue(value.value)),
            formatted,
          }
        })
      : []
  // On the case that wrote its authors, a value Audiobookshelf would store in
  // another order or spelling is not offered (#2884).
  const proposedChoices = sourcedChoices.filter(
    (_, index) => !authorsElseHow(selected, selected.proposedValues[index]?.value),
  )
  const retainedAdviceChoice: (DirectChoice & { id: string })[] =
    selectedAdvice?.selected_advice &&
    selectedAdvice.selected_advice.candidate.candidate_id !== selectedAdvice.candidate?.candidate_id
      ? [
          {
            id: 'advice:retained',
            advice: selectedAdvice,
            automatic: selectedAdvice.selection?.origin === 'automatic_policy',
            retainedAdvice: true,
            context: undefined,
            current: false,
            disabled: true,
            expanded: false,
            label: 'Description adviser · Earlier choice',
            longDescription: isLongDescription(
              'description',
              selectedAdvice.selected_advice.formatted ??
                selectedAdvice.selected_advice.visible_text ??
                selectedAdvice.selected_advice.candidate.output.description,
            ),
            onChoose: () => undefined,
            recording: false,
            selected: Boolean(
              selectedAdvice.selected_advice.current || selectedAdvice.application_outcome,
            ),
            toggle: () => undefined,
            // The card shows what is written: the copy, else the visible
            // text, never the adviser's own markup (#1995).
            value:
              selectedAdvice.selected_advice.visible_text ??
              selectedAdvice.selected_advice.candidate.output.description,
            formatted: selectedAdvice.selected_advice.formatted,
            plainText: selectedAdvice.selected_advice.visible_text !== null,
          },
        ]
      : []
  const adviceCandidate = selectedAdvice?.candidate
  const adviceChoice: (DirectChoice & { id: string })[] =
    selectedAdvice && adviceCandidate
      ? [
          {
            id: 'advice:candidate',
            advice: selectedAdvice,
            automatic:
              (selectedProgress === null || selectedProgress.phase === 'failed') &&
              selectedAdvice.selection?.origin === 'automatic_policy',
            retainedAdvice: selectedAdvice.selection?.candidate_id === adviceCandidate.candidate_id,
            context: undefined,
            current: false,
            disabled:
              !selected.editable ||
              !selectedAdvice.current ||
              !selectedAdvice.readable ||
              controller.recording ||
              controller.checking ||
              selectedAdvice.state === 'requested' ||
              selectedAdvice.state === 'running',
            expanded: false,
            label: 'Description adviser',
            longDescription: isLongDescription(
              'description',
              selectedAdvice.formatted ??
                selectedAdvice.visible_text ??
                adviceCandidate.output.description,
            ),
            onChoose: () => {
              if (!selectedAdvice.current || !selectedAdvice.readable || !selected.editable) return
              choose(
                selected,
                'accept',
                { kind: 'text', value: adviceCandidate.output.description },
                { candidateId: adviceCandidate.candidate_id, binding: selectedAdvice.binding },
              )
            },
            recording:
              selectedProgress?.command.authoredDescription?.candidateId ===
                adviceCandidate.candidate_id && selectedProgress.phase === 'recording',
            selected:
              selectedProgress && selectedProgress.phase !== 'failed'
                ? selectedProgress.command.authoredDescription?.candidateId ===
                  adviceCandidate.candidate_id
                : Boolean(
                    (selectedAdvice.selected_advice?.current === true ||
                      selectedAdvice.application_outcome) &&
                    selectedAdvice.selection?.candidate_id === adviceCandidate.candidate_id,
                  ),
            toggle: () => undefined,
            value: selectedAdvice.visible_text ?? adviceCandidate.output.description,
            formatted: selectedAdvice.formatted,
            plainText: selectedAdvice.visible_text !== null,
          },
        ]
      : []
  const newChoices = [...proposedChoices, ...retainedAdviceChoice, ...adviceChoice]
  const directChoices = choiceRadios(
    [...(currentChoice ? [{ ...currentChoice, id: 'current' }] : []), ...newChoices],
    (choice) => ({ checked: choice.selected || choice.pinned === true, disabled: choice.disabled }),
  )
  const choicesShown = (selectedChoiceMode || selectedCoverInspection) && !controller.reloadRequired
  // Another value to choose: a card not already chosen, or owner entry. The
  // recorded outcome says it may be changed only when one is (#1523).
  const anotherOffered =
    selected.destination === 'cover' ||
    Boolean(
      selected.ownerControl?.entry ??
      selected.ownerControl?.subset ??
      selected.ownerControl?.names ??
      selected.ownerControl?.series,
    ) ||
    directChoices.some((choice) => !choice.selected)
  // A decision Automatic made before the pin is not the field's recorded outcome.
  const outcomeShown = !choicesShown && selectedRecorded && selected === field
  const contextPin = pinControl(valuePin(selected, 'current'))
  const enteredPin =
    selected.humanDecision?.outcome === 'owner_entered'
      ? pinControl(valuePin(selected, 'entered'))
      : undefined
  // An answer the owner typed has its pin with Owner value; anything else
  // recorded without choice cards has it beside the recorded value.
  const outcomePin =
    outcomeShown && selected.humanDecision?.outcome !== 'owner_entered' ? contextPin : undefined
  const pinOnScreen =
    (choicesShown && directChoices.some((choice) => choice.pin?.on)) ||
    (!choicesShown && !outcomeShown && contextPin?.on === true) ||
    outcomePin?.on === true ||
    (!controller.reloadRequired && enteredPin?.on === true)
  const staleNotice =
    ownerNotice?.caseId === selectedReviewCaseId && ownerNotice.destination === selected.destination
      ? ownerNotice.text
      : ''
  const cardNotice = ownerNotice?.choice && choicesShown ? staleNotice : ''
  const controlNotice = cardNotice ? '' : staleNotice

  return (
    <article
      key={selected.destination}
      className={`decision-canvas${controller.recording ? ' is-recording' : ''}${selectedChoiceMode ? '' : ' is-context-only'}`}
    >
      {inspectingCompletion ? (
        <button type="button" className="decision-back" onClick={backToCompletion}>
          Back to completion
        </button>
      ) : null}
      <header>
        <div>
          {selectedActionable && returningExplanation ? (
            <div className="decision-question-row">
              {/* Takes focus when a retry below it leaves nothing in its place. */}
              <h3 className="decision-question" tabIndex={-1}>
                {selectedChoiceMode
                  ? decisionQuestion(selected.destination)
                  : destinationLabel(selected.destination)}
              </h3>
              <AskedAgainDisclosure
                key={JSON.stringify([
                  selectedReviewCaseId,
                  selected.destination,
                  selected.offerDigest,
                  selected.askedAgain,
                ])}
                explanation={returningExplanation}
                next={
                  selected.destination === 'cover'
                    ? 'Check the cover pictures below. Only available choices can be selected.'
                    : askedAgainNextAction(
                        selected.destination,
                        Boolean(
                          choicesShown &&
                          keepKind === 'keep' &&
                          currentChoice &&
                          !currentChoice.disabled &&
                          selected.decisionActions.includes('keep_current'),
                        ),
                        choicesShown &&
                          newChoices.some((choice) => !choice.disabled && !choice.selected),
                        selectedOwnerEntry,
                      )
                }
              />
            </div>
          ) : (
            <h3 className="decision-question" tabIndex={-1}>
              {selectedActionable && selectedChoiceMode
                ? decisionQuestion(selected.destination)
                : destinationLabel(selected.destination)}
            </h3>
          )}
          {selectedActionable ? (
            // One line under the question: this field's own reason (#1519),
            // and why a field this case wrote has no way back (#1523, #1424).
            <p
              className={selected.automaticWithheldReason ? 'automatic-withheld-reason' : undefined}
            >
              {askedAgainPictureShown ? (
                // One line tall, so the cover cards stay where they are (#2154).
                <img
                  className="asked-again-picture"
                  src={askedAgainPictureShown.url}
                  alt={askedAgainPictureShown.alt}
                  onError={() => setFailedPicture(askedAgainPictureShown.url)}
                />
              ) : null}
              <span
                className={
                  returningExplanation && selected.destination !== 'cover'
                    ? 'asked-again-short-reason'
                    : undefined
                }
              >
                {questionReason(selected, mediaKind)}
              </span>
              {wayBackSentence ? ` ${wayBackSentence}` : ''}
            </p>
          ) : selectedRevisitable ? (
            // A pin in force is said once, at the foot of the field.
            <p>
              {selected.pin?.state === 'in_force'
                ? ''
                : selected.humanDecision === null && selected.manualHold
                  ? 'Your earlier choice still holds this field. '
                  : 'The recorded outcome is marked below. '}
              {wayBackSentence ?? ''}
              {wayBackSentence && anotherOffered ? ' ' : ''}
              {anotherOffered ? 'You can choose another value.' : ''}
            </p>
          ) : selectedOptional ? (
            <p>{fieldReason(selected)}</p>
          ) : null}
          {selected.automaticWithheldReason && !selectedActionable ? (
            <p className="automatic-withheld-reason">{selected.automaticWithheldReason}</p>
          ) : null}
        </div>
      </header>
      {choicesShown ? (
        selected.destination === 'cover' ? (
          <LibraryCoverChoices
            reviewCaseId={selectedReviewCaseId}
            mediaKind={mediaKind}
            field={selected}
            disabled={(!selectedChoiceMode && !selectedCoverPreparation) || controller.checking}
            expandedEvidence={expandedChoices}
            progress={selectedProgress}
            choose={(outcome, value) => choose(selected, outcome, value)}
            revealEvidence={toggleChoiceEvidence}
            prepareFailure={coverPrepareFailure}
          />
        ) : (
          <section
            className="direct-choice protected-choice"
            // The radio group inside is named by the question.
            aria-label={
              selectedActionable
                ? undefined
                : selectedOptional
                  ? `${destinationLabel(selected.destination)} choices`
                  : `${destinationLabel(selected.destination)} recorded choices`
            }
          >
            {selectedRevisitable ? (
              <>
                {combinedAutomaticTags(selected, mediaKind) ||
                selectedAutomaticLanguageForm(selected) ||
                selectedAutomaticYear(selected) ||
                automaticGenresOnNoCard(selected) ? (
                  <RecordedOutcome
                    field={selected}
                    mediaKind={mediaKind}
                    expanded={expandedChoices.has(`${selected.destination}:recorded`)}
                    toggle={() => toggleChoiceEvidence(`${selected.destination}:recorded`)}
                  />
                ) : null}
                <ProviderConsensusAutomaticStatement field={selected} />
                <DescriptionAutomaticStatement field={selected} />
                <SeriesAutomaticStatement field={selected} />
                <NarratorsAutomaticStatement field={selected} />
                <AsinAutomaticStatement field={selected} />
                <VerifiedManifestationIsbnAutomaticStatement field={selected} />
              </>
            ) : null}
            <div
              className={`direct-choice-grid${selected.preservationOnly ? ' preservation-only' : ''}`}
              role="radiogroup"
              aria-label={decisionQuestion(selected.destination)}
              onKeyDown={moveChoiceFocus}
            >
              {currentChoice ? (
                <div className="current-choice-list">
                  <header>
                    <strong>{before ? 'Before your change' : 'Keep current value'}</strong>
                  </header>
                  {directChoices
                    .filter((choice) => choice.current)
                    .map(({ id, ...choice }) => (
                      <MetadataChoice key={id} {...choice} />
                    ))}
                </div>
              ) : null}
              {proposedChoices.length > 0 ||
              selectedAdvice?.candidate ||
              selectedAdvice?.selected_advice ? (
                <div
                  className={`proposed-choice-list${proposedChoices.length + (selectedAdvice?.candidate ? 1 : 0) === 1 ? ' has-one-choice' : ''}`}
                >
                  <header>
                    <strong>Choose a new value</strong>
                    <small aria-live="polite" className={teachingLine ? 'is-active' : ''}>
                      {teachingLine}
                    </small>
                  </header>
                  {directChoices
                    .filter((choice) => !choice.current)
                    .map(({ id, ...choice }) => (
                      <MetadataChoice key={id} {...choice} />
                    ))}
                </div>
              ) : null}
            </div>
            {/* A choice carried to a case no advice ran on has no adviser
                status to show, and nothing to retry (#2172). */}
            {selectedAdvice?.attempt_id ? (
              <DescriptionAdvicePreparation
                key={selectedReviewCaseId}
                advice={selectedAdvice}
                reviewCaseId={selectedReviewCaseId}
                disabled={controller.recording || controller.reloadRequired || controller.checking}
              />
            ) : null}
          </section>
        )
      ) : outcomeShown ? (
        <RecordedOutcome
          field={selected}
          mediaKind={mediaKind}
          expanded={expandedChoices.has(`${selected.destination}:recorded`)}
          toggle={() => toggleChoiceEvidence(`${selected.destination}:recorded`)}
          pin={outcomePin ?? undefined}
        />
      ) : (
        <SettledFieldContext
          field={selected}
          actionable={selectedActionable}
          ownerEntry={selectedOwnerEntry}
          expanded={expandedChoices.has(`${selected.destination}:context`)}
          toggle={() => toggleChoiceEvidence(`${selected.destination}:context`)}
          pin={contextPin}
        />
      )}
      {/* What went wrong with a choice is said right under the choices, where
          the owner pressed, never at the foot below the source values. */}
      {choiceStatus.offerChanged ? (
        <p className="choice-status" role="status">
          {choiceStatus.text}
        </p>
      ) : null}
      {cardNotice ? (
        <p className="decision-failure" role="status">
          {cardNotice}
        </p>
      ) : null}
      {choiceFailure ? recovery : null}
      {choiceFailure ? (
        <p ref={failureLine} tabIndex={-1} className="decision-failure" role="alert">
          {choiceStatus.text}
        </p>
      ) : null}
      {choiceFailure ? reload : null}
      {selected.ownerControl && !controller.reloadRequired ? (
        <OwnerControls
          key={ownerKey}
          ownerKey={ownerKey}
          field={selected}
          disabled={controller.recording || controller.reloadRequired || controller.checking}
          progress={selectedProgress}
          status={
            controlNotice || (ownerStatusShown ? controller.statusFor(selected.destination) : '')
          }
          failed={controller.failed}
          submit={(outcome, value) => {
            const key = choose(selected, outcome, value)
            setOwnerCommand(ownerKey)
            return key
          }}
          pin={enteredPin}
        />
      ) : null}
      {selected.manualHold ? (
        <AutomaticHandlingPanel
          handling={automaticHandling}
          reviewCaseId={selectedReviewCaseId}
          selected={selected}
        />
      ) : selected.resumeFailed ? (
        <ResumeFailedLine />
      ) : null}
      {selected.pinControl ? (
        <FieldPinFoot
          field={selected}
          reviewCaseId={selectedReviewCaseId}
          pinOnScreen={pinOnScreen}
          pressed={pinStatusShown}
          status={
            pinStatusShown
              ? controller.statusFor(selected.destination) ||
                (controller.messageFor(selected.destination) ?? '')
              : selected.ownerControl
                ? ''
                : controlNotice
          }
          alert={
            pinStatusShown &&
            (controller.alertFor(selected.destination) || controller.reloadRequired)
          }
          busy={pinBusy}
          onUnpin={() => pinControl({ on: true, press: { kind: 'unpin' } })?.onPress()}
        />
      ) : null}
      {comparisonNotices(selected).length ? (
        <aside className="comparison-notice" aria-label="Notice">
          {comparisonNotices(selected).map((notice) => (
            <p key={notice}>{`${noticeText(selected, notice, mediaKind) ?? ''}.`}</p>
          ))}
        </aside>
      ) : null}
      <RecordedFieldObservations
        key={selectedReviewCaseId}
        reviewCaseId={selectedReviewCaseId}
        field={selected}
      />
      {/* A pin's or an entered value's own line says what failed at its
          control, so its retry and reload stay at the foot, after it. */}
      {choiceFailure ? null : recovery}
      {choiceStatus.text && !choiceStatus.offerChanged && !choiceFailure ? (
        <p role="status">{choiceStatus.text}</p>
      ) : null}
      {choiceFailure ? null : reload}
      {selectedChoiceMode && effect ? (
        <aside className="field-apply-context" aria-label="Writing to your library">
          <span className="activity-state-mark" aria-hidden="true"></span>
          <span>
            <small>Writing to your library</small>
            <strong>{effect.state}</strong>
            {effect.detail ? <em>{effect.detail}</em> : null}
          </span>
        </aside>
      ) : null}
    </article>
  )
}
