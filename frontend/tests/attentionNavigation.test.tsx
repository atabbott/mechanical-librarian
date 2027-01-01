import { act, renderHook } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import type * as Router from '../src/router'
import type { CaseDetailView, LibrarySearch } from '../src/api/http'
import { useAttentionNavigation } from '../src/attentionNavigation'
import type { useAttentionQueue } from '../src/attentionQueue'
import { attentionItem } from './fixtures'

// The review session reads a skipped case's successor through the context.
vi.mock('../src/router', async (load) => ({
  ...(await load<typeof Router>()),
  useReviewContext: () => ({ http: {} }),
}))

const row = (id: string) => ({ ...attentionItem({ id }), attentionCursor: undefined })
type Queue = ReturnType<typeof useAttentionQueue>
interface Props {
  ids: readonly string[]
  preview: string
}

const setup = (refetch: () => Promise<unknown>, ids: readonly string[]) => {
  const select = vi.fn(async () => undefined)
  const hook = renderHook(
    ({ ids: open, preview }: Props) => {
      const items = open.map(row)
      const attention = { data: read(open).data, refetch, hasNextPage: false }
      return useAttentionNavigation({
        search: { attention: 'open', preview, field: 'title' } as LibrarySearch,
        queue: { attention, attentionItems: items, loadedItems: items } as unknown as Queue,
        caseMoves: {},
        select,
        selectedLibrary: 'Books',
        selectedDestination: 'title',
        selectedNeedsAttention: true,
      })
    },
    { initialProps: { ids, preview: ids[0] ?? '' } },
  )
  return { ...hook, select }
}
const read = (ids: readonly string[]) => ({
  isError: false,
  isPlaceholderData: false,
  data: { pages: [{ total: ids.length, items: ids.map(row) }], pageParams: [undefined] },
})
const decided: CaseDetailView['fields'] = []

it('goes to the next question when a refresh has already dropped the answered one', async () => {
  const { result, rerender, select } = setup(async () => read(['a', 'c']), ['a', 'b', 'c'])
  rerender({ ids: ['a', 'b', 'c'], preview: 'b' })
  act(() => result.current.beginAnswer('key-b', 'title'))
  rerender({ ids: ['a', 'c'], preview: 'b' })
  await act(async () => {
    await result.current.answered('title', decided)
  })
  expect(select).toHaveBeenCalledExactlyOnceWith('c', 'title', undefined)
})

it('moves on from a newer answer while an earlier move is still reading', async () => {
  let release!: (value: unknown) => void
  const held = new Promise((resolve) => {
    release = resolve
  })
  const refetch = vi
    .fn<() => Promise<unknown>>()
    .mockReturnValueOnce(held)
    .mockResolvedValue(read(['c']))
  const { result, rerender, select } = setup(refetch, ['a', 'b', 'c'])
  act(() => result.current.beginAnswer('key-a', 'title'))
  let first!: Promise<unknown>
  act(() => {
    first = result.current.answered('title', decided)
  })
  expect(result.current.busy).toBe(true)
  // The owner opens another question and answers it before that read ends.
  rerender({ ids: ['a', 'b', 'c'], preview: 'b' })
  expect(result.current.busy).toBe(false)
  act(() => result.current.beginAnswer('key-b', 'title'))
  await act(async () => {
    await result.current.answered('title', decided)
  })
  expect(select).toHaveBeenCalledExactlyOnceWith('c', 'title', undefined)
  await act(async () => {
    release(read(['b', 'c']))
    await first
  })
  expect(select).toHaveBeenCalledTimes(1)
  expect(result.current.busy).toBe(false)
})
