import { describe, expect, it } from 'vitest'

import type { CaseDetailView } from '../src/api/http'
import { completionRecorded } from '../src/fieldDecision'
import { detail } from './fixtures'

type Field = CaseDetailView['fields'][number]
const base = detail.fields[0]
if (!base) throw new Error('fixture requires a title field')

// Review complete lists the owner's decisions and an adviser's description
// the owner chose, but not one Automatic chose (#2227).
describe('completionRecorded', () => {
  const advice = (origin: 'human' | 'automatic_policy') =>
    ({
      selection: { origin },
      selected_advice: { current: true },
    }) as NonNullable<Field['descriptionAdvice']>
  const description: Field = {
    ...base,
    destination: 'description',
    humanDecision: null,
    descriptionAdvice: null,
  }

  it('counts an adviser description the owner chose, with no decision beside it', () => {
    expect(completionRecorded({ ...description, descriptionAdvice: advice('human') })).toBe(true)
  })

  it('leaves out an adviser description Automatic chose', () => {
    expect(
      completionRecorded({ ...description, descriptionAdvice: advice('automatic_policy') }),
    ).toBe(false)
  })

  it('leaves out a field with neither', () => {
    expect(completionRecorded(description)).toBe(false)
  })
})
