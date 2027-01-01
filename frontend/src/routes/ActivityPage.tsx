import { invalidateBackgroundQueries, invalidateForegroundQueries } from '../queryWork'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useMutation } from '@tanstack/react-query'
import { Link, useNavigate, useRouter, useRouterState } from '@tanstack/react-router'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  AmbiguousMutationError,
  ApiError,
  BuildMismatchError,
  CsrfRenewedError,
  sessionRefreshedCopy,
} from '../api/http'
import type {
  ActivityCommandPath,
  ActivityEventView,
  ActivitySearch,
  ActivityView,
} from '../api/http'
import { activityOutcome, ledgerRows } from '../activityState'
import { Button } from '../components/Button'
import { SegmentedControl } from '../components/SegmentedControl'
import { StatusPill } from '../components/StatusPill'
import { UpgradeNotice } from '../components/UpgradeNotice'
import { Dropdown } from '../components/Dropdown'
import { useRouteReadyFocus } from '../focus'
import { destinationLabel, writeHoldReasons, writeHoldSubject } from '../labels'
import { useLibraryName } from '../libraryNames'
import {
  confirmedReadiness,
  consentBasis,
  preparedChanges,
  readWriteConsent,
  writesEnabled,
  writesOffSentence,
} from '../writeConsent'
import {
  activityQuery,
  activityRoute,
  normalizeActivitySearch,
  PreparationNotice,
  useLiveStream,
  usePreparation,
  useReviewContext,
} from '../router'
import {
  categoryLabel,
  dayHeading,
  preparationPausedCopy,
  preparationPausedPill,
  stateLabel,
} from '../activityLabels'
import { ActivityEventRow, PageJump, RowTime } from './ActivityLedgerRow'
import { ActivityStatusCopy, ProviderRecoveryPanel, writesFailingPill } from './ActivityStatus'
import { useReviewerConditions } from '../reviewerConditions'
import { runWorks } from '../providerThrottling'
import { focusAfterRetry } from '../focusAfterRetry'
import { readinessUnavailableCopy } from './ActivityPermissionCheck'
import { ActivityWriteSummary } from './ActivityWriteSummary'
import { ActivityWritePermissions } from './ActivityWritePermissions'
import { ActivityFilters } from './ActivityFilters'
import type { ActivitySearchUpdate } from './ActivityFilters'
import { ActivityLibraryProgress } from './ActivityLibraryProgress'
import type { PermissionCheck } from './ActivityPermissionCheck'
// The activity response is validated into `ActivityDisplayView` at the
// transport boundary, so this route reads it as the typed view it already is
// rather than re-deriving `unknown` shapes a second time (#636).
// Raised by the verification read made on Confirm, before any grant is sent.
class ConsentBasisChanged extends Error {}
class ConsentBasisUnavailable extends Error {}
class ConsentBasisStale extends Error {}
const locationIdentity = (location: { href: string; state: { __TSR_key?: string } }) =>
  `${location.href}\u0000${location.state.__TSR_key ?? ''}`
