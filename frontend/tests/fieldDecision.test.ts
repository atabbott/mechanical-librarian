import { describe, expect, it } from 'vitest'

import type { CaseDetailView, DecisionCommand } from '../src/api/http'
import {
  authorsElseHow,
  automaticallySelected,
  choiceSelected,
  completionOutcome,
  coverNames,
  decisionValue,
  effectSummary,
  formattedNoWayBackSentence,
  isLongDescription,
  keepCard,
  noWayBackSentence,
  recordedAnswer,
  shownAdvice,
} from '../src/fieldDecision'
import type { ChoiceProgress } from '../src/fieldDecision'
import { detail } from './fixtures'

type Field = CaseDetailView['fields'][number]
type Advice = NonNullable<Field['descriptionAdvice']>
type Decision = NonNullable<Field['humanDecision']>
type Candidates = NonNullable<Field['coverConsideration']>['candidates']
const base = detail.fields[0]
if (!base) throw new Error('fixture requires a title field')
const NEW = { kind: 'text', value: 'New title' } as const
const OTHER = { kind: 'text', value: 'Another title' } as const
const field = (value: Partial<Field> = {}): Field => ({ ...base, ...value })
const decided = (
  outcome: Decision['outcome'],
  selected: { kind: string; value: unknown } | null = null,
) => ({ application: 'apply', outcome, selected_value: selected }) as Decision
const automatic = (selected: { kind: string; value: unknown }) =>
  ({ outcome: 'candidate', selected_value: selected }) as NonNullable<Field['automaticDecision']>
// The adviser's description, chosen by the owner or by Automatic.
const advice = (
  origin: 'human' | 'automatic_policy',
  {
    current = true,
    outcome = null,
    formatted = null,
  }: {
    current?: boolean
    outcome?: Advice['application_outcome']
    formatted?: string | null
  } = {},
) =>
  ({
    application_outcome: outcome,
    selected_advice: { current, formatted, visible_text: 'Advised text.' },
    selection: { origin },
  }) as Advice
const description = (value: Partial<Field> = {}) =>
  field({
    destination: 'description',
    currentValue: 'Current text.',
    currentRaw: 'Current text.',
    ...value,
  })

describe('the advised description a field shows', () => {
  const chosen = advice('automatic_policy')
  it('keeps Automatic’s choice, and drops it while a carried hold pauses it', () => {
    expect(shownAdvice(description({ descriptionAdvice: chosen }))).toEqual(chosen)
    expect(shownAdvice(description({ descriptionAdvice: chosen, manualHold: true }))).toEqual({
      ...chosen,
      selection: null,
      selected_advice: null,
    })
  })

  it('leaves the choice as it reads under an answer of the owner’s', () => {
    const answered = { manualHold: true, humanDecision: decided('keep_current') }
    expect(shownAdvice(description({ ...answered, descriptionAdvice: chosen }))).toEqual(chosen)
    expect(
      shownAdvice(description({ manualHold: true, descriptionAdvice: advice('human') })),
    ).toEqual(advice('human'))
  })

  it('shows none on a held field with no advice', () => {
    expect(shownAdvice(description({ manualHold: true, descriptionAdvice: null }))).toBeNull()
  })
})

describe('what a field says about writing its choice', () => {
  const noConnection = 'No library connection is set up to write it.'
  const paused = 'Writing is paused because the library connection needs checking.'
  it.each<[string, Partial<Field>, ReturnType<typeof effectSummary>]>([
    [
      'an accept that can be written',
      { effectCapability: 'allowed' },
      { state: 'Change recorded', detail: "Activity shows this change's progress." },
    ],
    [
      'an accept with no connection',
      { effectCapability: 'unavailable' },
      { state: 'Change recorded · Not written', detail: noConnection },
    ],
    [
      'an accept while writing is held',
      { effectCapability: 'connection_unavailable' },
      { state: 'Change recorded · Paused', detail: paused },
    ],
    [
      'an entered value',
      { effectCapability: 'allowed', humanDecision: decided('owner_entered', OTHER) },
      { state: 'Change recorded', detail: "Activity shows this change's progress." },
    ],
    [
      'an accept that already matches the library',
      { effectCapability: 'allowed', noChangeRequired: true },
      { state: 'No change needed', detail: 'Activity lists it.' },
    ],
    [
      'an accept that is only recorded',
      { humanDecision: { ...decided('accept', NEW), application: 'recorded_only' } },
      undefined,
    ],
    ['a kept value', { humanDecision: decided('keep_current') }, undefined],
    ['no choice', { humanDecision: null }, undefined],
  ])('says %s', (_, value, said) => {
    expect(effectSummary(field({ humanDecision: decided('accept', NEW), ...value }))).toEqual(said)
  })

  it.each<[string, Advice, Field['effectCapability'], ReturnType<typeof effectSummary>]>([
    [
      'written',
      advice('human', { outcome: 'verified' }),
      'allowed',
      { state: 'Written and checked', detail: 'Activity lists it.' },
    ],
    [
      'already in the library',
      advice('human', { outcome: 'no_change_required' }),
      'allowed',
      { state: 'No change needed', detail: 'Activity lists it.' },
    ],
    [
      'made on earlier advice',
      advice('human', { current: false }),
      'allowed',
      { state: 'Earlier choice', detail: 'Activity shows whether it was written.' },
    ],
    [
      'waiting to be written',
      advice('human'),
      'allowed',
      { state: 'Choice recorded', detail: null },
    ],
    [
      'recorded with no connection',
      advice('human'),
      'unavailable',
      { state: 'Choice recorded · Not written', detail: noConnection },
    ],
    [
      'recorded while writing is held',
      advice('human'),
      'connection_unavailable',
      { state: 'Choice recorded · Paused', detail: paused },
    ],
  ])('says a choice of advised text is %s', (_, descriptionAdvice, effectCapability, said) => {
    expect(effectSummary(description({ descriptionAdvice, effectCapability }))).toEqual(said)
  })
})

