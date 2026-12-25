import { render, screen, within } from '@testing-library/react'
import { beforeAll, expect, it, vi } from 'vitest'

import { isolated } from '../src/labels'
import { ChoiceEvidencePanel } from '../src/routes/FieldDecisionChoices'
import { createHttp, library, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)

const TITLE = 'מי גר במגדל?'

// Without a direction of its own, a right-to-left title that ends in "?" or
// starts with a number is laid out left to right, so the mark or the number
// lands on the wrong side (#2558).
it('gives each title in Works the direction of its own text', async () => {
  const [first] = library.works
  if (!first) throw new Error('library fixture requires a work')
  renderRoute('/library?lens=all', {
    ...createHttp(),
    getLibrary: vi.fn(async () => ({ ...library, works: [{ ...first, title: TITLE }] })),
  })
  const shown = await screen.findByText(TITLE, {
    selector: '.library-work-title, .library-work-title *',
  })
  expect(shown.closest('[dir="auto"], bdi')).not.toBeNull()
  expect(screen.getByRole('searchbox')).toHaveAttribute('dir', 'auto')
})

it('isolates a right-to-left value inside a sentence and leaves others alone', () => {
  expect(isolated(TITLE)).toBe(`\u2068${TITLE}\u2069`)
  expect(isolated('Example Story?')).toBe('Example Story?')
})

it('gives an observed value its own direction, apart from the field name before it', () => {
  render(
    <ChoiceEvidencePanel
      context={{
        alternativeId: 'alternative-title-1',
        evidence: [
          {
            language: null,
            observation: `Title: ${TITLE}`,
            role: 'external_corroboration',
            source: 'Hardcover',
          },
        ],
        limitations: [],
        rationale: '',
        recommendation: 'no_recommendation',
        recommendationReason: '',
        selection: 'proposed',
      }}
      evidenceId="evidence"
      label="Title"
    />,
  )
  const value = within(screen.getByRole('region')).getByText(TITLE)
  expect(value.tagName).toBe('BDI')
  expect(value.parentElement).toHaveTextContent(`Title: ${TITLE}`)
})
