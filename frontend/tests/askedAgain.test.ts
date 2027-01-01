import { describe, expect, it } from 'vitest'

import type { AskedAgainView, CaseDetailView } from '../src/api/http'
import { formatDate, formatWhen } from '../src/dates'
import { fieldDecisionMode } from '../src/fieldDecisionMode'
import {
  askedAgainExplanation,
  askedAgainNextAction,
  askedAgainSentence,
  keptFromSentence,
} from '../src/fieldReasons'
import { detail } from './fixtures'

// The sentences of #2039 (contract 3.1 and U2), with the formatter's locale
// and zone fixed as the date tests fix them.
const zone = { locale: 'en-GB', timeZone: 'UTC' } as const
const now = new Date('2026-11-26T12:00:00Z')
const day = Date.parse('2026-11-03T09:30:00Z') / 1000
const lastYear = Date.parse('2025-11-04T09:30:00Z') / 1000

const asked = (
  reason: AskedAgainView['reason'],
  outcome: AskedAgainView['earlier']['outcome'] = 'accept',
  value: AskedAgainView['earlier']['value'] = { kind: 'text', value: 'Example Title' },
  occurredAt = day,
): AskedAgainView => ({ reason, earlier: { outcome, value, occurred_at: occurredAt } })
const say = (value: AskedAgainView) => askedAgainSentence(value, now, zone)

describe('formatDate (#2039)', () => {
  it('names the weekday, day and month, and the year only in another year', () => {
    expect(formatDate(day, now, zone)).toBe('Tue 3 Nov')
    expect(formatDate(lastYear, now, zone)).toBe('Tue, 4 Nov 2025')
  })

  it('is the day formatWhen shows beside a clock time', () => {
    expect(formatWhen(day, now, zone)).toBe(`${formatDate(day, now, zone)}, 9:30`)
    expect(formatWhen(lastYear, now, zone)).toBe('Tue, 4 Nov 2025, 9:30')
  })
})

