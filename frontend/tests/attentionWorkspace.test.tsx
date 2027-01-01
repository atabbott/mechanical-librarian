import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, expect, it, vi } from 'vitest'
import { ApiError, BuildMismatchError, type ReviewHttp } from '../src/api/http'
import { normalizeDetailSearch, normalizeLibrarySearch } from '../src/router'
import {
  attentionItem,
  createHttp,
  createLiveStream,
  detail,
  library,
  loadRouteModules,
  renderRoute,
} from './fixtures'

beforeAll(loadRouteModules)

it('combines library, field and reason filters across empty pages, counts distinct works and clears an empty scope', async () => {
  const rows = [
    attentionItem(),
    attentionItem({
      id: 'case-2',
      title: 'Other Book',
      library: 'Audio',
      destination: 'authors',
      classificationReason: 'Two names disagree',
    }),
  ] as const
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
    cursor === 'last'
      ? { total: 2, items: [rows[1], rows[1]] }
      : cursor === 'empty'
        ? { total: 2, items: [], nextCursor: 'last' }
        : { total: 2, items: [rows[0]], nextCursor: 'empty' },
  )
  const { router } = renderRoute(
    '/library?attention=open&attentionLibrary=Audio&attentionField=authors&attentionReason=Two%20names%20disagree',
    http,
  )
  const rail = await screen.findByLabelText('Attention queue')
  expect(
    await within(rail).findByRole('button', { name: /Authors · Two names disagree, Other Book/u }),
  ).toBeVisible()
  expect(rail.querySelector('header p')).toHaveTextContent('1 question · 1 work')
  expect(rail.querySelectorAll('[data-attention-row]')).toHaveLength(1)
  expect(rail.querySelector('details')).not.toHaveAttribute('open')
  expect(within(rail).getByRole('button', { name: 'Clear filters' })).toBeVisible()
  expect(vi.mocked(http.getAttention).mock.calls.map(([query]) => query.cursor)).toEqual([
    undefined,
    'empty',
    'last',
  ])
  await userEvent.setup().click(within(rail).getByText('Filters 3'))
  fireEvent.change(within(rail).getByLabelText('Library'), { target: { value: 'Books' } })
  await within(rail).findByText('No questions match these filters.')
  fireEvent.click(within(rail).getByRole('button', { name: 'Clear filters' }))
  await waitFor(() => expect(router.state.location.search.attentionLibrary).toBeUndefined())
  expect(router.state.location.search.attentionField).toBeUndefined()
  expect(router.state.location.search.attentionReason).toBeUndefined()
  await waitFor(() =>
    expect(rail.querySelector('header p')).toHaveTextContent('2 questions · 2 works'),
  )
})

