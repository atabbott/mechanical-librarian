import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { AmbiguousMutationError, ApiError } from '../src/api/http'
import type { CaseDetailView, DecisionCommand, ReviewHttp } from '../src/api/http'
import { classifyDecisionEcho } from '../src/decisionEcho'
import { linkChangedNotice, useReviewDecisionController } from '../src/reviewDecisionController'
import { detailQuery } from '../src/router'
import type * as Router from '../src/router'
import { createHttp, detail, recordedAcknowledgement } from './fixtures'

const context = vi.hoisted((): { value: unknown } => ({ value: null }))
vi.mock('../src/router', async (original) => ({
  ...(await original<typeof Router>()),
  useReviewContext: () => context.value,
}))

type Field = CaseDetailView['fields'][number]
type Destination = 'title' | 'subtitle' | 'publisher'
const title = detail.fields[0]
if (!title) throw new Error('decision fixture requires one field')
const fieldOf = (destination: Destination): Field => ({
  ...title,
  destination,
  pinControl: { pin: 'available', unpin: false },
})
const pinInForce = {
  state: 'in_force',
  value: { destination: 'title', state: 'value', value: 'Old title' },
} as NonNullable<Field['pin']>
interface Answer {
  failure?: Error
  // How the field reads once this command is answered.
  after?: Partial<Field>
  confirmation?: 'unavailable'
  current?: false
  sequences?: number[]
}

// One work with three fields to decide, where each command waits until it is
// answered, so the owner can press another field or leave first.
const threeFields = async (
  open: Destination,
  { page = {}, fields = {} }: { page?: object; fields?: Partial<Record<Destination, Field>> } = {},
) => {
  const state = {
    fields: (['title', 'subtitle', 'publisher'] as const).map(
      (destination) => fields[destination] ?? fieldOf(destination),
    ),
    open,
    page,
    unreadable: false,
  }
  const answers = new Map<string, (answer: Answer) => void>()
  const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (caseId, sent) => {
    const answer = await new Promise<Answer>((resolve) => {
      answers.set(sent.idempotencyKey, resolve)
    })
    const after = answer.after ?? (answer.failure ? {} : { needsAttention: false })
    state.fields = state.fields.map((field) =>
      field.destination === sent.destination ? { ...field, ...after } : field,
    )
    if (answer.failure) throw answer.failure
    return {
      ...recordedAcknowledgement(
        { ...detail, id: caseId },
        {
          invalidation_sequences: answer.sequences ?? [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner',
          application: 'apply',
          application_reason: null,
          decision_id: `decision-${sent.idempotencyKey}`,
          destination: sent.destination,
          occurred_at: 2,
          outcome: sent.outcome,
          proposal_id: sent.proposalId,
          review_case_id: caseId,
          selected_value: sent.selectedValue ?? null,
          target_fingerprint: sent.targetFingerprint,
        },
      ),
      confirmation:
        answer.confirmation === 'unavailable'
          ? { status: 'unavailable' }
          : {
              status: 'confirmed',
              case: {
                ...detail,
                id: caseId,
                current: answer.current ?? true,
                fields: state.fields,
              },
            },
    }
  })
  const http: ReviewHttp = {
    ...createHttp(),
    recordDecision,
    getCaseDetail: vi.fn(async (id: string) => {
      if (state.unreadable) throw new ApiError(503, 'unavailable')
      return { ...detail, id, fields: state.fields }
    }),
  }
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  context.value = { http, queryClient }
  for (const id of ['case-1', 'case-2']) await queryClient.query(detailQuery(http, id))
  const moved: string[] = []
  // Whether each render asked for a reload, in order.
  const reloadAsked: boolean[] = []
  const show = () =>
    renderHook(
      ({ id }: { id: string }) => {
        const controller = useReviewDecisionController({
          reviewCaseId: id,
          fields: state.fields,
          active: (destination) => destination === state.open,
          onAdvance: (destination) => void moved.push(destination),
          onComplete: () => void moved.push('complete'),
          onStale: () => void moved.push('stale'),
          ...state.page,
        })
        reloadAsked.push(controller.reloadRequired)
        return controller
      },
      {
        initialProps: { id: 'case-1' },
        wrapper: ({ children }: { children: ReactNode }) =>
          createElement(QueryClientProvider, { client: queryClient }, children),
      },
    )
  const hook = show()
  const choose = (
    destination: Destination,
    {
      outcome = 'accept',
      pin = false,
    }: { outcome?: DecisionCommand['outcome']; pin?: boolean } = {},
  ) => {
    let taken = false as boolean
    act(() => {
      taken = hook.result.current.submit({
        destination,
        outcome,
        proposalId: title.proposalId,
        selectedValue: outcome === 'accept' ? { kind: 'text', value: 'New value' } : null,
        targetFingerprint: title.targetFingerprint,
        offerDigest: title.offerDigest,
        idempotencyKey: destination,
      })
      if (pin) hook.result.current.pinAfter(destination)
    })
    return taken
  }
  // Commands on one work are sent one after another, each once the one before
  // it is answered.
  const answer = async (destination: Destination, value: Answer = {}) => {
    await waitFor(() => expect(answers.has(destination)).toBe(true))
    await act(async () => {
      const resolve = answers.get(destination)
      answers.delete(destination)
      resolve?.(value)
      await new Promise((settled) => setTimeout(settled, 20))
    })
  }
  return {
    answer,
    choose,
    controller: () => hook.result.current,
    hook,
    http,
    moved,
    queryClient,
    reloadAsked,
    sent: () =>
      recordDecision.mock.calls.map(([, command]) => `${command.outcome} ${command.destination}`),
    show,
    state,
  }
}

