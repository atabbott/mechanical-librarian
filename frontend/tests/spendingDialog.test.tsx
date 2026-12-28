// Asking first (ADR-0120 decisions 11 to 16, #2278): the words for the new
// questions that wait, the limit's raise and removal lines, and Activity's
// condition with the owner's press. The model change dialog is driven through
// Settings in router.settings.test.tsx.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, renderHook, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import type { ReviewerSpendingView } from '../src/api/http'
import { MonthlyLimit } from '../src/components/MonthlyLimit'
import { useReviewerConditions } from '../src/reviewerConditions'
import {
  attentionWaiting,
  raiseLine,
  removalConfirmation,
  dialogBody,
  modelEstimateLine,
  shownWaiting,
  suggestionsAtLimit,
  tasteEstimateLine,
  waitingHeading,
  waitingParagraph,
} from '../src/reviewerSpending'
import type { SpendingWaiting } from '../src/reviewerSpending'
import { createHttp, noLimitSpending, renderRoute } from './fixtures'

const dollar = 1_000_000_000
const waiting = (overrides: Partial<SpendingWaiting> = {}): SpendingWaiting => ({
  cover_observation: 380,
  description_rewrite: 32,
  at_limit: false,
  estimate: 21 * dollar,
  fits: false,
  answer: null,
  ...overrides,
})
const limited = (overrides: Partial<ReviewerSpendingView> = {}): ReviewerSpendingView => ({
  ...noLimitSpending,
  limit: 30,
  used: 18_400_000_000,
  left: 11_600_000_000,
  waiting: waiting(),
  ...overrides,
})

describe('the words for questions that wait', () => {
  it('says the heading, the text and Attention’s line as accepted', () => {
    const view = limited()
    const shown = shownWaiting(view)
    if (shown === null) throw new Error('the waiting questions are shown')
    expect(waitingHeading(shown)).toBe('412 new reviewer questions are waiting')
    expect(waitingParagraph(view, shown)).toBe(
      'The last scan prepared every book and left out 380 cover comparisons and 32 description suggestions. Their estimate is $21, and $11.60 of your $30 monthly limit is left.',
    )
    expect(attentionWaiting(view, shown)).toBe(
      '412 new reviewer questions are estimated at $21. $11.60 of your $30 monthly limit is left.',
    )
    expect(waitingHeading(waiting({ cover_observation: 1, description_rewrite: 0 }))).toBe(
      '1 new reviewer question is waiting',
    )
  })

  it('says one kind, the limit and no estimate', () => {
    const view = limited()
    expect(waitingParagraph(view, waiting({ description_rewrite: 0 }))).toBe(
      'The last scan prepared every book and left out 380 cover comparisons. Their estimate is $21, and $11.60 of your $30 monthly limit is left.',
    )
    expect(
      waitingParagraph(
        limited({ left: 30 * dollar }),
        waiting({ at_limit: true, estimate: 41 * dollar }),
      ),
    ).toBe(
      '380 cover comparisons and 32 description suggestions were left out at the monthly limit. Their estimate is $41, and $30 of your $30 monthly limit is left.',
    )
    expect(waitingParagraph(view, waiting({ description_rewrite: 0, estimate: null }))).toBe(
      'The last scan prepared every book and left out 380 cover comparisons. No estimate for these questions. $11.60 of your $30 monthly limit is left.',
    )
    expect(removalConfirmation(limited({ waiting: waiting({ estimate: null }) }))).toBe(
      'Removing the limit asks the 412 waiting questions. No estimate for these questions.',
    )
  })

  it('shows nothing that fits, nothing with no limit, and what the owner held', () => {
    expect(shownWaiting(limited({ waiting: waiting({ fits: true }) }))).toBeNull()
    expect(shownWaiting({ ...noLimitSpending, waiting: waiting() })).toBeNull()
    expect(
      shownWaiting(limited({ waiting: waiting({ fits: true, answer: 'without' }) })),
    ).not.toBeNull()
  })

  it('says the estimates beside the models and in the dialog', () => {
    const row = {
      task: 'description_rewrite' as const,
      engine: 'anthropic' as const,
      model: 'claude-sonnet',
      works: 1722,
      per_question: 1_990_000,
      estimate: 3 * dollar,
    }
    expect(modelEstimateLine({ ...row, estimate: 27 * dollar })).toBe(
      'Estimate for your 1,722 works: about $27',
    )
    // Rounded up, never down, so "more than is left" holds for its figures.
    expect(modelEstimateLine({ ...row, estimate: 20_100_000_000 })).toBe(
      'Estimate for your 1,722 works: about $21',
    )
    expect(modelEstimateLine({ ...row, estimate: null })).toBe('No estimate for this model.')
    expect(modelEstimateLine(undefined)).toBe('No estimate for this model.')
    expect(dialogBody(limited({ left: 1_600_000_000 }), row, 'Claude Sonnet')).toBe(
      'Claude Sonnet writes description suggestions for your 1,722 works again, an estimated $3. $1.60 of your $30 monthly limit is left. At the limit, books are prepared without the remaining suggestions.',
    )
    expect(
      tasteEstimateLine(limited({ taste: { build: 400_000_000, suggestions_held: false } })),
    ).toBe('Estimate for one taste profile: about $0.40')
    expect(
      suggestionsAtLimit(Date.UTC(2027, 0, 1) / 1000, new Date(Date.UTC(2026, 11, 28))),
    ).toMatch(
      /^Mechanical Librarian reached your monthly limit\. Suggestions resume on .+, or sooner if you raise the limit\.$/u,
    )
  })
})

