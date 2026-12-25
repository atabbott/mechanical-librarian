// What an open work says while no preparation has read its current book link,
// or its withdrawal (#2219). Its old options are refused until one has, so the
// page shows none: each undecided field says it is finding options instead.
import type { CaseDetailView, PreparationView } from './api/http'
import { authoredOwnerRecorded } from './fieldDecision'
import type { ReviewField } from './fieldDecision'
import { linkName, sourceName, unusedLinkLine } from './findThisBook'
import { actionable } from './reviewDecisionController'

export type LinkPending = NonNullable<CaseDetailView['linkPending']>
export type LinkPendingState = 'finding' | 'paused' | 'failed'

/** A preparation that ended without reading the link says so, even while paused. */
export const linkPendingState = (
  pending: LinkPending,
  preparation: PreparationView | undefined,
): LinkPendingState =>
  pending.recovery !== null
    ? 'failed'
    : // The masthead's own words for these are paused and stopped.
      preparation?.paused ||
        preparation?.recovery_required ||
        preparation?.presentation?.state === 'blocked'
      ? 'paused'
      : 'finding'

/** Whether the field's answer is the owner's, so it stays. What Automatic chose
    came from the old link's sources, so it goes with the options. */
export const ownerAnswered = (field: ReviewField) =>
  !actionable(field) &&
  (field.humanDecision !== null || authoredOwnerRecorded(field) || field.pin?.state === 'in_force')

/** The tab of a field the owner has not answered. */
export const linkPendingStatus = {
  finding: 'Finding options',
  paused: 'Paused',
  failed: 'No options yet',
} as const satisfies Record<LinkPendingState, string>

/** The one waiting line. A failure's next step is the case's own, so a work the
    list does not hold has it too. */
export const linkPendingLine = (
  { link, recovery }: LinkPending,
  state: LinkPendingState,
  checkGivenUp: boolean,
  givenUpRetry: string | null,
) => {
  if (recovery !== null) {
    const failure = { checkGivenUp, recovery }
    return link
      ? unusedLinkLine(failure, givenUpRetry)
      : unusedLinkLine(failure, givenUpRetry, 'there are no new options yet')
  }
  if (state === 'paused') return 'Options will appear when preparation resumes.'
  if (!link) return 'Link withdrawn. Finding options again…'
  // The linked book's name is isolated, so a direction mark in it stays inside.
  return (
    <>
      Finding options for <bdi>{linkName(link)}</bdi>
      {link.provider === null ? null : ` from ${sourceName(link.provider)}`}…
    </>
  )
}
