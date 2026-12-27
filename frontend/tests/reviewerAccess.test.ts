import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, CsrfRenewedError } from '../src/api/http'
import type { ReviewHttp, ReviewerAccessView, ReviewerLabAccessView } from '../src/api/http'
import {
  checkedFamily,
  reviewerMutationFailure,
  tasteProfileKey,
  useReviewerAccess,
} from '../src/reviewerAccess'
import type { Action } from '../src/reviewerAccess'
import { createHttp } from './fixtures'
import viewWire from './wire/delete-reviewer-access-openrouter.200.json'
import labsWire from './wire/get-reviewer-access-labs.200.json'

const accessAt = (revision: number) =>
  ({ ...viewWire.body, revision }) as unknown as ReviewerAccessView
const labsAt = (revision: number, mappings: Partial<ReviewerLabAccessView['mappings']> = {}) => {
  const body = labsWire.body as ReviewerLabAccessView
  return { ...body, revision, mappings: { ...body.mappings, ...mappings } }
}
const anthropicKey: Action = { kind: 'key', service: 'anthropic', key: 'sk-ant-synthetic' }
const openaiKey: Action = { kind: 'key', service: 'openai', key: 'sk-synthetic' }

describe('why a reviewer change was not saved', () => {
  // The server checks a key alone on the family a task already uses on that
  // lab, else on the lab's setup family, and the refusal names the same one.
  it.each<[string, Action, ReviewerLabAccessView, string]>([
    [
      'the Anthropic setup model while no task uses Anthropic',
      anthropicKey,
      labsAt(3, { cover_observation: { engine: 'openai', family: 'gpt_terra' } }),
      'Anthropic does not offer Claude Sonnet to this key. Choose another model.',
    ],
    [
      'the OpenAI setup model while no task uses OpenAI',
      openaiKey,
      labsAt(3, { cover_observation: { engine: 'anthropic', family: 'claude_opus' } }),
      'OpenAI does not offer GPT Luna to this key. Choose another model.',
    ],
    [
      'the model a task already uses on that lab',
      anthropicKey,
      labsAt(3, {
        cover_observation: { engine: 'openai', family: 'gpt_terra' },
        cover_taste_judge: { engine: 'anthropic', family: 'claude_opus' },
      }),
      'Anthropic does not offer Claude Opus to this key. Choose another model.',
    ],
  ])('names %s', (_name, action, labs, copy) => {
    expect(reviewerMutationFailure(new ApiError(422, 'model_unavailable'), action, labs)).toBe(copy)
  })

  it.each<[string, Error, Action, string]>([
    [
      'a renewed session',
      new CsrfRenewedError(),
      anthropicKey,
      'Your session was refreshed. Press again.',
    ],
    // The key is checked before anything is saved, so nothing is uncertain.
    [
      'a model choice whose lab could not be reached',
      new ApiError(503, 'unreachable'),
      { kind: 'family', task: 'cover_observation', engine: 'anthropic', family: 'claude_opus' },
      'Anthropic could not be reached. Check network access, then retry.',
    ],
    [
      'a key check that got no answer in time',
      new ApiError(503, 'timed_out'),
      openaiKey,
      'OpenAI did not answer in time. Check network access, then retry.',
    ],
  ])('says %s', (_name, failure, action, copy) => {
    expect(reviewerMutationFailure(failure, action, labsAt(3))).toBe(copy)
  })
})

