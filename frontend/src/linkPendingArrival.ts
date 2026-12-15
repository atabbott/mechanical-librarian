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

// A read that fails as the options arrive is tried again this often, each the
// Library's own spacing apart; then the next frame, focus or return asks.
const maxRetries = 3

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
  // The refused case the page reports as it always has: its work `ended` with no
  // case, or what replaced it could not be read, which is still asked about.
  const [released, setReleased] = useState<{ caseId: string; ended: boolean } | null>(null)
  if (released !== null && released.caseId === preview && !read.isError) setReleased(null)

  const openedAs = preview === undefined ? '' : (origins[preview] ?? preview)
  const listed = works.find((work) => preview !== undefined && work.reviewCaseId === preview)
  if (listed && (known?.openedAs !== openedAs || known.workId !== listed.workId))
    setKnown({ openedAs, workId: listed.workId })

  const pending = read.data?.linkPending ?? null
  const letGo = released !== null && released.caseId === preview
  const following = pending !== null && preview !== undefined && !(letGo && released.ended)
  const refused = following && read.isError && replaced(read.error)
  // The old case can be refused before its successor is found. What is on
  // screen holds meanwhile, so an arrival never passes through an error.
  const held = refused && !letGo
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

  // Asks again now; `news` asks only when the last ask ran out of retries.
  const ask = useRef<((news?: 'news') => void) | null>(null)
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
    let retries = 0
    let unanswered = false
    const { queryKey } = detailQuery(http, preview)
    const caseRefused = () => {
      const state = queryClient.getQueryState(queryKey)
      return state?.status === 'error' && replaced(state.error)
    }
    const settle = async (readCase: boolean) => {
      // Refused before this asks, the case has no other read to wait for.
      const gone = caseRefused()
      let successor = await http.getCaseSuccessor(preview)
      if (successor === null && (readCase || gone) && !ended()) {
        if (!gone) {
          const before = queryClient.getQueryData<CaseDetailView>(queryKey)
          try {
            const now = await queryClient.query({ ...detailQuery(http, preview), staleTime: 0 })
            // The work's row says the failure too, so it is read with it.
            if (now.linkPending?.recovery !== before?.linkPending?.recovery)
              void refreshLists().catch(() => undefined)
            return
          } catch (error) {
            if (!replaced(error)) throw error
          }
          // Replaced between the two reads, or ended with no case.
          successor = await http.getCaseSuccessor(preview)
        }
        if (successor === null && !ended()) {
          await refreshLists().catch(() => undefined)
          if (!ended()) setReleased({ caseId: preview, ended: true })
          return
        }
      }
      if (successor === null || ended()) return
      const next = await queryClient.query({ ...detailQuery(http, successor), staleTime: 0 })
      // Replaced again meanwhile: asked again, the server names the newest.
      if (!next.current) throw new Error('replaced')
      if (!ended()) await arrive(preview, successor)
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
        retries = 0
      } catch {
        if (retries < maxRetries) {
          retries += 1
          request(readCase)
        } else {
          // A case already refused has nothing left to show, so the page
          // reports it meanwhile.
          retries = 0
          unanswered = true
          if (!ended() && caseRefused()) setReleased({ caseId: preview, ended: false })
        }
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
      unanswered = false
      owed = readCase || owed === 'case' ? 'case' : 'successor'
      plan()
    }
    const news = () => {
      if (unanswered) request(true)
    }
    ask.current = (only) => (only ? news() : request(true))
    request(true)
    const unsubscribe = updates?.subscribe((update) => {
      news()
      if (update.topic === 'activity') return
      if (update.topic === 'preparation') {
        preparationOwed = true
        // A new attempt after a failed one is announced by this frame alone.
        if (queryClient.getQueryData<CaseDetailView>(queryKey)?.linkPending?.recovery) request(true)
        else plan()
      } else request(update.subject === null || update.subject === preview)
    })
    const shown = () => {
      if (document.visibilityState !== 'hidden') request(true)
    }
    document.addEventListener('visibilitychange', shown)
    window.addEventListener('focus', news)
    return () => {
      stopped = true
      ask.current = null
      if (timer !== null) window.clearTimeout(timer)
      unsubscribe?.()
      document.removeEventListener('visibilitychange', shown)
      window.removeEventListener('focus', news)
    }
  }, [following, http, preview, queryClient, updates])
  // A refused read is asked about at once, the page's own Try again included,
  // and so is each poll without a stream.
  useEffect(() => {
    if (refused) ask.current?.()
  }, [refused, read.errorUpdateCount])
  useEffect(() => {
    ask.current?.(updates?.state === 'live' ? 'news' : undefined)
  }, [preparation, updates, works])
  // A frame names the open case, or every case, when its link changes. Where
  // no stream gets through, Library is polled and the case is not, so its row is
  // what says so.
  const missed = read.isSuccess && pending === null && unread(listed)
  useEffect(() => {
    if (!missed || preview === undefined) return
    void invalidateBackgroundQueries(queryClient, {
      queryKey: ['review-case', preview],
      exact: true,
    })
  }, [missed, preview, queryClient, works])

  return { detail, pending: following && !letGo ? pending : null, openedAs, row }
}
