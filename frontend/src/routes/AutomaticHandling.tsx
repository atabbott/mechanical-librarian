// The panel that offers to resume automatic handling for one held field, and
// its result and failed-checks lines. Moved out of the Library route, with its
// state in automaticHandling.ts, under the route-size rule (AGENTS.md: split a
// frontend route file over about 1,500 lines when a unit already changes it),
// as #1755 grew this unit.
import { sessionRefreshedCopy } from '../api/http'
import type { useAutomaticHandling } from '../automaticHandling'
import type { ReviewField } from '../fieldDecision'

// Outside the Resume offer (for example in Preview) a failed Resume has no
// control to ask again, so the field only says so (C2b-21).
export const resumeFailedOutsideOffer =
  'Resume automatic handling did not finish. The new check ended with failures.'

export const ResumeFailedLine = () => <p role="status">{resumeFailedOutsideOffer}</p>

export const AutomaticHandlingPanel = ({
  handling,
  reviewCaseId,
  selected,
}: {
  handling: ReturnType<typeof useAutomaticHandling>
  reviewCaseId: string
  selected: ReviewField
}) => {
  const {
    automaticCompletedForSelected,
    automaticPanelVisible,
    automaticReload,
    // Another field's or work's request leaves this one's controls alone.
    automaticRequesting: requesting,
    automaticReturnFailed,
    automaticShown,
    automaticTrigger,
    closeAutomaticPanel,
    keepManualHandling,
    returnAutomatic,
    selectedAutomaticKey,
    setAutomaticPanel,
  } = handling
  return (
    <section
      className="automatic-handling-panel"
      aria-label="Automatic handling"
      onKeyDown={(event) => {
        if (event.key === 'Escape' && !requesting) {
          event.preventDefault()
          closeAutomaticPanel()
        }
      }}
    >
      {automaticPanelVisible ? (
        <>
          <h4>Automatic handling is paused for this field</h4>
          <p>
            Your value stays until a new check finishes. Then Automatic can change this field again.
          </p>
          {automaticShown === 'success' ? (
            <p className="automatic-handling-result is-success" role="status">
              New check requested.
            </p>
          ) : automaticShown === 'error' ? (
            <p className="automatic-handling-result is-error" role="alert">
              The new check could not be requested. Choose Resume after a new check to try again.
            </p>
          ) : automaticShown === 'uncertain' ? (
            // A warning, not an error: requesting again does no harm (#1755).
            <p className="automatic-handling-result is-uncertain" role="status">
              {automaticReload === 'not-requested'
                ? 'No answer came back. This work does not show a new check as requested. Request it again.'
                : 'No answer came back. Reloading this work to check…'}
            </p>
          ) : automaticShown === 'refreshed' ? (
            <p className="automatic-handling-result is-refreshed" role="alert">
              {sessionRefreshedCopy}
            </p>
          ) : automaticReturnFailed ? (
            // A reread can show the failure while the panel is
            // open, so it names the button shown here.
            <p className="automatic-handling-result is-error" role="status">
              The new check ended with failures. Choose Resume after a new check to request it
              again.
            </p>
          ) : null}
          <div className="automatic-handling-actions">
            <button
              ref={keepManualHandling}
              type="button"
              disabled={requesting}
              onClick={closeAutomaticPanel}
            >
              Keep manual handling
            </button>
            <button
              type="button"
              disabled={requesting || automaticCompletedForSelected}
              onClick={() => {
                if (!selectedAutomaticKey) return
                returnAutomatic.mutate({
                  caseId: reviewCaseId,
                  destination: selected.destination,
                  key: selectedAutomaticKey,
                })
              }}
            >
              {requesting ? 'Requesting a new check…' : 'Resume after a new check'}
            </button>
          </div>
        </>
      ) : (
        <>
          {/* Once chosen, the button says so, and the line would ask again (#2610). */}
          {selected.humanDecision === null && !automaticCompletedForSelected ? (
            <p>Automatic stays off for this field until you choose Resume automatic handling.</p>
          ) : null}
          {automaticReturnFailed ? (
            // The earlier-decision line already names the
            // button, so the step is said once.
            <p className="automatic-handling-result is-error">
              {selected.humanDecision === null
                ? 'The new check ended with failures.'
                : 'The new check ended with failures. Choose Resume automatic handling to request it again.'}
            </p>
          ) : null}
          <button
            ref={automaticTrigger}
            type="button"
            aria-disabled={automaticCompletedForSelected}
            onClick={
              automaticCompletedForSelected
                ? undefined
                : () => setAutomaticPanel(selectedAutomaticKey)
            }
          >
            {automaticCompletedForSelected ? 'New check requested' : 'Resume automatic handling'}
          </button>
        </>
      )}
    </section>
  )
}
