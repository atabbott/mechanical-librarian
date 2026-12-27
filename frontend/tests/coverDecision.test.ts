import { QueryClient } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'

import type { ReviewHttp } from '../src/api/http'
import { coverCommand, coverField, retainedCandidate, submitCover } from '../src/coverDecision'
import type { ReviewField } from '../src/fieldDecision'
import { createHttp, detail, recordedAcknowledgement } from './fixtures'

const [title] = detail.fields
if (!title) throw new Error('decision fixture requires one field')
const cover: ReviewField = { ...title, destination: 'cover', proposalId: 'proposal-cover' }

describe('a cover decision', () => {
  it('answers the cover field of a case that asks about other fields first', () => {
    expect(coverField([title, cover])).toBe(cover)
    expect(coverField([title])).toBeUndefined()
  })

  it.each([
    ['the case has no cover field', undefined],
    ['no comparison is prepared', { ...cover, coverConsideration: null }],
  ])('has no original to put back when %s', (_, field) => {
    expect(retainedCandidate(field)).toBeUndefined()
  })

  it('reads the case again when the recorded decision comes back without it', async () => {
    const recorded = recordedAcknowledgement(detail, {
      schema_version: 'human-decision-ack-v2',
      actor: 'owner',
      application: 'apply',
      application_reason: null,
      decision_id: 'decision-1',
      destination: 'cover',
      occurred_at: 1,
      outcome: 'keep_current',
      proposal_id: cover.proposalId,
      review_case_id: 'case-1',
      selected_value: null,
      target_fingerprint: cover.targetFingerprint,
      invalidation_sequences: [],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      recordDecision: vi.fn(async () => ({
        ...recorded,
        confirmation: { status: 'unavailable' as const },
      })),
    }
    const client = new QueryClient()
    client.setQueryData(['review-case', 'case-1'], detail)
    client.setQueryData(['review-case', 'case-2'], { ...detail, id: 'case-2' })
    const command = coverCommand(cover, 'keep_current', null)
    await submitCover(http, client, 'case-1', command)
    expect(http.recordDecision).toHaveBeenCalledWith('case-1', command)
    await vi.waitFor(() =>
      expect(client.getQueryState(['review-case', 'case-1'])?.isInvalidated).toBe(true),
    )
    expect(client.getQueryState(['review-case', 'case-2'])?.isInvalidated).toBe(false)
  })
})