describe('the card marked as chosen', () => {
  const pressing = (phase: NonNullable<ChoiceProgress>['phase']): ChoiceProgress => ({
    phase,
    command: { destination: 'title', outcome: 'accept', selectedValue: NEW } as DecisionCommand,
  })
  const kept = field({ humanDecision: decided('keep_current') })
  const marked = (shown: Field, progress: ChoiceProgress) => ({
    kept: choiceSelected(shown, progress, 'keep_current'),
    proposed: choiceSelected(shown, progress, 'accept', NEW),
    another: choiceSelected(shown, progress, 'accept', OTHER),
  })

  it.each<[string, ChoiceProgress, ReturnType<typeof marked>]>([
    ['the recorded choice', null, { kept: true, proposed: false, another: false }],
    [
      'only a new choice while it records',
      pressing('recording'),
      { kept: false, proposed: true, another: false },
    ],
    [
      'only a new choice once it is recorded',
      pressing('confirmed'),
      { kept: false, proposed: true, another: false },
    ],
    [
      'the recorded choice again when a new one fails',
      pressing('failed'),
      { kept: true, proposed: false, another: false },
    ],
  ])('is %s', (_, progress, cards) => {
    expect(marked(kept, progress)).toEqual(cards)
  })

  it('does not mark a matching proposal pressed on a different field', () => {
    const subtitle = field({ destination: 'subtitle' })
    expect(choiceSelected(subtitle, pressing('recording'), 'accept', NEW)).toBe(false)
  })

  it('keeps the library value while a carried hold suspends the automatic choice', () => {
    const held = field({ manualHold: true, automaticDecision: automatic(NEW) })
    expect(decisionValue(held)).toBe('Old title')
  })

  it('is the owner’s recorded value while an adviser’s earlier text no longer stands', () => {
    const chosen = description({
      humanDecision: decided('accept', NEW),
      descriptionAdvice: advice('automatic_policy', { current: false }),
    })
    expect(choiceSelected(chosen, null, 'accept', NEW)).toBe(true)
  })

  it.each<[string, Partial<Field>, ChoiceProgress, boolean]>([
    ['decided the field', {}, null, true],
    ['decided it and a press of the owner’s failed', {}, pressing('failed'), true],
    ['decided it and the owner’s press is recording', {}, pressing('recording'), false],
    ['decided it before the owner did', { humanDecision: decided('keep_current') }, null, false],
    ['decided it under a carried hold', { manualHold: true }, null, false],
    ['decided nothing', { automaticDecision: null }, null, false],
  ])('is said to be Automatic’s only where Automatic %s (%#)', (_, value, progress, said) => {
    expect(
      automaticallySelected(field({ automaticDecision: automatic(NEW), ...value }), progress),
    ).toBe(said)
  })
})

