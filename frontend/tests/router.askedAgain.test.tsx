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
  expect(document.querySelector('.asked-again-explanation p:nth-child(1)')).toHaveTextContent(
    'You chose “Earlier title” on',
  )
  expect(document.querySelector('.asked-again-explanation p:nth-child(2)')).toHaveTextContent(
    'The record does not say why',
  )
  expect(document.querySelector('.asked-again-explanation p:nth-child(3)')).toHaveTextContent(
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
  await user.click(screen.getByRole('button', { name: 'Why again?' }))
  expect(document.querySelector('.asked-again-explanation p:nth-child(2)')).toHaveTextContent(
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
  expect(document.querySelector('.asked-again-explanation p:nth-child(2)')).toHaveTextContent(
    'Resume automatic handling did not finish.',
  )
  expect(document.querySelector('.asked-again-explanation p:nth-child(3)')).toHaveTextContent(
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
  expect(document.querySelector('.asked-again-explanation p:nth-child(3)')).toHaveTextContent(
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

it('says once why a cover is asked again while the explanation is open', async () => {
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a field')
  renderRoute('/library?lens=all&preview=case-1&field=cover', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...detail,
      fields: [
        {
          ...base,
          destination: 'cover',
          askedAgain: {
            reason: 'question_changed',
            earlier: { outcome: 'keep_current', value: null, occurred_at: 11 },
          },
        },
      ],
    })),
  })
  await userEvent.setup().click(await screen.findByRole('button', { name: 'Why again?' }))
  // The stylesheet hides this line while the explanation is open.
  expect(document.querySelector('.asked-again-short-reason')).not.toBeEmptyDOMElement()
  expect(document.querySelector('.asked-again-explanation p:nth-child(3)')).toHaveTextContent(
    /^Check the cover pictures below\.$/u,
  )
})

it.each(['names', 'series'] as const)(
  'names the %s editor when no choice is offered',
  async (kind) => {
    const base = detail.fields[0]
    if (!base) throw new Error('fixture requires a title field')
    const destination = kind === 'names' ? ('authors' as const) : ('series' as const)
    renderRoute(`/library?lens=all&preview=case-1&field=${destination}`, {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...base,
            destination,
            decisionActions: [],
            proposedValues: [],
            ownerControl: {
              entry: null,
              subset: null,
              names: kind === 'names' ? { maxItems: 32, maxCharacters: 512, previous: null } : null,
              series:
                kind === 'series'
                  ? {
                      maxItems: 8,
                      maxCharacters: 512,
                      maxNumberBytes: 32,
                      offered: [],
                      previous: null,
                      pinned: null,
                    }
                  : null,
              clear: false,
              current: [],
              withdraw: null,
            },
            askedAgain: {
              reason: 'resume_failed',
              earlier: { outcome: 'keep_current', value: null, occurred_at: 11 },
            },
          },
        ],
      })),
    })
    await userEvent.setup().click(await screen.findByRole('button', { name: 'Why again?' }))
    expect(document.querySelector('.asked-again-explanation p:nth-child(3)')).toHaveTextContent(
      `Enter your own ${kind === 'names' ? 'author' : 'series'} list below.`,
    )
  },
)
