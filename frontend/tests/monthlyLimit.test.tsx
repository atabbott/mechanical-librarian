import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, renderHook, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { ReviewerSpendingView } from '../src/api/http'
import { MonthlyLimit } from '../src/components/MonthlyLimit'
import { descriptionAdviceStatus } from '../src/descriptionAdviceStatus'
import { formatClock, formatWhen } from '../src/dates'
import { reviewerFailureCopy } from '../src/labels'
import { useReviewerConditions } from '../src/reviewerConditions'
import { activityPauseCopy, settingsPauseCopy } from '../src/reviewerPauses'
import type { ReviewerPause } from '../src/reviewerPauses'
import {
  cents,
  monthFigure,
  noPriceModel,
  parsedAmount,
  pricesCheckedLine,
  reachedParagraph,
  readLine,
  tooLargeLine,
  unconfirmedLine,
  unpriced,
} from '../src/reviewerSpending'
import { createHttp, noLimitSpending } from './fixtures'

const dollar = 1_000_000_000
const spending = (overrides: Partial<ReviewerSpendingView> = {}): ReviewerSpendingView => ({
  ...noLimitSpending,
  used: 18_400_000_000,
  ...overrides,
})

// The strings of the accepted wording (ADR-0120, #2278), filled from the view.
describe('the monthly limit copy', () => {
  it('says the month’s figure with and without a limit', () => {
    expect(monthFigure(spending())).toBe('No limit. $18.40 used in December.')
    expect(monthFigure(spending({ limit: 30, left: 11_600_000_000 }))).toBe(
      '$18.40 of $30 used in December.',
    )
    expect(monthFigure(spending({ unpriced_questions: 4 }))).toBe(
      'No limit. $18.40 used in December. Leaves out questions to a model that lists no price.',
    )
  })

  it('rounds the figure up, what is left down, and groups counts', () => {
    expect(cents(18_400_000_001, 'up')).toBe('$18.41')
    expect(cents(70_999_999, 'down')).toBe('$0.07')
    expect(cents(10_000 * dollar, 'up')).toBe('$10,000.00')
  })

  it('says the unconfirmed part, in the singular for one question, and nothing for none', () => {
    expect(unconfirmedLine(spending({ unconfirmed: { questions: 3, amount: 330_000_000 } }))).toBe(
      'Includes $0.33 for 3 questions whose cost the service did not confirm. Each is counted at the most it can cost.',
    )
    expect(unconfirmedLine(spending({ unconfirmed: { questions: 1, amount: 110_000_000 } }))).toBe(
      'Includes $0.11 for 1 question whose cost the service did not confirm. It is counted at the most it can cost.',
    )
    expect(unconfirmedLine(spending({ unconfirmed: { questions: 0, amount: 0 } }))).toBeNull()
  })

  it('accepts only a whole number of dollars from 1 to 10,000', () => {
    expect(['1', '30', ' 10000 '].map(parsedAmount)).toEqual([1, 30, 10_000])
    expect(['0', '10001', '1.5', '-3', '30 dollars', ''].map(parsedAmount)).toEqual(
      Array(6).fill(null),
    )
  })

  it('names the day the lab prices were checked', () => {
    expect(pricesCheckedLine('2026-12-27')).toBe(
      'Claude and GPT prices were checked on 27 December 2026.',
    )
  })

  it('says where the limit stands once it refused a question', () => {
    const now = new Date(Date.UTC(2026, 11, 27, 15, 0))
    const at = Date.UTC(2026, 11, 27, 14, 32) / 1000
    const resumes = Date.UTC(2027, 0, 1) / 1000
    const reached = { at, resumes_at: resumes, left_out: 212, too_large: 1_260_000_000 }
    const view = spending({
      limit: 30,
      used: 29_930_000_000,
      left: 70_000_000,
      reached,
      read: { questions: 214, cost: 3_480_000_000 },
    })
    expect(readLine(view)).toBe('214 reviewer questions asked so far, costing $3.48.')
    expect(reachedParagraph(view, reached, now)).toBe(
      `Mechanical Librarian stopped asking reviewer questions at ${formatClock(at)}. The $0.07 left of your $30 monthly limit is less than the next question can cost. Books are prepared without the 212 questions left out. Questions resume on ${formatWhen(resumes, now)}, or sooner if you raise the limit.`,
    )
    const one = { ...reached, left_out: 1 }
    expect(readLine({ ...view, read: { questions: 1, cost: 20_000_000 } })).toBe(
      '1 reviewer question asked so far, costing $0.02.',
    )
    expect(readLine({ ...view, read: { questions: 0, cost: 0 } })).toBeNull()
    expect(reachedParagraph(view, one, now)).toContain(
      ' Books are prepared without the 1 question left out. ',
    )
    expect(reachedParagraph(view, { ...reached, left_out: 0 }, now)).toContain(
      ' Books are prepared without new questions. ',
    )
    expect(tooLargeLine(spending({ limit: 1 }), reached)).toBe(
      'One question can cost up to $1.26, more than your $1 monthly limit. Raise the limit to ask it.',
    )
  })

  it('says each book’s comparison and suggestion left out, or the model with no price', () => {
    expect(reviewerFailureCopy.spending_limit).toBe(
      'Mechanical Librarian reached your monthly limit. This comparison waits until it fits a new month or a higher limit.',
    )
    const advice = { state: 'failed', failure: 'spending_limit' } as Parameters<
      typeof descriptionAdviceStatus
    >[0]
    expect(descriptionAdviceStatus(advice)).toBe(
      'Mechanical Librarian reached your monthly limit. This suggestion waits until it fits a new month or a higher limit.',
    )
    expect(descriptionAdviceStatus(advice, false, true)).toBe(noPriceModel)
    expect(reviewerFailureCopy.spending_held).toBe(
      'This comparison waits until the new questions fit what is left of your monthly limit.',
    )
    expect(descriptionAdviceStatus({ ...advice, failure: 'spending_held' })).toBe(
      'This suggestion waits until the new questions fit what is left of your monthly limit.',
    )
    expect(
      descriptionAdviceStatus({ ...advice, failure: 'unconfirmed_charges', engine: 'anthropic' }),
    ).toBe(
      'Mechanical Librarian paused Anthropic, which did not confirm what its answers cost. This suggestion waits until the service is asked again.',
    )
    const limited = spending({ limit: 30, unpriced_tasks: ['description_rewrite'] })
    expect(unpriced(limited, 'description_rewrite')).toBe(true)
    expect(unpriced(limited, 'cover_observation')).toBe(false)
    expect(unpriced({ ...limited, limit: null }, 'description_rewrite')).toBe(false)
  })

  it('says a service paused for unconfirmed charges', () => {
    const now = new Date(Date.UTC(2026, 11, 27, 12))
    const pause: ReviewerPause = {
      service: 'anthropic',
      reason: 'unconfirmed_charges',
      next_check_at: null,
    }
    expect(activityPauseCopy([pause], now)).toEqual({
      heading: 'Anthropic did not confirm what its answers cost',
      paragraph:
        'Anthropic did not confirm what 3 questions in a row cost, so each was counted at the most it can cost. Books are prepared without its advice.',
      link: 'Check Anthropic in Settings',
    })
    const due = now.getTime() / 1000 + 3 * 3_600
    expect(activityPauseCopy([{ ...pause, next_check_at: due }], now)?.paragraph).toBe(
      `Anthropic did not confirm what 3 questions in a row cost, so each was counted at the most it can cost. Books are prepared without its advice. Next automatic retry ${formatWhen(due, now)}.`,
    )
    expect(settingsPauseCopy(pause, now)).toBe(
      'Paused. Anthropic did not confirm what 3 questions in a row cost. Press Check again, or wait for the next retry.',
    )
  })
})