const renderLimit = (view: ReviewerSpendingView, setMonthlyLimit = vi.fn()) => {
  const http = { ...createHttp(), setMonthlyLimit }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <MonthlyLimit http={http} view={view} onDraft={vi.fn()} />
    </QueryClientProvider>,
  )
}

describe('the limit while questions wait', () => {
  it('says what a higher amount asks, and nothing for a lower one', async () => {
    renderLimit(limited())
    const user = userEvent.setup()
    const field = screen.getByRole('textbox', { name: 'Amount in US dollars' })
    await user.clear(field)
    await user.type(field, '50')
    expect(
      screen.getByText(
        'Saving a higher limit asks the 412 waiting questions if their estimate fits.',
      ),
    ).toBeVisible()
    await user.clear(field)
    await user.type(field, '20')
    expect(screen.queryByText(/Saving a higher limit/u)).toBeNull()
  })

  it('describes the field by the raise line while it shows', async () => {
    renderLimit(limited())
    const user = userEvent.setup()
    const field = screen.getByRole('textbox', { name: 'Amount in US dollars' })
    await user.clear(field)
    await user.type(field, '50')
    expect(field).toHaveAccessibleDescription(
      '1 to 10,000 Saving a higher limit asks the 412 waiting questions if their estimate fits.',
    )
  })

  it('announces a saved limit with the month’s figure', async () => {
    const setMonthlyLimit = vi.fn(async () => limited({ limit: 50, left: 31_600_000_000 }))
    renderLimit(limited(), setMonthlyLimit)
    const user = userEvent.setup()
    const field = screen.getByRole('textbox', { name: 'Amount in US dollars' })
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
    await user.clear(field)
    await user.type(field, '50')
    await user.click(screen.getByRole('button', { name: 'Save limit' }))
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('$18.40 of $50 used in December.'),
    )
  })

  it('confirms a removal, and Keep limit returns focus and sends nothing', async () => {
    const setMonthlyLimit = vi.fn(async () => ({ ...limited(), limit: null }))
    renderLimit(limited(), setMonthlyLimit)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Remove limit' }))
    expect(
      screen.getByText('Removing the limit asks the 412 waiting questions, an estimated $21.'),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Keep limit' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove limit' })).toHaveFocus())
    expect(setMonthlyLimit).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Remove limit' }))
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByText(/Removing the limit asks/u)).toBeNull())
    await user.click(screen.getByRole('button', { name: 'Remove limit' }))
    await user.click(screen.getByRole('button', { name: 'Remove limit' }))
    await waitFor(() =>
      expect(setMonthlyLimit).toHaveBeenCalledWith({ limit: null, expected_revision: 0 }),
    )
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Amount in US dollars' })).toHaveFocus(),
    )
  })

  it('removes a limit at once when nothing waits', async () => {
    const setMonthlyLimit = vi.fn(async () => ({ ...limited(), limit: null }))
    renderLimit(limited({ waiting: null }), setMonthlyLimit)
    await userEvent.setup().click(screen.getByRole('button', { name: 'Remove limit' }))
    await waitFor(() => expect(setMonthlyLimit).toHaveBeenCalled())
  })
})

describe('Activity’s condition while questions wait', () => {
  it('names the waiting questions with the revision the press answers, and Action needed', async () => {
    const view = limited({ revision: 7 })
    const http = { ...createHttp(), getReviewerSpending: vi.fn().mockResolvedValue(view) }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { result } = renderHook(() => useReviewerConditions(http, undefined, true), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    })
    await waitFor(() => expect(result.current.limit).not.toBeNull())
    expect(result.current.limit).toEqual({
      heading: '412 new reviewer questions are waiting',
      paragraph:
        'The last scan prepared every book and left out 380 cover comparisons and 32 description suggestions. Their estimate is $21, and $11.60 of your $30 monthly limit is left.',
      ask: 7,
    })
    expect(result.current.limitPill).toBe('Action needed')
  })

  it('is said whatever the write permission', async () => {
    const http = {
      ...createHttp(),
      getReviewerSpending: vi.fn().mockResolvedValue(limited({ revision: 7 })),
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { result } = renderHook(() => useReviewerConditions(http, undefined, false), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    })
    await waitFor(() => expect(result.current.limit).not.toBeNull())
    expect(result.current.limit).toMatchObject({ ask: 7 })
  })
})

