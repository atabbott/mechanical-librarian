import { invalidateForegroundQueries } from './queryWork'
import { invalidateBackgroundQueries } from './queryWork'
import { queryWorkClass, useRequiredQuery as useQuery, useRetainedQuery } from './queryWork'
import { QueryClient, queryOptions, useMutation } from '@tanstack/react-query'
import {
  Link,
  Navigate,
  Outlet,
  createLink,
  createRootRouteWithContext,
  createRoute,
  createRouter,
  useRouterState,
} from '@tanstack/react-router'
import {
  Suspense,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react'

import type { SettingsView } from './api/http'
import type { ComponentPropsWithRef } from 'react'
import type { createMemoryHistory } from '@tanstack/react-router'
import {
  ApiError,
  BuildMismatchError,
  SessionExpiredError,
  TARGET_DESTINATIONS,
  refusalCopy,
  uncertainWriteOutcome,
} from './api/http'
import type {
  ActivitySearch,
  AutomaticSafetyView,
  DetailSearch,
  LibraryLens,
  LibrarySearch,
  PolicySearch,
  PolicyStateView,
  PreparationActionPath,
  PreparationView,
  ReviewHttp,
  PreviewPostureView,
} from './api/http'
import { recoverableLazy } from './chunkRecovery'
import { DraftContext, DraftKeysContext, useDraftStore } from './sessionDraft'
import { coverFaultCodes, isFileHealthKind } from './labels'
import { SourceDetailsContext } from './sourceDetailsContext'
import { BackgroundActivity } from './components/BackgroundActivity'
import { DoorIcon, IconButton } from './components/MastheadIcons'
import { ThemeControl } from './components/ThemeControl'
import { LiveStreamNotice } from './components/LiveStreamNotice'
import { SettingsPathText } from './components/SettingsPathText'
import { formatWhen } from './dates'
import {
  preparationInvalidationDebtKey,
  useLiveInvalidation,
  useLiveStreamState,
} from './liveInvalidation'
import type { LiveUpdateStream } from './liveUpdates'
import { useLibraryName } from './libraryNames'
import { handoffNeedsLibraryNames } from './writeConsent'
import { type ShowLibraryListing, useLibraryVisit } from './libraryVisit'
import { DirectEntryFallback, RouteFailure, RoutePending } from './components/RouteStates'
import {
  fileManagedRetry,
  needsYou,
  nextNoticeAt,
  sourceCandidates,
  sourceRecordId,
  retryRecovered,
  timerDelay,
  useProviderRetry,
} from './providerThrottling'

const LibraryPage = recoverableLazy(() => import('./routes/LibraryWorkspace'))
const CoversView = recoverableLazy(() => import('./routes/CoversView'))
const DuplicatesView = recoverableLazy(() => import('./routes/DuplicatesView'))
const NamesView = recoverableLazy(() => import('./routes/NamesView'))
const GenresView = recoverableLazy(() => import('./routes/GenresView'))
const FileHealthView = recoverableLazy(() => import('./routes/FileHealthView'))
const DetailPage = recoverableLazy(() => import('./routes/DetailPage'))
const PolicyPage = recoverableLazy(() => import('./routes/PolicyPage'))
const ActivityPage = recoverableLazy(() => import('./routes/ActivityPage'))
const SettingsPage = recoverableLazy(() => import('./routes/SettingsPage'))

export interface RouterContext {
  http: ReviewHttp
  queryClient: QueryClient
  preparation: ReturnType<typeof preparationQuery>
  /**
   * The tab's one live-update stream, absent where a composition has none.
   *
   * Absent is a supported posture rather than a broken one: every surface falls
   * back to the polling cadence it had before the stream existed, and says it
   * is doing so. That is also exactly the degraded posture, so the fallback is
   * exercised by the ordinary case rather than only by a failure (#641).
   */
  updates?: LiveUpdateStream
}
const bounded = (value: unknown) =>
  typeof value === 'string' && value.length > 0 && value.length <= 128 ? value : undefined
// Reasons are exact API prose, whose schema has no string-length bound.
const attentionReasonSearch = (value: unknown) =>
  typeof value === 'string' && value.length > 0 ? value : undefined
const libraryLens = (value: unknown): LibraryLens =>
  value === 'flagged' ||
  value === 'new' ||
  value === 'needs_attention' ||
  value === 'no_attention_needed' ||
  value === 'not_matched' ||
  value === 'preparation_failed'
    ? value
    : 'all'
const coverTab = (value: unknown) =>
  value === 'kept' ||
  value === 'switched' ||
  value === 'all' ||
  value === 'taste' ||
  value === 'picks'
    ? value
    : 'decide'
const nameToken = (value: unknown) =>
  typeof value === 'string' && /^[0-9a-f]{64}$/.test(value) ? value : undefined
export const normalizeLibrarySearch = (search: Record<string, unknown>): LibrarySearch => {
  const lens = libraryLens(search.lens)
  // The Covers view keeps its own tab, open book, search and page; Works
  // ignores the tab and the book.
  // Duplicates keeps its open group, a match level other than the default,
  // its search and its page after the first.
  if (search.view === 'duplicates') {
    const group = bounded(search.group)
    const q = bounded(search.q)
    const page = Number(search.page)
    return {
      lens,
      view: 'duplicates',
      ...(group ? { group } : {}),
      ...(search.match === 'title_and_creator_exact' ? { match: search.match } : {}),
      ...(q ? { q } : {}),
      ...(Number.isSafeInteger(page) && page > 1 && page <= 1_000_000 ? { page } : {}),
    }
  }
  // Names keeps the role when it is narrators, the library's name, the open
  // group and form by their tokens, and the groups page; never a name's text.
  if (search.view === 'names') {
    const library = bounded(search.library)
    const cursor = bounded(search.cursor)
    const group = nameToken(search.group)
    const form = nameToken(search.form)
    const page = Number(search.page)
    return {
      lens,
      view: 'names',
      ...(search.role === 'narrators' ? { role: 'narrators' } : {}),
      ...(library ? { library } : {}),
      ...(group ? { group } : {}),
      ...(group && form ? { form } : {}),
      ...(cursor ? { cursor } : {}),
      ...(cursor && Number.isSafeInteger(page) && page > 1 && page <= 1_000_000 ? { page } : {}),
    }
  }
  // Genres keeps the library's name and the open row: a name by its token, a
  // genre by its id, a left-out reason, or a new genre; never a name's text.
  if (search.view === 'genres') {
    const library = bounded(search.library)
    const open =
      typeof search.open === 'string' &&
      (/^(name|genre):[0-9a-f]{64}$/.test(search.open) ||
        /^left:(yours|format|too_broad|says_nothing|different_things|subject|place_language)$/.test(
          search.open,
        ) ||
        search.open === 'new')
        ? search.open
        : undefined
    return {
      lens,
      view: 'genres',
      ...(library ? { library } : {}),
      ...(open ? { open } : {}),
    }
  }
  // File health keeps the filters and its page after the first.
  if (search.view === 'file_health') {
    const page = Number(search.page)
    const q = bounded(search.q)
    const library = bounded(search.library)
    return {
      lens,
      view: 'file_health',
      ...(isFileHealthKind(search.kind) ? { kind: search.kind } : {}),
      ...(q ? { q } : {}),
      ...(library ? { library } : {}),
      ...(Number.isSafeInteger(page) && page > 1 && page <= 1_000_000 ? { page } : {}),
    }
  }
  if (search.view === 'covers') {
    const cover = bounded(search.cover)
    const q = bounded(search.q)
    // A Covers cursor carries a row key with its title, up to the server's
    // 6,144 characters (#2194).
    const cursor =
      typeof search.cursor === 'string' && search.cursor.length > 0 && search.cursor.length <= 6144
        ? search.cursor
        : undefined
    const tab = coverTab(search.tab)
    // Switched's Show, as the server reads it: a taste profile version or a
    // measured rule's reason (#2383). Anything else is All.
    const show =
      tab === 'switched' &&
      typeof search.show === 'string' &&
      (/^taste-[1-9][0-9]{0,8}$/u.test(search.show) ||
        (coverFaultCodes as readonly string[]).includes(search.show))
        ? search.show
        : undefined
    return {
      lens,
      view: 'covers',
      tab,
      ...(cover ? { cover } : {}),
      ...(q ? { q } : {}),
      ...(cursor ? { cursor } : {}),
      // Always named, so a raw `show` the route drops cannot survive the
      // router's merge of the raw search under this one.
      show,
    }
  }
  const q = bounded(search.q)
  const cursor = bounded(search.cursor)
  const attentionCursor = bounded(search.attentionCursor)
  const attentionLibrary = bounded(search.attentionLibrary)
  const attentionField = TARGET_DESTINATIONS.find((name) => name === search.attentionField)
  const attentionReason = attentionReasonSearch(search.attentionReason)
  const preview = bounded(search.preview)
  // A work with no current review case has no case identity to preview, so its
  // selection is owned by its own key rather than by borrowing ``preview``.
  const work = bounded(search.work)
  const field = bounded(search.field)
  const preparation = bounded(search.preparation)
  return {
    lens,
    ...(q ? { q } : {}),
    ...(cursor ? { cursor } : {}),
    ...(attentionCursor ? { attentionCursor } : {}),
    ...(preview ? { preview } : {}),
    ...(preview ? {} : work ? { work } : {}),
    ...(field ? { field } : {}),
    ...(preparation ? { preparation } : {}),
    ...(search.attention === 'open' ? { attention: 'open' } : {}),
    ...(attentionLibrary ? { attentionLibrary } : {}),
    ...(attentionField ? { attentionField } : {}),
    ...(attentionReason ? { attentionReason } : {}),
    ...(search.attentionDetail === 'open' ? { attentionDetail: 'open' } : {}),
  }
}
export const normalizeDetailSearch = (search: Record<string, unknown>): DetailSearch => {
  const field = bounded(search.field)
  const lens = libraryLens(search.lens)
  const subview = search.subview === 'history' ? 'history' : 'evidence'
  const q = bounded(search.q)
  const cursor = bounded(search.cursor)
  const attentionCursor = bounded(search.attentionCursor)
  const attentionLibrary = bounded(search.attentionLibrary)
  const attentionField = TARGET_DESTINATIONS.find((name) => name === search.attentionField)
  const attentionReason = attentionReasonSearch(search.attentionReason)
  const preparation = bounded(search.preparation)
  return {
    ...(field ? { field } : {}),
    lens,
    subview,
    ...(q ? { q } : {}),
    ...(cursor ? { cursor } : {}),
    ...(attentionCursor ? { attentionCursor } : {}),
    ...(preparation ? { preparation } : {}),
    ...(search.attention === 'open' ? { attention: 'open' } : {}),
    ...(attentionLibrary ? { attentionLibrary } : {}),
    ...(attentionField ? { attentionField } : {}),
    ...(attentionReason ? { attentionReason } : {}),
    ...(search.attentionDetail === 'open' ? { attentionDetail: 'open' } : {}),
  }
}
export const normalizePolicySearch = (search: Record<string, unknown>): PolicySearch => ({
  section:
    search.section === 'publication' ||
    search.section === 'curation' ||
    search.section === 'unsupported'
      ? search.section
      : 'identity',
})
export const normalizeActivitySearch = (search: Record<string, unknown>): ActivitySearch => {
  const eventType = ['review', 'policy', 'metadata', 'safety', 'unknown'].includes(
    String(search.eventType),
  )
    ? (String(search.eventType) as ActivitySearch['eventType'])
    : 'all'
  const rangeDays = [7, 90].includes(Number(search.rangeDays))
    ? (Number(search.rangeDays) as 7 | 90)
    : 30
  const pageSize = [50, 100].includes(Number(search.pageSize))
    ? (Number(search.pageSize) as 50 | 100)
    : 25
  const requestedPage = Number(search.page)
  const page =
    Number.isSafeInteger(requestedPage) && requestedPage >= 1 && requestedPage <= 1_000_000
      ? requestedPage
      : 1
  const q = bounded(search.q)
  // The router rewrites the address to this result on entry, so an unknown
  // filter is kept as a flag rather than lost; the flag itself is kept so a
  // second pass agrees with the first.
  const unrecognised =
    search.filter === 'unrecognised' ||
    (search.result !== undefined && search.result !== 'stopped') ||
    (search.eventType !== undefined && eventType === 'all' && search.eventType !== 'all')
  const stopped = search.result === 'stopped' && !unrecognised
  return {
    eventType: stopped || unrecognised ? 'all' : eventType,
    ...(stopped ? { result: 'stopped' as const } : {}),
    rangeDays,
    pageSize,
    page,
    ...(q ? { q } : {}),
    ...(unrecognised ? { filter: 'unrecognised' as const } : {}),
  }
}

export type SettingsGroup =
  'connection' | 'libraries' | 'providers' | 'reviewer' | 'background' | 'access' | 'appearance'
export interface SettingsSearch {
  group: SettingsGroup
}
// `automation` and `server` were the earlier names for Background work, so
// links saved before the sections were regrouped still open a useful page.
export const normalizeSettingsSearch = (search: Record<string, unknown>): SettingsSearch => ({
  group:
    search.group === 'libraries' ||
    search.group === 'providers' ||
    search.group === 'reviewer' ||
    search.group === 'background' ||
    search.group === 'access' ||
    search.group === 'appearance'
      ? search.group
      : search.group === 'automation' || search.group === 'server'
        ? 'background'
        : 'connection',
})

export const libraryQuery = (http: ReviewHttp, search: LibrarySearch) =>
  queryOptions({
    queryKey: ['library', search.lens, search.q ?? null, search.cursor ?? null] as const,
    queryFn: (queryContext) =>
      http.getLibrary(search, queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
// Library-wide counts. The server counts independently of lens, cursor and
// limit, so the default landing read is the summary: it shares that request,
// and with no q no search can reach a global figure (#1284).
export const librarySummaryQuery = (http: ReviewHttp) => libraryQuery(http, { lens: 'all' })
// The narrow consent read behind Library's completion handoff (#1236). Library
// waits for it to settle, so the handoff arrives with the works rather than
// pushing them down after they are read (#1291).
export const handoffConsentQuery = (http: ReviewHttp) =>
  queryOptions({
    queryKey: ['activity', 'library-handoff'] as const,
    queryFn: (queryContext) =>
      http.getActivityConsent(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 4_000,
    retry: false,
  })
export const detailQuery = (http: ReviewHttp, id: string) =>
  queryOptions({
    queryKey: ['review-case', id] as const,
    queryFn: (queryContext) =>
      http.getCaseDetail(id, queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
const policyStateQuery = (http: ReviewHttp) =>
  queryOptions({
    queryKey: ['policy', 'state'] as const,
    queryFn: (queryContext) =>
      http.getPolicyState(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
const previewPostureQuery = (http: ReviewHttp) =>
  queryOptions({
    queryKey: ['policy', 'preview-mode'] as const,
    queryFn: (queryContext) =>
      http.getPreviewPosture(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
const safetyQuery = (http: ReviewHttp) =>
  queryOptions({
    queryKey: ['policy', 'safety'] as const,
    queryFn: (queryContext) =>
      http.getAutomaticSafety(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
export const activityQuery = (http: ReviewHttp, search: ActivitySearch) =>
  queryOptions({
    queryKey: [
      'activity',
      search.q ?? null,
      search.eventType,
      search.rangeDays,
      search.page,
      search.pageSize,
      search.result ?? null,
    ] as const,
    queryFn: (queryContext) =>
      http.getActivity(search, queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 4_000,
    retry: false,
  })
export const preparationQuery = (
  http: ReviewHttp,
  fallbackPolling: boolean | (() => boolean) = false,
) =>
  queryOptions({
    queryKey: ['review-preparation'] as const,
    queryFn: (queryContext) =>
      http.getPreparation(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 1_000,
    retry: false,
    structuralSharing: false,
    // The shell's always-mounted observer owns this singleton snapshot. Lazy
    // route consumers subscribe to that same query and must not turn a slow
    // route/chunk mount into a second startup read once the snapshot is stale.
    refetchOnMount: false,
    // The cadence survives only as the degraded fallback. While the stream is
    // up the snapshot is refetched when preparation actually advances, which is
    // both sooner than 1.5 seconds and, for an idle library, never.
    refetchInterval: (result) => {
      if (!(typeof fallbackPolling === 'function' ? fallbackPolling() : fallbackPolling))
        return false
      const value = result.state.data
      return value?.active || value?.actionable || value?.paused ? 1_500 : 15_000
    },
  })

const routeTitle = (path: string) =>
  path.startsWith('/review/')
    ? 'Review'
    : path === '/library'
      ? 'Library'
      : path === '/policy'
        ? 'Policy'
        : path === '/activity'
          ? 'Activity'
          : path === '/settings'
            ? 'Settings'
            : 'Page unavailable'

export const useLiveStream = () => {
  const { updates } = rootRoute.useRouteContext()
  return useLiveStreamState(updates)
}

export const usePreparation = () => {
  const { http, preparation, queryClient } = rootRoute.useRouteContext()
  const streamState = useLiveStream()
  const live = streamState === 'live'
  const previousSnapshot = useRef<string | null>(null)
  const debtQuery = useQuery({
    queryKey: preparationInvalidationDebtKey,
    queryFn: (): Promise<boolean> => Promise.resolve(false),
    enabled: false,
    initialData: false,
  })
  const query = useQuery(preparation)
  const reconnecting = debtQuery.data
  // TanStack Query retains the last successful snapshot while a refetch is in
  // flight or the stream is degraded.  Frames never write this cache, so this
  // is the last server-confirmed state rather than a client-side catch-up.
  const data = query.data
  const snapshot = data ? JSON.stringify(data) : null
  useEffect(() => {
    if (snapshot === null) return
    if (previousSnapshot.current === null) {
      previousSnapshot.current = snapshot
      return
    }
    if (previousSnapshot.current === snapshot) return
    previousSnapshot.current = snapshot
    // Only while polling. A snapshot that changed used to be the only sign that
    // a work might have been published, so every poll that saw a difference
    // rebuilt the Library and the attention rail. With a stream, the cutover
    // announces itself and names the work, so this cascade would be a second,
    // coarser copy of an invalidation that already arrived (#641).
    if (live) return
    void Promise.all([
      invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
      invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
      invalidateBackgroundQueries(queryClient, { queryKey: ['covers'] }),
    ])
  }, [data?.presentation?.state, live, queryClient, snapshot])
  const adoptDismissal = useCallback(
    (runId: string, value: PreparationView) => {
      const dismissed = value.presentation
      if (dismissed !== null) return false
      const current = queryClient.getQueryData<PreparationView>([
        'review-preparation',
      ])?.presentation
      if (current !== undefined && current !== null && current.run_id !== runId) return false
      queryClient.setQueryData(['review-preparation'], value)
      const preparationDebt = queryClient.getQueryData(preparationInvalidationDebtKey) === true
      void Promise.all([
        invalidateForegroundQueries(queryClient, {
          queryKey: ['review-preparation'],
          exact: true,
          refetchType: preparationDebt ? 'none' : 'active',
        }),
        invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
        invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
      ])
      return true
    },
    [queryClient],
  )
  return {
    data,
    confirmed: query.data !== undefined,
    queryClient,
    http,
    live,
    reconnecting,
    adoptDismissal,
  }
}

const connectionCopy = (code: 'tls' | 'authentication' | 'authorization' | 'unavailable') =>
  ({
    tls: 'Audiobookshelf’s secure connection failed. Check its address and certificate in Settings → Audiobookshelf.',
    authentication:
      'Audiobookshelf refused the access key. Replace it in Settings → Audiobookshelf.',
    authorization:
      'Audiobookshelf refused access to this library. Check the access key’s permissions in Audiobookshelf.',
    unavailable: 'Audiobookshelf did not answer.',
  })[code]

// When preparation checks an unavailable connection again by itself (#2186).
// A null time means no automatic check will run, so nothing is said.
const connectionWhen = (next: number | null, now: Date) =>
  next === null
    ? ''
    : next * 1000 <= now.getTime()
      ? 'Automatic check due now.'
      : `Next automatic check ${formatWhen(next, now)}.`

export const ConnectionNotice = ({
  data,
  works,
  checking,
  onCheck,
  recovered,
  onDismissRecovery,
  onControlFocusChange,
  error,
  now,
}: {
  data: PreparationView | undefined
  /** Works in Library, from the library summary; undefined until it resolves. */
  works: number | undefined
  checking: boolean
  onCheck: (connection: string) => void
  recovered: PreparationView['connections'][number] | undefined
  onDismissRecovery: () => void
  onControlFocusChange: (focused: boolean) => void
  error: Error | null
  now: Date
}) => {
  const condition = data?.connections.find((item) => item.state !== 'recovered') ?? recovered
  if (!condition) return null
  const paused = condition.state === 'recovered' ? 0 : condition.affected
  const title = data?.recovery_required
    ? 'Preparation stopped'
    : condition.state === 'checking'
      ? 'Checking library connection'
      : condition.state === 'recovered'
        ? 'Library connection recovered'
        : 'Library connection failed'
  const copy = data?.recovery_required
    ? 'Restart Mechanical Librarian to resume preparation. Prepared works can still be reviewed.'
    : condition.state === 'checking'
      ? 'Preparation is paused until the check finishes.'
      : condition.state === 'recovered'
        ? 'Preparation resumed where it stopped.'
        : `${connectionCopy(condition.code)} ${String(paused)} ${paused === 1 ? 'work is' : 'works are'} paused.`
  const when =
    data?.recovery_required || condition.state !== 'paused'
      ? ''
      : connectionWhen(condition.next_check_at, now)
  const canCheck = condition.state === 'paused' && !checking && !data?.recovery_required
  const action = condition.state === 'paused' ? 'Check connection again' : 'Checking connection…'
  return (
    <section
      className={`connection-notice is-${condition.state}`}
      aria-live="polite"
      aria-label="Library connection"
      onFocus={() => onControlFocusChange(true)}
      onBlur={() => onControlFocusChange(false)}
    >
      <div>
        <strong>{title}</strong>
        <span>
          <SettingsPathText text={copy} />
          {/*
           * The time moves after each automatic check and when it falls due;
           * inside the notice it would be announced each time, so it is its
           * own quiet region.
           */}
          {when ? (
            <>
              {' '}
              <span aria-live="off">{when}</span>
            </>
          ) : null}
        </span>
      </div>
      <dl>
        <div>
          <dt>In Library</dt>
          <dd>{works === undefined ? '…' : String(works)}</dd>
        </div>
        <div>
          <dt>Paused</dt>
          <dd>{String(paused)}</dd>
        </div>
      </dl>
      <button
        type="button"
        disabled={data?.recovery_required && condition.state !== 'recovered'}
        aria-disabled={condition.state === 'recovered' ? undefined : !canCheck}
        aria-busy={checking || undefined}
        onClick={() => {
          if (condition.state === 'recovered') onDismissRecovery()
          else if (canCheck) onCheck(condition.connection)
        }}
      >
        {condition.state === 'recovered' ? 'Dismiss' : action}
      </button>
      {error ? (
        <p>
          {uncertainWriteOutcome(error)
            ? 'No answer came back. Check whether the connection check started before checking again.'
            : refusalCopy(error, 'The connection check did not finish. Try again.')}
        </p>
      ) : null}
    </section>
  )
}

export const PreparationNotice = ({ routeIdentity }: { routeIdentity: string }) => {
  const { data, queryClient, http } = usePreparation()
  const [clock, setClock] = useState(0)
  const now = new Date()
  // One timer to the shown condition's next automatic check while it is ahead.
  const nextCheck = data?.connections.find(
    (condition) => condition.state !== 'recovered',
  )?.next_check_at
  const nextDue =
    nextCheck === undefined || nextCheck === null || nextCheck * 1000 <= now.getTime()
      ? Infinity
      : nextCheck * 1000
  useEffect(() => {
    if (!Number.isFinite(nextDue)) return
    const timer = setTimeout(() => setClock((tick) => tick + 1), timerDelay(nextDue, Date.now()))
    return () => clearTimeout(timer)
  }, [nextDue, clock])
  const connectionControlFocused = useRef(false)
  const [recovered, setRecovered] = useState<PreparationView['connections'][number] | undefined>()
  const currentRecovery = data?.connections.find(
    (condition) => condition.connection === recovered?.connection,
  )
  const acknowledgedRecovery =
    recovered &&
    (!currentRecovery ||
      (currentRecovery.state === 'recovered' &&
        currentRecovery.updated_at === recovered.updated_at))
      ? recovered
      : undefined
  const activeConnection = data?.connections.some((condition) => condition.state !== 'recovered')
  // Only a shown notice reads the summary, so Activity issues no extra read.
  const summary = useQuery({
    ...librarySummaryQuery(http),
    enabled: activeConnection === true || acknowledgedRecovery !== undefined,
  })
  useLayoutEffect(() => {
    if (activeConnection || acknowledgedRecovery || !connectionControlFocused.current) return
    connectionControlFocused.current = false
    document.querySelector<HTMLElement>('[data-route-focus]')?.focus()
  }, [acknowledgedRecovery, activeConnection])
  useEffect(() => {
    if (!recovered) return
    if (!acknowledgedRecovery) {
      queueMicrotask(() => setRecovered(undefined))
      return
    }
    const timer = window.setTimeout(() => setRecovered(undefined), 8_000)
    return () => window.clearTimeout(timer)
  }, [acknowledgedRecovery, recovered])
  const action = useMutation({
    mutationFn: (path: PreparationActionPath) => http.preparationAction(path),
    retry: false,
    onMutate: (path) => {
      setRecovered(undefined)
      const match = /^([^/]+)\/check-connection$/.exec(path)
      if (!match) return
      const encodedConnection = match[1]
      if (!encodedConnection) return
      const connection = decodeURIComponent(encodedConnection)
      const previous = queryClient.getQueryData<PreparationView>(['review-preparation'])
      queryClient.setQueryData<PreparationView>(['review-preparation'], (current) => {
        if (!current) return current
        return {
          ...current,
          connections: current.connections.map((condition) =>
            condition.connection === connection
              ? { ...condition, state: 'checking' as const, next_check_at: null }
              : condition,
          ),
        }
      })
      return { previous }
    },
    onSuccess: (result, path) => {
      if (!('schema_version' in result)) return
      const match = /^([^/]+)\/check-connection$/.exec(path)
      const encodedConnection = match?.[1]
      if (!encodedConnection) return
      const connection = decodeURIComponent(encodedConnection)
      queryClient.setQueryData(['review-preparation'], result)
      setRecovered(
        result.connections.find(
          (condition) => condition.connection === connection && condition.state === 'recovered',
        ),
      )
    },
    onError: (_error, _path, context) => {
      if (context?.previous) queryClient.setQueryData(['review-preparation'], context.previous)
    },
    onSettled: async () => {
      await invalidateForegroundQueries(queryClient, { queryKey: ['review-preparation'] })
      await Promise.all([
        invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
        invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
      ])
    },
  })
  return (
    <ConnectionNotice
      data={data}
      works={summary.data?.counts.all}
      checking={action.isPending}
      error={action.error}
      now={now}
      recovered={acknowledgedRecovery}
      onDismissRecovery={() => setRecovered(undefined)}
      onControlFocusChange={(focused) => {
        connectionControlFocused.current = focused
      }}
      onCheck={(connection) => {
        const main = document.getElementById('main-content')
        if (main) main.dataset.routeFocusIdentity = `${window.location.pathname}:${routeIdentity}`
        action.mutate(`${encodeURIComponent(connection)}/check-connection`)
      }}
    />
  )
}

/**
 * Library-level provider throttling: one entry per library and source, and one
 * Retry now that raises the recovery generation for all of them (#1282).
 *
 * The container is always mounted but is a named region only while it holds
 * entries. Its two live regions sit beside Retry now and are mounted whenever
 * the server composes the projection, so an outcome is announced into a region
 * that already exists. Empty, none of them takes any space.
 */
export const ProviderThrottleNotice = ({ settings }: { settings: SettingsView['document'] }) => {
  const { data, queryClient, http } = usePreparation()
  const container = useRef<HTMLElement>(null)
  const controlFocused = useRef(false)
  const throttling = data?.provider_throttling ?? null
  const [clock, setClock] = useState(0)
  const now = new Date()
  // Separate owner waits from routine retries; details live beside the source.
  const entries = (throttling?.entries ?? []).filter((entry) => needsYou(entry, now.getTime()))
  const targetEntry = entries.length === 1 ? entries[0] : undefined
  const candidates = targetEntry ? sourceCandidates(targetEntry, settings) : []
  const targetSource = candidates.length === 1 ? candidates[0] : undefined
  const retryable = (throttling?.entries ?? []).some((entry) => entry.deferred > 0)
  const retry = useProviderRetry(http, queryClient, throttling, 'notice')
  const pressedHere = retry.press?.origin === 'notice'
  const status = pressedHere ? retry.status : ''
  const refusal = pressedHere ? (retry.press?.refusal ?? '') : ''
  // A focused control that leaves (the notice emptied, or the command was
  // replaced) hands focus to the route's focus target, else to main, never
  // to the document body.
  useLayoutEffect(() => {
    if (!controlFocused.current) return
    const active = document.activeElement
    if (active && active !== document.body) {
      if (!container.current?.contains(active)) controlFocused.current = false
      return
    }
    controlFocused.current = false
    const main = document.getElementById('main-content')
    ;(main?.querySelector<HTMLElement>('[data-route-focus]') ?? main)?.focus({
      preventScroll: true,
    })
  })
  // One timer to the earliest change still ahead: a wait that falls due, or a
  // day-long wait that starts to need the owner.
  const nextDue = Math.min(
    nextNoticeAt(throttling?.entries ?? [], now.getTime()),
    ...entries.flatMap((entry) =>
      entry.state === 'checking' ||
      entry.state === 'dormant' ||
      entry.state === 'exhausted' ||
      entry.next_retry_at === null ||
      entry.next_retry_at * 1000 <= now.getTime()
        ? []
        : [entry.next_retry_at * 1000],
    ),
  )
  useEffect(() => {
    if (!Number.isFinite(nextDue)) return
    const timer = setTimeout(() => setClock((tick) => tick + 1), timerDelay(nextDue, Date.now()))
    return () => clearTimeout(timer)
  }, [nextDue, clock])
  return (
    <section
      ref={container}
      className={`provider-throttle-notice settings-source-status-bar${throttling?.entries.length || status || refusal ? '' : ' is-empty'}`}
      aria-label={throttling?.entries.length ? 'Source lookups waiting to retry' : undefined}
      onFocus={() => {
        controlFocused.current = true
      }}
      onBlur={(event) => {
        // A window blur keeps the element focused; only a real move clears it.
        if (event.relatedTarget !== null || document.hasFocus()) controlFocused.current = false
      }}
    >
      {throttling && throttling.entries.length > 0 ? (
        <Link
          className="settings-source-status"
          to="/settings"
          search={{ group: 'providers' }}
          hash={targetSource ? sourceRecordId(targetSource.name) : ''}
        >
          <strong>Metadata sources</strong>{' '}
          <span>
            {entries.length} {entries.length === 1 ? 'needs' : 'need'} you ·{' '}
            {throttling.entries.length - entries.length} retrying
          </span>
        </Link>
      ) : null}
      {/* Mounted whenever the projection exists, so before any outcome. */}
      {throttling ? (
        <div className="provider-throttle-retry">
          {/* Retry now acts on every library, so it shows while any waits. */}
          {entries.length > 0 && retryable && throttling.retry === 'available' ? (
            <div className="provider-throttle-command">
              <button
                type="button"
                aria-disabled={retry.busy || undefined}
                aria-busy={retry.busy || undefined}
                onClick={retry.start}
              >
                {retry.busy ? 'Retrying…' : 'Retry now'}
              </button>
              <small>Retries the waiting lookups in every library.</small>
            </div>
          ) : entries.length > 0 && retryable && throttling.retry === 'managed_by_file' ? (
            <p className="provider-throttle-file">{fileManagedRetry}</p>
          ) : null}
          <p
            className="provider-throttle-outcome provider-throttle-status"
            role="status"
            data-outcome={status === retryRecovered ? 'recovered' : undefined}
          >
            {status}
          </p>
          <p className="provider-throttle-outcome provider-throttle-refusal" role="alert">
            {refusal}
          </p>
        </div>
      ) : null}
    </section>
  )
}

// A route showing a retained read is not yet loaded, so the shell holds its announcement.
const RetainingContext = createContext<(retaining: boolean) => void>(() => undefined)
const useAnnounceRetaining = (retaining: boolean) => {
  const setRetaining = useContext(RetainingContext)
  useLayoutEffect(() => {
    setRetaining(retaining)
    return () => setRetaining(false)
  }, [setRetaining, retaining])
}
// The brand leads to Library too, but the Library nav link is the one current
// page; TanStack marks every active link current, so the brand drops it (#1488).
const BrandLink = createLink((props: ComponentPropsWithRef<'a'>) => (
  <a {...props} aria-current={undefined} />
))
const Shell = () => {
  const [sourceRequest, setSourceRequest] = useState<{ opener: HTMLElement } | null>(null)
  const { store, keys } = useDraftStore()
  const draftHint = (dirty: boolean) => (dirty ? 'unsaved-draft' : undefined)
  const masthead = useRef<HTMLElement>(null)
  const main = useRef<HTMLElement>(null)
  const previousPath = useRef('')
  const popNavigation = useRef(false)
  const navigation = useRouterState({
    select: (state) => ({ href: state.location.href, status: state.status }),
  })
  // A review is part of Library, as is the attention rail, so Library stays the
  // current destination while a review is open.
  const libraryCurrent = useRouterState({
    select: (state) => /^\/library(?:\/|$)|^\/review\//.test(state.location.pathname),
  })
  const { http, queryClient, updates } = rootRoute.useRouteContext()
  useLiveInvalidation(updates, queryClient)
  // The one preparation observer in the shell; the masthead control reads it.
  const preparation = usePreparation()
  const streamState = useLiveStreamState(updates)
  const appearance = useQuery({
    queryKey: ['appearance'] as const,
    queryFn: (queryContext) =>
      http.getAppearance(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
  const path = new URL(navigation.href, window.location.origin).pathname
  const title = routeTitle(path)
  const [mismatch, setMismatch] = useState(false)
  const [retaining, setRetaining] = useState(false)
  const [shellError, setShellError] = useState('')
  // An unconfirmed sign-out is a warning, not a failure: it may have worked.
  const [shellUncertain, setShellUncertain] = useState(false)
  useEffect(() => {
    const listener = () => setMismatch(true)
    addEventListener('ml:build-mismatch', listener)
    return () => removeEventListener('ml:build-mismatch', listener)
  }, [])
  useEffect(() => {
    const preference = appearance.data?.reduced_motion
    if (preference === 'always_reduced')
      document.documentElement.dataset.reducedMotion = 'always-reduced'
    else delete document.documentElement.dataset.reducedMotion
  }, [appearance.data?.reduced_motion])
  useLayoutEffect(() => {
    const mastheadElement = masthead.current
    if (!mastheadElement) return
    const root = document.documentElement
    // The masthead sticks only while it takes at most a sixth of the
    // viewport. Taller -- a phone, a short window, enlarged text -- it scrolls
    // away with the page, so it never covers what the owner reads or focuses.
    const updateMastheadClearance = () => {
      const height = mastheadElement.getBoundingClientRect().height
      root.style.setProperty('--masthead-clearance', `${(height + 8).toString()}px`)
      if (height > window.innerHeight / 6) root.dataset.masthead = 'static'
      else delete root.dataset.masthead
    }
    updateMastheadClearance()
    addEventListener('resize', updateMastheadClearance)
    const observer = 'ResizeObserver' in window ? new ResizeObserver(updateMastheadClearance) : null
    observer?.observe(mastheadElement)
    return () => {
      observer?.disconnect()
      removeEventListener('resize', updateMastheadClearance)
      root.style.removeProperty('--masthead-clearance')
      delete root.dataset.masthead
    }
  }, [])
  useEffect(() => {
    const listener = () => {
      popNavigation.current = true
    }
    addEventListener('popstate', listener)
    return () => removeEventListener('popstate', listener)
  }, [])
  useEffect(() => {
    if (navigation.status !== 'idle') return
    document.title = `${title} · Mechanical Librarian`
    const changed = previousPath.current !== path
    previousPath.current = path
    const held = document.activeElement
    const focusAlreadyInsideRoute = held !== null && main.current?.contains(held) === true
    const frame = requestAnimationFrame(() => {
      if (changed && !focusAlreadyInsideRoute && document.activeElement === held) {
        const target =
          main.current?.querySelector<HTMLElement>('[data-route-focus]') ?? main.current
        target?.focus({ preventScroll: true })
      }
      if (changed && !popNavigation.current) window.scrollTo({ top: 0 })
      popNavigation.current = false
      main.current?.setAttribute('data-restored-path', path)
      dispatchEvent(new Event('ml:route-restored'))
    })
    return () => cancelAnimationFrame(frame)
  }, [navigation.status, path, title])
  const signOut = async () => {
    setShellError('')
    setShellUncertain(false)
    const failure = await http.logout().catch((error: unknown) => error)
    // A session already gone is signed out too (#1588).
    if (!failure || failure instanceof SessionExpiredError) window.location.assign('/login')
    else if (!(failure instanceof BuildMismatchError)) {
      const uncertain = uncertainWriteOutcome(failure)
      setShellUncertain(uncertain)
      setShellError(
        uncertain
          ? 'No answer came back. Reload the page, and sign out again if you are still signed in.'
          : refusalCopy(failure, 'Sign out failed. Try again.'),
      )
    }
  }
  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">
        Skip to content
      </a>
      <header ref={masthead} className="masthead">
        <BrandLink
          to="/library"
          search={{ lens: 'all' }}
          className="brand"
          aria-label="Mechanical Librarian"
        >
          <span className="brand-mark" aria-hidden="true">
            ML
          </span>
          <span>Mechanical Librarian</span>
        </BrandLink>
        <nav aria-label="Primary workspace">
          <Link
            to="/library"
            aria-describedby={draftHint([...keys].some((key) => key.startsWith('field:')))}
            search={{ lens: 'all' }}
            activeOptions={{ includeSearch: false }}
            aria-current={libraryCurrent ? 'page' : undefined}
          >
            Library
          </Link>
          <Link
            to="/policy"
            aria-describedby={draftHint(keys.has('policy'))}
            search={{ section: 'identity' }}
            activeProps={{ 'aria-current': 'page' }}
          >
            Policy
          </Link>
          <Link
            to="/activity"
            search={{ eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 }}
            activeProps={{ 'aria-current': 'page' }}
          >
            Activity
          </Link>
          <Link
            to="/settings"
            aria-describedby={draftHint(keys.has('settings'))}
            search={{ group: 'connection' }}
            activeOptions={{ includeSearch: false }}
            activeProps={{ 'aria-current': 'page' }}
          >
            Settings
          </Link>
        </nav>
        <span id="unsaved-draft" hidden>
          Unsaved draft in this tab
        </span>
        {/* Status has a slot of its own, so a notice arriving moves nothing else. */}
        <div className="shell-status">
          <LiveStreamNotice state={streamState} />
          <BackgroundActivity
            data={preparation.data}
            http={http}
            queryClient={queryClient}
            sourceRequest={sourceRequest}
          />
        </div>
        <div className="shell-actions">
          <ThemeControl />
          <IconButton className="sign-out" label="Sign out" onClick={() => void signOut()}>
            <DoorIcon />
          </IconButton>
        </div>
      </header>
      <p className="navigation-status" role="status" aria-live="polite">
        {navigation.status === 'idle' && !retaining ? `${title} loaded` : `Loading ${title}`}
      </p>
      {shellError ? (
        <p className={shellUncertain ? 'shell-error is-uncertain' : 'shell-error'} role="alert">
          {shellError}
        </p>
      ) : null}
      {mismatch ? (
        <section className="build-mismatch" role="alert">
          <strong>Mechanical Librarian was updated.</strong>
          <span>Reload to keep working. This tab cannot save changes until it reloads.</span>
          <button onClick={() => window.location.reload()}>Reload</button>
        </section>
      ) : null}
      <main id="main-content" ref={main} tabIndex={-1} aria-busy={navigation.status !== 'idle'}>
        <Suspense fallback={<RoutePending title={title} />}>
          <RetainingContext.Provider value={setRetaining}>
            <DraftContext.Provider value={store}>
              <DraftKeysContext.Provider value={keys}>
                <SourceDetailsContext.Provider value={(opener) => setSourceRequest({ opener })}>
                  <Outlet />
                </SourceDetailsContext.Provider>
              </DraftKeysContext.Provider>
            </DraftContext.Provider>
          </RetainingContext.Provider>
        </Suspense>
      </main>
    </div>
  )
}

const rootRoute = createRootRouteWithContext<RouterContext>()({
  component: Shell,
  pendingComponent: RoutePending,
  errorComponent: RouteFailure,
  notFoundComponent: DirectEntryFallback,
})
const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: () => <Navigate to="/library" search={{ lens: 'all' }} replace />,
})
// Library shows Works, Covers, Duplicates, Names, Genres or File health; each
// view owns its own reads (#1633, #1342, #1522, #1347, #1343). The visit spans them all, so time spent on
// covers keeps it going (#1351).
const LibraryRouteComponent = () => {
  const { http } = rootRoute.useRouteContext()
  const showListing = useLibraryVisit(http)
  const view = libraryRoute.useSearch().view
  return view !== undefined ? (
    <Suspense fallback={<RoutePending title="Library" />}>
      {view === 'covers' ? (
        <CoversView />
      ) : view === 'duplicates' ? (
        <DuplicatesView />
      ) : view === 'names' ? (
        <NamesView />
      ) : view === 'genres' ? (
        <GenresView />
      ) : (
        <FileHealthView />
      )}
    </Suspense>
  ) : (
    <LibraryWorksRoute showListing={showListing} />
  )
}
const LibraryWorksRoute = ({ showListing }: { showListing: ShowLibraryListing }) => {
  const { http } = rootRoute.useRouteContext()
  const search = libraryRoute.useSearch()
  // The open work's read starts before the collection reads, under the key the
  // page reads it by, so its choice renders from it while Library and Attention
  // are still pending once the page opens (#2117).
  useQuery({
    ...detailQuery(http, search.preview ?? ''),
    enabled: Boolean(search.preview) && !search.preparation,
  })
  const query = useRetainedQuery(libraryQuery(http, search))
  const handoff = useQuery(handoffConsentQuery(http))
  const names = useLibraryName(http, handoffNeedsLibraryNames(handoff.data))
  const [railRetaining, setRailRetaining] = useState(false)
  useAnnounceRetaining(query.isPlaceholderData || railRetaining)
  // Library waits for the handoff's read to settle once, either way, and for
  // the library names the notice states, so the notice above the works is
  // there when they are and never moves them. A read that failed has settled
  // even while a later mount retries it, and a failed names read falls through.
  // Once open, Library never returns to pending: a later read only updates.
  const [opened, setOpened] = useState(false)
  const settling = (!handoff.dataUpdatedAt && !handoff.errorUpdatedAt) || !names.ready
  if (!opened && !settling) setOpened(true)
  if (!opened && settling) return <RoutePending title="Library" />
  return (
    <LibraryPage
      data={query.data}
      retained={query.isPlaceholderData}
      onRailRetaining={setRailRetaining}
      pending={query.isPending}
      fetching={query.isFetching}
      failed={query.isError}
      error={query.error}
      retry={() => query.refetch()}
      showListing={showListing}
    />
  )
}
const DiagnosticRouteComponent = () => {
  const { reviewCaseId } = detailRoute.useParams()
  const { http } = rootRoute.useRouteContext()
  const search = normalizeDetailSearch(detailRoute.useSearch())
  const detail = useRetainedQuery(detailQuery(http, reviewCaseId))
  useAnnounceRetaining(detail.isPlaceholderData)
  const backSearch = normalizeLibrarySearch({ ...search, preview: reviewCaseId })
  const problem =
    detail.error instanceof ApiError && detail.error.code === 'not_found'
      ? 'This work has nothing to review.'
      : detail.error instanceof ApiError && detail.error.code === 'stale'
        ? 'This review is out of date. Go back to the work to open the current one.'
        : 'Reload the page. If it still fails, restart Mechanical Librarian.'
  return (
    <div className="diagnostic-route" aria-busy={detail.isPlaceholderData || undefined}>
      <Link className="diagnostic-back-to-work" to="/library" search={backSearch}>
        <span aria-hidden="true">←</span> Back to work
      </Link>
      {detail.isPending ? (
        <section aria-busy="true" className="diagnostic-state" data-route-focus tabIndex={-1}>
          <h1>Loading the review…</h1>
        </section>
      ) : detail.isError ? (
        <section className="diagnostic-state diagnostic-failure" data-route-focus tabIndex={-1}>
          <h1>The review could not be opened</h1>
          <p role="alert">{problem}</p>
        </section>
      ) : (
        <Suspense
          fallback={
            <section aria-busy="true" className="diagnostic-state" data-route-focus tabIndex={-1}>
              <h1>Loading the review…</h1>
            </section>
          }
        >
          <DetailPage data={detail.data} />
        </Suspense>
      )}
    </div>
  )
}
export const libraryRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/library',
  validateSearch: normalizeLibrarySearch,
  // Each route component preloads its page chunk on intent through the lazy wrapper.
  component: Object.assign(LibraryRouteComponent, {
    preload: () => (
      LibraryPage.preload?.(),
      CoversView.preload?.(),
      DuplicatesView.preload?.(),
      NamesView.preload?.(),
      GenresView.preload?.(),
      FileHealthView.preload?.()
    ),
  }),
})
export const detailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/review/$reviewCaseId',
  validateSearch: normalizeDetailSearch,
  component: Object.assign(DiagnosticRouteComponent, { preload: () => DetailPage.preload?.() }),
})
export interface PolicyCritical {
  state: PolicyStateView
  posture: PreviewPostureView
  safety: AutomaticSafetyView
}
const PolicyRouteComponent = () => {
  const { http } = rootRoute.useRouteContext()
  const state = useQuery(policyStateQuery(http))
  const posture = useQuery(previewPostureQuery(http))
  const safety = useQuery(safetyQuery(http))
  const error = state.error ?? posture.error ?? safety.error
  if (error instanceof SessionExpiredError) return null
  if (error)
    return (
      <RouteFailure
        error={error}
        reset={() => {
          void state.refetch()
          void posture.refetch()
          void safety.refetch()
        }}
        title="Policy"
      />
    )
  if (!state.data || !posture.data || !safety.data) return <RoutePending title="Policy" />
  return <PolicyPage data={{ state: state.data, posture: posture.data, safety: safety.data }} />
}
export const policyRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/policy',
  validateSearch: normalizePolicySearch,
  component: Object.assign(PolicyRouteComponent, { preload: () => PolicyPage.preload?.() }),
})
const ActivityRouteComponent = () => {
  const { http } = rootRoute.useRouteContext()
  const search = activityRoute.useSearch()
  const query = useQuery(activityQuery(http, search))
  if (!query.data) {
    if (query.isError)
      return <RouteFailure error={query.error} reset={() => undefined} title="Activity" />
    return <RoutePending title="Activity" />
  }
  return <ActivityPage initial={query.data} />
}
export const activityRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/activity',
  validateSearch: normalizeActivitySearch,
  loaderDeps: ({ search }) => search,
  preload: false,
  loader: ({ context, deps, abortController, cause }) =>
    cause === 'enter'
      ? undefined
      : context.queryClient.query({
          ...activityQuery(context.http, deps),
          queryFn: (queryContext) =>
            context.http.getActivity(deps, abortController.signal, queryWorkClass(queryContext)),
          staleTime: 'static',
        }),
  pendingMs: Infinity,
  pendingComponent: () => <RoutePending title="Activity" />,
  errorComponent: (props) => <RouteFailure {...props} title="Activity" />,
  component: Object.assign(ActivityRouteComponent, { preload: () => ActivityPage.preload?.() }),
})
export const settingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings',
  validateSearch: normalizeSettingsSearch,
  component: SettingsPage,
})
const routeTree = rootRoute.addChildren([
  indexRoute,
  libraryRoute,
  detailRoute,
  policyRoute,
  activityRoute,
  settingsRoute,
])

export const useReviewContext = () => rootRoute.useRouteContext()

export const createApplicationRouter = (
  http: ReviewHttp,
  queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false },
      mutations: { retry: false },
    },
  }),
  history?: ReturnType<typeof createMemoryHistory>,
  updates?: LiveUpdateStream,
) => {
  const preparation = preparationQuery(
    http,
    () =>
      updates === undefined ||
      (updates.hasBeenLive !== true && updates.state !== 'live') ||
      (updates.state === 'live' &&
        queryClient.getQueryData(preparationInvalidationDebtKey) === true),
  )
  return createRouter({
    routeTree,
    context: { http, queryClient, preparation, ...(updates ? { updates } : {}) },
    ...(history ? { history } : {}),
    defaultPreload: 'intent',
    defaultPreloadStaleTime: 15_000,
    defaultPendingMs: 140,
    defaultPendingMinMs: 220,
    scrollRestoration: true,
  })
}
export type ApplicationRouter = ReturnType<typeof createApplicationRouter>
declare module '@tanstack/react-router' {
  interface Register {
    router: ApplicationRouter
  }
}