it('keeps the queue, full ribbon and scope while Previous, Next and Skip cross works and a page boundary without writing', async () => {
  const title = detail.fields[0]
  if (!title) throw new Error('title fixture required')
  const user = userEvent.setup()
  const first = attentionItem()
  const second = attentionItem({
    destination: 'description',
    classificationReason: 'Two descriptions disagree',
  })
  const third = attentionItem({ id: 'case-2', title: 'Second Book' })
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
    cursor
      ? { total: 3, items: [third] }
      : { total: 3, items: [first, second], nextCursor: 'later' },
  )
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
    ...detail,
    id,
    title: id === 'case-1' ? 'A Book' : 'Second Book',
    fields: [title, { ...title, destination: 'description' as const }],
  }))
  const { router } = renderRoute('/library?attention=open&attentionLibrary=Books', http)
  const rail = await screen.findByLabelText('Attention queue')
  await user.click(
    await within(rail).findByRole('button', { name: /Title · Title needs a decision, A Book/u }),
  )
  await screen.findByRole('navigation', { name: 'Question navigation' })
  expect(rail).toBeInTheDocument()
  expect(document.querySelector('.library-works')).toBeNull()
  expect(document.querySelectorAll('.field-filmstrip > button').length).toBeGreaterThanOrEqual(2)
  await user.click(screen.getByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('description'))
  await user.click(screen.getByRole('button', { name: 'Next question' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  expect(router.state.location.search).toMatchObject({
    attention: 'open',
    attentionLibrary: 'Books',
  })
  await user.click(screen.getByRole('button', { name: 'Previous question' }))
  await waitFor(() =>
    expect(router.state.location.search).toMatchObject({ preview: 'case-1', field: 'description' }),
  )
  expect(http.recordDecision).not.toHaveBeenCalled()
  act(() => router.history.back())
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
})

it('advances only after a confirmed answer, keeps a failed answer in place and never claims the full work complete from filtered rows', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const record = http.recordDecision
  let decided = false
  let fail = true
  const first = attentionItem()
  const second = attentionItem({ id: 'case-2', title: 'Second Book' })
  http.getAttention = vi.fn(async () => ({
    total: decided ? 1 : 2,
    items: decided ? [second] : [first, second],
  }))
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
    ...detail,
    id,
    title: id === 'case-1' ? 'A Book' : 'Second Book',
  }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    if (fail) throw new ApiError(503, 'unavailable')
    decided = true
    return record(id, command)
  })
  const { router } = renderRoute(
    '/library?attention=open&attentionField=title&preview=case-1',
    http,
  )
  const choice = await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
  await user.click(choice)
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(1))
  await screen.findByRole('button', { name: 'Try the same choice again' })
  expect(router.state.location.search.preview).toBe('case-1')
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  fail = false
  await user.click(screen.getByRole('button', { name: 'Try the same choice again' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  expect(screen.getByText('This review: 1 answered · 0 skipped')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Review last answer' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
  expect(document.querySelector('.decision-canvas')).toHaveTextContent('Your choice')
  expect(http.recordDecision).toHaveBeenCalledTimes(2)
  await user.click(screen.getByRole('button', { name: 'Return to review' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  expect(router.state.location.search.attentionField).toBe('title')
  await user.click(screen.getByText('Filters 1', { exact: true }))
  await user.selectOptions(screen.getByLabelText('Field', { exact: true }), 'description')
  expect(screen.queryByText('This review: 1 answered · 0 skipped')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Review last answer' })).toBeNull()
  await user.selectOptions(screen.getByLabelText('Field', { exact: true }), 'title')
  expect(screen.getByText('This review: 1 answered · 0 skipped')).toBeVisible()
  expect(screen.queryByRole('heading', { name: 'Review complete' })).toBeNull()
  expect(screen.getByLabelText('Attention queue')).toBeInTheDocument()
})

it('does not move a newer filter scope when an earlier answer arrives', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const record = http.recordDecision
  let release!: () => void
  const held = new Promise<void>((resolve) => {
    release = resolve
  })
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    await held
    return record(id, command)
  })
  http.getAttention = vi.fn(async () => ({
    total: 2,
    items: [attentionItem(), attentionItem({ id: 'case-2', title: 'Other Book' })],
  }))
  const { router } = renderRoute('/library?attention=open&preview=case-1&field=title', http)
  await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
  expect(router.state.location.search.preview).toBe('case-1')
  await user.click(screen.getByText('Filters', { exact: true }))
  fireEvent.change(screen.getByLabelText('Field', { exact: true }), { target: { value: 'isbn' } })
  await waitFor(() => expect(router.state.location.search.attentionField).toBe('isbn'))
  await act(async () => release())
  await waitFor(() =>
    expect(document.querySelector('.decision-canvas')).toHaveTextContent('Your choice'),
  )
  expect(router.state.location.search).toMatchObject({
    preview: 'case-1',
    field: 'title',
    attentionField: 'isbn',
  })
  expect(screen.queryByText('Review complete')).toBeNull()
})

it('keeps the final answered field available and reports only the exhausted scope', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const record = http.recordDecision
  let decided = false
  http.getAttention = vi.fn(async () => ({
    total: decided ? 0 : 1,
    items: decided ? [] : [attentionItem()],
  }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    decided = true
    return record(id, command)
  })
  const { router } = renderRoute(
    '/library?attention=open&attentionField=title&preview=case-1&field=title',
    http,
  )
  await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
  expect(await screen.findByText('No questions remain in this view.')).toBeVisible()
  expect(router.state.location.search).toMatchObject({
    preview: 'case-1',
    field: 'title',
    attentionField: 'title',
  })
  expect(screen.queryByText('Review complete')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Next question' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Review last answer' })).toBeNull()
  expect(screen.getByRole('button', { name: 'All works' })).toBeEnabled()
})

