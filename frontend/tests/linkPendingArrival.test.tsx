// Following an open work to its new options (#2219), apart from the page that
// shows it: what is asked of the server and when, and what the page is told.
import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { act, fireEvent, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { CaseDetailView, LibraryWorkView, ReviewHttp } from '../src/api/http'
import { useLinkPendingArrival } from '../src/linkPendingArrival'
import { coalesceMilliseconds, libraryRefreshMilliseconds } from '../src/liveInvalidation'
import type { LiveUpdate } from '../src/liveUpdates'
import { useOpenedWork } from '../src/openedWork'
import { useRequiredQuery } from '../src/queryWork'
import { detailQuery } from '../src/router'
import { linked } from './findThisBookFixtures'
import { createHttp, createLiveStream, detail, library } from './fixtures'

const [row] = library.works
if (!row) throw new Error('the fixture requires one work')
const { target } = detail
const dune: NonNullable<CaseDetailView['linkPending']> = {
  link: { provider: 'hardcover', title: 'Dune', scope: 'work', identifier: null },
  recovery: null,
}
const waiting = (id = 'case-1'): CaseDetailView => ({ ...detail, id, linkPending: dune })
const ready = (id = 'case-2'): CaseDetailView => ({ ...detail, id })
const other: LibraryWorkView = {
  ...row,
  id: 'case-9',
  reviewCaseId: 'case-9',
  workId: 'library_work_9',
}
const reportOf = (at: Partial<typeof target> = {}) => {
  const { connection, library: name, item } = { ...target, ...at }
  return `/api/v1/library/report?${new URLSearchParams({ connection, library: name, item })}`
}
/** The open work's row while it has no case. */
const caseless = {
  ...row,
  reviewCaseId: undefined,
  id: row.workId,
  detailKind: 'report',
  detailUrl: reportOf(),
} as unknown as LibraryWorkView
/** Its row once a new case is made for it. */
const moved: LibraryWorkView = { ...row, id: 'case-2', reviewCaseId: 'case-2' }

interface Address {
  preview?: string
  work?: string
  field?: string
}
/** The page around the hook: its address, its list and its read of the case. */
const openPage = async (
  address: Address,
  { cases = { 'case-1': waiting() }, works = [row], found = [], shown }: Partial<Opened> = {},
) => {
  const server = {
    cases: { ...cases } as Record<string, CaseDetailView | ApiError | undefined>,
    successor: null as string | null,
    /** What a search of every work finds. */
    found,
  }
  const http: ReviewHttp = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
      const read = server.cases[id] ?? new ApiError(409, 'stale')
      if (read instanceof ApiError) throw read
      return read
    }),
    getCaseSuccessor: vi.fn<ReviewHttp['getCaseSuccessor']>(async () => server.successor),
    getLibrary: vi.fn<ReviewHttp['getLibrary']>(async () => ({ ...library, works: server.found })),
  }
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const updates = createLiveStream()
  const openField = { current: shown }
  let page = { address, works, preparation: {} as unknown }
  const recordMove = vi.fn()
  const navigate = vi.fn(async ({ search }: { search: (current: Address) => Address }) =>
    show({ address: search(page.address) }),
  )
  const view = renderHook(
    ({ address: { preview, work }, works, preparation }: typeof page) => {
      const read = useRequiredQuery(
        { ...detailQuery(http, preview ?? ''), enabled: preview !== undefined },
        queryClient,
      )
      const [selected, keepWork] = useOpenedWork(work, works)
      return useLinkPendingArrival({
        preview,
        caseless: selected,
        keepWork,
        read,
        works,
        openField,
        preparation,
        http,
        updates,
        queryClient,
        navigate: navigate as unknown as Parameters<typeof useLinkPendingArrival>[0]['navigate'],
        recordMove,
      })
    },
    { initialProps: page },
  )
  const show = (next: Partial<typeof page>) => {
    page = { ...page, ...next }
    view.rerender(page)
  }
  let sequence = 0
  const announce = (topic: LiveUpdate['topic'], subject: string | null = null) =>
    act(() => updates.announce({ topic, subject, sequence: ++sequence }))
  /** How often a surface beside the case reads its query again. */
  const watch = (key: string) => {
    const read = vi.fn(async () => key)
    new QueryObserver(queryClient, {
      queryKey: [key],
      queryFn: read,
      initialData: key,
      staleTime: Infinity,
    }).subscribe(() => undefined)
    return read
  }
  /** The server refuses or fails the case's next read, which the page makes now. */
  const reread = async (answer: ApiError | CaseDetailView) => {
    server.cases['case-1'] = answer
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-case', 'case-1'] }))
    await after(0)
  }
  /** A read of the case settles. */
  const settle = (answer: CaseDetailView) =>
    queryClient.setQueryData(['review-case', 'case-1'], answer)
  const reads = (id = 'case-1') =>
    vi.mocked(http.getCaseDetail).mock.calls.filter(([read]) => read === id).length
  const asks = () => vi.mocked(http.getCaseSuccessor).mock.calls.length
  /** The reads and asks made from here on. */
  const since = () => {
    const [readsBefore, asksBefore] = [reads(), asks()]
    return () => ({ reads: reads() - readsBefore, asks: asks() - asksBefore })
  }
  await after(quiet)
  return {
    server,
    http,
    navigate,
    recordMove,
    view,
    show,
    announce,
    watch,
    reread,
    settle,
    updates,
    reads,
    asks,
    since,
    address: () => page.address,
  }
}
interface Opened {
  cases: Record<string, CaseDetailView>
  works: readonly LibraryWorkView[]
  found: readonly LibraryWorkView[]
  /** The field the page shows. */
  shown: string
}