describe('where a recorded choice takes the owner', () => {
  it('opens the next field after the one chosen, before an earlier one', async () => {
    const work = await threeFields('subtitle')
    work.choose('subtitle')
    await work.answer('subtitle')
    expect(work.moved).toEqual(['publisher'])
  })

  it('passes over a field whose own choice is still being recorded', async () => {
    const work = await threeFields('title')
    work.choose('title')
    work.choose('subtitle')
    await work.answer('title')
    expect(work.moved).toEqual(['publisher'])
  })

  it('leaves an owner who opened another field on it', async () => {
    const work = await threeFields('title')
    work.choose('title')
    work.state.open = 'publisher'
    await work.answer('title')
    expect(work.moved).toEqual([])
  })
})

describe('where a choice that was not recorded leaves the owner', () => {
  const failures = [
    { name: 'refused', failure: new ApiError(422, 'invalid_selection') },
    { name: 'unanswered', failure: new AmbiguousMutationError() },
    {
      name: 'refused over a changed offer',
      failure: new ApiError(409, 'offer_changed', 'digest_mismatch'),
    },
    { name: 'refused over a changed book link', failure: new ApiError(409, 'link_changed') },
  ]
  it.each(failures)('returns to its field from another when $name', async ({ failure }) => {
    const work = await threeFields('subtitle')
    work.choose('subtitle')
    work.state.open = 'publisher'
    await work.answer('subtitle', { failure })
    expect(work.moved).toEqual(['subtitle'])
  })

  it.each(failures)('stays on its field when $name', async ({ failure }) => {
    const work = await threeFields('subtitle')
    work.choose('subtitle')
    await work.answer('subtitle', { failure })
    expect(work.moved).toEqual([])
  })
})

describe('choices on several fields of one work', () => {
  it('keeps each one readable until its own answer', async () => {
    const work = await threeFields('publisher')
    work.choose('title')
    work.choose('subtitle')
    expect(work.controller().phase('title')?.phase).toBe('recording')
    expect(work.controller().phase('subtitle')?.phase).toBe('recording')
    expect(work.controller().phase('publisher')).toBeNull()

    await work.answer('title')
    expect(work.controller().phase('title')).toMatchObject({
      phase: 'confirmed',
      command: { destination: 'title' },
    })
    expect(work.controller().phase('subtitle')).toMatchObject({
      phase: 'recording',
      command: { destination: 'subtitle' },
    })
    expect(work.controller().recording).toBe(true)

    await work.answer('subtitle', { failure: new ApiError(422, 'invalid_selection') })
    expect(work.controller().phase('subtitle')).toBeNull()
    expect(work.controller().phase('title')?.phase).toBe('confirmed')
    expect(work.controller().recording).toBe(false)
    expect(work.controller().canRetry).toBe(false)
  })

  it('says a refusal on its own field alone', async () => {
    const work = await threeFields('subtitle')
    work.choose('subtitle')
    await work.answer('subtitle', { failure: new ApiError(422, 'invalid_selection') })
    expect(work.controller().alertFor('subtitle')).toBe(true)
    expect(work.controller().alertFor('title')).toBe(false)
    expect(work.controller().statusFor('title')).toBe('')
  })
})