it('bounds eager filter reads and exposes later matching pages without claiming a complete count', async () => {
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
    const page = Number(cursor ?? 1)
    return {
      total: 22,
      items: [
        attentionItem({
          id: `case-${String(page)}`,
          title: `Book ${String(page)}`,
          destination: page === 1 || page === 22 ? 'isbn' : 'title',
        }),
      ],
      ...(page < 22 ? { nextCursor: String(page + 1) } : {}),
    }
  })
  renderRoute('/library?attention=open&attentionField=isbn', http)
  const rail = await screen.findByLabelText('Attention queue')
  await waitFor(() => expect(http.getAttention).toHaveBeenCalledTimes(20))
  expect(rail.querySelector('header p')).toHaveTextContent('1 question · 1 work loaded')
  expect(
    within(rail).getByText('More questions and reasons may appear as you load more.'),
  ).toBeVisible()
  const user = userEvent.setup()
  await user.click(within(rail).getByRole('button', { name: 'Load more attention' }))
  await waitFor(() => expect(http.getAttention).toHaveBeenCalledTimes(21))
  await user.click(within(rail).getByRole('button', { name: 'Load more attention' }))
  await waitFor(() =>
    expect(rail.querySelector('header p')).toHaveTextContent(/^2 questions · 2 works$/u),
  )
  expect(rail.querySelectorAll('[data-attention-row]')).toHaveLength(2)
  expect(within(rail).queryByRole('button', { name: 'Load more attention' })).toBeNull()
})

it('preserves an exact long reason through URL and diagnostic roundtrips', () => {
  const attentionReason = 'A source disagrees — owner’s edition & volume? '.repeat(20)
  const scope = {
    attention: 'open',
    attentionLibrary: 'Books',
    attentionField: 'title',
    attentionReason,
  }
  const decoded = Object.fromEntries(new URLSearchParams(new URLSearchParams(scope).toString()))
  const library = normalizeLibrarySearch(decoded)
  const diagnostic = normalizeDetailSearch({ ...library, subview: 'evidence' })
  expect(normalizeLibrarySearch({ ...diagnostic })).toMatchObject(scope)
  expect(normalizeLibrarySearch({ attentionReason: 42 }).attentionReason).toBeUndefined()
  expect(normalizeDetailSearch({ attentionReason: '' }).attentionReason).toBeUndefined()
  expect(normalizeLibrarySearch({ q: 'x'.repeat(129) }).q).toBeUndefined()
})