const after = (milliseconds: number) => act(() => vi.advanceTimersByTimeAsync(milliseconds))
/** Long enough that whatever was owed has been asked, and its spacing passed. */
const quiet = libraryRefreshMilliseconds * 2.5
const stale = new ApiError(409, 'stale')
const unavailable = new ApiError(503, 'unavailable')

/** Something on the page, there until the test ends. */
const place = (html: string) => {
  const holder = document.createElement('div')
  holder.innerHTML = html
  document.body.append(holder)
  return holder
}

beforeEach(() => {
  vi.useFakeTimers()
})
afterEach(() => {
  vi.useRealTimers()
  document.body.replaceChildren()
})

describe('asking about a case whose link is unread', () => {
  it.each([
    ['every work', 'reads the case again', null, 1],
    ['its own work', 'reads the case again', 'case-1', 1],
    ['another work', 'asks only whether it was replaced', 'case-9', 0],
  ])('for a Library frame about %s, %s', async (_, __, subject, reads) => {
    const { announce, since } = await openPage({ preview: 'case-1' })
    const made = since()
    announce('library', subject)
    await after(quiet)
    expect(made()).toEqual({ reads, asks: 1 })
  })

  it('still reads the case when a frame about another work follows its own', async () => {
    const { announce, since } = await openPage({ preview: 'case-1' })
    const made = since()
    announce('library')
    announce('library', 'case-9')
    await after(quiet)
    expect(made()).toEqual({ reads: 1, asks: 1 })
  })

  it.each<[string, (page: Awaited<ReturnType<typeof openPage>>) => void, number]>([
    ['an Activity frame', ({ announce }) => announce('activity'), 0],
    ['a preparation frame', ({ announce }) => announce('preparation'), 1],
    ['a new preparation snapshot', ({ show }) => show({ preparation: {} }), 0],
    [
      'a list read again',
      ({ show }) =>
        show({
          works: [
            { ...row, link: { state: 'preparing', source: 'search', provider: 'hardcover' } },
          ],
        }),
      0,
    ],
  ])('asks nothing about the case for %s while updates are live', async (_, change, snapshots) => {
    const page = await openPage({ preview: 'case-1' })
    const [made, preparation] = [page.since(), page.watch('review-preparation')]
    change(page)
    await after(quiet)
    expect(made()).toEqual({ reads: 0, asks: 0 })
    expect(preparation).toHaveBeenCalledTimes(snapshots)
  })

  it('passes on a preparation frame that arrives as the case is read, before the page shows it', async () => {
    const { settle, updates } = await openPage({ preview: 'case-1' })
    const heard = vi.fn()
    updates.subscribe(heard)
    act(() => {
      settle(ready('case-1'))
      updates.announce({ topic: 'preparation', subject: null, sequence: 99 })
    })
    expect(heard).toHaveBeenCalledOnce()
  })

  it('leaves the preparation snapshot alone for a Library frame', async () => {
    const { announce, watch, since } = await openPage({ preview: 'case-1' })
    const [made, preparation] = [since(), watch('review-preparation')]
    announce('library')
    await after(quiet)
    expect(made().asks).toBe(1)
    expect(preparation).not.toHaveBeenCalled()
  })

  it('asks soon after a quiet spell, then no more often than Library is read', async () => {
    const { announce, since } = await openPage({ preview: 'case-1' })
    const made = since()
    announce('library')
    await after(coalesceMilliseconds - 1)
    expect(made().asks).toBe(0)
    await after(1)
    expect(made().asks).toBe(1)
    announce('library')
    await after(libraryRefreshMilliseconds - 1)
    expect(made().asks).toBe(1)
    await after(1)
    expect(made().asks).toBe(2)
  })

  it('waits for an answer before it asks again, however many frames come', async () => {
    const { http, announce, since } = await openPage({ preview: 'case-1' })
    const made = since()
    let answer: (id: null) => void = () => undefined
    vi.mocked(http.getCaseSuccessor).mockImplementationOnce(
      () => new Promise((resolve) => (answer = resolve)),
    )
    announce('library')
    await after(coalesceMilliseconds - 1)
    announce('library')
    await after(quiet)
    announce('library')
    await after(quiet)
    expect(made().asks).toBe(1)
    answer(null)
    await after(quiet)
    expect(made().asks).toBe(2)
  })

  it('asks nothing in a hidden tab, and reads the case as the tab returns', async () => {
    const { announce, since } = await openPage({ preview: 'case-1' })
    const [made, visibility] = [since(), vi.spyOn(document, 'visibilityState', 'get')]
    visibility.mockReturnValue('hidden')
    announce('library', 'case-9')
    await after(quiet)
    expect(made()).toEqual({ reads: 0, asks: 0 })
    visibility.mockReturnValue('visible')
    fireEvent(document, new Event('visibilitychange'))
    await after(quiet)
    expect(made()).toEqual({ reads: 1, asks: 1 })
  })

  it('tries a failed ask three times more, then waits for the next frame', async () => {
    const { http, announce, since } = await openPage({ preview: 'case-1' })
    const made = since()
    vi.mocked(http.getCaseSuccessor).mockRejectedValue(unavailable)
    announce('library')
    await after(libraryRefreshMilliseconds * 10)
    expect(made().asks).toBe(4)
    vi.mocked(http.getCaseSuccessor).mockResolvedValue(null)
    announce('activity')
    await after(quiet)
    expect(made().asks).toBe(5)
  })

  it.each([
    ['changes', { ...dune, recovery: 'Replace the file.' }, 1],
    ['stays the same', dune, 0],
  ])('reads the lists again only if what stopped its preparation %s', async (_, next, times) => {
    const { server, announce, watch, since } = await openPage({ preview: 'case-1' })
    const [made, works, attention] = [since(), watch('library'), watch('attention')]
    server.cases['case-1'] = { ...waiting(), linkPending: next }
    announce('library')
    await after(quiet)
    expect(made().reads).toBe(1)
    expect(works).toHaveBeenCalledTimes(times)
    expect(attention).toHaveBeenCalledTimes(times)
  })
})