describe('the press in Attention', () => {
  const attention = '/library?lens=all&attention=open'

  it('asks what waits, and focus goes to the Attention heading', async () => {
    const http = createHttp()
    const asked = limited({ revision: 8, waiting: null })
    http.getReviewerSpending = vi
      .fn()
      .mockResolvedValueOnce(limited({ revision: 7 }))
      .mockResolvedValue(asked)
    http.askUntilTheLimit = vi.fn(async () => asked)
    renderRoute(attention, http)
    const rail = await screen.findByRole('complementary', { name: /Attention/u })
    expect(
      await within(rail).findByText(
        '412 new reviewer questions are estimated at $21. $11.60 of your $30 monthly limit is left.',
      ),
    ).toBeVisible()
    expect(
      within(rail).getByRole('link', { name: 'Change the limit in Settings' }),
    ).toHaveAttribute('href', '/settings?group=reviewer')
    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Ask until the limit' }))
    await waitFor(() => expect(http.askUntilTheLimit).toHaveBeenCalledWith(7))
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
  })

  it('says a failed press, and the press stays', async () => {
    const http = createHttp()
    http.getReviewerSpending = vi.fn().mockResolvedValue(limited({ revision: 7 }))
    http.askUntilTheLimit = vi.fn(async () => {
      throw new Error('unavailable')
    })
    renderRoute(attention, http)
    const rail = await screen.findByRole('complementary', { name: /Attention/u })
    await userEvent
      .setup()
      .click(await within(rail).findByRole('button', { name: 'Ask until the limit' }))
    expect(await within(rail).findByRole('alert')).toHaveTextContent(
      'The questions were not asked. Try again.',
    )
    expect(within(rail).getByRole('button', { name: 'Ask until the limit' })).toBeVisible()
  })
})

describe('the words for one question, and for no estimate', () => {
  it('says the singular lines and the removal with no estimate as accepted', () => {
    const one = waiting({ cover_observation: 1, description_rewrite: 0, estimate: 20_000_000 })
    const view = limited({ left: 10_000_000, waiting: one })
    expect(waitingParagraph(view, one)).toBe(
      'The last scan prepared every book and left out 1 cover comparison. Its estimate is $0.02, and $0.01 of your $30 monthly limit is left.',
    )
    const single = limited({
      waiting: waiting({ cover_observation: 1, description_rewrite: 0, estimate: 50_000_000 }),
    })
    expect(raiseLine(single, 50)).toBe(
      'Saving a higher limit asks the 1 waiting question if its estimate fits.',
    )
    expect(removalConfirmation(single)).toBe(
      'Removing the limit asks the 1 waiting question, an estimated $0.05.',
    )
    expect(removalConfirmation(limited({ waiting: null }))).toBeNull()
  })
})

describe('the press on Activity', () => {
  it('asks what waits once, then says the status the answer leaves', async () => {
    const view = limited({ revision: 7 })
    const asked = { ...view, waiting: null }
    const http = createHttp()
    http.getReviewerSpending = vi.fn().mockResolvedValueOnce(view).mockResolvedValue(asked)
    http.askUntilTheLimit = vi.fn(async () => asked)
    renderRoute('/activity', http)
    expect(
      await screen.findByRole('heading', { name: '412 new reviewer questions are waiting' }),
    ).toBeVisible()
    expect(screen.getByRole('link', { name: 'Change the limit in Settings' })).toHaveAttribute(
      'href',
      '/settings?group=reviewer',
    )
    await userEvent.setup().click(screen.getByRole('button', { name: 'Ask until the limit' }))
    await waitFor(() => expect(http.askUntilTheLimit).toHaveBeenCalledWith(7))
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Ask until the limit' })).toBeNull(),
    )
    expect(http.askUntilTheLimit).toHaveBeenCalledTimes(1)
    expect(screen.queryByText('The questions were not asked. Try again.')).toBeNull()
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: 'No action needed' })).toHaveFocus(),
    )
  })
})

