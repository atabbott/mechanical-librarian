import { describe, expect, it } from 'vitest'

import activityV2Predecessor from './activityV2Predecessor.json'
import descriptionAdviceActivityFixture from './descriptionAdviceActivityFixture.json'
import descriptionAdviceFixture from './descriptionAdviceFixture.json'
import descriptionAdvicePreservationFixture from './descriptionAdvicePreservationFixture.json'
import descriptionAdviceRepeatedFixture from './descriptionAdviceRepeatedFixture.json'
import descriptionAdviceRetryFixture from './descriptionAdviceRetryFixture.json'
import identifierEvidenceFixture from './identifierEvidenceFixture.json'
import * as builders from './wireFixtures'
import type { D } from '../src/generated/review-decoders'
import {
  d__ActivityEvent,
  d__AttentionItem,
  d__ChoiceContext,
  d__FieldChoiceContext,
  d__CoverAutomaticDecisionProjection,
  d__CoverCandidate,
  d__CoverIdentity,
  d__CoverPolicyReport,
  d__DecisionProjection,
  d__DescriptionAdviceResponse,
  d__HistoryCoverItem,
  d__HistoryDecisionItem,
  d__HistoryPreviewItem,
  d__LibraryWork,
  d__PreparationPresentation,
  d__ReviewField,
  d__TargetField,
  d__TargetIdentity,
  matchOperation,
  responseDecoders,
} from '../src/generated/review-decoders'

// Every fixture here is a server capture (`tests/unit/test_browser_wire_fixtures.py`
// and the identifier-evidence test) or a base builder fixed against one.
interface Wire {
  readonly method: string
  readonly path: string
  readonly status: number
  readonly body: unknown
}
const captures = import.meta.glob<Wire>('./wire/*.json', { eager: true, import: 'default' })
const decoders = responseDecoders as Record<string, Record<string, D<unknown>>>

const decoderFor = (method: string, path: string, status: number) => {
  const key = matchOperation(method, path)
  if (key === undefined) throw new Error(`no operation for ${method} ${path}`)
  const decode = decoders[key]?.[String(status)]
  if (decode === undefined) throw new Error(`no decoder for ${key} ${String(status)}`)
  return decode
}
const failure = (decode: () => unknown) => {
  try {
    decode()
  } catch (error) {
    const { at, reason } = error as { at: string; reason: string }
    return `${reason}@${at}`
  }
  throw new Error('decoding succeeded')
}
const roundTrip = (decode: D<unknown>, body: unknown) => {
  const decoded = decode(body, '')
  expect(decoded).toEqual(body)
  if (typeof body === 'object' && body !== null) expect(decoded).not.toBe(body)
}

describe('captured wire fixtures', () => {
  // 2a-i's 30, and the upgrade notice read (#2039), less the two Codex
  // operations removed with it (#2056), plus the labs read, write and clear
  // (#2056), the duplicates read (#1342), the restore point read (#2164),
  // the upgrade notice after a start set work aside (#2155), the three
  // reads of covers beside a close link (#2220), the two reads of covers
  // while a recording is not admitted (#2239), the upgrade notice after a
  // confirmed reset (#2156), the three Names reads (#1522), the files on
  // disk (#1344), the four genre list reads and its change, the works read
  // of an answered name and a press of Apply (#1347), and the monthly
  // limit's read and save (#2278).
  it('has a capture for every operation 2a-i records', () => {
    expect(Object.keys(captures)).toHaveLength(56)
  })

  it.each(Object.entries(captures))('%s decodes by operation and status', (_file, wire) => {
    roundTrip(decoderFor(wire.method, wire.path, wire.status), wire.body)
  })

  it.each([
    ['descriptionAdviceFixture', descriptionAdviceFixture],
    ['descriptionAdvicePreservationFixture', descriptionAdvicePreservationFixture],
    ['descriptionAdviceRepeatedFixture', descriptionAdviceRepeatedFixture],
  ])('%s decodes as a case detail', (_name, detail) => {
    roundTrip(decoderFor('GET', `/api/v1/review-cases/${detail.review_case_id}`, 200), detail)
  })

  it('decodes the description Activity capture', () => {
    roundTrip(decoderFor('GET', '/api/v1/activity', 200), descriptionAdviceActivityFixture)
  })

  it.each(Object.entries(descriptionAdviceRetryFixture))(
    'decodes the %s retry part as description advice',
    (_state, advice) => {
      roundTrip(d__DescriptionAdviceResponse, advice)
    },
  )

  it('decodes the identifier evidence capture', () => {
    const { detail, evidence } = identifierEvidenceFixture
    const path = `/api/v1/review-cases/${detail.review_case_id}`
    roundTrip(decoderFor('GET', path, 200), detail)
    roundTrip(decoderFor('GET', `${path}/evidence?limit=1`, 200), evidence)
  })
})