describe('askedAgainSentence (#2039)', () => {
  it.each([
    ['question_changed', 'The choices changed since you chose “Example Title” on Tue 3 Nov.'],
    [
      'target_changed',
      'Audiobookshelf shows a different value from when you chose “Example Title” on Tue 3 Nov.',
    ],
    [
      'withdrawn',
      'You withdrew your later choice. Before it, you chose “Example Title” on Tue 3 Nov.',
    ],
    [
      'resume_failed',
      'Resume automatic handling did not finish. You chose “Example Title” on Tue 3 Nov.',
    ],
    ['retired', 'Your choice of “Example Title” on Tue 3 Nov was not written before the upgrade.'],
    [
      'matching_changed',
      'Book matching changed what this field offers since you chose “Example Title” on Tue 3 Nov.',
    ],
    ['other', 'You chose “Example Title” on Tue 3 Nov. This field asks you again.'],
  ] as const)('says %s in its own sentence', (reason, sentence) => {
    expect(say(asked(reason))).toBe(sentence)
  })

  it.each([
    ['accept', 'chose'],
    ['owner_entered', 'entered'],
    ['keep_current', 'kept'],
  ] as const)('names a %s as "%s" in every reason', (outcome, verb) => {
    expect(say(asked('question_changed', outcome))).toBe(
      `The choices changed since you ${verb} “Example Title” on Tue 3 Nov.`,
    )
    expect(say(asked('target_changed', outcome))).toBe(
      `Audiobookshelf shows a different value from when you ${verb} “Example Title” on Tue 3 Nov.`,
    )
    expect(say(asked('withdrawn', outcome))).toBe(
      `You withdrew your later choice. Before it, you ${verb} “Example Title” on Tue 3 Nov.`,
    )
    expect(say(asked('resume_failed', outcome))).toBe(
      `Resume automatic handling did not finish. You ${verb} “Example Title” on Tue 3 Nov.`,
    )
    expect(say(asked('matching_changed', outcome))).toBe(
      `Book matching changed what this field offers since you ${verb} “Example Title” on Tue 3 Nov.`,
    )
    expect(say(asked('other', outcome))).toBe(
      `You ${verb} “Example Title” on Tue 3 Nov. This field asks you again.`,
    )
    // The retired sentence names the value, not the verb.
    expect(say(asked('retired', outcome))).toBe(
      'Your choice of “Example Title” on Tue 3 Nov was not written before the upgrade.',
    )
  })

  it('quotes nothing for a clear, as the owner controls do', () => {
    expect(say(asked('target_changed', 'owner_entered', { kind: 'empty', value: null }))).toBe(
      'Audiobookshelf shows a different value from when you entered nothing on Tue 3 Nov.',
    )
    expect(say(asked('other', 'keep_current', null))).toBe(
      'You kept nothing on Tue 3 Nov. This field asks you again.',
    )
  })

  it('names the proposed change for a decline, which has no value', () => {
    expect(say(asked('question_changed', 'reject', null))).toBe(
      'The choices changed since you declined the proposed change on Tue 3 Nov.',
    )
    expect(say(asked('target_changed', 'reject', null))).toBe(
      'Audiobookshelf shows a different value from when you declined the proposed change on Tue 3 Nov.',
    )
    expect(say(asked('withdrawn', 'reject', null))).toBe(
      'You withdrew your later choice. Before it, you declined the proposed change on Tue 3 Nov.',
    )
    expect(say(asked('resume_failed', 'reject', null))).toBe(
      'Resume automatic handling did not finish. You declined the proposed change on Tue 3 Nov.',
    )
    expect(say(asked('matching_changed', 'reject', null))).toBe(
      'Book matching changed what this field offers since you declined the proposed change on Tue 3 Nov.',
    )
    expect(say(asked('other', 'reject', null))).toBe(
      'You declined the proposed change on Tue 3 Nov. This field asks you again.',
    )
    // A retired decline has no value to name: the field keeps its server reason.
    expect(say(asked('retired', 'reject', null))).toBeUndefined()
  })

  it('shows the year only when the answer was given in another year', () => {
    expect(say(asked('other', 'accept', undefined, lastYear))).toBe(
      'You chose “Example Title” on Tue, 4 Nov 2025. This field asks you again.',
    )
  })

  it('bounds a long value and lists several as the page does', () => {
    const long = 'x'.repeat(200)
    expect(say(asked('other', 'owner_entered', { kind: 'text', value: long }))).toBe(
      `You entered “${'x'.repeat(157)}…” on Tue 3 Nov. This field asks you again.`,
    )
    expect(say(asked('other', 'accept', { kind: 'names', value: ['Ada', 'Grace'] }))).toBe(
      'You chose “Ada · Grace” on Tue 3 Nov. This field asks you again.',
    )
  })

  // A cover asked again after an upgrade (#2154) names no artifact id.
  it.each([
    ['question_changed', 'The cover choices changed since you chose one on Tue 3 Nov.'],
    ['target_changed', 'The cover in Audiobookshelf changed after you chose one on Tue 3 Nov.'],
    ['other', 'You chose a cover on Tue 3 Nov. This field asks you again.'],
  ] as const)('says a cover asked again by %s without its artifact id', (reason, sentence) => {
    const cover = { kind: 'cover', value: `cover_${'a'.repeat(64)}` } as const
    const said = say(asked(reason, 'accept', cover))
    expect(said).toBe(sentence)
    expect(said).not.toContain('cover_')
  })

  it('says nothing without a reason', () => {
    expect(askedAgainSentence(null)).toBeUndefined()
    expect(askedAgainSentence(undefined)).toBeUndefined()
  })
})

describe('keptFromSentence (#2039)', () => {
  it('names the day of the choice a carried answer kept', () => {
    expect(keptFromSentence(day, 'title', false, now, zone)).toBe(
      'Kept from your choice on Tue 3 Nov, because the same choices were offered.',
    )
    expect(keptFromSentence(lastYear, 'title', false, now, zone)).toBe(
      'Kept from your choice on Tue, 4 Nov 2025, because the same choices were offered.',
    )
  })

  it('gives no reason where the review offered no choices (#3013)', () => {
    expect(keptFromSentence(day, 'title', true, now, zone)).toBe(
      'Kept from your choice on Tue 3 Nov.',
    )
  })

  it('says a carried cover kept the same picture (#2154)', () => {
    expect(keptFromSentence(day, 'cover', false, now, zone)).toBe(
      'Kept from your choice on Tue 3 Nov, because the same cover was offered again.',
    )
  })
})

