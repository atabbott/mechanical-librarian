// The write-permission check in Activity's consent review: what the latest
// check found, the control that starts the next one, and the write plan's lead
// and files (#1336). Moved out of the Activity route under the route-size rule
// (#1742); the page keeps the check's query, the draft and the consent
// command.
import type { UseQueryResult } from '@tanstack/react-query'
import type { RefObject } from 'react'

import { BuildMismatchError } from '../api/http'
import type { ActivityPermissionReadinessView } from '../api/http'
import { StaleBuildRead } from '../components/StaleBuildRead'

import { ActivityWritePlan } from './ActivityWritePlan'

// A permission draft is the readiness check and the ticked libraries, kept
// against the consent basis it was checked on (#1279).
export interface PermissionCheck extends ActivityPermissionReadinessView {
  readonly policyId: string
  readonly basis: string
}
export const basisChangedCopy = 'Your library settings changed. Check write permissions again.'
export const readinessUnavailableCopy =
  'The check before giving permission did not run, so none was given. Try again.'

export const ActivityPermissionCheck = ({
  discarded,
  requested,
  permissions,
  permission,
  checking,
  basisStale,
  checkButton,
  check,
}: {
  /** Whether the last draft was discarded because its consent basis changed. */
  discarded: boolean
  /** Whether a check has been requested since the review opened or the library changed. */
  requested: boolean
  permissions: UseQueryResult<PermissionCheck>
  /** The current request's check, while it holds. */
  permission: PermissionCheck | undefined
  checking: boolean
  /** Confirm's re-read of the consent basis met a newer build. */
  basisStale: boolean
  /** The check button, or Reload once the tab is on an earlier build. */
  checkButton: RefObject<HTMLButtonElement | null>
  check: () => void
}) => {
  // Another check cannot succeed on an earlier build: only a reload can.
  const staleLead = basisStale
    ? 'The check was not run again, so no permission was given.'
    : permissions.error instanceof BuildMismatchError
      ? 'The permission check was not loaded.'
      : null
  return (
    <>
      <div className="activity-permission-check">
        <p role="status">
          {staleLead !== null
            ? ''
            : discarded
              ? basisChangedCopy
              : !requested
                ? ''
                : permissions.isFetching
                  ? 'Checking the backup and write permissions…'
                  : permissions.isError
                    ? readinessUnavailableCopy
                    : permission?.backup_ready === null
                      ? 'The backup check did not finish. Check again before turning writes on.'
                      : permission?.backup_ready === false
                        ? 'The backup check did not pass. Check again before turning writes on.'
                        : 'Backup checked.'}
        </p>
        {staleLead !== null ? (
          <StaleBuildRead lead={staleLead} ref={checkButton} />
        ) : (
          // Busy, not disabled: a disabled button would drop a keyboard owner's focus to <body>.
          <button
            ref={checkButton}
            type="button"
            onClick={checking ? undefined : check}
            aria-disabled={checking || undefined}
          >
            {!requested ? 'Check write permissions' : 'Check again'}
          </button>
        )}
      </div>
      {permission ? <ActivityWritePlan plan={permission.plan} /> : null}
    </>
  )
}
