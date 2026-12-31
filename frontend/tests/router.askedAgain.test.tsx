import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, expect, it, vi } from 'vitest'
import type { CaseDetailView, ReviewHttp } from '../src/api/http'
import { createHttp, detail, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)

it('keeps Why again beside the selected question and closes it on navigation and new evidence', async () => {
  const user = userEvent.setup()
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a title field')
  let current: CaseDetailView = {
    ...detail,
    fields: [
      {
        ...base,
        askedAgain: {
          reason: 'other',
          earlier: {
            outcome: 'accept',
            value: { kind: 'text', value: 'Earlier title' },
            occurred_at: 11,
          },
        },
      },
      { ...base, destination: 'subtitle', askedAgain: null },
    ],
  }
  const http = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
  }
  const { queryClient } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
  const summary = await screen.findByText('Why again?', { selector: 'button' })
  expect(summary).toHaveAttribute('aria-expanded', 'false')
  await user.click(summary)
  expect(summary).toHaveAttribute('aria-expanded', 'true')
  expect(screen.getByText('Earlier', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'You chose “Earlier title” on',
  )
  expect(screen.getByText('Now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'The record does not say why',
  )
  expect(screen.getByText('What now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'Keep the current title or choose another one.',
  )
  expect(http.recordDecision).not.toHaveBeenCalled()
  const rail = screen.getByRole('navigation', { name: 'Review fields' })
  await user.click(within(rail).getByRole('button', { name: /^Subtitle/u }))
  expect(screen.queryByText('Why again?')).toBeNull()
  await user.click(within(rail).getByRole('button', { name: /^Title/u }))
  const returned = await screen.findByText('Why again?', { selector: 'button' })
  expect(returned).toHaveAttribute('aria-expanded', 'false')
  await user.click(returned)
  const [title, subtitle] = current.fields
  if (!title?.askedAgain || !subtitle) throw new Error('fixture requires two fields')
  current = {
    ...current,
    fields: [
      {
        ...title,
        askedAgain: { ...title.askedAgain, reason: 'matching_changed' },
      },
      subtitle,
    ],
  }
  await act(async () => {
    await queryClient.invalidateQueries()
  })
  await waitFor(() =>
    expect(screen.getByText('Why again?', { selector: 'button' })).toHaveAttribute(
      'aria-expanded',
      'false',
    ),
  )
  expect(screen.getByText('Now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'Book matching changed what this field offers.',
  )
  expect(http.recordDecision).not.toHaveBeenCalled()
})

it('does not promise a choice when a returning field offers none', async () => {
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a title field')
  renderRoute('/library?lens=all&preview=case-1&field=title', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...detail,
      fields: [
        {
          ...base,
          decisionActions: [],
          proposedValues: [],
          ownerControl: null,
          askedAgain: {
            reason: 'resume_failed',
            earlier: { outcome: 'keep_current', value: null, occurred_at: 11 },
          },
        },
      ],
    })),
  })
  await userEvent.setup().click(await screen.findByText('Why again?', { selector: 'button' }))
  expect(screen.getByText('Now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'Resume automatic handling did not finish.',
  )
  expect(screen.getByText('What now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'There are no choices to record right now.',
  )
  expect(screen.queryByRole('radiogroup')).toBeNull()
})

it('does not offer a replacement just because accept remains in the action list', async () => {
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a title field')
  renderRoute('/library?lens=all&preview=case-1&field=title', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...detail,
      fields: [
        {
          ...base,
          proposedValues: [],
          ownerControl: null,
          askedAgain: {
            reason: 'other',
            earlier: { outcome: 'keep_current', value: null, occurred_at: 11 },
          },
        },
      ],
    })),
  })
  await userEvent.setup().click(await screen.findByRole('button', { name: 'Why again?' }))
  expect(screen.getByText('What now', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
    'Keep the current title using the choice below.',
  )
})

it('keeps an independent way-back warning outside the replaceable short reason', async () => {
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a field')
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...detail,
      fields: [
        {
          ...base,
          destination: 'description',
          writtenByCase: true,
          restoreUnavailable: true,
          askedAgain: {
            reason: 'other',
            earlier: {
              outcome: 'accept',
              value: { kind: 'text', value: 'Earlier description' },
              occurred_at: 11,
            },
          },
        },
      ],
    })),
  })
  await userEvent.setup().click(await screen.findByRole('button', { name: 'Why again?' }))
  const warning = screen.getByText(/so restore it in Audiobookshelf/u, { selector: 'p' })
  expect(warning).toBeVisible()
  expect(warning.querySelector('.asked-again-short-reason')).not.toHaveTextContent(
    'restore it in Audiobookshelf',
  )
})