describe('once the owner has left the work', () => {
  it.each<[string, (page: Awaited<ReturnType<typeof openPage>>) => void]>([
    ['Library', ({ view }) => view.unmount()],
    ['for another work', ({ show }) => show({ address: { preview: 'case-9' } })],
  ])('asks nothing more about it after leaving %s', async (_, leave) => {
    const page = await openPage(
      { preview: 'case-1' },
      { cases: { 'case-1': waiting(), 'case-9': ready('case-9') } },
    )
    leave(page)
    const made = page.since()
    page.announce('library')
    await after(quiet)
    expect(made()).toEqual({ reads: 0, asks: 0 })
  })

  it.each<[string, (held: Promise<void>) => Partial<ReviewHttp>, Record<string, CaseDetailView>]>([
    [
      'its successor is read',
      (held) => ({
        getCaseSuccessor: async () => 'case-2',
        getCaseDetail: async () => held.then(() => ready()),
      }),
      { 'case-1': waiting(), 'case-2': ready() },
    ],
    [
      'the work it ended as is looked for',
      (held) => ({
        getCaseDetail: async () => Promise.reject(stale),
        getLibrary: async () => held.then(() => ({ ...library, works: [caseless] })),
      }),
      { 'case-1': waiting() },
    ],
  ])('takes the owner nowhere when they leave Library while %s', async (_, answers, cases) => {
    const { http, view, announce, navigate } = await openPage({ preview: 'case-1' }, { cases })
    let release: () => void = () => undefined
    const held = new Promise<void>((resolve) => (release = resolve))
    Object.assign(http, answers(held))
    announce('library')
    await after(quiet)
    view.unmount()
    release()
    await after(quiet)
    expect(navigate).not.toHaveBeenCalled()
  })
})

