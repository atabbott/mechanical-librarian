import { expect, it } from 'vitest'

import type { ReviewerLabAccessView } from '../src/api/http'
import { checkedFamily } from '../src/reviewerAccess'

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