// Another field's pin says nothing about the field the owner pressed.
describe('a pin beside another field of the same work', () => {
  const changeWaiting = { ...fieldOf('title'), pinControl: { pin: 'change_waiting', unpin: false } }
  const pinned = { ...fieldOf('title'), pin: pinInForce }

  it('follows its value where its own field still offers one', async () => {
    const work = await threeFields('subtitle', { fields: { title: changeWaiting as Field } })
    work.choose('subtitle', { pin: true })
    await work.answer('subtitle')
    expect(work.sent()).toEqual(['accept subtitle', 'pin subtitle'])
  })

  it('reads as not recorded where only the other field is pinned', async () => {
    const work = await threeFields('subtitle', { fields: { title: pinned } })
    work.choose('subtitle', { outcome: 'pin' })
    await work.answer('subtitle', { failure: new ApiError(503, 'persistence') })
    expect(work.controller().statusFor('subtitle')).toBe(
      'The pin was not recorded. Press the pin again.',
    )
  })

  it('is named after a reload where only the other field is pinned', async () => {
    const work = await threeFields('subtitle', { fields: { title: pinned } })
    work.choose('subtitle', { pin: true })
    await work.answer('subtitle', { confirmation: 'unavailable' })
    await act(async () => {
      await work.controller().settle()
    })
    expect(work.controller().statusFor('subtitle')).toBe(
      'Your choice is recorded, but the pin was not. Press the pin again.',
    )
  })
})

describe('when no further choice is sent', () => {
  it('sends none while the work waits for its Book matching check', async () => {
    const work = await threeFields('title', { page: { checking: true } })
    expect(work.choose('title')).toBe(false)
    expect(work.sent()).toEqual([])
  })

  it('sends none until a work that could not be reloaded is read again', async () => {
    const work = await threeFields('title')
    work.choose('title')
    await work.answer('title', { confirmation: 'unavailable' })
    expect(work.controller().reloadRequired).toBe(true)
    expect(work.choose('subtitle')).toBe(false)
    expect(work.sent()).toEqual(['accept title'])
  })

  it('tries again the named field’s choice, not the last one that failed', async () => {
    const work = await threeFields('title')
    for (const field of ['title', 'subtitle'] as const) {
      work.choose(field)
      await work.answer(field, { failure: new ApiError(503, 'persistence') })
    }
    act(() => work.controller().retry('title'))
    await work.answer('title')
    expect(work.sent()).toEqual(['accept title', 'accept subtitle', 'accept title'])
    expect(work.controller().phase('subtitle')?.phase).toBe('failed')
  })

  it('sends no second choice for a field while its first is tried again', async () => {
    const work = await threeFields('title')
    work.choose('title')
    await work.answer('title', { failure: new ApiError(503, 'persistence') })
    act(() => work.controller().retry('title'))
    expect(work.choose('title', { outcome: 'keep_current' })).toBe(false)
    await work.answer('title')
    expect(work.sent()).toEqual(['accept title', 'accept title'])
  })
})