describe('when the case is refused', () => {
  it.each([
    ['stale', stale],
    ['missing', new ApiError(404, 'not_found')],
  ])('holds the waiting line over a %s case until its successor cannot be read', async (_, no) => {
    const { http, view, reread, asks } = await openPage({ preview: 'case-1' })
    vi.mocked(http.getCaseSuccessor).mockRejectedValue(unavailable)
    const before = asks()
    // Nothing announces the refusal: its own read says it.
    await reread(no)
    expect(view.result.current.detail.isError).toBe(false)
    expect(view.result.current.pending).toEqual(dune)
    await after(libraryRefreshMilliseconds * 10)
    expect(asks()).toBeGreaterThan(before)
    expect(view.result.current.detail.isError).toBe(true)
    expect(view.result.current.pending).toBeNull()
    // Read after all, the case still waits for its link.
    await reread(waiting())
    expect(view.result.current.detail.isError).toBe(false)
    expect(view.result.current.pending).toEqual(dune)
  })

  it('reports a read that only failed, and does not look for the work elsewhere', async () => {
    const { http, view, reread, announce } = await openPage({ preview: 'case-1' })
    await reread(unavailable)
    expect(view.result.current.detail.isError).toBe(true)
    // Asked about until the tries run out, it is still the open, waiting case.
    announce('library')
    await after(libraryRefreshMilliseconds * 10)
    expect(http.getLibrary).not.toHaveBeenCalled()
    expect(view.result.current.pending).toEqual(dune)
  })

  it('keeps another work’s waiting line after it stops asking about this one', async () => {
    const { http, view, show, reread } = await openPage(
      { preview: 'case-1' },
      { cases: { 'case-1': waiting(), 'case-3': waiting('case-3') } },
    )
    vi.mocked(http.getCaseSuccessor).mockRejectedValue(unavailable)
    await reread(stale)
    await after(libraryRefreshMilliseconds * 10)
    expect(view.result.current.pending).toBeNull()
    show({ address: { preview: 'case-3' } })
    await after(0)
    expect(view.result.current.pending).toEqual(dune)
  })

  it('opens the case that replaced it between two reads, without searching Library', async () => {
    const { http, server, address, announce, recordMove } = await openPage({ preview: 'case-1' })
    server.cases = { 'case-2': ready() }
    server.successor = 'case-2'
    vi.mocked(http.getCaseSuccessor).mockResolvedValueOnce(null)
    announce('library')
    await after(quiet)
    expect(address()).toMatchObject({ preview: 'case-2' })
    expect(http.getLibrary).not.toHaveBeenCalled()
    // An answer held for the old case follows the work.
    expect(recordMove).toHaveBeenCalledExactlyOnceWith('case-1', 'case-2')
  })

  it('opens the newest case when its successor was replaced too', async () => {
    const { http, server, navigate, address, announce } = await openPage({ preview: 'case-1' })
    server.cases = { 'case-2': { ...ready(), current: false }, 'case-3': ready('case-3') }
    server.successor = 'case-3'
    vi.mocked(http.getCaseSuccessor).mockResolvedValueOnce('case-2')
    announce('library')
    await after(quiet)
    expect(address()).toMatchObject({ preview: 'case-3' })
    expect(navigate).toHaveBeenCalledOnce()
  })

  it.each([
    ['takes the field on screen', {}, 'title'],
    ['keeps the address’s own field', { field: 'series' }, 'series'],
  ])('%s to the case that replaced it', async (_, field, kept) => {
    const { server, address, announce } = await openPage(
      { preview: 'case-1', ...field },
      { shown: 'title' },
    )
    server.cases = { 'case-2': ready() }
    server.successor = 'case-2'
    announce('library')
    await after(quiet)
    expect(address()).toEqual({ preview: 'case-2', field: kept })
  })
})

