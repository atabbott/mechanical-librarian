import { expect, it } from 'vitest'

import type { PreparationView } from '../src/api/http'
import { linkPendingState } from '../src/linkPending'
import { idlePreparation } from './fixtures'

it.each<[string, PreparationView | undefined, string]>([
  ['the preparation snapshot has not been read', undefined, 'finding'],
  [
    'preparation is blocked',
    { ...idlePreparation, presentation: { state: 'blocked' } as PreparationView['presentation'] },
    'paused',
  ],
  ['preparation needs recovery', { ...idlePreparation, recovery_required: true }, 'paused'],
])('says what a waiting work does when %s', (_, preparation, state) => {
  expect(linkPendingState({ link: null, recovery: null }, preparation)).toBe(state)
})
