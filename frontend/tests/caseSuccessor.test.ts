import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import { createElement, type ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'

import { type CaseDetailView, ApiError, type ReviewHttp } from '../src/api/http'
import { useCaseSuccessor } from '../src/caseSuccessor'
import { coalesceMilliseconds } from '../src/liveInvalidation'
import type { LiveUpdate } from '../src/liveUpdates'
import { createHttp, createLiveStream, detail, library } from './fixtures'

interface Selection {
  preview: string
  field: string
}
type Page = Parameters<typeof useCaseSuccessor>[0]

const view = (id: string, changes: Partial<CaseDetailView> = {}): CaseDetailView => ({
  ...detail,
  id,
  ...changes,
})
const otherItem = { target: { ...detail.target, item: 'internal-item-2' } }

// The Library page around the selected case: what its address selects, which
// cases its works list, and the selected case's read, each changed by `show`.
// The server refuses a replaced case's own read as stale.
const openLibrary = (
  first: { read?: CaseDetailView | undefined; listed?: readonly string[] } = {},
) => {
  const cases: Record<string, CaseDetailView | undefined> = { 'case-2': view('case-2') }
  const getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
    const found = cases[id]
    if (!found) throw new ApiError(409, 'stale')
    return found
  })
  const getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>(async () => null)
  const http: ReviewHttp = { ...createHttp(), getCaseDetail, getCaseSuccessor }
  const queryClient = new QueryClient()
  onTestFinished(() => queryClient.clear())
  const updates = createLiveStream()
  // The browser's entries: a move that replaces one leaves nothing to go back to.
  const entries: Selection[] = [{ preview: 'case-1', field: 'title' }]
  const go = ({
    replace,
    search,
  }: {
    replace?: boolean
    search: (current: Selection) => Selection
  }) => {
    const current = entries.at(-1)
    if (current) entries.splice(replace ? -1 : entries.length, 1, search(current))
    return Promise.resolve()
  }
  const listing = (ids: readonly string[]) =>
    library.works.flatMap((work) => ids.map((id) => ({ ...work, id, reviewCaseId: id })))
  const page: Page = {
    preview: 'case-1',
    http,
    updates,
    queryClient,
    navigate: go as unknown as Page['navigate'],
    data: library,
    retained: false,
    works: listing(first.listed ?? ['case-1']),
    detailData: 'read' in first ? first.read : view('case-1'),
    ownerField: { current: null },
    noticeMovedOwner: () => undefined,
    followed: false,
    recordMove: () => undefined,
  }
  const hook = renderHook((props: Page) => useCaseSuccessor(props), {
    initialProps: page,
    wrapper: ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children),
  })
  const settle = (milliseconds = 0) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(milliseconds)
    })
  let current = page
  let sequence = 0
  return {
    cases,
    entries,
    getCaseDetail,
    getCaseSuccessor,
    move: () => hook.result.current,
    queryClient,
    settle,
    show: async ({
      listed,
      ...changes
    }: Partial<Omit<Page, 'works'>> & { listed?: readonly string[] }) => {
      current = { ...current, ...changes, ...(listed ? { works: listing(listed) } : {}) }
      hook.rerender(current)
      await settle()
    },
    announce: async (subject: string | null, topic: LiveUpdate['topic'] = 'library') => {
      act(() => updates.announce({ sequence: ++sequence, subject, topic }))
      await settle()
    },
  }
}