describe('what stays after a choice that was not recorded', () => {
  it('offers no second try on a field that no longer takes a choice', async () => {
    const work = await threeFields('title')
    work.choose('title')
    await work.answer('title', {
      failure: new ApiError(503, 'persistence'),
      after: { needsAttention: false, editable: false },
    })
    expect(work.controller().canRetry).toBe(false)
    expect(work.controller().phase('title')).toBeNull()
  })

  it('leaves nothing recording once the book link changed', async () => {
    const work = await threeFields('title')
    work.choose('title')
    await work.answer('title', { failure: new ApiError(409, 'link_changed') })
    expect(work.controller().statusFor('title')).toBe(linkChangedNotice)
    expect(work.controller().phase('title')).toBeNull()
    expect(work.controller().recording).toBe(false)
  })

  it('asks for a check of the work when no answer came and it cannot be reloaded', async () => {
    const work = await threeFields('title')
    work.choose('title')
    work.state.unreadable = true
    await work.answer('title', { failure: new AmbiguousMutationError() })
    expect(work.controller().messageFor('title')).toBe(
      'No answer came back. Choose Reload this work, then check whether your choice was recorded before choosing again.',
    )
    expect(work.controller().choiceStatusFor('title', true)).toEqual({
      text: work.controller().messageFor('title'),
      offerChanged: false,
    })
  })

  it.each([
    [new ApiError(409, 'offer_changed', 'digest_mismatch'), true],
    [new ApiError(422, 'invalid_selection'), false],
  ])('says under the choices only that the offer changed (%#)', async (failure, offerChanged) => {
    const work = await threeFields('title')
    work.choose('title')
    await work.answer('title', { failure })
    expect(work.controller().choiceStatusFor('title', true)).toEqual({
      text: work.controller().statusFor('title'),
      offerChanged,
    })
  })
})

describe('what a recorded choice reads again', () => {
  const history = ['review-case', 'case-1', 'history']
  const watched = async () => {
    const work = await threeFields('title')
    const fresh = () => {
      for (const key of [history, ['library', 'all'], ['attention', 'all'], ['policy', 'state']])
        work.queryClient.setQueryData(key, 'read')
    }
    fresh()
    const stale = () =>
      [history, ['library', 'all'], ['attention', 'all'], ['policy', 'state']].filter(
        (key) => work.queryClient.getQueryState(key)?.isInvalidated,
      )
    return { ...work, fresh, stale }
  }

  it('reads its history, the Library and what needs a decision, and nothing else', async () => {
    const work = await watched()
    work.choose('title')
    expect(work.stale()).toEqual([])
    await work.answer('title')
    expect(work.stale()).toEqual([history, ['library', 'all'], ['attention', 'all']])
  })

  it('reads them before the pin that follows is answered', async () => {
    const work = await watched()
    work.choose('title', { pin: true })
    await work.answer('title')
    expect(work.sent()).toEqual(['accept title', 'pin title'])
    expect(work.stale()).toEqual([history, ['library', 'all'], ['attention', 'all']])
  })

  it('reads the Library again on leaving for another work, after its own announcement', async () => {
    const work = await watched()
    work.choose('title')
    // The announcement of this choice arrives before the answer that names it.
    classifyDecisionEcho(work.queryClient, { sequence: 7, subject: 'case-1', topic: 'library' })
    await work.answer('title', { sequences: [7] })
    work.fresh()
    expect(work.stale()).toEqual([])
    work.hook.rerender({ id: 'case-2' })
    expect(work.stale()).toEqual([
      ['library', 'all'],
      ['attention', 'all'],
    ])
  })
})

describe('a choice answered after the owner left Review', () => {
  it.each([
    ['is recorded', {}],
    ['finds its work replaced', { current: false as const }],
    ['is refused as stale', { failure: new ApiError(409, 'stale') }],
  ])('moves nobody when it %s', async (_, value) => {
    const work = await threeFields('title')
    work.choose('title')
    work.hook.unmount()
    await work.answer('title', value)
    expect(work.moved).toEqual([])
  })

  it('says it was recorded when the owner returns', async () => {
    const work = await threeFields('title')
    work.choose('title')
    work.hook.unmount()
    await work.answer('title')
    expect(work.show().result.current.statusFor('title')).toBe('Your choice is recorded.')
  })
})

it('never asks for a reload in a render that has already read the work again', async () => {
  const work = await threeFields('title')
  work.choose('title')
  await work.answer('title', { confirmation: 'unavailable' })
  expect(work.controller().reloadRequired).toBe(true)
  await act(async () => {
    await work.queryClient.query({ ...detailQuery(work.http, 'case-1'), staleTime: 0 })
  })
  const before = work.reloadAsked.length
  work.hook.rerender({ id: 'case-1' })
  expect(work.reloadAsked.slice(before)).not.toContain(true)
})
