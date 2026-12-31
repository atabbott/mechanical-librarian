// The selected work's field rail: one tab per field saying where it stands, and
// the control that shows the empty fields left out of it. Moved out of the
// Library route under the route-size rule (#1903).
import { reducedMotion, useReducedMotion } from '../motion'
import { useEffect, useRef, useState } from 'react'
import { useWorkDrafts } from '../sessionDraft'
import type { RefObject } from 'react'

import { authoredOwnerRecorded } from '../fieldDecision'
import type { ReviewField } from '../fieldDecision'
import { optionalChoice } from '../fieldDecisionMode'
import { destinationLabel, destinationPhrase } from '../labels'
import { ownerAnswered } from '../linkPending'
import { actionable } from '../reviewDecisionController'

// A recording's settled fill stays choosable without asking for review (#1249).
// A field tab says where its field stands in words, never a glyph: an
// undecided optional field and a decided one both drew a check (#1290).
const decidedStatus = (field: ReviewField) =>
  actionable(field)
    ? (['needs', 'Needs you'] as const)
    : field.pin?.state === 'in_force'
      ? (['pinned', 'Pinned'] as const)
      : field.humanDecision ||
          authoredOwnerRecorded(field) ||
          field.manualHold ||
          field.classificationCause === 'held_in_preview'
        ? (['decided', 'Decided'] as const)
        : field.classification === 'automatic_recorded' || field.automaticDecision
          ? (['automatic', 'Automatic'] as const)
          : optionalChoice(field)
            ? (['optional', 'Optional'] as const)
            : (['unchanged', 'No change'] as const)

// While a book link is unread, every field the owner has not answered says what
// its options are doing (#2219).
const fieldStatus = (field: ReviewField, pending: string | null) =>
  pending !== null && !ownerAnswered(field) ? (['pending', pending] as const) : decidedStatus(field)

const centreFieldRail = (rail: HTMLElement, button: HTMLButtonElement) => {
  // This is a horizontal rail adjustment, not a request to reposition the
  // document. `scrollIntoView` can pull the selected work back to the top
  // when the owner records a middle field.
  const railBounds = rail.getBoundingClientRect()
  const buttonBounds = button.getBoundingClientRect()
  const left = Math.max(
    0,
    rail.scrollLeft +
      buttonBounds.left -
      railBounds.left -
      (rail.clientWidth - buttonBounds.width) / 2,
  )
  if (typeof rail.scrollTo === 'function')
    rail.scrollTo({ left, behavior: reducedMotion() ? 'auto' : 'smooth' })
}

