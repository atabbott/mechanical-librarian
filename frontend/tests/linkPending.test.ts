import { expect, it } from 'vitest'

import type { PreparationView } from '../src/api/http'
import { linkPendingState } from '../src/linkPending'
import { idlePreparation } from './fixtures'

// A connection check holds only its own connection's work, so a run blocked by
// another connection's hold still finds this work's options (#2601).
const heldConnection = (connection: string): PreparationView => ({
  ...idlePreparation,
  presentation: { state: 'blocked' } as PreparationView['presentation'],
  connections: [
    {
      connection,
      code: 'unavailable',
      state: 'paused',
      affected: 1,
      updated_at: 1,
      next_check_at: 61,
    },
  ] as PreparationView['connections'],
})

it.each<[string, PreparationView | undefined, string]>([
  ['the preparation snapshot has not been read', undefined, 'finding'],
  ['preparation is blocked by another connection', heldConnection('secondary'), 'finding'],
  ["preparation is blocked by the work's connection", heldConnection('primary'), 'paused'],
  ['preparation needs recovery', { ...idlePreparation, recovery_required: true }, 'paused'],
])('says what a waiting work does when %s', (_, preparation, state) => {
  expect(linkPendingState({ link: null, recovery: null }, preparation, 'primary')).toBe(state)
})