export default function ActivityPage({ initial }: { initial: ActivityView }) {
  const { http, queryClient, updates } = useReviewContext()
  const router = useRouter()
  const navigate = useNavigate({ from: activityRoute.fullPath })
  const search = activityRoute.useSearch()
  const resolvedLocation = useRouterState({ select: (state) => state.resolvedLocation })
  const hash = useRouterState({ select: (state) => state.location.hash })
  const view =
    hash === 'activity-consent'
      ? 'permissions'
      : hash === 'activity-library-progress'
        ? 'progress'
        : 'events'
  const [queryText, setQueryText] = useState(search.q ?? '')
  const queryCommit = useRef<number | null>(null)
  const queryDraftVersion = useRef(0)
  const canonicalQuery = useRef(search.q ?? '')
  const pendingLocalNavigations = useRef<{ q: string; draftVersion: number }[]>([])
  const localNavigations = useRef(new Map<string, { q: string; draftVersion: number }>())
  const externalTarget = useRef<string | null>(null)
  const requestedPage = useRef(search.page)
  const pageNavigationVersion = useRef(0)
  const focusVersion = useRef(0)
  const [focusRequest, setFocusRequest] = useState<{ key: string; version: number } | null>(null)
  useEffect(
    () => () => {
      if (queryCommit.current !== null) window.clearTimeout(queryCommit.current)
    },
    [],
  )
  useEffect(
    () =>
      router.history.subscribe(({ action, location }) => {
        if (action.type === 'PUSH' || action.type === 'REPLACE') {
          const q = new URL(location.href, window.location.origin).searchParams.get('q') ?? ''
          const pending = pendingLocalNavigations.current
          const index = pending.findIndex((intent) => intent.q === q)
          if (index !== -1) {
            const [intent] = pending.splice(index, 1)
            if (intent) localNavigations.current.set(locationIdentity(location), intent)
          }
        }
        if (action.type === 'BACK' || action.type === 'FORWARD' || action.type === 'GO') {
          externalTarget.current = locationIdentity(location)
          if (queryCommit.current !== null) {
            window.clearTimeout(queryCommit.current)
            queryCommit.current = null
          }
          pendingLocalNavigations.current.length = 0
          localNavigations.current.clear()
          ++queryDraftVersion.current
          ++pageNavigationVersion.current
          ++focusVersion.current
        }
      }),
    [router],
  )
  useEffect(() => {
    if (!resolvedLocation) return
    const identity = locationIdentity(resolvedLocation)
    const current = search.q ?? ''
    // Route search and resolved location can publish in separate renders.
    // Acknowledge only matching queries, preserving a newer pending draft.
    if ((normalizeActivitySearch(resolvedLocation.search).q ?? '') !== current) return
    const external = externalTarget.current === identity
    if (external) {
      externalTarget.current = null
      if (queryCommit.current !== null) {
        window.clearTimeout(queryCommit.current)
        queryCommit.current = null
      }
      pendingLocalNavigations.current.length = 0
      localNavigations.current.clear()
      ++queryDraftVersion.current
      ++pageNavigationVersion.current
      ++focusVersion.current
      canonicalQuery.current = current
      setQueryText(current)
      requestedPage.current = search.page
      return
    }
    const local = localNavigations.current.get(identity)
    if (local) {
      localNavigations.current.delete(identity)
      canonicalQuery.current = local.q
      requestedPage.current = search.page
      return
    }
    if (canonicalQuery.current === current) {
      requestedPage.current = search.page
      return
    }
    externalTarget.current = null
    if (queryCommit.current !== null) {
      window.clearTimeout(queryCommit.current)
      queryCommit.current = null
    }
    pendingLocalNavigations.current.length = 0
    localNavigations.current.clear()
    ++queryDraftVersion.current
    ++pageNavigationVersion.current
    ++focusVersion.current
    canonicalQuery.current = current
    setQueryText(current)
    requestedPage.current = search.page
  }, [resolvedLocation, search.page, search.q])
  useEffect(() => {
    if (focusVersion.current !== focusRequest?.version) return
    let outer: number | null = null
    let inner: number | null = null
    let active = true
    outer = requestAnimationFrame(() => {
      outer = null
      inner = requestAnimationFrame(() => {
        inner = null
        if (!active || focusVersion.current !== focusRequest.version) return
        const control = document.querySelector<HTMLElement>(
          `[data-activity-focus="${focusRequest.key}"]`,
        )
        control?.focus({ preventScroll: true })
        // A shorter page can leave the control below the fold (#1490).
        control?.scrollIntoView({ block: 'nearest' })
      })
    })
    return () => {
      active = false
      if (outer !== null) cancelAnimationFrame(outer)
      if (inner !== null) cancelAnimationFrame(inner)
    }
  }, [
    focusRequest,
    search.eventType,
    search.page,
    search.pageSize,
    search.q,
    search.rangeDays,
    search.result,
  ])
  const routeIdentity = 'activity'
  useRouteReadyFocus(routeIdentity)
  const live = useLiveStream() === 'live'
  const query = useQuery({
    ...activityQuery(http, search),
    initialData: initial,
    // Five seconds was the only reason a write that started between polls ever
    // became visible. It survives as the fallback for a stream that is down;
    // while one is up, the write lane announces each transition itself (#641).
    refetchInterval: live ? false : 5_000,
  })
  const data = query.data
  const preparation = usePreparation().data
  // A source that limits lookups, or needs an owner's key, is never calm (#1286).
  const throttles = (preparation?.provider_throttling?.entries ?? []).filter(
    (entry) => entry.remedy !== null || entry.state !== 'checking',
  )
  const throttled = throttles.length > 0
  const throttleRemedy = throttles.some((entry) => entry.remedy !== null)
  const connectionConditions = preparation?.connections ?? []
  const connection = connectionConditions.find((item) => item.state !== 'recovered')
  // A paused or held run keeps its active libraries, but nothing is running.
  const running =
    preparation?.active === true &&
    !preparation.recovery_required &&
    !preparation.paused &&
    preparation.presentation?.state !== 'blocked' &&
    !connection
  const preparing = runWorks(preparation)
  const ledger = data.ledger
  const rows = ledgerRows(data.events)
  const eventsElement = useRef<HTMLDivElement | null>(null)
  // The focused ledger control, and the focus key of the checks toggle whose
  // list holds it, if any.
  const ledgerFocus = useRef<{
    control: HTMLElement
    toggle: string | undefined
    row?: string | undefined
  } | null>(null)
  const pagerFallback = useRef<HTMLElement | null>(null)
  // A control the user left is forgotten; one a refetch removed is still
  // remembered, whether or not the engine fired a blur for it.
  const forgetLeftControl = (left: HTMLElement) => {
    queueMicrotask(() => {
      // A window blur fires this while the control keeps focus; keep it.
      if (
        left.isConnected &&
        ledgerFocus.current?.control === left &&
        document.activeElement !== left
      )
        ledgerFocus.current = null
    })
  }
  // A focused ledger control that a changed page removed hands focus to its
  // replacement, then to its row's Details (a Try again that worked, #2245),
  // then to its group's toggle, then to the ledger heading; it never falls to
  // the document. A page control removed because one page is
  // left hands focus to the page size beside it.
  useLayoutEffect(() => {
    const removed = ledgerFocus.current
    if (!removed || removed.control.isConnected) return
    ledgerFocus.current = null
    if (document.activeElement !== null && document.activeElement !== document.body) return
    const controls = [
      ...(eventsElement.current?.querySelectorAll<HTMLElement>('[data-activity-focus]') ?? []),
      ...(pagerFallback.current ? [pagerFallback.current] : []),
    ]
    const find = (key: string | undefined) =>
      key ? controls.find((control) => control.dataset.activityFocus === key) : undefined
    ;(
      find(removed.control.dataset.activityFocus) ??
      find(removed.row) ??
      find(removed.toggle) ??
      document.getElementById('activity-ledger-title')
    )?.focus({ preventScroll: true })
  }, [data])
  // Filled after mount, so the status region exists before what it announces.
  const unrecognisedFilter = search.filter === 'unrecognised'
  const [filterNotice, setFilterNotice] = useState('')
  useEffect(() => {
    if (resolvedLocation?.hash !== 'activity-ledger-title' || !search.result) return
    const frame = requestAnimationFrame(() => {
      const heading = document.getElementById('activity-ledger-title')
      heading?.focus({ preventScroll: true })
      heading?.scrollIntoView({ block: 'start' })
    })
    return () => cancelAnimationFrame(frame)
  }, [resolvedLocation, search.result])
  useEffect(() => {
    const frame = requestAnimationFrame(() =>
      setFilterNotice(
        unrecognisedFilter ? 'That activity filter is not recognised. Showing all events.' : '',
      ),
    )
    return () => cancelAnimationFrame(frame)
  }, [unrecognisedFilter])
  const [consentOpen, setConsentOpen] = useState(
    () => router.state.location.hash === 'activity-consent',
  )
  const consentTrigger = useRef<HTMLElement | null>(null)
  const openingPermissionCheck = useRef(consentOpen)
  const nextPermissionRequest = useRef(0)
  const [permissionRequest, setPermissionRequest] = useState<number | null>(null)
  const permissions = useQuery({
    queryKey: ['activity-permissions', permissionRequest],
    queryFn: async (context): Promise<PermissionCheck> => {
      const [readiness, policy] = await Promise.all([
        confirmedReadiness(
          () => http.getActivityPermissionReadiness(context.signal, queryWorkClass(context)),
          context.signal,
        ),
        http.getPolicyState(context.signal, queryWorkClass(context)),
      ])
      return {
        ...readiness,
        policyId: policy.policy_id,
        basis: consentBasis(readiness, policy.policy_id),
      }
    },
    enabled: consentOpen && permissionRequest !== null,
    retry: false,
    staleTime: Infinity,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  // The draft outlives refetches, focus, live updates and same-basis retries;
  // only a result for the current request establishes or replaces it, and a
  // replacement keeps the ticks while the basis holds.
  const checked = permissionRequest === null ? undefined : permissions.data
  const [discarded, setDiscarded] = useState<object | null>(null)
  const [draft, setDraft] = useState<{
    check: PermissionCheck
    checkedAt: number
    names: ReadonlySet<string>
  } | null>(null)
  if (checked && draft?.check !== checked) {
    const kept = draft?.check.basis === checked.basis
    setDraft({
      check: checked,
      checkedAt: permissions.dataUpdatedAt,
      names: kept ? draft.names : new Set(),
    })
    // A retry that finds another basis clears the ticks, and says so.
    if (draft && !kept) setDiscarded({})
  }
  const permission = permissionRequest === null || permissions.isError ? undefined : draft?.check
  const checking = permissions.isFetching && permissionRequest !== null
  const confirming = useRef(false)
  const discardPermissions = () => {
    setPermissionRequest(null)
    setDraft(null)
  }
  // The check button, or Reload once the tab is on an earlier build.
  const checkButton = useRef<HTMLButtonElement>(null)
  const [basisStale, setBasisStale] = useState(false)
  // A check the owner pressed hands focus, once it settles, to the control
  // that replaced the button if it went (Reload on an earlier build).
  const checkPressed = useRef(false)
  useEffect(() => {
    if (!checkPressed.current || permissions.isFetching) return
    checkPressed.current = false
    focusAfterRetry(() => checkButton.current)
  }, [permissions.isFetching])
  const discardChangedDraft = () => {
    discardPermissions()
    setDiscarded({})
  }
  // An Activity response settled after the check states other libraries or
  // destinations than the draft was checked against.
  if (
    draft &&
    query.dataUpdatedAt > draft.checkedAt &&
    consentBasis(data, draft.check.policyId) !== draft.check.basis
  )
    discardChangedDraft()
  const discardedRef = useRef(discarded)
  useEffect(() => {
    discardedRef.current = discarded
    if (!discarded) return
    // Focus that was in the panel, or fell when its controls unmounted, goes to
    // the one control that can start the next check.
    const active = document.activeElement
    if (
      active === null ||
      active === document.body ||
      document.getElementById('activity-consent')?.contains(active)
    )
      checkButton.current?.focus({ preventScroll: true })
  }, [discarded])
  useEffect(() => {
    if (!openingPermissionCheck.current || query.isFetching) return
    // Let the entering history query publish its final cache event before the
    // hash handoff starts a check. Later history keeps the draft unless its
    // consent basis changed.
    const frame = requestAnimationFrame(() => {
      if (!openingPermissionCheck.current) return
      openingPermissionCheck.current = false
      setPermissionRequest(++nextPermissionRequest.current)
    })
    return () => cancelAnimationFrame(frame)
  }, [query.isFetching])
  // Preparing a change announces no activity, so while a checked library has
  // none, preparation's own updates have Activity read again, at most once in
  // five seconds (#2995). So does the check itself, once: a change prepared
  // while it ran announced itself before anything here listened.
  const awaitingFirstChange =
    consentOpen &&
    permission?.configured_libraries.some((item) => preparedChanges(item) === 0) === true
  const checkedAt = draft?.checkedAt
  useEffect(() => {
    if (!updates || !awaitingFirstChange || checkedAt === undefined) return
    let timer: number | null = null
    const readSoon = () => {
      timer ??= window.setTimeout(() => {
        timer = null
        if (document.visibilityState !== 'hidden')
          void invalidateBackgroundQueries(queryClient, { queryKey: ['activity'] })
      }, 5_000)
    }
    readSoon()
    const stop = updates.subscribe((update) => {
      if (update.topic === 'preparation' || update.topic === 'library') readSoon()
    })
    return () => {
      stop()
      if (timer !== null) window.clearTimeout(timer)
    }
  }, [awaitingFirstChange, checkedAt, queryClient, updates])
  // A library with nothing prepared when it was checked can't be ticked. Once
  // Activity shows its first prepared change, the check runs again by itself,
  // once for each library until the owner presses it (#2995).
  const recounted = useRef(new Set<string>())
  useEffect(() => {
    if (!draft || permissionRequest === null || permissions.isFetching) return
    if (query.dataUpdatedAt <= draft.checkedAt) return
    const empty = new Set(
      draft.check.configured_libraries
        .filter((item) => preparedChanges(item) === 0)
        .map((item) => item.library),
    )
    const prepared = data.configured_libraries
      .filter((item) => preparedChanges(item) > 0 && empty.has(item.library))
      .map((item) => item.library)
      .filter((library) => !recounted.current.has(library))
    if (!prepared.length) return
    const frame = requestAnimationFrame(() => {
      for (const library of prepared) recounted.current.add(library)
      setPermissionRequest(++nextPermissionRequest.current)
    })
    return () => cancelAnimationFrame(frame)
  }, [data, draft, permissionRequest, permissions.isFetching, query.dataUpdatedAt])
  const checkPermissions = () => {
    openingPermissionCheck.current = false
    recounted.current.clear()
    setDiscarded(null)
    setPermissionRequest(++nextPermissionRequest.current)
  }
  const openView = (hash: string) => {
    if (queryCommit.current !== null) {
      window.clearTimeout(queryCommit.current)
      queryCommit.current = null
    }
    ++focusVersion.current
    pendingLocalNavigations.current.push({ q: queryText, draftVersion: queryDraftVersion.current })
    void navigate({
      search: (current) => {
        const next = { ...current }
        if ((current.q ?? '') !== queryText) next.page = 1
        if (queryText) next.q = queryText
        else delete next.q
        return next
      },
      hash,
      resetScroll: false,
      hashScrollIntoView: false,
    })
  }
  const openConsentReview = () => {
    consentTrigger.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null
    openView('activity-consent')
  }
  const closedReview = useRef(false)
  const entered = useRef(false)
  useEffect(
    () => () => {
      entered.current = false
    },
    [],
  )
  useEffect(() => {
    if (view !== 'permissions') return
    const frame = requestAnimationFrame(() => {
      setConsentOpen(true)
      // A cleared selection says why and asks for the next check; starting one
      // here would leave its result behind that sentence.
      if (!openingPermissionCheck.current && !discardedRef.current)
        setPermissionRequest((current) => current ?? ++nextPermissionRequest.current)
    })
    return () => cancelAnimationFrame(frame)
  }, [view])
  useEffect(() => {
    const arriving = !entered.current
    entered.current = true
    if (closedReview.current) {
      closedReview.current = false
      return
    }
    // Back to Events carries no hash. Only focus the closed view dropped moves.
    if (
      view === 'events' &&
      !router.state.location.hash &&
      (arriving || document.activeElement !== document.body)
    )
      return
    const target =
      view === 'permissions'
        ? 'activity-consent'
        : view === 'progress'
          ? 'activity-library-progress'
          : 'activity-ledger-title'
    // The selected view is already mounted. Focus it before an interaction
    // can move focus elsewhere; a delayed frame could undo that newer action.
    // The shell and route-ready callbacks preserve focus moved into this view.
    document.getElementById(target)?.focus({ preventScroll: true })
  }, [view, router])
  useEffect(() => {
    if (!consentOpen) return
    const section = document.getElementById('activity-consent')
    section?.focus({ preventScroll: true })
    section?.scrollIntoView({ block: 'nearest' })
  }, [consentOpen])
  const closeConsentReview = (succeeded = false) => {
    closedReview.current = router.state.location.hash === 'activity-consent'
    openingPermissionCheck.current = false
    setConsentOpen(false)
    setDiscarded(null)
    setBasisStale(false)
    discardPermissions()
    // A hash handoff has no trigger of its own; the page's entry stands in.
    const trigger =
      consentTrigger.current ?? document.querySelector<HTMLElement>('[data-consent-entry]')
    requestAnimationFrame(() => {
      const target =
        trigger?.isConnected && !trigger.matches(':disabled')
          ? trigger
          : document.querySelector<HTMLElement>(
              succeeded ? '.cm-activity-route > .activity-command-status' : '[data-consent-entry]',
            )
      target?.focus({ preventScroll: true })
      if (target !== trigger) target?.scrollIntoView({ block: 'nearest' })
    })
    if (router.state.location.hash === 'activity-consent')
      void navigate({ search: (current) => current, hash: '', replace: true })
  }
  const configured = permission?.configured_libraries ?? []
  const enabled = data.enabled_libraries
  const capability = (library: string) =>
    permission?.capabilities.find((item) => item.library === library)
  const consentCandidates = configured.filter((item) =>
    (capability(item.library)?.destinations ?? []).some(
      (destination) => destination.state === 'allowed' && !destination.consented,
    ),
  )
  const selectable = consentCandidates.filter((item) => {
    const state = capability(item.library)?.state ?? 'not_ready'
    return (
      permission?.backup_ready === true &&
      !connection &&
      ['allowed', 'partially_allowed'].includes(state) &&
      preparedChanges(item) > 0
    )
  })
  const selectableNames = new Set(selectable.map((item) => item.library))
  const selected = permission && draft ? draft.names : new Set<string>()
  const [status, setStatus] = useState('')
  const [expandedId, setExpandedId] = useState<string | null>(null)
  // A checks row opens apart from any one record's Details, and both survive a
  // refetch; only a new search or page closes them.
  const [expandedChecks, setExpandedChecks] = useState<string | null>(null)
  const mutation = useMutation({
    mutationFn: async ({
      path,
      body,
      basis,
    }: {
      path: ActivityCommandPath
      body?: unknown
      basis?: string
    }) => {
      // Re-read the basis the draft was reviewed against, freshly and before
      // any grant is sent; the server still checks the grant itself.
      if (basis !== undefined) {
        let current: string
        try {
          const [state, policy] = await Promise.all([
            http.getActivityConsent(),
            http.getPolicyState(),
          ])
          current = consentBasis(state, policy.policy_id)
        } catch (error) {
          throw error instanceof BuildMismatchError
            ? new ConsentBasisStale()
            : new ConsentBasisUnavailable()
        }
        if (current !== basis) throw new ConsentBasisChanged()
      }
      return http.activityCommand(path, body)
    },
    retry: false,
    // A new command starts silent, so even an identical outcome is announced.
    onMutate: () => setStatus(''),
    onSuccess: async (_result, command) => {
      if (command.path === 'activity/consent') closeConsentReview(true)
      setStatus('The change was made.')
      await invalidateForegroundQueries(queryClient, { queryKey: ['activity'] })
    },
    onError: async (error, command) => {
      // Refused before any effect: keep the reviewed selection and readiness so
      // the same press can be repeated, and confirmation re-validates them (#1018).
      if (error instanceof CsrfRenewedError) {
        setStatus(sessionRefreshedCopy)
        return
      }
      if (error instanceof ConsentBasisUnavailable) {
        setStatus(readinessUnavailableCopy)
        return
      }
      if (error instanceof ConsentBasisStale) {
        // Confirm can no longer act, so focus moves to the reload that replaces the check.
        setBasisStale(true)
        setStatus('')
        focusAfterRetry(
          () => checkButton.current,
          () => document.getElementById('activity-consent'),
        )
        return
      }
      if (error instanceof ConsentBasisChanged) {
        discardChangedDraft()
        await invalidateForegroundQueries(queryClient, { queryKey: ['activity'] })
        return
      }
      if (command.path === 'activity/consent') discardPermissions()
      if (
        error instanceof AmbiguousMutationError ||
        error instanceof BuildMismatchError ||
        (error instanceof ApiError && error.status >= 500)
      ) {
        try {
          const refreshed = await query.refetch()
          const outcome = refreshed.isError ? 'unknown' : activityOutcome(refreshed.data, command)
          setStatus(
            outcome === 'applied'
              ? 'The change was made.'
              : 'No answer came back. Check whether the change was made before trying again.',
          )
        } catch {
          setStatus('No answer came back. Check whether the change was made before trying again.')
        }
        return
      }
      setStatus(
        error instanceof ApiError &&
          command.path === 'activity/consent' &&
          error.code === 'capability'
          ? 'The fields that can be written changed after your check, so no permission was given. Check write permissions again.'
          : error instanceof ApiError &&
              command.path === 'activity/consent' &&
              error.code === 'backup'
            ? 'The backup check no longer passes, so no permission was given. Check write permissions again.'
            : 'The change was not made. Try again.',
      )
      await invalidateForegroundQueries(queryClient, { queryKey: ['activity'] })
    },
  })
  const confirmBusy = mutation.isPending || permissions.isFetching
  const commandStatusRef = useRef<HTMLParagraphElement>(null)
  const pageHeading = useRef<HTMLElement>(null)
  useEffect(() => {
    const target = commandStatusRef.current
    if (!status || !target) return
    // A native disabled command can drop focus to body while it runs. On
    // success, recover only that lost focus, never a newer choice or a status
    // inside controls closed by switching views. Consent has its own handoff.
    if (
      !mutation.isError &&
      (!mutation.isSuccess ||
        mutation.variables.path === 'activity/consent' ||
        document.activeElement !== document.body ||
        target.closest('details:not([open]), [hidden]'))
    )
      return
    // Switching views closes Write controls; a failure inside them still shows.
    target.closest('details')?.setAttribute('open', '')
    target.focus({ preventScroll: true })
    target.scrollIntoView({ block: 'center' })
  }, [mutation.isError, mutation.isSuccess, mutation.variables?.path, status])
  const selectedGrants = selectable.flatMap((library) => {
    const name = library.library
    return selected.has(name)
      ? [
          {
            library: name,
            destinations: (capability(name)?.destinations ?? [])
              .filter((destination) => destination.state === 'allowed')
              .map((destination) => destination.destination),
          },
        ]
      : []
  })
  const toggle = (library: string) => {
    if (!draft) return
    const next = new Set(selected)
    if (next.has(library)) next.delete(library)
    else next.add(library)
    setDraft({ ...draft, names: next })
  }
  const restoreFocus = (key: string, version: number) => {
    // A dropdown hands focus back to its own trigger, which counts as a later
    // move; the request still stands, so that trigger comes into view (#1490).
    const returned = document.activeElement?.getAttribute('data-activity-focus') === key
    if (focusVersion.current !== version && !returned) return
    setFocusRequest({ key, version: focusVersion.current })
  }
  const changeSearch = (next: ActivitySearchUpdate, focusKey?: string) => {
    setExpandedId(null)
    setExpandedChecks(null)
    ++pageNavigationVersion.current
    const resetsPage =
      Object.hasOwn(next, 'q') ||
      Object.hasOwn(next, 'eventType') ||
      Object.hasOwn(next, 'rangeDays') ||
      Object.hasOwn(next, 'pageSize')
    if (resetsPage) requestedPage.current = 1
    const base: ActivitySearch = {
      eventType: next.eventType ?? search.eventType,
      ...(search.result && !Object.hasOwn(next, 'eventType') ? { result: search.result } : {}),
      rangeDays: next.rangeDays ?? search.rangeDays,
      pageSize: next.pageSize ?? search.pageSize,
      page: resetsPage ? 1 : (next.page ?? 1),
      ...(!Object.hasOwn(next, 'q') && search.q ? { q: search.q } : {}),
      ...(next.q ? { q: next.q } : {}),
    }
    const key = focusKey ?? document.activeElement?.getAttribute('data-activity-focus') ?? undefined
    const version = ++focusVersion.current
    pendingLocalNavigations.current.push({
      q: base.q ?? '',
      draftVersion: queryDraftVersion.current,
    })
    // The page stays where it is, so the control with focus stays in view (#1490).
    void navigate({ search: base, replace: true, resetScroll: false }).then(() => {
      if (key) restoreFocus(key, version)
    })
  }
  const changeQuery = (value: string) => {
    ++focusVersion.current
    setQueryText(value)
    ++queryDraftVersion.current
    if (queryCommit.current !== null) window.clearTimeout(queryCommit.current)
    queryCommit.current = window.setTimeout(() => {
      queryCommit.current = null
      // Activity stays painted while the next route's code loads, but no longer owns the URL.
      if (router.latestLocation.pathname !== '/activity') return
      changeSearch({ q: value || undefined }, 'search')
    }, 150)
  }
  const resetQuery = () => {
    ++queryDraftVersion.current
    if (queryCommit.current !== null) {
      window.clearTimeout(queryCommit.current)
      queryCommit.current = null
    }
    setQueryText('')
  }
  const clearFilters = () => {
    resetQuery()
    changeSearch({ q: undefined, eventType: 'all' }, 'events')
  }
  const goToPage = (target: number | ((page: number) => number), focusKey?: string) => {
    const requested = typeof target === 'function' ? target(requestedPage.current) : target
    const clamped = Math.max(1, Math.min(ledger.page_count, requested))
    requestedPage.current = clamped
    ++pageNavigationVersion.current
    setExpandedId(null)
    setExpandedChecks(null)
    const key = focusKey ?? document.activeElement?.getAttribute('data-activity-focus') ?? undefined
    const restoredKey =
      (clamped === 1 && (key === 'first' || key === 'previous')) ||
      (clamped === ledger.page_count && (key === 'next' || key === 'last'))
        ? 'page-jump'
        : key
    const version = ++focusVersion.current
    // Paging is a navigation like any other, so it drops the unrecognised
    // filter flag along with the notice it raised.
    const next: ActivitySearch = {
      eventType: search.eventType,
      ...(search.result ? { result: search.result } : {}),
      rangeDays: search.rangeDays,
      pageSize: search.pageSize,
      page: clamped,
      ...(search.q ? { q: search.q } : {}),
    }
    pendingLocalNavigations.current.push({
      q: next.q ?? '',
      draftVersion: queryDraftVersion.current,
    })
    void navigate({ search: () => next, resetScroll: false }).then(() => {
      if (restoredKey) restoreFocus(restoredKey, version)
    })
  }
  const suspensions = data.suspensions
  const writes = ['claimed', 'applying', 'reconciling'].reduce(
    (total, state) => total + (data.counts[state] ?? 0),
    0,
  )
  const providerRecovery = data.provider_recovery
  const dormantRecovery = providerRecovery
    .filter((item) => item.state === 'dormant')
    .reduce((total, item) => total + item.affected_count, 0)
  // One condition remains focused for the banner/action, but recovery totals
  // must reflect every independently paused/checking connection.
  const connectionRecovery = connectionConditions.reduce(
    (total, item) => total + (item.state === 'recovered' ? 0 : item.affected),
    0,
  )
  const recoveryCount = suspensions.length + dormantRecovery + connectionRecovery
  // Changes stopped until the owner acts on what their ledger entry says; the
  // page never reads calm while one is waiting (#1430).
  const ownerAction = data.owner_action_required
  const reasons = data.waiting
  const waitingEvent = data.current_waiting
  const needsConsent = data.configured_libraries.length > 0
  const enabling = mutation.isPending && mutation.variables.path === 'activity/consent'
  // Library states the same offer compactly, from this same reading, so the two
  // routes into the decision can never disagree about it (#639).
  // A lapse is stated by Settings name; the summary announces nothing until
  // that read settles, so it is announced once (#1370).
  // Every library is named as Settings names it: in the ledger, the consent
  // card, permission review and the authority controls alike (#1286).
  const names = useLibraryName(
    http,
    data.configured_libraries.length > 0 || data.events.length > 0 || enabled.length > 0,
  )
  // A prepared change an earlier version decided is never written, so
  // granting permission would not apply it: it is counted beside Waiting
  // for permission, per library, and not inside it (#1261).
  const earlierVersion = data.configured_libraries.flatMap((item) => {
    const count = item.prepared?.stale_manifest ?? 0
    return count > 0
      ? [
          <div key={`earlier-version-${item.library}`}>
            <dt>
              {data.configured_libraries.length > 1
                ? `Not written in ${names.name(item.library)} because the rules changed`
                : 'Not written because the rules changed'}
            </dt>
            <dd>{count}</dd>
          </div>,
        ]
      : []
  })
  const consent = readWriteConsent(permission ? { ...data, ...permission } : data, {
    libraryName: names.name,
    enabling,
    // A connection that needs an owner check is the one condition that makes
    // enabling writes the wrong next step. Preparation still running is not:
    // permission given now covers the work preparation is still finding.
    connectionUnavailable: Boolean(connection),
  })
  // Beside a library that holds permission, writes are off only for the ones
  // still waiting, so the heading says which is which (#1286).
  const writesOff = writesOffSentence(
    permission ? { ...data, ...permission } : data,
    enabled.map((item) => item.library),
    names.name,
    data.paused,
  )
  // A library that already writes makes the off line say "Nothing else", as
  // Library's write notice does.
  const writing = (permission ?? data).capabilities.some((item) =>
    item.destinations.some(writesEnabled),
  )
  const consentState = consent.state
  const consentActionable = consent.actionable
  // One reading of "prepared work is waiting on the owner", shared by the
  // masthead pill, the status panel and the current waiting item. #639 asks
  // that no screen say no action is required while its own displayed prepared
  // work requires consent, and three cascades each deciding that separately is
  // how one of them came to say it directly above the count that refutes it.
  const permissionNeeded = consentState === 'off' && reasons.awaiting_permission > 0
  // Guarded work continues automatically only while some library holds write
  // permission; with none, the status says writes are off and why (#1370).
  const writesHeld = enabled.length > 0 || !needsConsent
  // A reviewer service out of credit is said after a limiting source (#2279).
  const reviewer = useReviewerConditions(http, preparation, writesHeld)
  const reviewerPause = reviewer.pause
  const reviewerLimit = reviewer.limit
  // Changes that only preparation can move wait for the owner while they have
  // it paused; with writes off, permission comes first (#2260).
  const preparationPaused =
    writesHeld && preparation?.paused === true
      ? preparationPausedCopy(reasons.awaiting_preparation)
      : null
  // Prepared changes ready to write wait for Resume writes while paused, and
  // Resume writes is offered only beside a library holding permission (#2260).
  // The current waiting item's one line. A write already under way finishes
  // while paused (#2607); with no library holding permission, resuming writes
  // would not write it, so the row says nothing of resuming.
  const waitingLine = !data.paused
    ? 'The current value is checked again before anything is written.'
    : waitingEvent && ['claimed', 'applying', 'reconciling'].includes(waitingEvent.state)
      ? 'This write is already under way and finishes while writes are paused.'
      : enabled.length > 0
        ? 'Nothing is checked or written until you resume writes.'
        : null
  // A lapse is stated once: by the write card while it is offering permission,
  // otherwise by the status paragraph, even beside a library that kept its
  // permission. The paragraph is not a live region, so until Settings settles
  // it names the library by its slug rather than reading calm (#1370).
  const cardLapse = consentActionable && consentState === 'off' && consent.lapsed !== null
  const lapse = cardLapse ? null : consent.lapsed
  // The disclosure holds pause, removal and recovery only; reviewing write
  // permissions has one entry, outside it (#1279).
  const hasAuthority = enabled.length > 0 || suspensions.length > 0
  const cardOffers = consentActionable && (consentState === 'off' || consentState === 'enabling')
  const statusEntry = needsConsent && !cardOffers
  // The write card states waiting changes and a lapse itself, so the status
  // repeats neither (#639, #1765).
  const showOperationalSummary =
    !(permissionNeeded || cardLapse) ||
    Boolean(connection) ||
    recoveryCount > 0 ||
    ownerAction > 0 ||
    throttled ||
    reviewerPause !== null ||
    reviewerLimit !== null ||
    preparationPaused !== null ||
    data.paused ||
    data.writes_failing
  // The pill follows the status heading: a reviewer out of credit gives way
  // to failing writes, the owner's pause and a lapse, which say their own
  // (#2279).
  const pausePill = reviewerPause !== null && !data.writes_failing && !data.paused && !lapse
  // So does paused preparation (#2260).
  const preparationPill =
    preparationPaused !== null && !data.writes_failing && !data.paused && !lapse
  // A daily limit gives way to the same, and asks nothing of the owner (#2773).
  const limitPill = reviewerLimit !== null && !data.writes_failing && !data.paused && !lapse
  // A checking or failed connection is said by the shell's connection notice
  // directly above, so the status panel adds no heading of its own (#1765).
  // That notice does not say writes are failing (#2711).
  const statusCopy = showOperationalSummary && (!connection || data.writes_failing)
  const consentFeedback = view === 'permissions' && mutation.variables?.path === 'activity/consent'
  // Pause, resume and revoke report beside the controls that issued them. The
  // authority and page lines both stay mounted, so a live region is never
  // created at the moment it is filled; only the line that owns the outcome
  // carries it, the focus ref and the alert role.
  const authorityFeedback =
    hasAuthority &&
    mutation.variables !== undefined &&
    mutation.variables.path !== 'activity/consent'
  const commandStatus = (owner: boolean) => (
    <p
      className="activity-command-status"
      ref={owner ? commandStatusRef : undefined}
      tabIndex={-1}
      role={owner && mutation.isError ? 'alert' : 'status'}
    >
      {owner ? status : ''}
    </p>
  )
  const viewBody = (
    <>
      <PreparationNotice routeIdentity={routeIdentity} />
      {view === 'progress' ? (
        <>
          {/* The connection notice above says this itself. */}
          {preparation?.recovery_required && !connection ? (
            <section className="connection-notice" aria-labelledby="activity-preparation-stopped">
              <div>
                <strong id="activity-preparation-stopped">Preparation stopped</strong>
                <span>
                  Restart Mechanical Librarian to resume preparation. Prepared works can still be
                  reviewed.
                </span>
              </div>
            </section>
          ) : null}
          {running ? (
            <p className="activity-preparing">
              <strong>Preparing libraries</strong>
              {preparing.total > 0
                ? ` · ${preparing.checked.toLocaleString('en-US')} of ${preparing.total.toLocaleString('en-US')} works checked`
                : ''}
            </p>
          ) : null}
          <UpgradeNotice http={http} focusAfterDismiss={pageHeading} />
        </>
      ) : null}
      <>
        <ActivityWriteSummary
          data={data}
          consent={consent}
          writesOff={writesOff}
          writing={writing}
          named={names.ready}
          {...(view !== 'permissions' && needsConsent ? { review: openConsentReview } : {})}
        />
        <div className="activity-progress-cues">
          {view === 'events' ? (
            <UpgradeNotice
              http={http}
              brief
              focusAfterDismiss={pageHeading}
              progressLink
              onProgress={() => openView('activity-library-progress')}
              {...(preparation?.recovery_required
                ? { preparationState: 'stopped' as const }
                : running
                  ? { preparationState: 'active' as const }
                  : {})}
            />
          ) : null}
        </div>
      </>
      {view === 'permissions' ? (
        <ActivityWritePermissions
          paused={data.paused}
          discarded={Boolean(discarded)}
          requested={permissionRequest !== null}
          permissions={permissions}
          permission={permission}
          checking={checking}
          basisStale={basisStale}
          checkButton={checkButton}
          check={() => {
            checkPressed.current = true
            checkPermissions()
          }}
          configured={configured}
          selectable={selectableNames}
          selected={selected}
          toggle={toggle}
          libraryName={names.name}
          lapsed={consent.lapsed !== null}
          status={consentFeedback ? commandStatus(true) : null}
          pending={mutation.isPending}
          confirmBusy={confirmBusy}
          hasGrants={selectedGrants.length > 0}
          cancel={() => closeConsentReview()}
          confirm={() => {
            if (confirmBusy || basisStale || confirming.current || !draft) return
            confirming.current = true
            mutation.mutate(
              {
                path: 'activity/consent',
                body: { grants: selectedGrants },
                basis: draft.check.basis,
              },
              {
                onSettled: () => {
                  confirming.current = false
                },
              },
            )
          }}
        />
      ) : null}
      {/* Outcomes the card or a closed panel leave behind read directly under them. */}
      {commandStatus(!authorityFeedback && !consentFeedback)}
      <section
        className={`cm-activity-status${view !== 'progress' ? ' is-compact' : ''}`}
        aria-labelledby={statusCopy ? 'activity-status-title' : undefined}
      >
        {statusCopy || (showOperationalSummary && statusEntry) || ownerAction > 0 ? (
          <div className="cm-activity-status-copy">
            {statusCopy ? (
              <ActivityStatusCopy
                writesFailing={data.writes_failing}
                recoveryCount={recoveryCount}
                dormantRecovery={dormantRecovery}
                ownerAction={ownerAction}
                throttled={throttled}
                throttleRemedy={throttleRemedy}
                reviewerPause={reviewerPause}
                reviewerLimit={reviewerLimit}
                paused={data.paused}
                writesHeld={writesHeld}
                lapse={lapse}
                preparationPaused={preparationPaused}
                resumable={preparation?.recovery_required === false}
              />
            ) : null}
            {ownerAction > 0 ? (
              <Link
                className="stopped-changes-link"
                to="/activity"
                search={{
                  eventType: 'all',
                  rangeDays: 90,
                  result: 'stopped',
                  page: 1,
                  pageSize: search.pageSize,
                }}
                hash="activity-ledger-title"
                resetScroll={false}
                onClick={(event) => {
                  if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
                    resetQuery()
                    setExpandedId(null)
                    setExpandedChecks(null)
                  }
                }}
              >
                View stopped changes
              </Link>
            ) : null}
          </div>
        ) : null}
        {view === 'progress' ? (
          <dl>
            <div>
              <dt>Writes in progress</dt>
              <dd>{writes}</dd>
            </div>
            <div>
              <dt>Waiting for permission</dt>
              <dd>{reasons.awaiting_permission}</dd>
            </div>
            {earlierVersion}
            <div>
              <dt>Ready to write</dt>
              <dd>{reasons.scheduled}</dd>
            </div>
            <div>
              <dt>Retrying</dt>
              <dd>{reasons.retrying}</dd>
            </div>
            <div>
              <dt>Held</dt>
              <dd>{reasons.held_for_recovery}</dd>
            </div>
            <div>
              <dt>Holds</dt>
              <dd>{recoveryCount}</dd>
            </div>
          </dl>
        ) : null}
        {view === 'progress' && waitingEvent && !permissionNeeded ? (
          <div className="cm-activity-waiting">
            <span className="cm-activity-pulse" aria-hidden="true" />
            <div>
              <strong>
                <bdi>{waitingEvent.work_label}</bdi> · {destinationLabel(waitingEvent.destination)}{' '}
                update
              </strong>
              {waitingLine ? <span>{waitingLine}</span> : null}
            </div>
          </div>
        ) : null}
        {view === 'progress' ? (
          <ProviderRecoveryPanel recovery={providerRecovery} />
        ) : recoveryCount > 0 ? (
          <Link
            to="/activity"
            search={search}
            hash="activity-library-progress"
            onClick={(event) => {
              if (
                event.metaKey ||
                event.ctrlKey ||
                event.shiftKey ||
                event.altKey ||
                event.button !== 0
              )
                return
              event.preventDefault()
              openView('activity-library-progress')
            }}
          >
            View recovery
          </Link>
        ) : null}
        {hasAuthority ? (
          <details className="cm-activity-authority">
            <summary>
              <span>
                <strong>Write controls</strong>
                {recoveryCount ? <small>{recoveryCount} held</small> : null}
              </span>
            </summary>
            <div className="cm-activity-authority-actions" aria-label="Write controls">
              {enabled.length > 0 ? (
                <button
                  disabled={mutation.isPending}
                  onClick={() =>
                    mutation.mutate({ path: `field-effects/${data.paused ? 'resume' : 'pause'}` })
                  }
                >
                  {data.paused ? 'Resume writes' : 'Pause writes'}
                </button>
              ) : null}
              {enabled.map((library) => (
                <Button
                  variant="danger"
                  key={`${library.connection}:${library.library}`}
                  disabled={mutation.isPending}
                  onClick={() =>
                    mutation.mutate({
                      path: `activity/${encodeURIComponent(library.connection)}/${encodeURIComponent(library.library)}/revoke`,
                    })
                  }
                >
                  Remove write permission for {names.name(library.library)}
                </Button>
              ))}
              {commandStatus(authorityFeedback)}
              {suspensions.length ? (
                <div className="cm-activity-recovery-facts" aria-label="Write holds">
                  {suspensions.map((item, index) => (
                    <p key={`${item.connection}:${item.destination ?? ''}:${String(index)}`}>
                      {writeHoldSubject(item.destination)} are held because{' '}
                      {writeHoldReasons[item.reason]}.
                    </p>
                  ))}
                </div>
              ) : null}
            </div>
          </details>
        ) : null}
      </section>
      {view === 'progress' ? <ActivityLibraryProgress http={http} withinView /> : null}
    </>
  )
  return (
    <div
      className="cm-activity-route"
      onFocusCapture={() => {
        ++focusVersion.current
      }}
    >
      <header ref={pageHeading} className="cm-page-heading" tabIndex={-1} data-route-focus>
        <div>
          <h1>Activity</h1>
        </div>
        <div className="activity-view-switch">
          <SegmentedControl
            label="Activity views"
            value={view}
            options={[
              { value: 'events', label: 'Events' },
              { value: 'permissions', label: 'Write permissions' },
              { value: 'progress', label: 'Progress' },
            ]}
            onChange={(next) =>
              openView(
                next === 'permissions'
                  ? 'activity-consent'
                  : next === 'progress'
                    ? 'activity-library-progress'
                    : 'activity-ledger-title',
              )
            }
          />
        </div>
        <StatusPill className="cm-activity-calm">
          {data.writes_failing
            ? writesFailingPill
            : connection?.state === 'checking'
              ? 'Checking connection'
              : connection?.state === 'paused'
                ? 'Connection failed'
                : recoveryCount
                  ? 'On hold'
                  : ownerAction
                    ? 'Action needed'
                    : throttleRemedy
                      ? 'Action needed'
                      : throttled
                        ? 'A source is limited'
                        : permissionNeeded || pausePill
                          ? 'Action needed'
                          : preparationPill
                            ? preparationPausedPill
                            : limitPill && reviewer.limitPill
                              ? reviewer.limitPill
                              : consentState === 'enabling'
                                ? 'Turning writes on'
                                : consentState === 'applying' ||
                                    (consentState === 'enabled' && !data.paused)
                                  ? 'Writes on'
                                  : // With no library holding permission, Resume
                                    // writes would write nothing: permission is the
                                    // next step, so writes read as off.
                                    !writesHeld
                                    ? 'Writes are off'
                                    : data.paused
                                      ? 'Writes paused'
                                      : consent.lapsed
                                        ? 'Action needed'
                                        : 'No action needed'}
        </StatusPill>
      </header>
      {view === 'progress' ? (
        <section id="activity-library-progress" tabIndex={-1} aria-label="Progress">
          {viewBody}
        </section>
      ) : (
        viewBody
      )}
      {view === 'events' ? (
        <section className="cm-activity-ledger" aria-labelledby="activity-ledger-title">
          <ActivityFilters
            search={search}
            queryText={queryText}
            changeQuery={changeQuery}
            changeSearch={changeSearch}
            clearFilters={clearFilters}
            filterNotice={filterNotice}
          />
          <div className="cm-activity-columns" aria-hidden="true">
            <span>When</span>
            <span>Type</span>
            <span>Work and field</span>
            <span>Change</span>
            <span>Result</span>
            <span />
          </div>
          <div
            className="cm-activity-events"
            ref={eventsElement}
            onFocus={(event) => {
              // A member's list is `activity-checks-{key}`, never a field's own
              // inner list; its toggle's focus key is `checks-{key}`.
              const list = event.target.closest('.cm-activity-event-group > .cm-activity-checks')
              // A control inside a row's Details falls back to that row's Details.
              const details = event.target
                .closest('article')
                ?.querySelector<HTMLElement>(':scope > [data-activity-focus^="details-"]')
              ledgerFocus.current = {
                control: event.target,
                toggle: list ? list.id.replace(/^activity-/u, '') : undefined,
                row: details?.dataset.activityFocus,
              }
            }}
            onBlur={(event) => forgetLeftControl(event.target)}
          >
            {data.events.length ? (
              rows.map((row, index) => {
                const first = row.kind === 'event' ? row.event : row.members[0]
                if (!first) return null
                const day = dayHeading(first.occurred_at)
                const previous = rows[index - 1]
                const previousDay = previous
                  ? dayHeading(
                      (previous.kind === 'event' ? previous.event : previous.members[0])
                        ?.occurred_at ?? null,
                    )
                  : null
                const heading = day !== previousDay ? <h3>{day}</h3> : null
                if (row.kind === 'event') {
                  const changeId = row.event.change_id || row.event.event_id
                  const expanded = expandedId === changeId
                  return (
                    <div className="cm-activity-event-group" key={changeId}>
                      {heading}
                      <ActivityEventRow
                        event={row.event}
                        expanded={expanded}
                        onToggle={() => setExpandedId(expanded ? null : changeId)}
                        library={names.name(row.event.library)}
                      />
                    </div>
                  )
                }
                const open = expandedChecks === row.key
                // One row per checked field (#1425).
                const byField = new Map<string, ActivityEventView[]>()
                for (const member of row.members)
                  byField.set(member.destination, [
                    ...(byField.get(member.destination) ?? []),
                    member,
                  ])
                const fields = byField.size
                const sentence = `Checked ${String(fields)} ${fields === 1 ? 'field' : 'fields'}, no changes`
                return (
                  <div className="cm-activity-event-group" key={`checks-${row.key}`}>
                    {heading}
                    <article className={`is-checks${open ? ' is-expanded' : ''}`}>
                      <time>
                        <RowTime seconds={first.occurred_at} />
                      </time>
                      <span className="cm-activity-category is-automatic">
                        {categoryLabel.automatic}
                      </span>
                      <div className="cm-activity-work">
                        <strong title={first.work_label}>
                          <bdi>{first.work_label}</bdi>
                        </strong>
                        <span>{names.name(first.library)}</span>
                      </div>
                      <div className="cm-activity-change">
                        <span>{sentence}</span>
                      </div>
                      <b>{stateLabel('no_change_required')}</b>
                      <button
                        data-activity-focus={`checks-${row.key}`}
                        aria-expanded={open}
                        aria-controls={`activity-checks-${row.key}`}
                        aria-label={`${open ? 'Hide details' : 'Details'} for ${first.work_label} checks`}
                        onClick={() => setExpandedChecks(open ? null : row.key)}
                      >
                        {open ? 'Hide details' : 'Details'}
                      </button>
                    </article>
                    {open ? (
                      <ul
                        className="cm-activity-checks"
                        id={`activity-checks-${row.key}`}
                        aria-label={`${first.work_label} checks`}
                      >
                        {[...byField.values()].map((members) => {
                          // A field leads with what its check found; the decision
                          // it checked opens inside that field's Details.
                          const member =
                            members.find((item) => item.state !== 'recorded') ?? members[0]
                          if (!member) return null
                          const leadId = member.change_id || member.event_id
                          const expanded = members.some(
                            (item) => (item.change_id || item.event_id) === expandedId,
                          )
                          const memberDay = dayHeading(member.occurred_at)
                          const paired = members.filter((item) => item !== member)
                          return (
                            <li key={leadId}>
                              <ActivityEventRow
                                event={member}
                                expanded={expanded}
                                onToggle={() => setExpandedId(expanded ? null : leadId)}
                                library={names.name(member.library)}
                                {...(memberDay === day ? {} : { day: memberDay })}
                              >
                                {paired.length ? (
                                  // The decision this check confirmed reads as
                                  // that decision, not as a second record (#1368).
                                  <p className="cm-activity-pair-note">
                                    This check confirmed the automatic choice below. Nothing was
                                    written.
                                  </p>
                                ) : null}
                                {paired.length ? (
                                  <ul
                                    className="cm-activity-checks"
                                    aria-label={`Choices this ${member.field_label} check confirmed`}
                                  >
                                    {paired.map((item) => {
                                      const itemId = item.change_id || item.event_id
                                      const itemOpen = expandedId === itemId
                                      const itemDay = dayHeading(item.occurred_at)
                                      return (
                                        <li key={itemId}>
                                          <ActivityEventRow
                                            event={item}
                                            expanded={itemOpen}
                                            onToggle={() =>
                                              setExpandedId(itemOpen ? leadId : itemId)
                                            }
                                            library={names.name(item.library)}
                                            result="Automatic choice"
                                            {...(itemDay === day ? {} : { day: itemDay })}
                                          />
                                        </li>
                                      )
                                    })}
                                  </ul>
                                ) : null}
                              </ActivityEventRow>
                            </li>
                          )
                        })}
                      </ul>
                    ) : null}
                  </div>
                )
              })
            ) : (
              <div className="cm-activity-empty">
                {search.result && !search.q ? (
                  <strong>No stopped changes in the last {search.rangeDays} days</strong>
                ) : (
                  <>
                    <strong>No activity matches these filters</strong>
                    <button data-activity-focus="clear-filters" onClick={clearFilters}>
                      Clear filters
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
          <footer className="cm-activity-pagination">
            <div className="cm-activity-pagination-summary">
              <strong>
                {ledger.total
                  ? `${String((ledger.page - 1) * ledger.page_size + 1)}–${String(Math.min(ledger.page * ledger.page_size, ledger.total))}`
                  : '0'}
              </strong>
              <span>of {ledger.total} events</span>
              <label
                className="cm-activity-page-size"
                ref={(node) => {
                  pagerFallback.current =
                    node?.querySelector<HTMLElement>('[data-activity-focus="page-size"]') ?? null
                }}
              >
                <span>Show</span>
                <Dropdown
                  compact
                  focusKey="page-size"
                  ariaLabel="Events per activity page"
                  value={String(search.pageSize)}
                  options={[
                    { value: '25', label: '25 per page' },
                    { value: '50', label: '50 per page' },
                    { value: '100', label: '100 per page' },
                  ]}
                  onChange={(value) =>
                    changeSearch(
                      { pageSize: Number(value) as ActivitySearch['pageSize'] },
                      'page-size',
                    )
                  }
                />
              </label>
            </div>
            {/* One page needs no page controls. */}
            {ledger.page_count > 1 || ledger.page > 1 ? (
              <nav
                className="cm-activity-pagination-nav"
                aria-label="Activity pages"
                onFocus={(event) => {
                  ledgerFocus.current = { control: event.target, toggle: 'page-size' }
                }}
                onBlur={(event) => forgetLeftControl(event.target)}
              >
                <button
                  data-activity-focus="first"
                  disabled={ledger.page === 1}
                  onClick={() => goToPage(1, 'first')}
                >
                  First
                </button>
                <button
                  data-activity-focus="previous"
                  disabled={ledger.page === 1}
                  onClick={() => goToPage((page) => page - 1, 'previous')}
                >
                  Previous
                </button>
                <PageJump
                  shownFor={`${String(ledger.page)}:${search.q ?? ''}:${search.eventType}:${search.result ?? ''}:${String(search.rangeDays)}:${String(search.pageSize)}`}
                  page={ledger.page}
                  pageCount={ledger.page_count}
                  onCommit={goToPage}
                  onEdit={() => {
                    ++focusVersion.current
                  }}
                />
                <button
                  data-activity-focus="next"
                  disabled={ledger.page >= ledger.page_count}
                  onClick={() => goToPage((page) => page + 1, 'next')}
                >
                  Next
                </button>
                <button
                  data-activity-focus="last"
                  disabled={ledger.page >= ledger.page_count}
                  onClick={() => goToPage(ledger.page_count, 'last')}
                >
                  Last
                </button>
              </nav>
            ) : null}
          </footer>
        </section>
      ) : null}
    </div>
  )
}