it.each(['first', 'later'] as const)(
  'locates a fresh later-page deep link while the %s page waits before enabling decisions or traversal',
  async (heldPage) => {
    const user = userEvent.setup()
    let release: (() => void) | undefined
    const later = new Promise<void>((resolve) => {
      release = resolve
    })
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
      if ((heldPage === 'first' && !cursor) || (heldPage === 'later' && cursor)) await later
      if (!cursor) return { total: 3, items: [attentionItem()], nextCursor: 'later' }
      return { total: 3, items: [attentionItem({ id: 'case-2' }), attentionItem({ id: 'case-3' })] }
    })
    http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id }))
    const { router } = renderRoute(
      '/library?attention=open&attentionDetail=open&preview=case-2&field=title&attentionCursor=later',
      http,
    )
    await screen.findByRole('navigation', { name: 'Question navigation' })
    expect(screen.getByRole('button', { name: 'Next question' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Skip for now' })).toBeDisabled()
    expect(
      await screen.findByRole('radio', { name: 'Choose proposed value: New title' }),
    ).toBeDisabled()
    await act(async () => {
      release?.()
    })
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Previous question' })).toBeEnabled(),
    )
    expect(screen.getByRole('radio', { name: 'Choose proposed value: New title' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Next question' }))
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-3'))
    await user.click(screen.getByRole('button', { name: 'Previous question' }))
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
    await user.click(screen.getByRole('button', { name: 'Previous question' }))
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
    expect(http.recordDecision).not.toHaveBeenCalled()
  },
)

it('keeps queue labels concise without changing exact reason filters', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const meaningful = 'Two sources disagree about the title.'
  const missingReason = attentionItem({ id: 'case-3', title: 'Missing reason' })
  delete missingReason.classificationReason
  http.getAttention = vi.fn(async () => ({
    total: 4,
    items: [
      attentionItem({ classificationReason: 'This field needs your choice.' }),
      attentionItem({ id: 'case-2', title: 'Empty reason', classificationReason: '' }),
      missingReason,
      attentionItem({ id: 'case-4', title: 'Meaningful reason', classificationReason: meaningful }),
    ],
  }))
  const { router } = renderRoute('/library?attention=open', http)
  const rail = await screen.findByLabelText('Attention queue')
  expect(await within(rail).findByRole('button', { name: 'Title, A Book' })).toHaveTextContent(
    /^Title$/u,
  )
  expect(within(rail).getByRole('button', { name: 'Title, Empty reason' })).toHaveTextContent(
    /^Title$/u,
  )
  expect(within(rail).getByRole('button', { name: 'Title, Missing reason' })).toHaveTextContent(
    /^Title$/u,
  )
  expect(
    within(rail).getByRole('button', {
      name: 'Title · Two sources disagree about the title, Meaningful reason',
    }),
  ).toHaveTextContent('Title · Two sources disagree about the title')
  await user.click(within(rail).getByText('Filters', { selector: 'summary' }))
  await user.selectOptions(within(rail).getByRole('combobox', { name: 'Reason' }), meaningful)
  await waitFor(() => expect(router.state.location.search.attentionReason).toBe(meaningful))
  await waitFor(() => expect(rail.querySelectorAll('.attention-queue-item')).toHaveLength(1))
})

it.each([
  ['library', 'attentionLibrary=Audio', { library: 'Audio' }],
  ['reason', 'attentionReason=Names%20disagree', { classificationReason: 'Names disagree' }],
] as const)(
  'answers a question outside the %s filter without waiting, then moves to a matching one',
  async (_name, filter, matching) => {
    const user = userEvent.setup()
    const http = createHttp()
    const record = http.recordDecision
    const other = attentionItem({ id: 'case-2', title: 'Second Book', ...matching })
    let decided = false
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
      if (cursor === 'never') return new Promise(() => undefined)
      return { total: 9, items: decided ? [other] : [attentionItem(), other], nextCursor: 'never' }
    })
    http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id }))
    http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
      decided = true
      return record(id, command)
    })
    const { router } = renderRoute(
      `/library?attention=open&${filter}&preview=case-1&field=title`,
      http,
    )
    const choice = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    await waitFor(() => expect(choice).toBeEnabled())
    await user.click(choice)
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
    expect(http.recordDecision).toHaveBeenCalledOnce()
  },
)

it('says when no matching question remains after an answer outside the filter', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getAttention = vi.fn(async () => ({ total: 1, items: [attentionItem()] }))
  const { router } = renderRoute(
    '/library?attention=open&attentionLibrary=Audio&preview=case-1&field=title',
    http,
  )
  await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
  expect(await screen.findByText('No questions remain in this view.')).toBeVisible()
  expect(router.state.location.search.preview).toBe('case-1')
})

it('stays on a decided field when its answer changes', async () => {
  const title = detail.fields[0]
  if (!title) throw new Error('title fixture required')
  const user = userEvent.setup()
  const http = createHttp()
  const other = attentionItem({ id: 'case-2', title: 'Second Book' })
  http.getAttention = vi.fn(async () => ({ total: 1, items: [other] }))
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
    ...detail,
    id,
    fields: [
      {
        ...title,
        classification: 'human_recorded' as const,
        classificationCause: 'human_decided' as const,
        needsAttention: false,
        humanDecision: {
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-1',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: 'proposal-1',
          review_case_id: 'case-1',
          selected_value: { kind: 'text' as const, value: 'New title' },
          target_fingerprint: 'fingerprint-1',
        },
      },
    ],
  }))
  const { router } = renderRoute('/library?attention=open&preview=case-1&field=title', http)
  await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50))
  })
  expect(router.state.location.search.preview).toBe('case-1')
})

