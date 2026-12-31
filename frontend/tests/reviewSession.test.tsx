import { act, render, renderHook, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import type * as Router from '../src/router'
import type { DecisionCommand, LibrarySearch } from '../src/api/http'
import { useAttentionNavigation } from '../src/attentionNavigation'
import type { useAttentionQueue } from '../src/attentionQueue'
import { QuestionNavigation } from '../src/routes/QuestionNavigation'
import { attentionItem } from './fixtures'

vi.mock('../src/router', async (load) => ({
  ...(await load<typeof Router>()),
  useReviewContext: () => ({ http: {} }),
}))

interface Props {
  ids: readonly string[]
  preview: string
  q?: string
  retained?: boolean
}
const setup = (initialProps: Props) => {
  const select = vi.fn(async () => undefined)
  const hook = renderHook(
    ({ ids, preview, q, retained = false }: Props) => {
      const items = ids.map((id) => ({ ...attentionItem({ id }), attentionCursor: undefined }))
      return useAttentionNavigation({
        search: { attention: 'open', preview, field: 'title', q } as LibrarySearch,
        queue: {
          attention: {
            data: { pages: [{ total: items.length, items }], pageParams: [undefined] },
            hasNextPage: false,
            isPlaceholderData: retained,
          },
          attentionItems: items,
          loadedItems: items,
        } as unknown as ReturnType<typeof useAttentionQueue>,
        select,
        selectedLibrary: 'Books',
        selectedDestination: 'title',
        selectedNeedsAttention: true,
      })
    },
    { initialProps },
  )
  const record = (id: string, outcome: DecisionCommand['outcome']) => {
    act(() => hook.result.current.beginAnswer(`${id}-${outcome}`, 'title'))
    act(() =>
      hook.result.current.confirmed(id, {
        outcome,
        destination: 'title',
        idempotencyKey: `${id}-${outcome}`,
      } as DecisionCommand),
    )
  }
  const session = () => hook.result.current.session
  return { ...hook, select, record, session }
}

it('counts under a search only what was answered or skipped in it, and all of it without one', () => {
  const { record, rerender, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  act(() => {
    const item = attentionItem({ id: 'b' })
    session().skip({ ...item, attentionCursor: undefined })
  })
  rerender({ ids: ['x'], preview: 'x', q: 'other' })
  expect(session().count).toBe(0)
  expect(session().last).toBeUndefined()
  expect(session().pendingSkips).toBe(0)
  record('x', 'accept')
  expect(session().count).toBe(1)
  rerender({ ids: ['b', 'c'], preview: 'c' })
  expect(session().count).toBe(2)
  expect(session().skipped).toHaveLength(1)
})

it('leaves review of an answer when that answer is withdrawn and another question opens', async () => {
  const { record, rerender, result, session } = setup({ ids: ['a', 'b', 'c'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  await act(async () => session().reviewLast())
  rerender({ ids: ['b', 'c'], preview: 'a' })
  record('a', 'withdraw')
  expect(session().count).toBe(0)
  // The way back stays, though nothing else is left to say here.
  render(<QuestionNavigation navigation={result.current} recording={false} />)
  expect(screen.getByRole('button', { name: 'Return to review' })).toBeEnabled()
  rerender({ ids: ['b', 'c'], preview: 'c' })
  expect(session().returnPlace).toBeNull()
})

it('starts no review of an answer while another search’s questions are on screen', async () => {
  const { record, rerender, result, select, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b'], preview: 'b', retained: true })
  render(<QuestionNavigation navigation={result.current} recording={false} />)
  expect(screen.getByRole('button', { name: 'Review last answer' })).toBeDisabled()
  await act(async () => session().reviewLast())
  expect(select).not.toHaveBeenCalled()
  expect(session().returnPlace).toBeNull()
})