describe('when the work ends with no case', () => {
  it.each<[string, Partial<LibraryWorkView>]>([
    ['nothing prepared', { detailUrl: null, detailKind: null }],
    ['another item', { detailUrl: reportOf({ item: `${target.item}0` }) }],
    ['the same item in another library', { detailUrl: reportOf({ library: 'Audiobooks' }) }],
    ['the same item on another server', { detailUrl: reportOf({ connection: 'second' }) }],
  ])('opens it, not a work with %s that the search lists first', async (_, first) => {
    const { reread, reads, address } = await openPage(
      { preview: 'case-1' },
      { found: [{ ...caseless, id: 'near', workId: 'near', ...first }, caseless] },
    )
    const before = reads()
    await reread(stale)
    await after(quiet)
    expect(address()).toEqual({ work: caseless.workId })
    // The refusal already said so: the case is not read once more.
    expect(reads()).toBe(before + 1)
  })

  it('leaves Library unsearched while the link’s dialog is open', async () => {
    const { http, reread, address } = await openPage({ preview: 'case-1' }, { found: [caseless] })
    const dialog = place('<div class="find-book-dialog"></div>')
    await reread(stale)
    await after(quiet)
    expect(http.getLibrary).not.toHaveBeenCalled()
    expect(address()).toEqual({ preview: 'case-1' })
    dialog.remove()
    await after(quiet)
    expect(address()).toEqual({ work: caseless.workId })
  })

  it('asks no more once the work is not in Library either', async () => {
    const { view, reread, announce, since } = await openPage({ preview: 'case-1' })
    await reread(stale)
    await after(quiet)
    expect(view.result.current.detail.isError).toBe(true)
    expect(view.result.current.pending).toBeNull()
    const made = since()
    announce('library')
    await after(quiet)
    expect(made()).toEqual({ reads: 0, asks: 0 })
  })
})