it('clears a typed search on Escape and closes the queue from an empty one', async () => {
  const user = userEvent.setup()
  const { router } = renderRoute('/library?attention=open', createHttp())
  const box = within(await screen.findByLabelText('Attention queue')).getByRole('searchbox')
  await user.type(box, 'Boo')
  await waitFor(() => expect(router.state.location.search.q).toBe('Boo'))
  await user.keyboard('{Escape}')
  expect(box).toHaveValue('')
  await waitFor(() => expect(router.state.location.search.q).toBeUndefined())
  expect(router.state.location.search.attention).toBe('open')
  expect(box).toHaveFocus()
  await user.keyboard('{Escape}')
  await waitFor(() => expect(router.state.location.search.attention).toBeUndefined())
})

it('keeps a clear that is still on its way when a filter or a search follows it', async () => {
  const http = createHttp()
  const rows = [
    attentionItem({ destination: 'isbn' }),
    attentionItem({ id: 'case-2', title: 'Other Book', library: 'Audio', destination: 'authors' }),
  ]
  http.getAttention = vi.fn(async () => ({ total: 2, items: rows }))
  const { router } = renderRoute(
    '/library?attention=open&attentionLibrary=Audio&attentionField=authors',
    http,
  )
  const rail = await screen.findByLabelText('Attention queue')
  await within(rail).findByRole('button', { name: /Other Book/u })
  await userEvent.setup().click(within(rail).getByText('Filters 2'))
  fireEvent.click(within(rail).getByRole('button', { name: 'Clear filters' }))
  fireEvent.change(within(rail).getByLabelText('Field'), { target: { value: 'isbn' } })
  await waitFor(() => expect(router.state.location.search.attentionField).toBe('isbn'))
  expect(router.state.location.search.attentionLibrary).toBeUndefined()

  fireEvent.click(within(rail).getByRole('button', { name: 'Clear filters' }))
  fireEvent.change(within(rail).getByRole('searchbox'), { target: { value: 'Book' } })
  await waitFor(() => expect(router.state.location.search.q).toBe('Book'))
  expect(router.state.location.search.attentionField).toBeUndefined()

  // A clear pressed after a filter wins over it.
  fireEvent.change(within(rail).getByLabelText('Field'), { target: { value: 'isbn' } })
  fireEvent.click(within(rail).getByRole('button', { name: 'Clear filters' }))
  await waitFor(() => expect(router.state.location.search.q).toBeUndefined())
  expect(router.state.location.search.attentionField).toBeUndefined()
})

it('drops a field filter that names no field, from either address', () => {
  for (const attentionField of ['__proto__', 'constructor', 'nothing', '', 7]) {
    expect(normalizeLibrarySearch({ attentionField })).not.toHaveProperty('attentionField')
    expect(normalizeDetailSearch({ attentionField })).not.toHaveProperty('attentionField')
  }
  expect(normalizeLibrarySearch({ attentionField: 'isbn' }).attentionField).toBe('isbn')
  expect(normalizeDetailSearch({ attentionField: 'isbn' }).attentionField).toBe('isbn')
})

it('puts focus on the queue heading when a refresh that failed loads on Try again', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  let fail = false
  http.getAttention = vi.fn(async () => {
    if (fail) throw new ApiError(503, 'unavailable')
    return { total: 1, items: [attentionItem()] }
  })
  const { queryClient } = renderRoute('/library?attention=open', http)
  const rail = await screen.findByLabelText('Attention queue')
  await within(rail).findByRole('button', { name: /A Book/u })
  fail = true
  await act(() => queryClient.refetchQueries({ queryKey: ['attention', 'workspace'] }))
  const retry = await within(rail).findByRole('button', { name: 'Try again' })
  fail = false
  await user.click(retry)
  await waitFor(() =>
    expect(within(rail).getByRole('heading', { name: /Attention/u })).toHaveFocus(),
  )
  expect(within(rail).queryByRole('button', { name: 'Try again' })).toBeNull()
})

