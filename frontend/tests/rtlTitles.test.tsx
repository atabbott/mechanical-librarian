import { render, screen, within } from '@testing-library/react'
import { beforeAll, expect, it, vi } from 'vitest'

import type { OwnerSearchCard } from '../src/api/http'
import { Isolates } from '../src/components/Isolates'
import { confirmQuestion } from '../src/findThisBook'
import { isolated } from '../src/labels'
import { ChoiceEvidencePanel } from '../src/routes/FieldDecisionChoices'
import { createHttp, detail, library, loadRouteModules, renderRoute } from './fixtures'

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

it('gives the title and authors above Evidence the direction of their own text', async () => {
  renderRoute('/review/case-1?subview=evidence', {
    ...createHttp(),
    getCaseDetail: vi.fn(async () => ({ ...detail, title: TITLE, authors: ['עדה'] })),
  })
  const heading = await screen.findByRole('heading', { level: 1, name: TITLE })
  expect(heading.querySelector('bdi')).toHaveTextContent(TITLE)
  expect(screen.getByText('עדה', { selector: '.diagnostic-authors bdi' })).toBeVisible()
})

it('gives the title of an out-of-date case the direction of its own text', async () => {
  const [first] = library.works
  if (!first) throw new Error('library fixture requires a work')
  renderRoute('/library?lens=all&preview=case-1', {
    ...createHttp(),
    getLibrary: vi.fn(async () => ({ ...library, works: [{ ...first, title: TITLE }] })),
    getCaseDetail: vi.fn(async () => ({ ...detail, title: TITLE, current: false })),
  })
  const heading = await screen.findByText(TITLE, { selector: '.library-selection h2 bdi' })
  expect(heading).toBeVisible()
})

it('isolates a right-to-left value inside a sentence and leaves others alone', () => {
  expect(isolated(TITLE)).toBe(`\u2068${TITLE}\u2069`)
  expect(isolated('Example Story?')).toBe('Example Story?')
})

it('renders each isolated value as an element and keeps the marks out of the text', () => {
  const sentence = `Link this work to ${isolated(TITLE)} by ${isolated('עדה')} from Hardcover?`
  render(
    <p role="status">
      <Isolates text={sentence} />
    </p>,
  )
  const shown = screen.getByRole('status')
  expect(shown.textContent).toBe(`Link this work to ${TITLE} by עדה from Hardcover?`)
  expect([...shown.querySelectorAll('bdi')].map((value) => value.textContent)).toEqual([
    TITLE,
    'עדה',
  ])
})

it('asks about a record with its title and its authors each kept apart', () => {
  const card = { title: TITLE, creators: ['עדה'] } as unknown as OwnerSearchCard
  render(
    <p role="status">
      <Isolates text={confirmQuestion(card, 'hardcover')} />
    </p>,
  )
  expect(screen.getByRole('status').querySelectorAll('bdi')).toHaveLength(2)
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
