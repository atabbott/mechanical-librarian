import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import type { CaseDetailView } from '../src/api/http'
import { RecordedOutcome } from '../src/routes/FieldDecisionOutcome'
import descriptionAdviceFixture from './descriptionAdviceFixture.json'
import { readCaseDetail } from './fixtures'

// Under Year, Automatic fills an audiobook's date with its year alone, and the
// card still offers the date as the source gives it (#2992).
type Field = CaseDetailView['fields'][number]

const sentence = 'Automatic writes only the year, as Policy says for audiobooks.'

const show = (written: string) => {
  const [base] = readCaseDetail(descriptionAdviceFixture).fields
  if (!base) throw new Error('the fixture requires a field')
  const date = (value: string) => ({
    kind: 'date' as const,
    value,
    precision: value.length === 4 ? 'year' : 'day',
    event: 'work_first_publication',
  })
  const field = {
    ...base,
    destination: 'publishedDate',
    descriptionAdvice: null,
    humanDecision: null,
    proposedValues: [date('2025-02-03')],
    automaticDecision: {
      ...base.automaticDecision,
      destination: 'publishedDate',
      outcome: 'candidate',
      selected_value: date(written),
    },
  } as unknown as Field
  render(
    <RecordedOutcome
      field={field}
      mediaKind="audiobook"
      expanded={false}
      toggle={() => undefined}
    />,
  )
}

describe('an audiobook date filled under Year', () => {
  it('shows the year and says why it is not the source’s date', () => {
    show('2025')
    expect(screen.getByText('2025')).toBeVisible()
    expect(screen.getByText(sentence)).toBeVisible()
  })

  it('says nothing when the date is written as the source gives it', () => {
    show('2025-02-03')
    expect(screen.queryByText(sentence)).toBeNull()
  })
})