// Every base builder decodes with its defaults: a root by operation and status,
// a nested component by its own decoder.
type Builder = keyof typeof builders
const roots: readonly (readonly [Builder, string, string, number])[] = [
  ['reportDetail', 'GET', '/api/v1/library/report?item=item-9', 200],
  ['caseDetail', 'GET', '/api/v1/review-cases/case-1', 200],
  ['coverConsideration', 'POST', '/api/v1/review-cases/case-1/cover-considerations/retry', 200],
  ['caseHistory', 'GET', '/api/v1/review-cases/case-1/history', 200],
  ['decisionAcknowledgement', 'POST', '/api/v1/review-cases/case-1/decisions', 200],
  ['scanProgress', 'POST', '/api/v1/review-preparation/primary/Books/scan', 202],
  ['preparation', 'GET', '/api/v1/review-preparation', 200],
  ['library', 'GET', '/api/v1/library?lens=all', 200],
  ['activityResponse', 'GET', '/api/v1/activity', 200],
  ['attention', 'GET', '/api/v1/attention', 200],
  ['policyProfile', 'POST', '/api/v1/metadata-policy/validate', 200],
  ['policyPreview', 'POST', '/api/v1/metadata-policy/preview', 200],
  ['genreList', 'GET', '/api/v1/library/genres', 200],
  ['genreUnknown', 'GET', '/api/v1/library/genres/unknown?library=ebooks', 200],
  ['genreSearch', 'GET', '/api/v1/library/genres/search?library=ebooks&q=weird', 200],
  ['genreWorks', 'GET', `/api/v1/library/genres/works?library=ebooks&name=${'0'.repeat(64)}`, 200],
  ['genreChange', 'POST', '/api/v1/library/genres/changes', 200],
  [
    'genreWorksApply',
    'GET',
    `/api/v1/library/genres/works?library=ebooks&name=${'0'.repeat(64)}`,
    200,
  ],
  ['genreApply', 'POST', '/api/v1/library/genres/apply', 200],
]
const components: readonly (readonly [Builder, D<unknown>])[] = [
  ['choiceContext', d__ChoiceContext],
  ['fieldChoiceContext', d__FieldChoiceContext],
  ['targetIdentity', d__TargetIdentity],
  ['targetField', d__TargetField],
  ['reviewField', d__ReviewField],
  ['coverIdentity', d__CoverIdentity],
  ['coverCandidate', d__CoverCandidate],
  ['coverPolicyReport', d__CoverPolicyReport],
  ['decisionProjection', d__DecisionProjection],
  ['coverAutomaticDecision', d__CoverAutomaticDecisionProjection],
  ['historyDecisionItem', d__HistoryDecisionItem],
  ['historyCoverItem', d__HistoryCoverItem],
  ['historyPreviewItem', d__HistoryPreviewItem],
  ['preparationPresentation', d__PreparationPresentation],
  ['libraryWork', d__LibraryWork],
  ['activityEvent', d__ActivityEvent],
  ['attentionItem', d__AttentionItem],
]

describe('shared base builders', () => {
  it.each(roots)('%s decodes as %s %s %i', (name, method, path, status) => {
    roundTrip(decoderFor(method, path, status), builders[name]())
  })

  it.each(components)('%s decodes as its component', (name, decode) => {
    roundTrip(decode, builders[name]())
  })

  it('has a decode row for every exported builder', () => {
    expect([...roots, ...components].map(([name]) => name).sort()).toEqual(
      Object.keys(builders).sort(),
    )
  })
})

describe('decode negative controls', () => {
  it('refuses the genuine earlier Activity producer', () => {
    const decode = decoderFor('GET', '/api/v1/activity', 200)
    expect(failure(() => decode(activityV2Predecessor, ''))).toBe('required@/lapsed_consents')
  })

  // An acknowledgement names only positions that were published: none at all
  // when the channel had closed, never 0, and at most eight (#1674).
  it.each([
    ['/api/v1/review-cases/case-1/decisions', builders.decisionAcknowledgement()],
    [
      '/api/v1/review-cases/case-1/description-advice/selection',
      captures['./wire/post-review-cases-description-advice-selection.200.json']?.body,
    ],
  ])('bounds the positions %s acknowledges', (path, body) => {
    const decode = decoderFor('POST', path, 200)
    const acknowledged = (invalidation_sequences: number[]) => ({
      ...(body as object),
      invalidation_sequences,
    })
    roundTrip(decode, acknowledged([]))
    roundTrip(decode, acknowledged([1, 2, 3]))
    expect(failure(() => decode(acknowledged([0]), ''))).toBe('min@/invalidation_sequences/0')
    expect(failure(() => decode(acknowledged([1, 0]), ''))).toBe('min@/invalidation_sequences/1')
    expect(failure(() => decode(acknowledged([1, 2, 3, 4, 5, 6, 7, 8, 9]), ''))).toBe(
      'max_items@/invalidation_sequences',
    )
  })

  it('refuses a captured body with a key the server never sends', () => {
    const decode = decoderFor('GET', '/api/v1/metadata-policy/preview-mode', 200)
    const wire = captures['./wire/get-metadata-policy-preview-mode.200.json']
    expect(failure(() => decode({ ...(wire?.body as object), unexpected: true }, ''))).toBe(
      'unknown_key@/unexpected',
    )
  })
})
