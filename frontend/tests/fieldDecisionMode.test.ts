import { describe, expect, it } from 'vitest'

import type { CaseDetailView } from '../src/api/http'
import { fieldDecisionMode } from '../src/fieldDecisionMode'
import { detail } from './fixtures'

type Field = CaseDetailView['fields'][number]
type Advice = NonNullable<Field['descriptionAdvice']>
const base = detail.fields[0]
if (!base) throw new Error('fixture requires a title field')
const settled: Field = {
  ...base,
  needsAttention: false,
  classification: 'unsupported',
  classificationCause: 'nothing_to_decide',
}

describe('how the canvas treats a field that does not ask', () => {
  it.each<[string, boolean, Advice['application_outcome'], boolean]>([
    ['stands', true, null, true],
    ['was written, on advice since replaced', false, 'verified', true],
    ['was never written, on advice since replaced', false, null, false],
  ])('reads advised text as the recorded choice where it %s', (_, current, outcome, recorded) => {
    const advised: Field = {
      ...settled,
      destination: 'description',
      descriptionAdvice: {
        application_outcome: outcome,
        selected_advice: { current },
        selection: { origin: 'human' },
      } as Advice,
    }
    expect(fieldDecisionMode(advised)).toMatchObject({ recorded, revisitable: recorded })
  })

  it.each<[string, Partial<Field>, boolean]>([
    ['with values to choose', {}, true],
    [
      'with only a value to enter',
      { decisionActions: [], ownerControl: { entry: {} } as NonNullable<Field['ownerControl']> },
      true,
    ],
    ['with neither', { decisionActions: [], ownerControl: null }, false],
    ['that cannot be changed', { editable: false }, false],
  ])('opens a recorded field %s for another choice only where one can be made', (...row) => {
    const [, value, revisitable] = row
    const recorded: Field = {
      ...settled,
      humanDecision: { outcome: 'keep_current', selected_value: null } as NonNullable<
        Field['humanDecision']
      >,
      ...value,
    }
    expect(fieldDecisionMode(recorded)).toMatchObject({
      recorded: true,
      revisitable,
      choiceMode: revisitable,
    })
  })
})