it('puts focus on Reload when a refresh retry finds a newer build', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  let failure: Error | null = null
  http.getAttention = vi.fn(async () => {
    if (failure) throw failure
    return { total: 1, items: [attentionItem()] }
  })
  const { queryClient } = renderRoute('/library?attention=open', http)
  const rail = await screen.findByLabelText('Attention queue')
  await within(rail).findByRole('button', { name: /A Book/u })
  failure = new ApiError(503, 'unavailable')
  await act(() => queryClient.refetchQueries({ queryKey: ['attention', 'workspace'] }))
  const retry = await within(rail).findByRole('button', { name: 'Try again' })
  failure = new BuildMismatchError()
  await user.click(retry)
  await waitFor(() => expect(within(rail).getByRole('button', { name: /Reload/u })).toHaveFocus())
})

it('sets aside only the current question, restores the last skip and preserves ordinary navigation', async () => {
  const user = userEvent.setup()
  const title = detail.fields[0]
  if (!title) throw new Error('title fixture required')
  const http = createHttp()
  http.getAttention = vi.fn(async () => ({
    total: 2,
    items: [attentionItem(), attentionItem({ destination: 'description' })],
  }))
  http.getCaseDetail = vi.fn(async () => ({
    ...detail,
    fields: [title, { ...title, destination: 'description' as const }],
  }))
  const { router } = renderRoute('/library?attention=open&preview=case-1&field=title', http)
  await user.click(await screen.findByRole('button', { name: 'Next question' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('description'))
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('title'))
  expect(screen.getByText('This review: 0 answered · 1 skipped')).toBeVisible()
  const rail = screen.getByLabelText('Attention queue')
  await user.click(within(rail).getByRole('button', { name: /Description/u }))
  await waitFor(() => expect(router.state.location.search.field).toBe('description'))
  expect(screen.getByRole('button', { name: 'Put back in this review' })).toBeEnabled()
  await user.click(screen.getByRole('button', { name: 'Previous question' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('title'))
  await user.click(screen.getByRole('button', { name: 'Skip for now' }))
  expect(await screen.findByText('Only skipped questions remain in this view.')).toBeVisible()
  expect(screen.getByText('This review: 0 answered · 2 skipped')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Put back in this review' }))
  expect(screen.getByText('This review: 0 answered · 1 skipped')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Restore skipped questions' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('description'))
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  expect(http.recordDecision).not.toHaveBeenCalled()
})

it('does not call the questions passed with Next skipped when the last page is empty', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
    cursor
      ? { total: 3, items: [] }
      : {
          total: 3,
          items: ['case-1', 'case-2', 'case-3'].map((id) => attentionItem({ id })),
          nextCursor: 'later',
        },
  )
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id }))
  const { router } = renderRoute(
    '/library?attention=open&attentionDetail=open&preview=case-1&field=title',
    http,
  )
  await user.click(await screen.findByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  // The work was already open, so no list gave way to it.
  expect(document.querySelector('[data-step-to]')).toBeNull()
  await user.click(await screen.findByRole('button', { name: 'Next question' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-3'))
  await user.click(await screen.findByRole('button', { name: 'Next question' }))
  expect(await screen.findByText('Last question in this view.')).toBeVisible()
  expect(screen.queryByText('Only skipped questions remain in this view.')).toBeNull()
})

it('keeps skips through failed reads and retires them only when a complete read removes that question', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  let fails = false
  let rows = [attentionItem(), attentionItem({ id: 'case-2' })]
  http.getAttention = vi.fn(async () => {
    if (fails) throw new ApiError(503, 'unavailable')
    return { total: rows.length, items: rows }
  })
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id }))
  const { queryClient, router } = renderRoute(
    '/library?attention=open&preview=case-1&field=title',
    http,
  )
  await user.click(await screen.findByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  fails = true
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ['attention'] })
  })
  expect(screen.getByText('This review: 0 answered · 1 skipped')).toBeVisible()
  fails = false
  rows = [attentionItem({ id: 'case-2' })]
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ['attention'] })
  })
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: 'Check skipped questions again' })).toBeNull(),
  )
  rows = [attentionItem(), attentionItem({ id: 'case-2' })]
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ['attention'] })
  })
  await user.click(await screen.findByRole('button', { name: 'Previous question' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
  expect(screen.getByRole('button', { name: 'Skip for now' })).toBeEnabled()
})

it('does not count or advance an acknowledged answer whose exact case cannot be read', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const record = http.recordDecision
  let recorded = false
  http.getAttention = vi.fn(async () => ({
    total: 2,
    items: [attentionItem(), attentionItem({ id: 'case-2' })],
  }))
  http.getCaseDetail = vi.fn(async () => {
    if (recorded) throw new ApiError(503, 'unavailable')
    return detail
  })
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    recorded = true
    return { ...(await record(id, command)), confirmation: { status: 'unavailable' as const } }
  })
  const { router } = renderRoute('/library?attention=open&preview=case-1&field=title', http)
  await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
  await screen.findByRole('button', { name: 'Reload this work' })
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  expect(router.state.location.search.preview).toBe('case-1')
  expect(screen.queryByRole('button', { name: 'Review last answer' })).toBeNull()
})