const renderLimit = (view: ReviewerSpendingView, setMonthlyLimit = vi.fn()) => {
  const http = { ...createHttp(), setMonthlyLimit }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onDraft = vi.fn()
  render(
    <QueryClientProvider client={client}>
      <MonthlyLimit http={http} view={view} onDraft={onDraft} />
    </QueryClientProvider>,
  )
  return { onDraft, client }
}

describe('MonthlyLimit', () => {
  it('shows the limit’s words and saves a whole number of dollars', async () => {
    const saved = spending({ limit: 30, revision: 1, left: 11_600_000_000 })
    const save = vi.fn(async () => saved)
    const { onDraft } = renderLimit(spending(), save)
    expect(screen.getByRole('heading', { name: 'Monthly limit' })).toBeVisible()
    expect(
      screen.getByText(
        'Mechanical Librarian stops asking questions, on every task and service together, when their cost this month reaches the limit.',
      ),
    ).toBeVisible()
    expect(screen.getByText('No limit. $18.40 used in December.')).toBeVisible()
    expect(
      screen.getByText(
        'Mechanical Librarian works this figure out from each answer and its own price list. The service’s bill is what you pay, and includes tax and other use of the key.',
      ),
    ).toBeVisible()
    expect(screen.getByText('1 to 10,000')).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Remove limit' })).toBeNull()
    await userEvent.type(screen.getByLabelText('Amount in US dollars'), '30')
    expect(onDraft).toHaveBeenLastCalledWith(true)
    await userEvent.click(screen.getByRole('button', { name: 'Save limit' }))
    expect(save).toHaveBeenCalledWith({ limit: 30, expected_revision: 0 })
  })

  it('keeps a bad amount beside the field and sends nothing', async () => {
    const save = vi.fn()
    renderLimit(spending(), save)
    const field = screen.getByLabelText('Amount in US dollars')
    await userEvent.type(field, '12.50')
    await userEvent.click(screen.getByRole('button', { name: 'Save limit' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Enter a whole number of dollars from 1 to 10,000.',
    )
    expect(field).toHaveValue('12.50')
    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(save).not.toHaveBeenCalled()
  })

  it('says a refused or failed save, and removes a limit', async () => {
    const save = vi.fn(async () => {
      throw new ApiError(409, 'spending_stale')
    })
    renderLimit(spending({ limit: 30, left: 11_600_000_000, revision: 4 }), save)
    await userEvent.click(screen.getByRole('button', { name: 'Remove limit' }))
    expect(save).toHaveBeenCalledWith({ limit: null, expected_revision: 4 })
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The limit was not saved. Try again.',
    )
  })

  it('shows the read, the limit reached and a question too large', () => {
    const at = Date.UTC(2026, 11, 27, 14, 32) / 1000
    renderLimit(
      spending({
        limit: 1,
        used: 930_000_000,
        left: 70_000_000,
        unconfirmed: { questions: 3, amount: 330_000_000 },
        reached: {
          at,
          resumes_at: Date.UTC(2027, 0, 1) / 1000,
          left_out: 2,
          too_large: 1_260_000_000,
        },
        read: { questions: 214, cost: 3_480_000_000 },
      }),
    )
    expect(
      screen.getByRole('heading', { name: 'Reviewer questions reached the monthly limit' }),
    ).toBeVisible()
    expect(screen.getByText('214 reviewer questions asked so far, costing $3.48.')).toBeVisible()
    expect(
      screen.getByText(/^Mechanical Librarian stopped asking reviewer questions at/u),
    ).toBeVisible()
    expect(
      screen.getByText(
        'One question can cost up to $1.26, more than your $1 monthly limit. Raise the limit to ask it.',
      ),
    ).toBeVisible()
    expect(
      screen.getByText(
        'Includes $0.33 for 3 questions whose cost the service did not confirm. Each is counted at the most it can cost.',
      ),
    ).toBeVisible()
  })

  it('says only that one question needs a higher limit when no other was refused', () => {
    renderLimit(
      spending({
        limit: 30,
        used: 5_000_000_000,
        left: 25_000_000_000,
        reached: {
          at: null,
          resumes_at: Date.UTC(2027, 0, 1) / 1000,
          left_out: 0,
          too_large: 31_000_000_000,
        },
      }),
    )
    expect(screen.getByRole('heading', { name: 'Monthly limit' })).toBeVisible()
    expect(
      screen.queryByRole('heading', { name: 'Reviewer questions reached the monthly limit' }),
    ).toBeNull()
    expect(screen.queryByText(/stopped asking reviewer questions/u)).toBeNull()
    expect(
      screen.getByText(
        'One question can cost up to $31.00, more than your $30 monthly limit. Raise the limit to ask it.',
      ),
    ).toBeVisible()
  })
})

describe('the Activity condition at the monthly limit', () => {
  const condition = async (reached: ReviewerSpendingView['reached']) => {
    const view = spending({ limit: 30, used: 5_000_000_000, left: 25_000_000_000, reached })
    const http = { ...createHttp(), getReviewerSpending: vi.fn().mockResolvedValue(view) }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { result } = renderHook(() => useReviewerConditions(http, undefined, true), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    })
    await waitFor(() => expect(http.getReviewerSpending).toHaveBeenCalled())
    await waitFor(() => expect(result.current.limit).not.toBeNull())
    return result.current
  }

  it('says one question needs a higher limit, with Action needed, when only it was refused', async () => {
    const { limit, limitPill } = await condition({
      at: null,
      resumes_at: Date.UTC(2027, 0, 1) / 1000,
      left_out: 0,
      too_large: 31_000_000_000,
    })
    expect(limit).toEqual({
      heading: 'One reviewer question needs a higher limit',
      paragraph:
        'One question can cost up to $31.00, more than your $30 monthly limit. Raise the limit to ask it.',
      settings: true,
    })
    expect(limitPill).toBe('Action needed')
  })

  it('says the limit is reached, with its pill, once a question did not fit', async () => {
    const { limit, limitPill } = await condition({
      at: Date.UTC(2026, 11, 27, 14, 32) / 1000,
      resumes_at: Date.UTC(2027, 0, 1) / 1000,
      left_out: 2,
      too_large: null,
    })
    expect(limit?.heading).toBe('Reviewer questions reached the monthly limit')
    expect(limitPill).toBe('Monthly limit reached')
  })
})