export function FieldFilmstrip({
  receipt = null,
  title,
  fields,
  omittedCount,
  pendingStatus,
  selectedDestination,
  reviewCaseId,
  advanceFocusRef,
  revealFocusDestination,
  clearRevealFocus,
  onSelectField,
  onShowMore,
}: {
  receipt?: { key: string; field: ReviewField['destination'] } | null
  /** The selected work's title. */
  title: string
  /** The fields the rail shows, in its order. */
  fields: readonly ReviewField[]
  /** How many empty fields are left out of the rail. */
  omittedCount: number
  /** What a field the owner has not answered says while no preparation has read the book link. */
  pendingStatus: string | null
  selectedDestination: string | undefined
  reviewCaseId: string
  advanceFocusRef: RefObject<boolean>
  /** The field whose tab takes focus once it renders, after Show more. */
  revealFocusDestination: string | null
  clearRevealFocus: () => void
  onSelectField: (destination: string) => void
  onShowMore: () => void
}) {
  const reduced = useReducedMotion()
  // A receipt moves in once; coming back to its place later is not news.
  const [settledReceipt, setSettledReceipt] = useState<string>()
  const shownReceipt = receipt && receipt.field !== selectedDestination ? receipt.key : undefined
  useEffect(() => {
    if (shownReceipt === undefined) return
    return () => setSettledReceipt(shownReceipt)
  }, [shownReceipt])
  const drafts = useWorkDrafts(reviewCaseId)
  const otherDrafts = fields.filter(
    ({ destination }) => destination !== selectedDestination && drafts.includes(destination),
  )
  const activeFieldButton = useRef<HTMLButtonElement>(null)
  const fieldRail = useRef<HTMLElement>(null)
  useEffect(() => {
    const rail = fieldRail.current
    const active = activeFieldButton.current
    if (!rail || !active) return
    centreFieldRail(rail, active)
    if (!advanceFocusRef.current) return
    advanceFocusRef.current = false
    // The next field's choices take focus at their one Tab stop (#1290).
    const action =
      document.querySelector<HTMLButtonElement>('.decision-canvas [role="radio"][tabindex="0"]') ??
      document.querySelector<HTMLButtonElement>('.decision-canvas button:not(:disabled)')
    action?.focus({ preventScroll: true })
    if (!action) return
    const bounds = action.getBoundingClientRect()
    const masthead = document.querySelector<HTMLElement>('.masthead')
    const visibleTop = Math.max(0, masthead?.getBoundingClientRect().bottom ?? 0) + 8
    const reveal =
      bounds.top < visibleTop
        ? bounds.top - visibleTop
        : Math.max(0, bounds.bottom - window.innerHeight)
    if (reveal) window.scrollBy({ top: reveal })
    // A case that replaces this one in place can have other tabs (#2219).
  }, [advanceFocusRef, selectedDestination, reviewCaseId, reduced])
  return (
    <section className="field-map" aria-label={`Fields in ${title}`}>
      <nav
        ref={fieldRail}
        className="field-filmstrip"
        aria-label="Review fields"
        onFocus={(event) => {
          // A tab that takes focus partly outside the strip is scrolled fully in,
          // which the browser leaves undone when some of it already shows, so
          // neither its name nor its focus ring is cut at the strip's edge.
          const rail = event.currentTarget
          const tab = event.target
          if (tab === rail) return
          const strip = rail.getBoundingClientRect()
          const box = tab.getBoundingClientRect()
          const by =
            box.left < strip.left
              ? box.left - strip.left
              : box.right > strip.right
                ? Math.min(box.right - strip.right, box.left - strip.left)
                : 0
          if (by) rail.scrollLeft += by
        }}
      >
        {fields.map((field) => {
          const [kind, status] = fieldStatus(field, pendingStatus)
          return (
            <button
              key={field.destination}
              ref={
                revealFocusDestination === field.destination
                  ? (button) => {
                      if (button) {
                        clearRevealFocus()
                        button.focus()
                        const rail = fieldRail.current
                        if (rail) centreFieldRail(rail, button)
                      }
                    }
                  : selectedDestination === field.destination
                    ? activeFieldButton
                    : undefined
              }
              aria-describedby={drafts.includes(field.destination) ? 'unsaved-draft' : undefined}
              aria-current={selectedDestination === field.destination}
              className={!actionable(field) ? 'is-recorded' : undefined}
              onClick={() => onSelectField(field.destination)}
            >
              <strong>{destinationLabel(field.destination)}</strong>{' '}
              <span className={`field-status is-${kind}`}>{status}</span>
            </button>
          )
        })}
        {omittedCount ? (
          <button type="button" className="field-more" onClick={onShowMore}>
            {`Show ${String(omittedCount)} more field${omittedCount === 1 ? '' : 's'}`}
          </button>
        ) : null}
      </nav>
      <p className="field-receipt" role="status">
        {/* The open field already says its choice was recorded. */}
        {receipt && shownReceipt ? (
          <span
            key={receipt.key}
            className={settledReceipt === receipt.key ? 'is-settled' : undefined}
          >
            {destinationLabel(receipt.field)} recorded.
          </span>
        ) : null}
      </p>
      {otherDrafts.length > 0 ? (
        <div className="field-drafts">
          {otherDrafts.map(({ destination }) => (
            <button key={destination} type="button" onClick={() => onSelectField(destination)}>
              Resume {destinationPhrase(destination)} draft
            </button>
          ))}
        </div>
      ) : null}
    </section>
  )
}
