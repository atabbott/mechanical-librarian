import { act, render, renderHook, screen, waitFor } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import type * as Router from '../src/router'
import type { DecisionCommand, LibrarySearch } from '../src/api/http'
import { useAttentionNavigation } from '../src/attentionNavigation'
import type { useAttentionQueue } from '../src/attentionQueue'
import { QuestionNavigation } from '../src/routes/QuestionNavigation'
import { attentionItem } from './fixtures'

const successor = vi.hoisted(() => vi.fn<(id: string) => Promise<string | null>>())
beforeEach(() => {
  successor.mockReset().mockResolvedValue(null)
})
vi.mock('../src/router', async (load) => ({
  ...(await load<typeof Router>()),
  useReviewContext: () => ({ http: { getCaseSuccessor: successor } }),
}))

interface Props {
  ids: readonly string[]
  preview: string
  q?: string
  retained?: boolean
  moves?: Readonly<Record<string, string>>
  field?: string | undefined
}
const setup = (initialProps: Props) => {
  const select = vi.fn(async () => undefined)
  const renders = vi.fn()
  const hook = renderHook(
    ({ ids, preview, q, retained = false, moves = {}, ...rest }: Props) => {
      const field = 'field' in rest ? rest.field : 'title'
      renders()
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
        caseMoves: moves,
        select,
        selectedLibrary: 'Books',
        selectedDestination: field,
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
  return { ...hook, renders, select, record, session }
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

it('keeps the way back when the answer being reviewed moves to the case that replaced its own', async () => {
  const { record, rerender, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  await act(async () => session().reviewLast())
  rerender({ ids: ['b', 'c'], preview: 'a' })
  const moves = { a: 'a2' }
  // The move is recorded before the address follows it, and the new case is
  // read before it names its field.
  rerender({ ids: ['b', 'c'], preview: 'a', moves })
  expect(session().returnPlace).not.toBeNull()
  rerender({ ids: ['b', 'c'], preview: 'a2', moves, field: undefined })
  expect(session().returnPlace).not.toBeNull()
  rerender({ ids: ['b', 'c'], preview: 'a2', moves })
  expect(session().returnPlace).toMatchObject({ id: 'b' })
  expect(session().count).toBe(1)
  // Changed on the new case, it is still the one answer.
  record('a2', 'accept')
  expect(session().count).toBe(1)
  record('a2', 'withdraw')
  expect(session().count).toBe(0)
  rerender({ ids: ['b', 'c'], preview: 'c', moves })
  expect(session().returnPlace).toBeNull()
})

it('reviews the last answer on the case that replaced its own while the owner was elsewhere', async () => {
  const { record, rerender, select, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  successor.mockImplementation(async (id) => (id === 'a' ? 'a2' : null))
  await act(async () => session().reviewLast())
  expect(select).toHaveBeenLastCalledWith('a2', 'title', undefined)
  rerender({ ids: ['b', 'c'], preview: 'a2' })
  expect(session().last).toBeUndefined()
  await act(async () => session().returnToReview())
  expect(select).toHaveBeenLastCalledWith('b', 'title', undefined)
})

it('opens no answer once the owner has gone elsewhere while it was looked for', async () => {
  const { record, rerender, select, session } = setup({ ids: ['a', 'b', 'c'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  let answer: (id: string | null) => void = () => undefined
  successor.mockReturnValue(new Promise((resolve) => (answer = resolve)))
  let review: Promise<void> | undefined
  act(() => {
    review = session().reviewLast()
  })
  rerender({ ids: ['b', 'c'], preview: 'c' })
  await act(async () => {
    answer('a2')
    await review
  })
  expect(select).not.toHaveBeenCalled()
  expect(session().returnPlace).toBeNull()
})

it('under a search follows a skip to its new case, and keeps one it cannot find', async () => {
  const { renders, rerender, session } = setup({ ids: ['a', 'b'], preview: 'a', q: 'house' })
  const skip = (id: string) =>
    act(() => session().skip({ ...attentionItem({ id }), attentionCursor: undefined }))
  skip('a')
  skip('b')
  successor.mockImplementation(async (id) => (id === 'a' ? 'a2' : null))
  rerender({ ids: ['a2', 'c'], preview: 'c', q: 'house' })
  await waitFor(() => expect(session().skipped.map((item) => item.id)).toEqual(['a2']))
  expect(session().pendingSkips).toBe(1)
  // Keeping it changes nothing, so the page comes to rest.
  await act(async () => new Promise((resolve) => setTimeout(resolve, 20)))
  const before = renders.mock.calls.length
  await act(async () => new Promise((resolve) => setTimeout(resolve, 20)))
  expect(renders.mock.calls).toHaveLength(before)
  // With every question in view, one that has gone is let go.
  rerender({ ids: ['a2', 'c'], preview: 'c' })
  await waitFor(() => expect(session().pendingSkips).toBe(0))
  expect(session().skipped.map((item) => item.id)).toEqual(['a2'])
})

it('holds the question controls while an answer is looked up, and yields to a command of the owner’s', async () => {
  const { record, rerender, result, select, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  let answer: (id: string | null) => void = () => undefined
  successor.mockReturnValue(new Promise((resolve) => (answer = resolve)))
  const page = render(<QuestionNavigation navigation={result.current} recording={false} />)
  const show = (recording = false) =>
    page.rerender(<QuestionNavigation navigation={result.current} recording={recording} />)
  let review: Promise<void> | undefined
  act(() => {
    review = session().reviewLast()
  })
  show()
  expect(screen.getByText('Opening that question…')).toBeVisible()
  for (const name of ['Review last answer', 'Next question', 'Skip for now'])
    expect(screen.getByRole('button', { name })).toBeDisabled()
  show(true)
  show()
  await act(async () => {
    answer(null)
    await review
  })
  show()
  expect(select).not.toHaveBeenCalled()
  expect(session().returnPlace).toBeNull()
  expect(screen.getByRole('button', { name: 'Skip for now' })).toBeEnabled()
})

it('lets go of a way back whose answer never opened', async () => {
  const { record, rerender, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  await act(async () => session().reviewLast())
  expect(session().returnPlace).not.toBeNull()
  rerender({ ids: ['b', 'c'], preview: 'c' })
  expect(session().returnPlace).toBeNull()
})

it('drops a lookup the owner walked away from, even once they are back where it began', async () => {
  const { record, rerender, select, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  let answer: (id: string | null) => void = () => undefined
  successor.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)))
  let review: Promise<void> | undefined
  act(() => {
    review = session().reviewLast()
  })
  expect(session().opening).toBe(true)
  rerender({ ids: ['b', 'c'], preview: 'c' })
  // Its controls do not wait for a lookup nobody wants any more.
  expect(session().opening).toBe(false)
  rerender({ ids: ['b', 'c'], preview: 'b' })
  await act(async () => {
    answer(null)
    await review
  })
  expect(select).not.toHaveBeenCalled()
  expect(session().returnPlace).toBeNull()
})

it('keeps a newer lookup going when one the owner left ends first', async () => {
  const { record, rerender, select, session } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  const answers: ((id: string | null) => void)[] = []
  successor.mockImplementation(() => new Promise((resolve) => answers.push(resolve)))
  const reviews: Promise<void>[] = []
  act(() => void reviews.push(session().reviewLast()))
  rerender({ ids: ['b', 'c'], preview: 'c' })
  act(() => void reviews.push(session().reviewLast()))
  await act(async () => {
    answers[0]?.(null)
    await reviews[0]
  })
  expect(session().opening).toBe(true)
  expect(select).not.toHaveBeenCalled()
  await act(async () => {
    answers[1]?.(null)
    await reviews[1]
  })
  expect(select).toHaveBeenCalledOnce()
  expect(session().returnPlace).toMatchObject({ id: 'c' })
})

it('drops a lookup still running when the owner leaves for another page', async () => {
  const { record, rerender, select, session, unmount } = setup({ ids: ['a', 'b'], preview: 'a' })
  record('a', 'accept')
  rerender({ ids: ['b', 'c'], preview: 'b' })
  let answer: (id: string | null) => void = () => undefined
  successor.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)))
  let review: Promise<void> | undefined
  act(() => {
    review = session().reviewLast()
  })
  unmount()
  await act(async () => {
    answer(null)
    await review
  })
  expect(successor).toHaveBeenCalled()
  expect(select).not.toHaveBeenCalled()
})