// The way back to what the case read before it wrote the field (#1523, #1424).
describe('the card that keeps the value the case read', () => {
  type Control = NonNullable<Field['ownerControl']>
  const control = (value: Partial<Control>): Control => ({
    clear: false,
    current: null,
    entry: null,
    names: null,
    series: null,
    subset: null,
    withdraw: 'written',
    ...value,
  })
  const suggesting = (rule: string, value: string) =>
    control({ entry: { maxCharacters: 512, suggestions: [{ rule, value }] } })
  const previousNames = (...previous: string[]) =>
    control({ names: { maxItems: 32, maxCharacters: 512, previous } })
  const previousSeries = (...previous: { name: string; sequence: string | null }[]) =>
    control({
      series: {
        maxItems: 16,
        maxCharacters: 512,
        maxNumberBytes: 128,
        offered: [],
        previous,
        pinned: null,
      },
    })
  const volume = (name: string) => ({ name, sequence: null })
  const nowSeries = (...current: ReturnType<typeof volume>[]) =>
    control({
      current,
      series: {
        maxItems: 16,
        maxCharacters: 512,
        maxNumberBytes: 128,
        offered: [],
        previous: null,
        pinned: null,
      },
    })
  const nowAuthors = (...current: string[]) =>
    control({ current, names: { maxItems: 32, maxCharacters: 512, previous: null } })
  const previousGenres = (...values: string[]) =>
    control({
      subset: {
        maxItems: 32,
        options: [
          { value: 'Written', current: true, proposed: true, previous: false },
          ...values.map((value) => ({ value, current: false, proposed: false, previous: true })),
        ],
      },
    })

  it.each<[string, Partial<Field>, ReturnType<typeof keepCard>]>([
    ['keeps a value the case did not write over', { writtenByCase: false }, 'keep'],
    ['goes back to a value nothing else offers', { ownerControl: control({}) }, 'before'],
    [
      'is left out where the entry offers that value as the previous one',
      { ownerControl: suggesting('previous', 'Old title') },
      null,
    ],
    [
      'stays where the entry offers another previous value',
      { ownerControl: suggesting('previous', 'Middle title') },
      'before',
    ],
    [
      'stays where the entry offers that value only as the pinned one',
      { ownerControl: suggesting('pinned', 'Old title') },
      'before',
    ],
    [
      'is left out where Clear goes back to no value',
      { destination: 'subtitle', currentRaw: null, ownerControl: control({ clear: true }) },
      null,
    ],
    [
      'is left out where Clear goes back to empty text',
      { destination: 'subtitle', currentRaw: '', ownerControl: control({ clear: true }) },
      null,
    ],
    [
      'is left out where the previous names are the ones it read',
      { destination: 'authors', currentRaw: ['Ada'], ownerControl: previousNames('Ada') },
      null,
    ],
    [
      'stays where the previous names are only some it read',
      { destination: 'authors', currentRaw: ['Ada', 'Bo'], ownerControl: previousNames('Ada') },
      'before',
    ],
    [
      'stays where one of the previous names differs',
      {
        destination: 'authors',
        currentRaw: ['Ada', 'Bo'],
        ownerControl: previousNames('Ada', 'Cy'),
      },
      'before',
    ],
    [
      'is left out where the previous genres are the ones it read, in any order',
      {
        destination: 'genres',
        currentRaw: ['Drama', 'Crime'],
        ownerControl: previousGenres('Crime', 'Drama'),
      },
      null,
    ],
    [
      'stays where the previous genres are only some it read',
      {
        destination: 'genres',
        currentRaw: ['Drama', 'Crime'],
        ownerControl: previousGenres('Drama'),
      },
      'before',
    ],
    [
      'stays where one of the previous genres differs',
      {
        destination: 'genres',
        currentRaw: ['Drama', 'Crime'],
        ownerControl: previousGenres('Drama', 'Poetry'),
      },
      'before',
    ],
    [
      'is left out where the previous series are the ones it read',
      {
        destination: 'series',
        currentRaw: [{ name: 'Harbour World', sequence: '4' }],
        ownerControl: previousSeries({ name: 'Harbour World', sequence: '4' }),
      },
      null,
    ],
    [
      'stays where a previous series has another number',
      {
        destination: 'series',
        currentRaw: [{ name: 'Harbour World', sequence: '4' }],
        ownerControl: previousSeries({ name: 'Harbour World', sequence: null }),
      },
      'before',
    ],
    [
      'is left out where the owner entered the series it read',
      {
        destination: 'series',
        currentRaw: [{ name: 'Harbour World', sequence: '4' }],
        humanDecision: decided('owner_entered', {
          kind: 'series',
          value: [{ name: 'Harbour World', sequence: '4' }],
        }),
      },
      null,
    ],
    ['is left out where a title had no value', { currentRaw: null }, null],
    [
      'is left out where the store cannot write the description back',
      { destination: 'description', restoreUnavailable: true },
      null,
    ],
    [
      'is left out where the owner entered that value',
      { humanDecision: decided('owner_entered', { kind: 'text', value: 'Old title' }) },
      null,
    ],
    [
      'stays where the owner entered another value',
      { humanDecision: decided('owner_entered', NEW) },
      'before',
    ],
    [
      'is left out where the owner cleared a field that had empty text',
      {
        destination: 'subtitle',
        currentRaw: '',
        humanDecision: decided('owner_entered', { kind: 'empty', value: null }),
      },
      null,
    ],
    // Audiobookshelf keeps the series a book has now first (#2110).
    [
      'is left out where the series would come back in another order',
      {
        destination: 'series',
        currentRaw: [volume('Mistborn'), volume('Alpha')],
        ownerControl: nowSeries(volume('Alpha')),
      },
      null,
    ],
    [
      'goes back to series that would come back as they were',
      {
        destination: 'series',
        currentRaw: [volume('Mistborn'), volume('Alpha')],
        ownerControl: nowSeries(volume('Mistborn')),
      },
      'before',
    ],
    [
      'is left out where the owner entered the same series back in another order',
      {
        destination: 'series',
        currentRaw: [volume('Mistborn'), volume('Alpha')],
        ownerControl: nowSeries(volume('Alpha'), volume('Mistborn')),
        humanDecision: decided('owner_entered', {
          kind: 'series',
          value: [volume('Alpha'), volume('Mistborn')],
        }),
      },
      null,
    ],
    // Audiobookshelf keeps the authors a book has now first, in their own
    // spelling (#2884).
    [
      'is left out where the authors would come back in another order',
      {
        destination: 'authors',
        currentRaw: ['Ada Example', 'Bo Writer'],
        ownerControl: nowAuthors('Bo Writer'),
      },
      null,
    ],
    [
      'is left out where the authors would come back in other capitals',
      {
        destination: 'authors',
        currentRaw: ['ada example'],
        ownerControl: nowAuthors('Ada Example', 'Cy Writer'),
      },
      null,
    ],
    [
      'goes back to authors that would come back as they were',
      {
        destination: 'authors',
        currentRaw: ['Ada Example', 'Bo Writer'],
        ownerControl: nowAuthors('Ada Example'),
      },
      'before',
    ],
  ])('%s', (_, value, card) => {
    expect(keepCard(field({ writtenByCase: true, ...value }))).toBe(card)
  })

  it('offers no authors Audiobookshelf would store otherwise', () => {
    const written = field({
      destination: 'authors',
      writtenByCase: true,
      ownerControl: nowAuthors('Bo Writer'),
    })
    expect(authorsElseHow(written, ['Ada Example', 'Bo Writer'])).toBe(true)
    expect(authorsElseHow(written, ['Bo Writer', 'Ada Example'])).toBe(false)
    expect(authorsElseHow(written, ['bo writer'])).toBe(true)
    expect(authorsElseHow({ ...written, writtenByCase: false }, ['Ada Example', 'Bo Writer'])).toBe(
      false,
    )
  })

  it.each<[string, Partial<Field>, string | null]>([
    [
      'a title that had no value',
      { currentRaw: null },
      'The title was empty before your change, and it cannot be emptied.',
    ],
    [
      'a description with formatting',
      { destination: 'description', restoreUnavailable: true },
      formattedNoWayBackSentence,
    ],
    ['a title that had a value', {}, null],
    ['an empty title the case has not written', { currentRaw: null, writtenByCase: false }, null],
    ['a subtitle that had no value', { destination: 'subtitle', currentRaw: null }, null],
    [
      'a description with nothing to choose',
      { destination: 'description', restoreUnavailable: true, decisionActions: [] },
      null,
    ],
  ])('says why there is no way back for %s', (_, value, sentence) => {
    expect(noWayBackSentence(field({ writtenByCase: true, ...value }))).toBe(sentence)
  })
})