it('carries skipped fields to a proved successor across pages and filters, then restores them without writing', async () => {
  const user = userEvent.setup()
  const title = detail.fields[0]
  if (!title) throw new Error('title fixture required')
  let replaced = false
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
    cursor
      ? { total: 3, items: [attentionItem({ id: 'case-2' })] }
      : {
          total: 3,
          items: [
            attentionItem({ id: replaced ? 'case-new' : 'case-1' }),
            attentionItem({ id: replaced ? 'case-new' : 'case-1', destination: 'description' }),
          ],
          nextCursor: 'later',
        },
  )
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
    ...detail,
    id,
    fields: [title, { ...title, destination: 'description' }],
  }))
  http.getCaseSuccessor = vi.fn(async () => 'case-new')
  const { queryClient, router } = renderRoute(
    '/library?attention=open&preview=case-1&field=title',
    http,
  )
  await user.click(await screen.findByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.field).toBe('description'))
  await user.click(screen.getByRole('button', { name: 'Skip for now' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  expect(screen.getByText('This review: 0 answered · 2 skipped')).toBeVisible()
  await user.click(screen.getByText('Filters', { exact: true }))
  await user.selectOptions(screen.getByLabelText('Field', { exact: true }), 'title')
  expect(screen.getByText('This review: 0 answered · 1 skipped')).toBeVisible()
  replaced = true
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ['attention'] })
  })
  await waitFor(() => expect(http.getCaseSuccessor).toHaveBeenCalledWith('case-1'))
  await user.click(screen.getByRole('button', { name: 'Clear filters' }))
  await waitFor(() => expect(screen.getByText('This review: 0 answered · 2 skipped')).toBeVisible())
  await user.click(screen.getByRole('button', { name: 'Restore skipped questions' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-new'))
  expect(screen.getByText('This review: 0 answered · 0 skipped')).toBeVisible()
  expect(http.recordDecision).not.toHaveBeenCalled()
})

it('counts the choice once when choosing and pinning the current value', async () => {
  const user = userEvent.setup()
  const title = detail.fields[0]
  if (!title) throw new Error('title fixture required')
  const http = createHttp()
  const offered = {
    ...detail,
    fields: [{ ...title, pinControl: { pin: 'available' as const, unpin: false } }],
  }
  http.getCaseDetail = vi.fn(async () => offered)
  const record = http.recordDecision
  let confirmed = detail
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    const result = await record(id, command)
    if (command.outcome !== 'pin' && result.confirmation.status === 'confirmed')
      confirmed = {
        ...result.confirmation.case,
        fields: result.confirmation.case.fields.map((field) => ({
          ...field,
          pinControl: { pin: 'available', unpin: false },
        })),
      }
    if (command.outcome === 'pin')
      confirmed = {
        ...confirmed,
        fields: confirmed.fields.map((field) => ({
          ...field,
          pin: {
            state: 'in_force',
            value: { destination: 'title', state: 'value', value: 'Old title', formatted: null },
          },
          pinControl: { pin: 'available', unpin: true },
        })),
      }
    return { ...result, confirmation: { status: 'confirmed', case: confirmed } }
  })
  http.getAttention = vi.fn(async () => ({ total: 1, items: [attentionItem()] }))
  const { router } = renderRoute('/library?attention=open&preview=case-1&field=title', http)
  const pin = (await screen.findAllByRole('button', { name: 'Pin this value' }))[0]
  if (!pin) throw new Error('current value pin required')
  await user.click(pin)
  expect(await screen.findByRole('button', { name: 'Unpin' })).toBeEnabled()
  expect(vi.mocked(http.recordDecision).mock.calls.map(([, command]) => command.outcome)).toEqual([
    'keep_current',
    'pin',
  ])
  expect(screen.getByText('This review: 1 answered · 0 skipped')).toBeVisible()
  expect(router.state.location.search.preview).toBe('case-1')
})

