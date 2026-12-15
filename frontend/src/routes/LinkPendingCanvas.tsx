// The decision canvas's place while no preparation has read the work's current
// book link (#2219): the field's name, its value or the owner's answer, and one
// line where its new values will be. Nothing here chooses, pins or records.
import { authoredOwnerRecorded, valueText } from '../fieldDecision'
import type { ReviewField } from '../fieldDecision'
import { destinationLabel } from '../labels'
import { ownerAnswered } from '../linkPending'
import type { LinkPendingState } from '../linkPending'
import type { useReviewDecisionController } from '../reviewDecisionController'
import { RecordedAnswer, WholeValue } from './FieldDecisionOutcome'

export function LinkPendingCanvas({
  field,
  state,
  line,
  controller,
  linkNotice,
}: {
  /** The field on screen; none when the case has no field to show. */
  field: ReviewField | undefined
  state: LinkPendingState
  line: string
  controller: Pick<
    ReturnType<typeof useReviewDecisionController>,
    'alertFor' | 'messageFor' | 'statusFor'
  >
  /** What the controller says of a choice refused because the link changed. */
  linkNotice: string
}) {
  // A choice sent as the link changed says it was not recorded; whatever an
  // earlier choice said asks for controls this field no longer shows.
  const said =
    field && controller.alertFor(field.destination) ? controller.statusFor(field.destination) : ''
  const refusal =
    (field && controller.messageFor(field.destination)) ?? (said === linkNotice ? said : '')
  const answered = field !== undefined && ownerAnswered(field)
  // A pin with no decision beside it keeps the current value.
  const recorded = answered && (field.humanDecision !== null || authoredOwnerRecorded(field))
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
        {field ? (
          <section
            className={recorded ? 'recorded-outcome' : undefined}
            aria-label={`${destinationLabel(field.destination)} ${recorded ? 'recorded outcome' : 'current value'}`}
          >
            {recorded ? (
              <RecordedAnswer field={field} valueId="link-pending-value" pinned whole />
            ) : (
              <>
                <header>
                  <strong>{answered ? 'Current value · Pinned' : 'Current value'}</strong>
                </header>
                <div className="link-pending-value">
                  <WholeValue
                    destination={field.destination}
                    value={
                      field.currentFormatted ?? valueText(field.destination, field.currentValue)
                    }
                  />
                </div>
              </>
            )}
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
            <span>{line}</span>
          </p>
        </section>
      </div>
    </article>
  )
}
