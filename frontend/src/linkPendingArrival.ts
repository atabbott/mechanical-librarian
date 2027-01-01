// Bringing an open work's new options in place (#2219). While no preparation
// has read its current book link, this asks what became of the open case:
// replaced, so the page shows the case that replaced it without reopening the
// work; still waiting, so it says why; or ended with no case, so the page shows
// the work as it opens without one (#2220). A work opened with no case is
// brought its first one the same way. It asks on the stream's own frames, which
// an idle owner's Library refresh does not wait on, and reads nothing once the
// options are there.
import type { QueryClient, UseQueryResult } from '@tanstack/react-query'
import type { UseNavigateResult } from '@tanstack/react-router'
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import type { RefObject } from 'react'

import { ApiError } from './api/http'
import type { CaseDetailView, LibraryWorkView, ReviewHttp, WorkAddress } from './api/http'
import { ownerLinkKey } from './findThisBook'
import { focusFieldHeading } from './focus'
import { coalesceMilliseconds, libraryRefreshMilliseconds } from './liveInvalidation'
import { invalidateBackgroundQueries } from './queryWork'
import { detailQuery } from './router'
import type { RouterContext } from './router'

// A work with no case is addressed by its report.
const addressOf = ({ detailUrl }: LibraryWorkView): WorkAddress | undefined => {
  const named = detailUrl ? new URL(detailUrl, 'http://local').searchParams : undefined
  const connection = named?.get('connection')
  const library = named?.get('library')
  const item = named?.get('item')
  return connection && library && item ? { connection, library, item } : undefined
}

const linkDialog = () => document.querySelector('.find-book-dialog')

// A superseded case is refused as stale, and one whose work is gone as missing.
const replaced = (error: unknown) =>
  error instanceof ApiError && (error.code === 'stale' || error.code === 'not_found')

// The link states of a row whose link no preparation has read.
const unread = (row: { link: { state: string } | null } | undefined) =>
  row?.link?.state === 'preparing' || row?.link?.state === 'preparation_failed'

// A read that fails as the options arrive is tried again this often, each the
// Library's own spacing apart; then the next frame, focus or return asks.
const maxRetries = 3

// Library's search takes this much text, and reads any run of spaces as one
// plain one. An item id is any text, so its longest part that stays as it is
// is what finds it.
const searchFor = (itemId: string) =>
  itemId
    .split(/\s{2,}|[^\S ]/u)
    .reduce((longest, part) => (part.length > longest.length ? part : longest))
    .slice(0, 128)

