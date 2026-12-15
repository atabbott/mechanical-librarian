// Bringing an open work's new options in place (#2219). While no preparation
// has read its current book link, this asks what became of the open case:
// replaced, so the page shows the case that replaced it without reopening the
// work; still waiting, so it says why; or ended with no case, so the Library
// says so as it always has. It asks on the stream's own frames, which an idle
// owner's Library refresh does not wait on, and reads nothing once the options
// are there.
import type { QueryClient, UseQueryResult } from '@tanstack/react-query'
import type { UseNavigateResult } from '@tanstack/react-router'
import { useEffect, useEffectEvent, useRef, useState } from 'react'
import type { RefObject } from 'react'

import { ApiError } from './api/http'
import type { CaseDetailView, LibraryWorkView, ReviewHttp } from './api/http'
import { coalesceMilliseconds, libraryRefreshMilliseconds } from './liveInvalidation'
import { invalidateBackgroundQueries } from './queryWork'
import { detailQuery } from './router'
import type { RouterContext } from './router'

// A superseded case is refused as stale, and one whose work is gone as missing.
const replaced = (error: unknown) =>
  error instanceof ApiError && (error.code === 'stale' || error.code === 'not_found')

// The link states of a row whose link no preparation has read.
const unread = (row: LibraryWorkView | undefined) =>
  row?.link?.state === 'preparing' || row?.link?.state === 'preparation_failed'