describe('a press that fails', () => {
  it('says the questions were not asked, and the press stays', async () => {
    const http = createHttp()
    http.getReviewerSpending = vi.fn().mockResolvedValue(limited({ revision: 7 }))
    http.askUntilTheLimit = vi.fn(async () => {
      throw new Error('unavailable')
    })
    renderRoute('/activity', http)
    const press = await screen.findByRole('button', { name: 'Ask until the limit' })
    await userEvent.setup().click(press)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The questions were not asked. Try again.',
    )
    expect(screen.getByRole('button', { name: 'Ask until the limit' })).toBeVisible()
  })
})

describe('cover suggestions that wait for the monthly limit', () => {
  const held = { build: null, suggestions_held: true }
  const only = (taste: Partial<typeof held> = {}) =>
    limited({ revision: 7, left: 1_600_000_000, waiting: null, taste: { ...held, ...taste } })

  it('are Activity’s condition when nothing else waits, with the press', async () => {
    const http = { ...createHttp(), getReviewerSpending: vi.fn().mockResolvedValue(only()) }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { result } = renderHook(() => useReviewerConditions(http, undefined, true), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    })
    await waitFor(() => expect(result.current.limit).not.toBeNull())
    expect(result.current.limit).toEqual({
      heading: 'Cover suggestions are waiting',
      paragraph: '$1.60 of your $30 monthly limit is left.',
      ask: 7,
    })
    expect(result.current.limitPill).toBe('Action needed')
  })

  it('are said last, beside the other questions that wait', () => {
    const view = limited({ taste: held })
    const shown = shownWaiting(view)
    if (shown === null) throw new Error('the waiting questions are shown')
    expect(waitingParagraph(view, shown)).toBe(
      'The last scan prepared every book and left out 380 cover comparisons and 32 description suggestions. Their estimate is $21, and $11.60 of your $30 monthly limit is left. Cover suggestions are waiting too.',
    )
    expect(attentionWaiting(view, shown)).toBe(
      '412 new reviewer questions are estimated at $21. $11.60 of your $30 monthly limit is left. Cover suggestions are waiting too.',
    )
  })

  it('are said in Attention with the press and the link', async () => {
    const http = createHttp()
    // The server's answer to the press no longer says they wait.
    const asked = only({ suggestions_held: false })
    http.getReviewerSpending = vi.fn().mockResolvedValueOnce(only()).mockResolvedValue(asked)
    http.askUntilTheLimit = vi.fn(async () => asked)
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: /Attention/u })
    expect(
      await within(rail).findByText(
        'Cover suggestions are waiting. $1.60 of your $30 monthly limit is left.',
      ),
    ).toBeVisible()
    expect(
      within(rail).getByRole('link', { name: 'Change the limit in Settings' }),
    ).toHaveAttribute('href', '/settings?group=reviewer')
    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Ask until the limit' }))
    await waitFor(() => expect(http.askUntilTheLimit).toHaveBeenCalledWith(7))
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    expect(within(rail).queryByText(/Cover suggestions are waiting/u)).toBeNull()
  })

  it('go from Activity at once after the press, and focus goes to its status', async () => {
    const http = createHttp()
    const asked = only({ suggestions_held: false })
    http.getReviewerSpending = vi.fn().mockResolvedValueOnce(only()).mockResolvedValue(asked)
    http.askUntilTheLimit = vi.fn(async () => asked)
    renderRoute('/activity', http)
    expect(
      await screen.findByRole('heading', { name: 'Cover suggestions are waiting' }),
    ).toBeVisible()
    await userEvent.setup().click(screen.getByRole('button', { name: 'Ask until the limit' }))
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: 'No action needed' })).toHaveFocus(),
    )
    expect(screen.queryByRole('button', { name: 'Ask until the limit' })).toBeNull()
  })
})

describe('the limit conditions that only the owner can change', () => {
  it.each([
    [
      'reached',
      { at: 1_798_400_000, too_large: null },
      'Reviewer questions reached the monthly limit',
    ],
    [
      'too large',
      { at: null, too_large: 40 * dollar },
      'One reviewer question needs a higher limit',
    ],
  ] as const)(
    'link Settings from Activity when the limit is %s',
    async (_name, reached, heading) => {
      const http = createHttp()
      http.getReviewerSpending = vi.fn().mockResolvedValue(
        limited({
          waiting: null,
          reached: { ...reached, resumes_at: Date.UTC(2027, 0, 1) / 1000, left_out: 3 },
        }),
      )
      renderRoute('/activity', http)
      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      expect(screen.getByRole('link', { name: 'Change the limit in Settings' })).toHaveAttribute(
        'href',
        '/settings?group=reviewer',
      )
      expect(screen.queryByRole('button', { name: 'Ask until the limit' })).toBeNull()
    },
  )
})