const answeredThenNext = async () => {
  const user = userEvent.setup()
  const updates = createLiveStream()
  const http = createHttp()
  const record = http.recordDecision
  const page = { decided: false, replaced: false }
  http.getAttention = vi.fn(async () => ({
    total: page.decided ? 1 : 2,
    items: [
      ...(page.decided ? [] : [attentionItem()]),
      attentionItem({ id: 'case-2', title: 'Second Book' }),
    ],
  }))
  http.getLibrary = vi.fn(async () => ({
    ...library,
    works: library.works.map((work) =>
      page.replaced && work.reviewCaseId === 'case-1'
        ? { ...work, id: 'case-9', reviewCaseId: 'case-9' }
        : work,
    ),
  }))
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
    if (page.replaced && id === 'case-1') throw new ApiError(409, 'stale')
    return { ...detail, id }
  })
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (id, command) => {
    page.decided = true
    return record(id, command)
  })
  http.getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>(async (id) =>
    page.replaced && id === 'case-1' ? 'case-9' : null,
  )
  const { router } = renderRoute(
    '/library?attention=open&preview=case-1&field=title',
    http,
    updates,
  )
  await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  return { http, page, router, updates, user }
}

it('keeps the way back when a rescan replaces the answer while it is open', async () => {
  const { page, router, updates, user } = await answeredThenNext()
  await user.click(await screen.findByRole('button', { name: 'Review last answer' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
  expect(await screen.findByRole('button', { name: 'Return to review' })).toBeEnabled()
  page.replaced = true
  await act(async () => {
    updates.announce({ sequence: 1, subject: null, topic: 'library' })
  })
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-9'))
  await user.click(await screen.findByRole('button', { name: 'Return to review' }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  expect(await screen.findByRole('button', { name: 'Review last answer' })).toBeEnabled()
})

it('leaves the owner on a question answered while their last answer is looked up', async () => {
  const { http, router, user } = await answeredThenNext()
  let release: (successor: string | null) => void = () => undefined
  http.getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>(
    () => new Promise((resolve) => (release = resolve)),
  )
  let recorded: () => void = () => undefined
  const record = vi.mocked(http.recordDecision)
  const recorder = record.getMockImplementation()
  record.mockImplementation(async (...args) => {
    await new Promise<void>((resolve) => (recorded = resolve))
    if (!recorder) throw new Error('recorder required')
    return recorder(...args)
  })
  await user.click(await screen.findByRole('button', { name: 'Review last answer' }))
  await screen.findByText('Opening that question…')
  await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
  await waitFor(() => expect(record).toHaveBeenCalledTimes(2))
  await act(async () => release(null))
  expect(router.state.location.search.preview).toBe('case-2')
  expect(screen.queryByRole('button', { name: 'Return to review' })).toBeNull()
  await act(async () => recorded())
  expect(await screen.findByText(/2 answered/u)).toBeVisible()
})