describe('following the selected case to the one that replaced it', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('says a move is pending, then under way, and replaces the entry it leaves', async () => {
    const opened = openLibrary()
    await opened.announce('case-2')
    expect(opened.move()).toMatchObject({ successorPending: 'case-1', movingFrom: null })

    let answer: (found: CaseDetailView) => void = () => undefined
    opened.getCaseDetail.mockRejectedValueOnce(new ApiError(409, 'stale')).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    await opened.show({ listed: [] })
    expect(opened.move()).toMatchObject({ successorPending: 'case-1', movingFrom: 'case-1' })

    answer(view('case-2'))
    await opened.settle()
    expect(opened.entries).toEqual([{ preview: 'case-2', field: 'title' }])
    expect(opened.move()).toMatchObject({ successorPending: null, movingFrom: null })
  })

  it('says a move is pending only once the selected case has been read', async () => {
    const opened = openLibrary({ read: undefined })
    await opened.announce('case-2')
    expect(opened.move().successorPending).toBeNull()

    await opened.show({ detailData: view('case-1') })
    expect(opened.move().successorPending).toBe('case-1')
  })

  it.each([
    ['that is no longer current itself', { current: false }],
    ['on another connection', { target: { ...detail.target, connection: 'second' } }],
    ['in another library', { target: { ...detail.target, library: 'Archive' } }],
  ])('stays on the work when the case named is one %s', async (_, changes) => {
    const opened = openLibrary()
    opened.cases['case-2'] = view('case-2', changes)
    await opened.announce('case-2')
    await opened.show({ listed: [] })
    expect(opened.getCaseDetail).toHaveBeenCalledWith('case-2')
    expect(opened.entries).toEqual([{ preview: 'case-1', field: 'title' }])
    expect(opened.move()).toMatchObject({ successorPending: null, movingFrom: null })
  })

  it('leaves the owner on a work they opened while the move was being checked', async () => {
    const opened = openLibrary()
    let answer: (found: CaseDetailView) => void = () => undefined
    opened.getCaseDetail.mockRejectedValueOnce(new ApiError(409, 'stale')).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    await opened.announce('case-2')
    await opened.show({ listed: [] })
    opened.entries.push({ preview: 'case-7', field: 'authors' })
    answer(view('case-2'))
    await opened.settle()
    expect(opened.entries.at(-1)).toEqual({ preview: 'case-7', field: 'authors' })
  })

  it('ends the move when the selected case is still current', async () => {
    const opened = openLibrary()
    opened.cases['case-1'] = view('case-1')
    await opened.announce('case-2')
    await opened.show({ listed: [] })
    expect(opened.getCaseDetail.mock.calls).toEqual([['case-1']])
    expect(opened.entries).toEqual([{ preview: 'case-1', field: 'title' }])
    expect(opened.move()).toMatchObject({ successorPending: null, movingFrom: null })
  })

  it('checks each case named later, though the works read again are the same', async () => {
    const opened = openLibrary({ read: undefined, listed: [] })
    opened.cases['case-3'] = view('case-3', otherItem)
    opened.cases['case-4'] = view('case-4', otherItem)
    await opened.announce('case-3')
    await opened.show({ detailData: view('case-1') })
    await opened.announce('case-4')
    expect(opened.getCaseDetail).toHaveBeenLastCalledWith('case-4')
    await opened.announce('case-2')
    expect(opened.entries).toEqual([{ preview: 'case-2', field: 'title' }])
  })

  it.each([
    ['no page has been read', { data: undefined }],
    ['the page shown is the previous search', { retained: true }],
    ['the case waits for its book link', { followed: true }],
  ])('does not take an unlisted case for a replaced one while %s', async (_, changes) => {
    const opened = openLibrary()
    await opened.announce('case-2')
    await opened.show({ ...changes, listed: [] })
    expect(opened.getCaseDetail).not.toHaveBeenCalled()
    expect(opened.entries).toEqual([{ preview: 'case-1', field: 'title' }])
  })

  it('keeps a case named while another work is being read until that read answers', async () => {
    const opened = openLibrary()
    opened.cases['case-6'] = view('case-6', otherItem)
    opened.entries[0] = { preview: 'case-5', field: 'title' }
    await opened.show({ preview: 'case-5', detailData: undefined, listed: [] })
    await opened.announce('case-6')
    expect(opened.getCaseDetail).not.toHaveBeenCalled()

    await opened.show({ detailData: view('case-5', otherItem) })
    expect(opened.entries).toEqual([{ preview: 'case-6', field: 'title' }])
  })

  it('reads only the case again when a move ends nowhere, and keeps its history', async () => {
    const opened = openLibrary()
    opened.queryClient.setQueryData(['review-case', 'case-1'], view('case-1'))
    opened.queryClient.setQueryData(['review-case', 'case-1', 'history'], { items: [] })
    opened.cases['case-2'] = view('case-2', otherItem)
    await opened.announce('case-2')
    await opened.show({ listed: [] })
    expect(opened.queryClient.getQueryData(['review-case', 'case-1'])).toBeUndefined()
    expect(opened.queryClient.getQueryData(['review-case', 'case-1', 'history'])).toEqual({
      items: [],
    })
  })

  it.each(['case', 'activity', 'preparation'] as const)(
    'asks and expects nothing on a %s update',
    async (topic) => {
      const opened = openLibrary()
      await opened.announce(null, topic)
      await opened.announce('case-2', topic)
      expect(opened.getCaseSuccessor).not.toHaveBeenCalled()
      expect(opened.move().successorPending).toBeNull()
    },
  )

  describe('when a Library update names no case', () => {
    it('says a move is pending once the server names a successor', async () => {
      const opened = openLibrary()
      opened.getCaseSuccessor.mockResolvedValue('case-2')
      await opened.announce(null)
      expect(opened.move()).toMatchObject({
        activeLineageReconciliation: false,
        successorPending: 'case-1',
      })
    })

    it('follows a successor named at the moment the case itself is read', async () => {
      const opened = openLibrary({ read: undefined, listed: [] })
      let answer: (successor: string) => void = () => undefined
      opened.getCaseSuccessor.mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve
        }),
      )
      await opened.announce(null)
      // Both answers reach the page in one render.
      await act(async () => {
        answer('case-2')
        await opened.show({ detailData: view('case-1') })
      })
      expect(opened.entries).toEqual([{ preview: 'case-2', field: 'title' }])
    })

    it('expects no move once the server names no successor', async () => {
      const opened = openLibrary({ listed: [] })
      await opened.announce(null)
      expect(opened.getCaseSuccessor).toHaveBeenCalledTimes(1)
      expect(opened.getCaseDetail).not.toHaveBeenCalled()
      expect(opened.move()).toMatchObject({
        activeLineageReconciliation: false,
        movingFrom: null,
        successorPending: null,
      })
    })

    it.each([
      ['named no successor', null],
      ['named a case for another work', 'case-3'],
    ])('asks again on a later update after the server %s', async (_, answered) => {
      const opened = openLibrary({ listed: [] })
      opened.cases['case-3'] = view('case-3', otherItem)
      opened.getCaseSuccessor.mockResolvedValueOnce(answered).mockResolvedValueOnce('case-2')
      await opened.announce(null)
      expect(opened.entries).toEqual([{ preview: 'case-1', field: 'title' }])
      await opened.announce(null)
      expect(opened.entries).toEqual([{ preview: 'case-2', field: 'title' }])
    })

    it('asks once more after a failure, then stops waiting', async () => {
      const opened = openLibrary({ listed: [] })
      opened.getCaseSuccessor.mockRejectedValue(new Error('unavailable'))
      await opened.announce(null)
      expect(opened.move().activeLineageReconciliation).toBe(true)
      await opened.settle(coalesceMilliseconds * 10)
      expect(opened.move().activeLineageReconciliation).toBe(false)
      expect(opened.getCaseSuccessor).toHaveBeenCalledTimes(2)
    })
  })
})