describe('a cover asked again after an upgrade (#2154)', () => {
  type Field = CaseDetailView['fields'][number]
  const base = detail.fields[0]
  if (!base) throw new Error('fixture requires a field')
  const cover: Field = {
    ...base,
    destination: 'cover',
    currentCoverSelectionId: `cover_selection_${'b'.repeat(64)}`,
    humanDecision: null,
    automaticDecision: null,
    editable: true,
    decisionActions: ['accept', 'keep_current'],
  }

  it('reads a kept pointer as the choice it records', () => {
    expect(fieldDecisionMode(cover).recorded).toBe(true)
  })

  it('records nothing while the cover is asked again, so its choices stay', () => {
    const askedCover = { ...cover, askedAgain: asked('question_changed') }
    expect(fieldDecisionMode(askedCover).recorded).toBe(false)
  })
})

describe('returning question explanation (#3072)', () => {
  it.each([
    ['question_changed', 'The choices offered for this field changed.'],
    ['target_changed', 'Audiobookshelf shows a different value from when you answered.'],
    ['matching_changed', 'Book matching changed what this field offers.'],
    ['withdrawn', 'You withdrew your later choice.'],
    ['resume_failed', 'Resume automatic handling did not finish.'],
    ['retired', 'Your earlier choice was not written before the upgrade.'],
    ['other', 'The record does not say why this field is being asked again.'],
  ] as const)('separates the retained answer from %s', (reason, cause) => {
    expect(askedAgainExplanation(asked(reason), now, zone)).toEqual({
      earlier: 'You chose “Example Title” on Tue 3 Nov.',
      now: cause,
    })
  })

  it('keeps cover and retired-decline evidence honest', () => {
    const explanation = askedAgainExplanation(
      asked('target_changed', 'accept', { kind: 'cover', value: `cover_${'a'.repeat(64)}` }),
      now,
      zone,
    )
    expect(explanation).toEqual({
      earlier: 'You chose a cover on Tue 3 Nov.',
      now: 'The cover in Audiobookshelf changed after you chose one.',
    })
    expect(askedAgainExplanation(asked('retired', 'reject', null), now, zone)).toEqual({
      earlier: 'You declined the proposed change on Tue 3 Nov.',
      now: 'This field is being asked again after the upgrade.',
    })
  })

  it('bounds long values without adding a clock time', () => {
    const result = askedAgainExplanation(
      asked('other', 'owner_entered', { kind: 'text', value: 'x'.repeat(200) }),
      now,
      zone,
    )
    expect(result.earlier).toBe(`You entered “${'x'.repeat(157)}…” on Tue 3 Nov.`)
  })
})

describe('returning question next action', () => {
  it.each([
    ['title', 'Keep the current title or choose another one.'],
    ['isbn', 'Keep the current ISBN or choose another one.'],
    ['authors', 'Keep the current author list or choose another one.'],
    ['series', 'Keep the current series list or choose another one.'],
    ['explicit', 'Keep the current explicit-content setting or choose another one.'],
  ] as const)('names the available %s choices', (field, expected) => {
    expect(askedAgainNextAction(field, true, true, false)).toBe(expected)
  })
  it('offers only actions the controls support', () => {
    expect(askedAgainNextAction('title', false, true, false)).toBe(
      'Choose an available title below.',
    )
    expect(askedAgainNextAction('title', true, false, true)).toBe(
      'Keep the current title or enter your own value.',
    )
    expect(askedAgainNextAction('title', true, false, false)).toBe(
      'Keep the current title using the choice below.',
    )
    expect(askedAgainNextAction('title', false, false, true)).toBe('Enter your own title below.')
    expect(askedAgainNextAction('title', false, false, false)).toBe(
      'There are no choices to record right now.',
    )
  })
})