describe('what a recorded answer is called and its value', () => {
  const pin = { state: 'in_force' } as NonNullable<Field['pin']>
  it('leaves the pin out of a chosen label when the pin is hidden', () => {
    const chosen = field({ humanDecision: decided('accept', NEW), pin })
    expect(recordedAnswer(chosen, false).label).toBe('Chosen value')
    expect(recordedAnswer(chosen, true).label).toBe('Chosen value · Pinned')
  })

  it.each<[string, Partial<Field>, ReturnType<typeof recordedAnswer>]>([
    [
      'chosen',
      { humanDecision: decided('accept', NEW) },
      { label: 'Chosen value', value: 'New title' },
    ],
    [
      'kept',
      { humanDecision: decided('keep_current') },
      { label: 'Kept value', value: 'Old title' },
    ],
    [
      'entered',
      { humanDecision: decided('owner_entered', OTHER) },
      { label: 'Your value', value: 'Another title' },
    ],
    [
      'entered and pinned',
      { humanDecision: decided('owner_entered', OTHER), pin },
      { label: 'Your value · Pinned', value: 'Another title' },
    ],
    [
      'declined',
      { humanDecision: decided('reject') },
      { label: 'Current value', value: 'Old title' },
    ],
  ])('reads a value the owner %s', (_, value, answer) => {
    expect(recordedAnswer(field(value), true)).toEqual(answer)
  })

  const TEXT = { kind: 'text', value: 'Second text.' } as const
  const offered = description({
    currentFormatted: '<p><b>Current</b> text.</p>',
    proposedValues: [{ kind: 'text', value: 'First text.' }, TEXT],
    proposedFormatted: ['<p>First <i>text</i>.</p>', '<p>Second <i>text</i>.</p>'],
  })
  it.each<[string, Partial<Field>, string]>([
    ['a chosen one', { humanDecision: decided('accept', TEXT) }, '<p>Second <i>text</i>.</p>'],
    ['a kept one', { humanDecision: decided('keep_current') }, '<p><b>Current</b> text.</p>'],
    [
      'a chosen one no longer offered',
      { humanDecision: decided('accept', { kind: 'text', value: 'Earlier text.' }) },
      'Earlier text.',
    ],
    [
      'advised text the owner chose',
      { descriptionAdvice: advice('human', { formatted: '<p>Advised <i>text</i>.</p>' }) },
      '<p>Advised <i>text</i>.</p>',
    ],
    [
      'a proposed one chosen over Automatic’s advised text',
      {
        humanDecision: decided('accept', TEXT),
        descriptionAdvice: advice('automatic_policy', { formatted: '<p>Advised <i>text</i>.</p>' }),
      },
      '<p>Second <i>text</i>.</p>',
    ],
  ])('shows the copy written for a description, for %s', (_, value, shown) => {
    expect(recordedAnswer({ ...offered, ...value }, true).value).toBe(shown)
  })

  it.each<[string, Partial<Field>]>([
    [
      'Adviser’s description chosen',
      { destination: 'description', descriptionAdvice: advice('human') },
    ],
    ['Change declined', { humanDecision: decided('reject') }],
    ['Current value kept', { humanDecision: decided('keep_current') }],
    ['Proposed value chosen', { humanDecision: decided('accept', NEW) }],
    ['Decided', { humanDecision: decided('owner_entered', OTHER) }],
  ])('lists %s once the review is complete', (outcome, value) => {
    expect(completionOutcome(field(value))).toBe(outcome)
  })
})