describe('reading reviewer access', () => {
  const mount = (overrides: Partial<ReviewHttp>) => {
    const http: ReviewHttp = {
      ...createHttp(),
      getReviewerAccess: vi.fn(async () => accessAt(3)),
      getReviewerLabAccess: vi.fn(async () => labsAt(3)),
      ...overrides,
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const hook = renderHook(() => useReviewerAccess(http), {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    })
    return {
      access: () => hook.result.current,
      queryClient,
      // How often the OpenRouter view and the labs view were read.
      reads: () => [
        vi.mocked(http.getReviewerAccess).mock.calls.length,
        vi.mocked(http.getReviewerLabAccess).mock.calls.length,
      ],
    }
  }
  // Lets every read that is about to start do so.
  const settle = () => act(async () => await new Promise((resolve) => setTimeout(resolve, 20)))
  const refuse = async () => {
    throw new ApiError(503, 'reviewer_access_unavailable')
  }

  it.each<[string, Partial<ReviewHttp>]>([
    ['OpenRouter', { getReviewerAccess: vi.fn(refuse) }],
    ['labs', { getReviewerLabAccess: vi.fn(refuse) }],
  ])('reads neither view again by itself when the %s view fails', async (_name, overrides) => {
    const { access, reads } = mount(overrides)
    await waitFor(() =>
      expect([access().query.isPending, access().labs.isPending]).toEqual([false, false]),
    )
    await settle()
    expect(reads()).toEqual([1, 1])
    expect(access().inSync).toBe(false)
  })

  it('reads the OpenRouter view once after a lab key is saved', async () => {
    let release!: (value: ReviewerAccessView) => void
    const { access, reads } = mount({
      getReviewerAccess: vi
        .fn<ReviewHttp['getReviewerAccess']>()
        .mockResolvedValueOnce(accessAt(3))
        .mockImplementation(async () => await new Promise((resolve) => (release = resolve))),
      configureLab: vi.fn(async () => labsAt(4)),
    })
    await waitFor(() => expect(access().inSync).toBe(true))
    act(() => access().mutation.mutate(anthropicKey))
    await waitFor(() => expect(access().mutation.isSuccess).toBe(true))
    await settle()
    // The save already asked for it; the read under way is not started over.
    expect(reads()).toEqual([2, 1])
    await act(async () => release(accessAt(4)))
    await waitFor(() => expect(access().inSync).toBe(true))
  })

  it.each([
    // Nothing was saved, so both views still stand.
    ['a refused key reads nothing again', new ApiError(422, 'invalid_key'), [1, 1], false],
    [
      'a stale change reads both views again',
      new ApiError(409, 'reviewer_access_stale'),
      [2, 2],
      true,
    ],
  ])('%s, and no other page’s data', async (_name, failure, expected, tasteStale) => {
    const { access, queryClient, reads } = mount({
      configureLab: vi.fn(async () => {
        throw failure
      }),
    })
    queryClient.setQueryData(['library'], { works: [] })
    queryClient.setQueryData(tasteProfileKey, { profile: null })
    await waitFor(() => expect(access().inSync).toBe(true))
    act(() => access().mutation.mutate(anthropicKey))
    await waitFor(() => expect(access().mutation.isError).toBe(true))
    await settle()
    expect(reads()).toEqual(expected)
    expect(queryClient.getQueryState(['library'])?.isInvalidated).toBe(false)
    expect(queryClient.getQueryState(tasteProfileKey)?.isInvalidated).toBe(tasteStale)
  })
})

// The server checks a key on the first of its tasks that uses the lab, and the
// decoder orders the tasks by name (#2761).
it('names the family the server checks a pasted key on, whatever order the tasks arrive in', () => {
  const opus = { engine: 'anthropic', family: 'claude_opus' } as const
  const haiku = { engine: 'anthropic', family: 'claude_haiku' } as const
  const labs = (mappings: ReviewerLabAccessView['mappings']) =>
    ({ mappings }) as ReviewerLabAccessView
  const key = { kind: 'key', service: 'anthropic', key: 'synthetic' } as const

  expect(
    checkedFamily(
      labs({
        cover_observation: null,
        cover_taste_build: haiku,
        cover_taste_judge: haiku,
        description_rewrite: opus,
      }),
      key,
    ),
  ).toBe('claude_opus')
  expect(
    checkedFamily(
      labs({
        description_rewrite: null,
        cover_taste_judge: opus,
        cover_taste_build: haiku,
        cover_observation: null,
      }),
      key,
    ),
  ).toBe('claude_haiku')
})