export const useLinkPendingArrival = ({
  preview,
  caseless,
  keepWork,
  read,
  works,
  openField,
  preparation,
  http,
  updates,
  queryClient,
  navigate,
  recordMove,
}: {
  /** The URL's selected case, and its read. */
  preview: string | undefined
  /** The work the URL selects instead, as last listed with no case. */
  caseless: LibraryWorkView | undefined
  /** Holds a work with no case open, whatever the list on screen holds. */
  keepWork: (work: LibraryWorkView) => void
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
  /** Tells the page the open case was replaced. */
  recordMove: (predecessor: string, successor: string) => void
}) => {
  // The case each followed case was opened as, so the page treats the two as
  // one work: focus, scroll and what the owner opened all stay.
  const [origins, setOrigins] = useState<Readonly<Record<string, string>>>({})
  const [known, setKnown] = useState<{ openedAs: string; workId: string } | null>(null)
  // The refused case the page reports as it always has: its work `ended` and is
  // not in Library, or what replaced it could not be read, which is still asked
  // about.
  const [released, setReleased] = useState<{ caseId: string; ended: boolean } | null>(null)
  if (released !== null && released.caseId === preview && !read.isError) setReleased(null)

  const work = preview === undefined ? caseless?.workId : undefined
  const opened = preview ?? work ?? ''
  const openedAs = origins[opened] ?? opened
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
  // Until Library lists the new case, the work's row is found by its work, which
  // a work with no case was opened as.
  const knownWork = known?.openedAs === openedAs ? known.workId : openedAs
  const row =
    listed ??
    (preview !== undefined && (following || openedAs !== preview)
      ? works.find((item) => item.workId === knownWork)
      : undefined)
  // An open work with no case is followed whatever its row says: the row can be
  // out of date, hidden by a search or gone from the lens.
  const listedCase = works.find((item) => work !== undefined && item.workId === work)?.reviewCaseId
  // Frames about other works keep coming through a scan, and a search reads the
  // whole library. So the work's own link says first whether it has been read.
  // A case is recorded with the report it was made from, so one search settles
  // each report: only this work's next preparation asks for another.
  const searched = useRef<string | null>(null)
  const find = useEffectEvent(
    async (itemId: string, wanted: (item: LibraryWorkView) => boolean, left: () => boolean) => {
      const q = searchFor(itemId)
      // Other works can match the same text, so only the last page says that
      // this one is not there.
      let cursor: string | undefined
      do {
        if (left()) throw new Error('left')
        const search = { lens: 'all' as const, q, ...(cursor ? { cursor } : {}) }
        const found = await http.getLibrary(search, undefined, 'background')
        const first = found.works.find(wanted)
        if (first) return first
        cursor = found.nextCursor
      } while (cursor)
      return undefined
    },
  )
  const firstCase = useEffectEvent(async (left: () => boolean) => {
    if (listedCase) return listedCase
    const address = caseless && addressOf(caseless)
    if (!address || !caseless.detailUrl) return undefined
    // Kept where the case's own pill reads it, so it is there to take the focus.
    const view = await queryClient.query({
      queryKey: ownerLinkKey(address),
      queryFn: ({ signal }) => http.getOwnerLinkView(address, signal, 'background'),
      staleTime: 0,
    })
    if (!view.link || unread(view)) return undefined
    const { reportId } = await http.getReportDetail(caseless.detailUrl, undefined, 'background')
    const read = `${work ?? ''} ${view.link.link_row_id} ${view.link.state} ${reportId}`
    if (searched.current === read) return undefined
    const first = await find(
      address.item,
      (item) => item.workId === work && item.reviewCaseId !== undefined,
      left,
    )
    if (!first) searched.current = read
    return first?.reviewCaseId
  })

  const refreshLists = useEffectEvent(() =>
    Promise.all(
      [['library'], ['attention']].map((queryKey) =>
        invalidateBackgroundQueries(queryClient, { queryKey }),
      ),
    ),
  )
  // A work's page with no case is replaced whole, and its row can leave the lens.
  // Focus lost with either goes to the case's own pill, or to the work's header.
  // Focus lost with a case's options, or with the line that stands for them,
  // goes to the open field's name.
  const waiting = following && !letGo
  const focused = useRef<{
    element: Element
    openedAs: string
    caseless: boolean
    waiting: boolean
  } | null>(null)
  useEffect(() => {
    const hold = () => {
      const element = document.activeElement
      if (element && element !== document.body)
        focused.current = { element, openedAs, caseless: work !== undefined, waiting }
    }
    // Focus the owner took off a control that is still there was not lost with it.
    const leave = () =>
      queueMicrotask(() => {
        if (document.activeElement === document.body && focused.current?.element.isConnected)
          focused.current = null
      })
    hold()
    document.addEventListener('focusin', hold)
    document.addEventListener('focusout', leave)
    return () => {
      document.removeEventListener('focusin', hold)
      document.removeEventListener('focusout', leave)
    }
  }, [openedAs, waiting, work])
  useLayoutEffect(() => {
    const last = focused.current
    if (last === null || last.element.isConnected) return
    focused.current = null
    if (last.openedAs !== openedAs || document.activeElement !== document.body) return
    if (!last.caseless) {
      if (last.waiting === waiting) return
      focusFieldHeading()
    }
    const places = ['.selected-work-header']
    if (last.element.closest('.selected-work-diagnostics'))
      places.unshift('.selected-work-diagnostics [aria-haspopup="dialog"]')
    for (const place of places) {
      if (document.activeElement !== document.body) return
      document.querySelector<HTMLElement>(place)?.focus({ preventScroll: true })
    }
  }, [openedAs, preview, waiting, works])
  const arrive = useEffectEvent(async (from: string, successor: string) => {
    void refreshLists().catch(() => undefined)
    setOrigins((current) => ({ ...current, [successor]: current[from] ?? from }))
    if (preview === from) recordMove(from, successor)
    const shown = openField.current
    await navigate({
      replace: true,
      resetScroll: false,
      search: (current) => {
        if (current.preview === from)
          return {
            ...current,
            preview: successor,
            ...(current.field === undefined && shown ? { field: shown } : {}),
          }
        if (current.preview !== undefined || current.work !== from) return current
        const next = { ...current, preview: successor }
        delete next.work
        return next
      },
    })
  })
  // The work ended with no case, so its page is the one it opens to without one.
  const end = useEffectEvent(async (from: string, found: LibraryWorkView) => {
    const origin = origins[from] ?? from
    setOrigins((current) => ({ ...current, [found.workId]: origin }))
    setKnown({ openedAs: origin, workId: found.workId })
    keepWork(found)
    // Its recorded evidence was read before this preparation, if at all.
    queryClient.removeQueries({ queryKey: ['library-report'] })
    await navigate({
      replace: true,
      resetScroll: false,
      search: (current) => {
        if (current.preview !== from) return current
        const next = { ...current, work: found.workId }
        delete next.preview
        delete next.field
        return next
      },
    })
  })

  // Asks again now; `news` asks only when the last ask ran out of retries.
  const ask = useRef<((news?: 'news') => void) | null>(null)
  useEffect(() => {
    const from = work ?? (following ? preview : undefined)
    if (from === undefined) return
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
    const { queryKey } = detailQuery(http, from)
    const caseRefused = () => {
      const state = queryClient.getQueryState(queryKey)
      return state?.status === 'error' && replaced(state.error)
    }
    const bring = async (successor: string) => {
      const next = await queryClient.query({ ...detailQuery(http, successor), staleTime: 0 })
      // Replaced again meanwhile: asked again, the server names the newest.
      if (!next.current) throw new Error('replaced')
      if (ended()) return
      if (work !== undefined && linkDialog()) request(true)
      else await arrive(from, successor)
    }
    const settle = async (readCase: boolean) => {
      if (work !== undefined) {
        // The dialog is the replaced page's own, so the owner finishes there first.
        if (linkDialog()) return request(true)
        const first = await firstCase(ended)
        if (first && !ended()) await bring(first)
        return
      }
      // Refused before this asks, the case has no other read to wait for.
      const gone = caseRefused()
      let successor = await http.getCaseSuccessor(from)
      if (successor === null && (readCase || gone) && !ended()) {
        if (!gone) {
          const before = queryClient.getQueryData<CaseDetailView>(queryKey)
          try {
            const now = await queryClient.query({ ...detailQuery(http, from), staleTime: 0 })
            // The work's row says the failure too, so it is read with it.
            if (now.linkPending?.recovery !== before?.linkPending?.recovery)
              void refreshLists().catch(() => undefined)
            return
          } catch (error) {
            if (!replaced(error)) throw error
          }
          // Replaced between the two reads, or ended with no case.
          successor = await http.getCaseSuccessor(from)
        }
        if (successor === null && !ended()) {
          // The link's dialog is the case's own, so the owner finishes there first.
          if (linkDialog()) return request(true)
          await refreshLists().catch(() => undefined)
          const target = queryClient.getQueryData<CaseDetailView>(queryKey)?.target
          const found =
            target &&
            (await find(
              target.item,
              (item) => {
                const address = item.reviewCaseId === undefined ? addressOf(item) : undefined
                return (
                  address?.item === target.item &&
                  address.library === target.library &&
                  address.connection === target.connection
                )
              },
              ended,
            ))
          if (ended()) return
          // Opened while the row was looked for, the dialog is waited for the same way.
          if (linkDialog()) return request(true)
          if (found) return await end(from, found)
          // A case made meanwhile takes the row, so no row means asking once more.
          successor = await http.getCaseSuccessor(from)
          if (successor === null && !ended()) setReleased({ caseId: from, ended: true })
        }
      }
      if (successor === null || ended()) return
      await bring(successor)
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
          if (!ended() && caseRefused()) setReleased({ caseId: from, ended: false })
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
      } else request(update.subject === null || update.subject === from)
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
  }, [work, following, http, preview, queryClient, updates])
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

  return { detail, pending: waiting ? pending : null, openedAs, row }
}