describe('how a cover is named', () => {
  const cover = (
    reference: string,
    sourceKinds: Candidates[number]['sourceKinds'],
    width = 600,
    incumbent = false,
  ) =>
    ({
      reference,
      artifactId: `artifact-${reference}`,
      incumbent,
      sourceKinds,
      width,
      height: 900,
    }) as Candidates[number]
  const current = cover('current', ['abs'], 600, true)

  it('is by its source, then its size, then its place, so each name is its own', () => {
    expect([
      ...coverNames([
        current,
        cover('a', ['epub']),
        cover('b', ['hardcover'], 600),
        cover('c', ['hardcover'], 800),
        cover('d', ['open_library']),
        cover('e', ['open_library']),
      ]).values(),
    ]).toEqual([
      'EPUB file cover',
      'Hardcover cover, 600 × 900 px',
      'Hardcover cover, 800 × 900 px',
      'Open Library cover, 600 × 900 px (4)',
      'Open Library cover, 600 × 900 px (5)',
    ])
  })

  it.each([
    ['Current cover', null],
    ['Current cover', 'artifact-current'],
    ['EPUB file cover', 'artifact-a'],
    ['Selected cover', 'artifact-gone'],
  ])('is %s for a recorded choice of %s', (name, artifact) => {
    expect(
      decisionValue(
        field({
          destination: 'cover',
          humanDecision: artifact ? decided('accept', { kind: 'cover', value: artifact }) : null,
          coverConsideration: {
            candidates: [current, cover('a', ['epub'])],
          } as unknown as NonNullable<Field['coverConsideration']>,
        }),
      ),
    ).toBe(name)
  })
})

it.each([
  ['description', 'x'.repeat(281), true],
  ['description', 'x'.repeat(280), false],
  ['description', '<p>A <b>short</b> line.</p>', true],
  ['title', 'x'.repeat(281), false],
])('reads a %s as body text only when it is a long or formatted description (%#)', (...row) => {
  const [destination, value, long] = row
  expect(isLongDescription(destination, value)).toBe(long)
})
