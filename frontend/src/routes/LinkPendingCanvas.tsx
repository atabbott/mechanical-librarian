// The decision canvas's place while no preparation has read the work's current
// book link (#2219): the field's name, its value or the owner's answer, and one
// line where its new values will be. Nothing here chooses, pins or records.
import { Isolates } from '../components/Isolates'
import { FormattedDescription } from '../descriptionFormatting'
import { authoredOwnerRecorded, recordedAnswer, valueText } from '../fieldDecision'
import type { ReviewField } from '../fieldDecision'
import { destinationLabel } from '../labels'
import { ownerAnswered } from '../linkPending'
import type { LinkPendingState } from '../linkPending'
import { unusedLinkNotice } from '../reviewDecisionController'
import type { useReviewDecisionController } from '../reviewDecisionController'

export function LinkPendingCanvas({
  field,
  state,
  line,
  controller,
}: {
  /** The field on screen; none when the case has no field to show. */
  field: ReviewField | undefined
  state: LinkPendingState
  line: string
  controller: Pick<
    ReturnType<typeof useReviewDecisionController>,
    'alertFor' | 'messageFor' | 'statusFor'
  >
}) {
  // A choice sent as the link changed says it was not recorded, for the reason
  // known as it was refused; whatever an earlier choice said asks for controls
  // this field no longer shows.
  const said =
    field && controller.alertFor(field.destination) ? controller.statusFor(field.destination) : ''
  const refusal =
    (field && controller.messageFor(field.destination)) ??
    (said.startsWith(unusedLinkNotice('')) ? said : '')
  const answered = field !== undefined && ownerAnswered(field)
  // A pin with no decision beside it keeps the current value.
  const recorded = answered && (field.humanDecision !== null || authoredOwnerRecorded(field))
  const shown = field && {
    ...(recorded
      ? recordedAnswer(field, true)
      : {
          label: answered ? 'Current value · Pinned' : 'Current value',
          value: field.currentFormatted ?? valueText(field.destination, field.currentValue),
        }),
    region: `${destinationLabel(field.destination)} ${recorded ? 'recorded outcome' : 'current value'}`,
  }
  return (
    <article className="decision-canvas link-pending">
      {field ? (
        <header>
          <div>
            <h3 className="decision-question" tabIndex={-1}>
              {destinationLabel(field.destination)}
            </h3>
          </div>
        </header>
      ) : null}
      {refusal ? (
        <p className="decision-failure" role="alert">
          {refusal}
        </p>
      ) : null}
      <div className="link-pending-columns">
        {shown ? (
          <section aria-label={shown.region}>
            <header>
              <strong>{shown.label}</strong>
            </header>
            <div>
              {field.destination === 'description' ? (
                <FormattedDescription value={shown.value}>{shown.value}</FormattedDescription>
              ) : (
                <bdi>{shown.value}</bdi>
              )}
            </div>
          </section>
        ) : null}
        <section aria-label="New values">
          <header>
            <strong>New values</strong>
          </header>
          {/* One line for the whole work: it stays mounted as the owner moves
              between fields, so it is announced when it changes, not on each. */}
          <p className={`live-state link-pending-line is-${state}`} role="status">
            <i aria-hidden="true" />
            <span>
              <Isolates text={line} />
            </span>
          </p>
        </section>
      </div>
    </article>
  )
}