export const useLinkPendingArrival = ({
  preview,
  read,
  works,
  openField,
  preparation,
  http,
  updates,
  queryClient,
  navigate,
}: {
  /** The URL's selected case, and its read. */
  preview: string | undefined
  read: UseQueryResult<CaseDetailView>
  /** The URL's own works. */
  works: readonly LibraryWorkView[]
  /** The destination of the field on screen. */
  openField: RefObject<string | undefined>
  /** Preparation's snapshot: with no live stream, its change is the only news. */
  preparation: unknown
  http: ReviewHttp
  updates: RouterContext['updates']
  queryClient: QueryClient
  navigate: UseNavigateResult<'/library'>
}) => {
  // The case each followed case was opened as, so the page treats the two as
  // one work: focus, scroll and what the owner opened all stay.
  const [origins, setOrigins] = useState<Readonly<Record<string, string>>>({})
  const [known, setKnown] = useState<{ openedAs: string; workId: string } | null>(null)
  // The case whose follow ended, which the page then reports as it always has.
  const [released, setReleased] = useState<string | null>(null)
  if (released !== null && released === preview && !read.isError) setReleased(null)

  const openedAs = preview === undefined ? '' : (origins[preview] ?? preview)
  const listed = works.find((work) => preview !== undefined && work.reviewCaseId === preview)
  if (listed && (known?.openedAs !== openedAs || known.workId !== listed.workId))
    setKnown({ openedAs, workId: listed.workId })

  const pending = read.data?.linkPending ?? null
  const following = pending !== null && preview !== undefined && released !== preview
  // The old case can be refused before its successor is found. What is on
  // screen holds meanwhile, so an arrival never passes through an error.
  const held = following && read.isError && replaced(read.error)
  const detail =
    held && read.isRefetchError
      ? ({
          ...read,
          error: null,
          isError: false,
          isRefetchError: false,
          isSuccess: true,
          status: 'success',
        } as UseQueryResult<CaseDetailView>)
      : read
  // Until Library lists the new case, the work's row is found by its work.
  const row =
    listed ??
    (known?.openedAs === openedAs && (following || openedAs !== preview)
      ? works.find((work) => work.workId === known.workId)
      : undefined)

  const refreshLists = useEffectEvent(() =>
    Promise.all(
      [['library'], ['attention']].map((queryKey) =>
        invalidateBackgroundQueries(queryClient, { queryKey }),
      ),
    ),
  )
  const arrive = useEffectEvent(async (from: string, successor: string) => {
    void refreshLists().catch(() => undefined)
    setOrigins((current) => ({ ...current, [successor]: current[from] ?? from }))
    const shown = openField.current
    await navigate({
      replace: true,
      resetScroll: false,
      search: (current) =>
        current.preview === from
          ? {
              ...current,
              preview: successor,
              ...(current.field === undefined && shown ? { field: shown } : {}),
            }
          : current,
    })
  })

  const ask = useRef<(() => void) | null>(null)
  useEffect(() => {
    if (!following) return
    let stopped = false
    // Read through a call: the cleanup sets it while a read waits.
    const ended = () => stopped
    let running = false
    let timer: number | null = null
    let askedAt = Number.NEGATIVE_INFINITY
    // What is owed: only whether the case was replaced, or its own read too.
    let owed: 'nothing' | 'successor' | 'case' = 'nothing'
    let preparationOwed = false
    const { queryKey } = detailQuery(http, preview)
    const settle = async (readCase: boolean) => {
      let successor = await http.getCaseSuccessor(preview)
      if (successor === null && readCase && !ended()) {
        const before = queryClient.getQueryData<CaseDetailView>(queryKey)
        try {
          const now = await queryClient.query({ ...detailQuery(http, preview), staleTime: 0 })
          // The work's row carries the failure's next step, so it is read with it.
          if (now.linkPending?.preparationFailed !== before?.linkPending?.preparationFailed)
            void refreshLists().catch(() => undefined)
          return
        } catch (error) {
          if (!replaced(error)) throw error
        }
        // Replaced between the two reads, or ended with no case.
        successor = await http.getCaseSuccessor(preview)
        if (successor === null && !ended()) {
          await refreshLists().catch(() => undefined)
          if (!ended()) setReleased(preview)
          return
        }
      }
      if (successor === null || ended()) return
      const next = await queryClient.query({ ...detailQuery(http, successor), staleTime: 0 })
      if (next.current && !ended()) await arrive(preview, successor)
    }
    const run = async () => {
      timer = null
      if (ended() || document.visibilityState === 'hidden') return
      const readCase = owed === 'case'
      const asked = owed !== 'nothing'
      owed = 'nothing'
      running = true
      askedAt = performance.now()
      // Paused shows here, so its snapshot is read even while the owner is idle.
      if (preparationOwed)
        void invalidateBackgroundQueries(queryClient, {
          queryKey: ['review-preparation'],
          exact: true,
        })
      preparationOwed = false
      try {
        if (asked) await settle(readCase)
      } catch {
        // The next frame asks again. A case already refused has nothing left
        // to show, so the page says so and offers its own retry.
        if (!ended() && queryClient.getQueryState(queryKey)?.status === 'error')
          setReleased(preview)
      } finally {
        running = false
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- a frame can arrive while this waits.
        if (owed !== 'nothing' || preparationOwed) plan()
      }
    }
    const plan = () => {
      if (stopped || running || timer !== null) return
      timer = window.setTimeout(
        () => void run(),
        Math.max(coalesceMilliseconds, askedAt + libraryRefreshMilliseconds - performance.now()),
      )
    }
    const request = (readCase: boolean) => {
      owed = readCase || owed === 'case' ? 'case' : 'successor'
      plan()
    }
    ask.current = () => request(true)
    request(true)
    const unsubscribe = updates?.subscribe((update) => {
      if (update.topic === 'activity') return
      if (update.topic === 'preparation') {
        preparationOwed = true
        // A new attempt after a failed one is announced by this frame alone.
        if (queryClient.getQueryData<CaseDetailView>(queryKey)?.linkPending?.preparationFailed)
          request(true)
        else plan()
      } else request(update.subject === null || update.subject === preview)
    })
    const shown = () => {
      if (document.visibilityState !== 'hidden') request(true)
    }
    document.addEventListener('visibilitychange', shown)
    return () => {
      stopped = true
      ask.current = null
      if (timer !== null) window.clearTimeout(timer)
      unsubscribe?.()
      document.removeEventListener('visibilitychange', shown)
    }
  }, [following, http, preview, queryClient, updates])
  // A refused read is asked about at once, and so is each poll without a stream.
  useEffect(() => {
    if (held) ask.current?.()
  }, [held])
  useEffect(() => {
    if (updates?.state !== 'live') ask.current?.()
  }, [preparation, updates, works])
  // An identifiers file names no work in its frame, so the row is what says the
  // open case's link changed.
  const missed = read.isSuccess && pending === null && unread(listed)
  useEffect(() => {
    if (!missed || preview === undefined) return
    void invalidateBackgroundQueries(queryClient, {
      queryKey: ['review-case', preview],
      exact: true,
    })
  }, [missed, preview, queryClient, works])

  return { detail, pending: following ? pending : null, openedAs, row }
}
