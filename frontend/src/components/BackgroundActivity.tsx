import { useMotionPresence } from '../motion'
import type { QueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'

import type {
  PreparationActionPath,
  PreparationView,
  ProviderThrottlingView,
  ReviewHttp,
} from '../api/http'
import { formatWhen } from '../dates'
import { scanStateLabels } from '../labels'
import { useLibraryName } from '../libraryNames'
import { usePreparationAction } from '../preparationAction'
import {
  entryKey,
  fileManagedRetry,
  mastheadState,
  needsYou,
  nextNoticeAt,
  providerLabels,
  remedyLabel,
  retryOutcome,
  retryRecovered,
  runScanIds,
  throttleLine,
  timerDelay,
  useProviderRetry,
} from '../providerThrottling'
import { IconButton, StatusIcon } from './MastheadIcons'
import { SettingsPathText } from './SettingsPathText'

type DiscoveryFailure = NonNullable<PreparationView['libraries'][number]['discovery_failure']>
const notRecorded =
  'Mechanical Librarian could not record this library’s works. Scan now to try again.'
// Why a library's discovery stopped (#2013), said under its name in place of
// its state. Item failures never set it, so their library keeps its state line.
const discoveryFailureLines = {
  library_unavailable:
    'Audiobookshelf no longer has this library. Check it in Settings → Libraries.',
  library_too_large:
    'This library would take the catalogue past 10,000 works. Remove a library in Settings → Libraries.',
  response_too_large:
    'An answer from Audiobookshelf was over the Audiobookshelf response limit. Raise it in Settings → Background work, or check this library in Audiobookshelf, then scan it again.',
  response_unreadable:
    'Mechanical Librarian could not read this library’s list of works from Audiobookshelf. Scan now to try again.',
  catalogue_unavailable: notRecorded,
  persistence: notRecorded,
  unknown: notRecorded,
} satisfies Record<DiscoveryFailure, string>

// When preparation scans a library that ended with failures again by itself
// (#2198). Said only while a time is set.
const scanWhen = (next: number, now: Date) =>
  next * 1000 <= now.getTime()
    ? 'Automatic scan due now.'
    : `Next automatic scan ${formatWhen(next, now)}.`

/**
 * The "Source lookups" part of the popover: every waiting library and source,
 * those that need the owner first, with Retry now and what it did.
 */
const SourceLookups = ({
  throttling,
  retry,
  name,
  now,
  onNavigate,
}: {
  throttling: ProviderThrottlingView | null
  retry: ReturnType<typeof useProviderRetry>
  name: (library: string) => string
  now: number
  onNavigate: () => void
}) => {
  const entries = throttling?.entries ?? []
  const retryable = entries.some((entry) => entry.deferred > 0)
  const refusal = retry.press?.origin === 'popover' ? retry.press.refusal : ''
  const command = useRef<HTMLButtonElement>(null)
  const outcomeLine = useRef<HTMLParagraphElement>(null)
  const commandFocused = useRef(false)
  // Retry now leaves when every pressed lookup got an answer; if it held
  // focus, the outcome line takes it, so the popover keeps focus and its keys.
  useLayoutEffect(() => {
    if (!commandFocused.current || command.current) return
    commandFocused.current = false
    const active = document.activeElement
    if (active && active !== document.body) return
    outcomeLine.current?.focus({ preventScroll: true })
  })
  if (!throttling || (!entries.length && !retry.status && !refusal)) return null
  const ordered = [
    ...entries.filter((entry) => needsYou(entry, now)),
    ...entries.filter((entry) => !needsYou(entry, now)),
  ]
  const live = retry.press === null || retry.press.origin === 'popover'
  return (
    <section className="source-lookups" aria-labelledby="source-lookups-heading">
      <h3 id="source-lookups-heading" tabIndex={-1}>
        Source lookups
      </h3>
      {ordered.length ? (
        <ul>
          {ordered.map((entry) => (
            <li key={entryKey(entry)} className={needsYou(entry, now) ? 'needs-you' : undefined}>
              <strong>
                {providerLabels[entry.adapter]} · {name(entry.library)}
              </strong>
              <span>{throttleLine(entry, new Date(now))}</span>
              {entry.remedy ? (
                <Link to="/settings" search={{ group: 'providers' }} onClick={onNavigate}>
                  {remedyLabel(entry.remedy)}
                </Link>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
      {/* Nothing waiting leaves nothing for Retry now to retry. */}
      {retryable && throttling.retry === 'available' ? (
        <button
          ref={command}
          type="button"
          aria-disabled={retry.busy || undefined}
          aria-busy={retry.busy || undefined}
          onClick={retry.start}
          onFocus={() => {
            commandFocused.current = true
          }}
          onBlur={() => {
            // Still mounted a frame later, focus really moved; a button that
            // left keeps the flag for the hand-off above.
            requestAnimationFrame(() => {
              if (command.current) commandFocused.current = false
            })
          }}
        >
          {retry.busy ? 'Retrying…' : 'Retry now'}
        </button>
      ) : retryable && throttling.retry === 'managed_by_file' ? (
        <p className="source-lookups-file">{fileManagedRetry}</p>
      ) : null}
      {/* Only the place Retry now was pressed announces; the other copy is
          text. Only the outcome that says every lookup got an answer is ticked. */}
      <p
        ref={outcomeLine}
        className="source-lookups-outcome"
        role={live ? 'status' : undefined}
        tabIndex={-1}
        data-outcome={retry.status === retryRecovered ? 'recovered' : undefined}
      >
        {retry.status}
      </p>
      <p className="source-lookups-outcome" role="alert">
        {refusal}
      </p>
    </section>
  )
}

/**
 * One library's line in the popover: its state or why it stopped, when it is
 * scanned again by itself, works checked, Scan now and Retry.
 */
const LibraryProgress = ({
  item,
  data,
  name,
  outsideRun,
  pending,
  command,
  onNavigate,
  now,
}: {
  item: PreparationView['libraries'][number]
  data: PreparationView
  name: string
  outsideRun: boolean
  pending: boolean
  command: (path: PreparationActionPath, refused: boolean) => () => void
  onNavigate: () => void
  now: number
}) => {
  const connection = encodeURIComponent(item.connection)
  const library = encodeURIComponent(item.library)
  const scanRefused =
    data.recovery_required || data.paused || item.state === 'queued' || item.state === 'discovering'
  return (
    <article>
      <strong>{name}</strong>
      <span>
        {data.recovery_required ? (
          'Last saved progress'
        ) : item.discovery_failure ? (
          <SettingsPathText
            text={discoveryFailureLines[item.discovery_failure]}
            onNavigate={onNavigate}
          />
        ) : item.state === 'completed' && item.blocked > 0 ? (
          // A book that could not finish ends the scan complete so it keeps
          // polling, and it is still listed (#2198).
          scanStateLabels.completed_with_failures
        ) : (
          scanStateLabels[item.state]
        )}
        {/*
         * The run line sums only the libraries its run enrolled, so a
         * library outside it is the one way the two totals differ.
         */}
        {outsideRun ? ' · not in this run' : ''}
      </span>
      {item.next_scan_at !== null && !data.recovery_required && !data.paused ? (
        <span>{scanWhen(item.next_scan_at, new Date(now))}</span>
      ) : null}
      {/* A library that stopped before listing its books has none to count. */}
      {item.discovery_failure && !data.recovery_required ? null : (
        <span>{`${item.checked.toLocaleString()} of ${item.total.toLocaleString()} works checked`}</span>
      )}
      <button
        type="button"
        aria-disabled={scanRefused || pending}
        aria-busy={pending || undefined}
        onClick={command(`${connection}/${library}/scan`, scanRefused)}
      >
        Scan now
      </button>
      {item.state === 'completed_with_failures' ? (
        <button
          type="button"
          aria-disabled={data.recovery_required || pending || data.paused}
          aria-busy={pending || undefined}
          onClick={command(`${connection}/${library}/retry`, data.recovery_required || data.paused)}
        >
          Retry
        </button>
      ) : null}
    </article>
  )
}

/**
 * The masthead's background-work control: one status icon whose popover holds
 * each library's progress, the source lookups waiting to retry, and Pause.
 * Shell owns the one preparation observer and passes its snapshot in.
 */
export const BackgroundActivity = ({
  data,
  http,
  queryClient,
  sourceRequest,
}: {
  data: PreparationView | undefined
  http: ReviewHttp
  queryClient: QueryClient
  sourceRequest?: { opener: HTMLElement } | null
}) => {
  const names = useLibraryName(http, Boolean(data?.libraries.length))
  const [open, setOpen] = useState(false)
  const present = useMotionPresence(open)
  const trigger = useRef<HTMLButtonElement>(null)
  const popover = useRef<HTMLElement>(null)
  const closeAfterTab = useRef(false)
  const tabCloseTimer = useRef<number | null>(null)
  const cancelTabClose = () => {
    closeAfterTab.current = false
    if (tabCloseTimer.current !== null) window.clearTimeout(tabCloseTimer.current)
    tabCloseTimer.current = null
  }
  useEffect(
    () => () => {
      if (tabCloseTimer.current !== null) window.clearTimeout(tabCloseTimer.current)
    },
    [],
  )
  const opener = useRef<HTMLElement | null>(null)
  const [previousRequest, setPreviousRequest] = useState(sourceRequest)
  if (previousRequest !== sourceRequest) {
    setPreviousRequest(sourceRequest)
    if (sourceRequest) setOpen(true)
  }
  useLayoutEffect(() => {
    if (!sourceRequest) return
    opener.current = sourceRequest.opener
    const heading = document.getElementById('source-lookups-heading')
    heading?.focus({ preventScroll: true })
    const panel = popover.current
    if (heading && panel) {
      panel.scrollTop +=
        heading.getBoundingClientRect().top - panel.getBoundingClientRect().top - 16
      heading.scrollIntoView({ block: 'nearest' })
    }
  }, [sourceRequest])
  const shown = useRef(false)
  const throttling = data?.provider_throttling ?? null
  const retry = useProviderRetry(http, queryClient, throttling, 'popover')
  const [clock, setClock] = useState(0)
  const now = new Date().getTime()
  const action = usePreparationAction(http, queryClient)
  const { command } = action
  // Retry now's outcome is read from the snapshot once the raised generation
  // arrives, and set once; later refetches do not change it.
  const press = retry.press
  useEffect(() => {
    if (!press?.accepted || press.outcome !== null) return
    const outcome = retryOutcome(press.pressed, press.expected, throttling)
    if (outcome !== null) retry.update({ outcome })
  })
  // Closing the popover after it showed an outcome clears that outcome. A new
  // press has shown nothing yet, so closing during it keeps it, wherever it
  // was pressed.
  useEffect(() => {
    if (!press?.outcome) shown.current = false
    else if (open) shown.current = true
    if (!open && shown.current) {
      shown.current = false
      // Clearing the final outcome also removes an otherwise empty trigger.
      if (
        !data?.libraries.length &&
        !throttling?.entries.length &&
        document.activeElement === trigger.current
      )
        document.getElementById('main-content')?.focus({ preventScroll: true })
      retry.clear()
    }
  })
  // One timer to the earliest day-long wait or automatic scan still ahead
  // re-renders it: as needing the owner, or as due now.
  const noticeDue = Math.min(
    nextNoticeAt(throttling?.entries ?? [], now),
    ...(throttling?.entries ?? []).flatMap((entry) =>
      entry.state !== 'waiting' || entry.next_retry_at === null || entry.next_retry_at * 1000 <= now
        ? []
        : [entry.next_retry_at * 1000],
    ),
    ...(data?.libraries ?? []).flatMap((item) =>
      item.next_scan_at === null || item.next_scan_at * 1000 <= now
        ? []
        : [item.next_scan_at * 1000],
    ),
  )
  useEffect(() => {
    if (!Number.isFinite(noticeDue)) return
    const timer = setTimeout(
      () => setClock((tick) => tick + 1),
      timerDelay(noticeDue, new Date().getTime()),
    )
    return () => clearTimeout(timer)
  }, [noticeDue, clock])
  // Idle is a state the owner can act on: Scan now and Pause stay reachable.
  const unavailable =
    !data || (data.libraries.length === 0 && !throttling?.entries.length && !retry.press)
  const runScans = runScanIds(data)
  useEffect(() => {
    if (!open || !unavailable) return
    requestAnimationFrame(() => {
      document.getElementById('main-content')?.focus({ preventScroll: true })
      setOpen(false)
    })
  }, [open, unavailable])
  if (unavailable && !open) return null
  const status = mastheadState(data, now)
  // Following a settings link closes the popover and the route takes focus.
  // A link to the route already shown remounts nothing, so focus left on the
  // body goes to the route's focus target.
  const closeForRoute = () => {
    setOpen(false)
    requestAnimationFrame(() => {
      const active = document.activeElement
      if (active && active !== document.body && !popover.current?.contains(active)) return
      const main = document.getElementById('main-content')
      ;(main?.querySelector<HTMLElement>('[data-route-focus]') ?? main)?.focus({
        preventScroll: true,
      })
    })
  }
  const close = () => {
    ;(opener.current?.isConnected ? opener.current : trigger.current)?.focus()
    setOpen(false)
  }
  return (
    <div
      className="preparation-activity"
      onBlurCapture={() => {
        if (closeAfterTab.current) {
          cancelTabClose()
          setOpen(false)
        }
      }}
      // Escape closes from the trigger or from anywhere inside the popover,
      // and ``close`` already returns focus to the trigger. Tabbing off either
      // end closes it where it stands -- the Dropdown precedent -- so the
      // popover never stays open behind a focus ring that has left it; the
      // browser keeps the tab order it was going to follow. Nothing is bound
      // while the popover is shut, so both keys stay available to the page.
      onKeyDown={(event) => {
        cancelTabClose()
        if (!open || event.defaultPrevented) return
        if (event.key === 'Escape') {
          event.preventDefault()
          event.stopPropagation()
          close()
          return
        }
        if (event.key !== 'Tab') return
        const focusable = popover.current?.querySelectorAll<HTMLElement>(
          'button:not([disabled]),a[href]',
        )
        if (!focusable?.length) return
        const edge = event.shiftKey ? focusable[0] : focusable[focusable.length - 1]
        if (event.target === edge) {
          closeAfterTab.current = true
          // A prevented default or a browser that keeps focus must not leave
          // a pending close for an unrelated later blur.
          tabCloseTimer.current = window.setTimeout(cancelTabClose, 0)
        }
      }}
    >
      <IconButton
        ref={trigger}
        className="status-trigger"
        label={status.name}
        aria-expanded={open}
        onClick={() => {
          cancelTabClose()
          opener.current = trigger.current
          setOpen((value) => !value)
        }}
      >
        <StatusIcon centre={status.centre} active={status.active} fill={status.fill} />
      </IconButton>
      {present && data ? (
        <section
          ref={popover}
          className="preparation-popover"
          aria-label="Background activity"
          inert={!open}
          aria-hidden={!open || undefined}
          data-motion={open ? 'open' : 'closing'}
        >
          <h2>{data.recovery_required ? 'Preparation stopped' : 'Background activity'}</h2>
          {data.recovery_required ? (
            <p role="status">
              Restart Mechanical Librarian to resume preparation. Prepared works can still be
              reviewed.
            </p>
          ) : null}
          {data.libraries.map((item) => (
            <LibraryProgress
              key={`${item.connection}:${item.library}`}
              item={item}
              data={data}
              name={names.name(item.library)}
              outsideRun={Boolean(runScans && item.scan_id && !runScans.includes(item.scan_id))}
              pending={action.pending}
              command={command}
              onNavigate={closeForRoute}
              now={now}
            />
          ))}
          {/*
           * Scan now and Retry call the same operation, a new library cycle,
           * which tries the works that could not finish at once; the recovery
           * schedule they do not control is documented in
           * `docs/operations/provider-recovery.md`. Said once, below the list,
           * because Retry shows only on a library whose run had failures.
           * While paused no scan is scheduled and Scan now is refused, so
           * nothing is tried again until Resume (#2602).
           */}
          {!data.recovery_required && !data.paused ? (
            <small className="activity-backup-note">
              Works that could not finish are tried again after an hour, then less often. Scan now
              tries them at once.
            </small>
          ) : null}
          <SourceLookups
            throttling={throttling}
            retry={retry}
            name={names.name}
            now={now}
            onNavigate={closeForRoute}
          />
          <button
            type="button"
            aria-disabled={data.recovery_required || action.pending}
            aria-busy={action.pending || undefined}
            onClick={command(data.paused ? 'resume' : 'pause', data.recovery_required)}
          >
            {data.paused ? 'Resume' : 'Pause'}
          </button>
          {action.failure ? <p role="alert">{action.failure}</p> : null}
          {!data.recovery_required ? (
            <small className="activity-backup-note">
              Pause stops new scans. Lookups already waiting still retry on schedule.
            </small>
          ) : null}
          <button type="button" onClick={close}>
            Close
          </button>
        </section>
      ) : null}
    </div>
  )
}
