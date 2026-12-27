import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { AmbiguousMutationError, ApiError } from '../src/api/http'
import type { CaseDetailView, DecisionCommand, ReviewHttp } from '../src/api/http'
import { useReviewDecisionController } from '../src/reviewDecisionController'
import { detailQuery } from '../src/router'
import type * as Router from '../src/router'
import { createHttp, detail, recordedAcknowledgement } from './fixtures'

const context = vi.hoisted((): { value: unknown } => ({ value: null }))
vi.mock('../src/router', async (original) => ({
  ...(await original<typeof Router>()),
  useReviewContext: () => context.value,
}))

type Field = CaseDetailView['fields'][number]
const title = detail.fields[0]
if (!title) throw new Error('decision fixture requires one field')
const offered: Field = { ...title, pinControl: { pin: 'available', unpin: false } }
const command = (idempotencyKey: string) =>
  ({
    destination: 'title',
    outcome: 'accept',
    proposalId: offered.proposalId,
    selectedValue: { kind: 'text', value: 'New title' },
    targetFingerprint: offered.targetFingerprint,
    offerDigest: offered.offerDigest,
    idempotencyKey,
  }) satisfies DecisionCommand

// Two works on one page, where each command waits until it is answered, so the
// owner can open the other work first.
const twoWorks = async () => {
  const answers = new Map<string, (failure?: Error) => void>()
  const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (caseId, sent) => {
    const failure = await new Promise<Error | undefined>((resolve) => {
      answers.set(sent.idempotencyKey, resolve)
    })
    if (failure) throw failure
    return {
      ...recordedAcknowledgement(
        { ...detail, id: caseId },
        {
          invalidation_sequences: [],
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
      confirmation: {
        status: 'confirmed',
        case: {
          ...detail,
          id: caseId,
          current: true,
          fields: [{ ...offered, needsAttention: false }],
        },
      },
    }
  })
  const http: ReviewHttp = {
    ...createHttp(),
    recordDecision,
    getCaseDetail: vi.fn(async (id: string) => ({ ...detail, id, fields: [offered] })),
  }
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  context.value = { http, queryClient }
  for (const id of ['first', 'second']) await queryClient.query(detailQuery(http, id))
  const moved: string[] = []
  const hook = renderHook(
    ({ id }: { id: string }) =>
      useReviewDecisionController({
        reviewCaseId: id,
        fields: [offered],
        active: () => false,
        onAdvance: () => void moved.push(`${id} advanced`),
        onComplete: () => void moved.push(`${id} completed`),
        onStale: () => void moved.push(`${id} left as stale`),
      }),
    {
      initialProps: { id: 'first' },
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    },
  )
  const submit = async (key: string) => {
    let taken = false as boolean
    act(() => {
      taken = hook.result.current.submit(command(key))
    })
    if (taken) await waitFor(() => expect(answers.has(key)).toBe(true))
    return taken
  }
  const answer = (key: string, failure?: Error) =>
    act(async () => {
      answers.get(key)?.(failure)
      await new Promise((resolve) => setTimeout(resolve, 20))
    })
  return {
    answer,
    controller: () => hook.result.current,
    moved,
    open: (id: string) => hook.rerender({ id }),
    sent: () => recordDecision.mock.calls.map(([id, item]) => `${id} ${item.idempotencyKey}`),
    submit,
  }
}

// The answer to a choice belongs to the work it was made on, whichever work is
// open when it arrives (#2527).
describe('a choice answered after the owner opened another work', () => {
  it('is recorded on its own work and completes neither', async () => {
    const works = await twoWorks()
    await works.submit('one')
    works.open('second')
    await works.answer('one')

    expect(works.controller().statusFor('title')).toBe('')
    expect(works.controller().phase('title')).toBeNull()
    expect(works.moved).toEqual([])

    works.open('first')
    expect(works.controller().statusFor('title')).toBe('Your choice is recorded.')
    expect(works.controller().phase('title')?.phase).toBe('confirmed')
  })

  const refusals = [
    {
      name: 'unanswered',
      failure: new AmbiguousMutationError(),
      said: 'No answer came back. Check whether your choice was recorded before choosing again.',
      alert: true,
      retry: false,
    },
    {
      name: 'failed',
      failure: new ApiError(503, 'persistence'),
      said: 'Your choice could not be confirmed. Choose Try the same choice again to send it once more.',
      alert: true,
      retry: true,
    },
    {
      name: 'already decided',
      failure: new ApiError(409, 'already_decided'),
      said: 'This field was already decided. The page shows that choice.',
      alert: true,
      retry: false,
    },
    { name: 'stale', failure: new ApiError(409, 'stale'), said: '', alert: false, retry: false },
  ]
  const orders = [
    { order: 'before a choice on the other', steps: ['open', 'answer', 'choose'] },
    { order: 'after a choice on the other', steps: ['open', 'choose', 'answer'] },
    { order: 'before the other is opened', steps: ['answer', 'open', 'choose'] },
  ]
  it.each(refusals.flatMap((refusal) => orders.map((order) => ({ ...refusal, ...order }))))(
    'says $name on its own work, answered $order',
    async ({ failure, said, alert, retry, steps }) => {
      const works = await twoWorks()
      await works.submit('one')
      for (const step of steps) {
        if (step === 'open') works.open('second')
        else if (step === 'choose') await works.submit('two')
        else await works.answer('one', failure)
      }
      expect(works.controller().statusFor('title')).toBe('Recording your choice…')
      expect(works.controller().alertFor('title')).toBe(false)
      expect(works.controller().canRetry).toBe(false)
      expect(works.controller().failed).toBe(false)
      expect(works.moved.filter((item) => item.startsWith('second'))).toEqual([])

      works.open('first')
      expect(works.controller().statusFor('title')).toBe(said)
      expect(works.controller().alertFor('title')).toBe(alert)
      expect(works.controller().canRetry).toBe(retry)
      expect(works.controller().failed).toBe(true)
    },
  )

  it('keeps a second press from being sent on either work', async () => {
    const works = await twoWorks()
    await works.submit('one')
    works.open('second')
    await works.submit('two')
    works.open('first')
    expect(works.controller().phase('title')?.phase).toBe('recording')
    expect(await works.submit('one again')).toBe(false)

    works.open('second')
    await works.answer('one')
    expect(works.controller().phase('title')?.phase).toBe('recording')
    expect(await works.submit('two again')).toBe(false)
    expect(works.sent()).toEqual(['first one', 'second two'])
  })

  it('sends no pin after the value, and says so on its own work', async () => {
    const works = await twoWorks()
    await works.submit('one')
    act(() => works.controller().pinAfter('one'))
    works.open('second')
    await works.answer('one')

    expect(works.sent()).toEqual(['first one'])
    expect(works.controller().statusFor('title')).toBe('')
    works.open('first')
    expect(works.controller().statusFor('title')).toMatch(/pin/iu)
  })
})

// A confirmed choice is kept while the owner works elsewhere, and goes once a
// later read of its own work shows another answer (#2680).
describe('a confirmed choice on a work read again', () => {
  const reread = async (
    works: Awaited<ReturnType<typeof twoWorks>>,
    humanDecision: Field['humanDecision'],
  ) => {
    const queryClient = (context.value as { queryClient: QueryClient }).queryClient
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 5))
      queryClient.setQueryData(detailQuery(createHttp(), 'first').queryKey, {
        ...detail,
        id: 'first',
        fields: [{ ...offered, humanDecision }],
      })
    })
    works.open('first')
  }
  const answered = (outcome: string, value: string | null) =>
    ({
      outcome,
      selected_value: value === null ? null : { kind: 'text', value },
    }) as unknown as NonNullable<Field['humanDecision']>

  it('goes when another tab replaced it', async () => {
    const works = await twoWorks()
    await works.submit('one')
    await works.answer('one')
    works.open('second')
    await reread(works, answered('keep_current', null))
    expect(works.controller().phase('title')).toBeNull()
  })

  it('stays when the read shows it', async () => {
    const works = await twoWorks()
    await works.submit('one')
    await works.answer('one')
    works.open('second')
    await reread(works, answered('accept', 'New title'))
    expect(works.controller().phase('title')?.phase).toBe('confirmed')
  })

  it('stays when the read shows no answer', async () => {
    const works = await twoWorks()
    await works.submit('one')
    await works.answer('one')
    works.open('second')
    await reread(works, null)
    expect(works.controller().phase('title')?.phase).toBe('confirmed')
  })

  it('leaves a failed choice to be tried again', async () => {
    const works = await twoWorks()
    await works.submit('one')
    await works.answer('one', new ApiError(503, 'persistence'))
    works.open('second')
    await reread(works, answered('keep_current', null))
    expect(works.controller().phase('title')?.phase).toBe('failed')
    expect(works.controller().canRetry).toBe(true)
  })
})
