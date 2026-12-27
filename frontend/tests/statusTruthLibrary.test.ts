// Status-sentence truth check (25 Dec 2026): each test states the
// condition under which a Library or masthead sentence is true and builds the
// state that breaks it. Synthetic data only.
import { describe, expect, it } from 'vitest'

import type { PreparationView } from '../src/api/http'
import { linkPendingLine, linkPendingState } from '../src/linkPending'
import type { LinkPending } from '../src/linkPending'
import { idlePreparation } from './fixtures'

describe('link pending "Options will appear when preparation resumes."', () => {
  // True when the work's own preparation is held until preparation resumes.
  // A run reads blocked when any enrolled connection is held by a connection
  // check, so a link on another connection, whose library keeps preparing,
  // is told to wait for a resume that it does not need.
  const pending: LinkPending = {
    link: { provider: 'open_library', state: 'linked', source: 'search' },
    recovery: null,
  } as unknown as LinkPending
  it('is not said while only another connection is held', () => {
    const preparation = {
      ...idlePreparation,
      paused: false,
      active: true,
      connections: [
        {
          connection: 'secondary',
          code: 'unavailable',
          state: 'paused',
          affected: 1,
          updated_at: 1,
          next_check_at: null,
        },
      ],
      presentation: { state: 'blocked' },
    } as unknown as PreparationView
    const state = linkPendingState(pending, preparation, 'primary')
    expect(linkPendingLine(pending, state, false, null)).not.toBe(
      'Options will appear when preparation resumes.',
    )
    // A work that names no connection is not told to wait for one either.
    expect(linkPendingState(pending, preparation)).toBe('finding')
  })

  it("is said while the work's own connection is held", () => {
    for (const held of ['paused', 'checking'] as const) {
      const preparation = {
        ...idlePreparation,
        paused: false,
        active: true,
        connections: [
          {
            connection: 'primary',
            code: 'unavailable',
            state: held,
            affected: 1,
            updated_at: 1,
            next_check_at: null,
          },
        ],
        presentation: { state: 'blocked' },
      } as unknown as PreparationView
      const state = linkPendingState(pending, preparation, 'primary')
      expect(linkPendingLine(pending, state, false, null)).toBe(
        'Options will appear when preparation resumes.',
      )
    }
  })

  it('is said while preparation is paused or stopped, whatever the connection', () => {
    for (const control of [{ paused: true }, { recovery_required: true }]) {
      const preparation = { ...idlePreparation, ...control } as PreparationView
      expect(linkPendingState(pending, preparation, 'primary')).toBe('paused')
    }
  })
})