describe('the work’s row', () => {
  it('is found by its work while the list and the open case differ', async () => {
    const { server, view, show, announce, address } = await openPage(
      { preview: 'case-1' },
      { works: [other, row] },
    )
    expect(view.result.current.row).toBe(row)
    // The list names the new case before the page has followed it there.
    show({ works: [other, moved] })
    expect(view.result.current.row).toBe(moved)
    // The page has followed it, and the list on screen is older.
    show({ works: [other, row] })
    server.cases = { 'case-2': ready() }
    server.successor = 'case-2'
    announce('library')
    await after(quiet)
    expect(address()).toMatchObject({ preview: 'case-2' })
    expect(view.result.current.row).toBe(row)
  })

  it('is not another case’s for a case that waits for nothing', async () => {
    const { view, show } = await openPage(
      { preview: 'case-1' },
      { cases: { 'case-1': ready('case-1') } },
    )
    expect(view.result.current.row).toBe(row)
    show({ works: [moved] })
    expect(view.result.current.row).toBeUndefined()
  })
})

describe('a work opened with no case', () => {
  it('is brought the case its own row names, though it has no link', async () => {
    const { http, show, announce, address } = await openPage(
      { work: caseless.workId },
      { cases: { 'case-2': ready(), 'case-9': ready('case-9') }, works: [other, caseless] },
    )
    expect(address()).toEqual({ work: caseless.workId })
    show({ works: [other, moved] })
    announce('library')
    await after(quiet)
    expect(address()).toEqual({ preview: 'case-2' })
    expect(http.getLibrary).not.toHaveBeenCalled()
  })

  it('keeps its page while a dialog opened during the last read is open', async () => {
    const { http, show, announce, address } = await openPage(
      { work: caseless.workId },
      { works: [caseless] },
    )
    let answer: () => void = () => undefined
    vi.mocked(http.getCaseDetail).mockImplementation(async () => {
      await new Promise<void>((resolve) => (answer = resolve))
      return ready()
    })
    show({ works: [moved] })
    announce('library')
    await after(quiet)
    const dialog = place('<div class="find-book-dialog"></div>')
    answer()
    await after(quiet)
    expect(address()).toEqual({ work: caseless.workId })
    dialog.remove()
    await after(quiet)
    answer()
    await after(quiet)
    expect(address()).toEqual({ preview: 'case-2' })
  })

  it('is searched for by the longest run of its item ID that a search keeps', async () => {
    const { http, announce } = await openPage(
      { work: caseless.workId },
      { works: [{ ...caseless, detailUrl: reportOf({ item: 'the longer part  end' }) }] },
    )
    vi.mocked(http.getOwnerLinkView).mockResolvedValue({
      schema_version: 'owner-link-view-v3',
      offered: true,
      link: linked(),
      prefill: { title: 'A Book', authors: [], isbn: null, asin: null },
      sources: [],
    })
    vi.mocked(http.getReportDetail).mockResolvedValue({ reportId: 'report-1' } as never)
    announce('library')
    await after(quiet)
    expect(vi.mocked(http.getLibrary).mock.calls.map(([search]) => search.q)).toEqual([
      'the longer part',
    ])
  })
})

describe('focus lost with what had it', () => {
  it('stays off the field’s name when only the list changed', async () => {
    place('<div class="decision-canvas"><header><h3>Title</h3></header></div>')
    const listed = place('<button>Other</button>')
    const { show } = await openPage({ preview: 'case-1' }, { works: [other, row] })
    listed.querySelector('button')?.focus()
    listed.remove()
    show({ works: [row] })
    expect(document.body).toHaveFocus()
  })

  it('goes to the work’s header without scrolling the page to it', async () => {
    const header = place('<div class="selected-work-header" tabindex="-1"></div>')
      .firstElementChild as HTMLElement
    const pressed = place('<button>Evidence</button>')
    const { show, announce } = await openPage(
      { work: caseless.workId },
      { cases: { 'case-2': ready() }, works: [caseless] },
    )
    const focused = vi.spyOn(header, 'focus')
    pressed.querySelector('button')?.focus()
    pressed.remove()
    show({ works: [moved] })
    announce('library')
    await after(quiet)
    expect(header).toHaveFocus()
    expect(focused.mock.calls).toEqual([[{ preventScroll: true }]])
  })
})
