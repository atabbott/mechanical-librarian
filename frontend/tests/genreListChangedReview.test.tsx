import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { CaseDetailView, ReviewHttp } from '../src/api/http'
import {
  createHttp,
  detail,
  focusSettled,
  library,
  loadRouteModules,
  renderRoute,
} from './fixtures'

beforeAll(loadRouteModules)

// A genres answer refused because the library's genre list changed since the
// work's case was prepared (#1347): every way of answering keeps the owner on
// the work and its Genres field, with the one sentence the owner approved.

const changed =
  'Not recorded. The genre list changed. Choose again when this work has been prepared again.'
const title = detail.fields[0]
if (!title) throw new Error('the decision fixture requires a title field')
type Field = CaseDetailView['fields'][number]
const present = <T,>(value: T | undefined): T => {
  if (value === undefined) throw new Error('the page lacks the expected control')
  return value
}

const genres: Field = {
  ...title,
  destination: 'genres',
  proposalId: 'proposal-genres',
  targetFingerprint: 'fingerprint-genres',
  decisionActions: ['keep_current', 'accept'],
  currentValue: 'Drama',
  currentRaw: ['Drama'],
  proposedValues: [{ kind: 'list', value: ['Fantasy', 'Mystery'] }],
  choiceContexts: [],
  pinControl: { pin: 'available', unpin: false },
  ownerControl: {
    entry: null,
    names: null,
    series: null,
    clear: true,
    current: ['Drama'],
    withdraw: null,
    subset: {
      maxItems: 32,
      options: [
        { value: 'Drama', current: true, proposed: false, previous: false },
        { value: 'Fantasy', current: false, proposed: true, previous: false },
      ],
    },
  },
}

const refusing = (fields: Field[]) => {
  const http: ReviewHttp = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({ ...detail, fields })),
    getLibrary: vi.fn(async () => library),
    recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
      throw new ApiError(409, 'genre_list_changed')
    }),
  }
  return http
}

const stays = async (
  router: { state: { location: { search: unknown } } },
  http: ReviewHttp,
  said = changed,
) => {
  const line = await screen.findByText(said)
  // Announced as the book link notice is: the alert beside the field.
  expect(line.closest('[role="alert"]')).not.toBeNull()
  expect(screen.getAllByText(said)).toHaveLength(1)
  expect(http.recordDecision).toHaveBeenCalledTimes(1)
  // The same work and field, never the Needs you lens.
  expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-1', field: 'genres' })
  expect(screen.getByRole('region', { name: 'Your value for Genres' })).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
  expect(document.activeElement).not.toBe(document.body)
}

const address = '/library?lens=all&preview=case-1&field=genres'

describe('a genres answer after the genre list changed', () => {
  it('says so for a proposed card, and keeps the work and its Genres field open', async () => {
    const user = userEvent.setup()
    const http = refusing([genres])
    const { router } = renderRoute(address, http)
    const card = await screen.findByRole('radio', {
      name: 'Choose proposed value: Fantasy · Mystery',
    })
    await user.click(card)
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
      destination: 'genres',
      outcome: 'accept',
    })
    await stays(router, http)
  })

  it('says so for Keep current value', async () => {
    const user = userEvent.setup()
    const http = refusing([genres])
    const { router } = renderRoute(address, http)
    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Drama' }))
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
      outcome: 'keep_current',
    })
    await stays(router, http)
  })

  it('says so for the number-key shortcut', async () => {
    const http = refusing([genres])
    const { router } = renderRoute(address, http)
    await screen.findByRole('radio', { name: 'Choose proposed value: Fantasy · Mystery' })
    // The page takes keys only once the opened work's focus has settled.
    await focusSettled()
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: '2' })
    })
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(1))
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({ outcome: 'accept' })
    await stays(router, http)
  })

  it('says so for genres chosen from the subset', async () => {
    const user = userEvent.setup()
    const http = refusing([genres])
    const { router } = renderRoute(address, http)
    const panel = await screen.findByRole('region', { name: 'Your value for Genres' })
    await user.click(within(panel).getByRole('button', { name: 'Change' }))
    const group = within(panel).getByRole('group', { name: 'Choose genres' })
    await user.click(within(group).getByRole('checkbox', { name: /^Fantasy/u }))
    await user.click(within(panel).getByRole('button', { name: 'Record these genres' }))
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
      outcome: 'owner_entered',
    })
    await stays(router, http)
  })

  it('says so for a withdrawn value', async () => {
    const user = userEvent.setup()
    const entered: Field = {
      ...genres,
      classification: 'human_recorded',
      classificationCause: 'human_decided',
      classificationReason: 'You decided this field. You can change it here.',
      humanDecision: {
        actor: 'owner',
        application: 'apply',
        application_reason: null,
        decision_id: 'decision-genres',
        destination: 'genres',
        occurred_at: 1,
        outcome: 'owner_entered',
        proposal_id: 'proposal-genres',
        review_case_id: 'case-1',
        selected_value: { kind: 'list', value: ['Fantasy'] } as never,
        target_fingerprint: 'fingerprint-genres',
      },
      ownerControl: { ...present(genres.ownerControl ?? undefined), withdraw: 'available' },
    }
    const http = refusing([entered])
    const { router } = renderRoute(address, http)
    const panel = await screen.findByRole('region', { name: 'Your value for Genres' })
    await user.click(within(panel).getByRole('button', { name: 'Withdraw' }))
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
      outcome: 'withdraw',
    })
    await stays(router, http)
  })

  it('says so for a card pressed with its pin, and sends no pin', async () => {
    const user = userEvent.setup()
    const http = refusing([genres])
    const { router } = renderRoute(address, http)
    // The second card's pin: the proposed genres.
    const pins = await screen.findAllByRole('button', { name: 'Pin this value' })
    await user.click(present(pins[1]))
    // The choice goes first; refused, its pin is never sent.
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({ outcome: 'accept' })
    await stays(router, http)
  })

  it('says a pin over a recorded answer was not recorded, without asking for it again', async () => {
    const user = userEvent.setup()
    const recorded: Field = {
      ...genres,
      classification: 'human_recorded',
      classificationCause: 'human_decided',
      classificationReason: 'You decided this field. You can change it here.',
      humanDecision: {
        actor: 'owner',
        application: 'apply',
        application_reason: null,
        decision_id: 'decision-genres',
        destination: 'genres',
        occurred_at: 1,
        outcome: 'accept',
        proposal_id: 'proposal-genres',
        review_case_id: 'case-1',
        selected_value: { kind: 'list', value: ['Fantasy', 'Mystery'] } as never,
        target_fingerprint: 'fingerprint-genres',
      },
    }
    const http = refusing([recorded])
    const { router } = renderRoute(address, http)
    const pins = await screen.findAllByRole('button', { name: 'Pin this value' })
    await user.click(present(pins.at(-1)))
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({ outcome: 'pin' })
    await stays(router, http, 'The pin was not recorded.')
    expect(screen.queryByText(/Press the pin again/u)).toBeNull()
    expect(screen.queryByText(changed)).toBeNull()
  })
})
