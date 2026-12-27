import { describe, expect, it } from 'vitest'

import { automaticChoiceSelected, humanChoiceSelected } from '../src/reviewAutomaticSelection'

describe('automaticChoiceSelected', () => {
  it('restores only the exact scalar or cover candidate', () => {
    expect(
      automaticChoiceSelected(
        { outcome: 'candidate', selected_value: { kind: 'text', value: 'Title' } },
        'accept',
        { kind: 'text', value: 'Title' },
      ),
    ).toBe(true)
    expect(
      automaticChoiceSelected(
        { outcome: 'candidate', selected_value: { kind: 'cover', value: 'cover-a' } },
        'accept',
        { kind: 'cover', value: 'cover-a' },
      ),
    ).toBe(true)
    expect(
      automaticChoiceSelected(
        { outcome: 'candidate', selected_value: { kind: 'text', value: 'Title' } },
        'accept',
        { kind: 'text', value: 'Other' },
      ),
    ).toBe(false)
  })

  it('restores only the complete selected Authors list', () => {
    const decision = {
      outcome: 'candidate',
      selected_value: { kind: 'list', value: ['Ada Example', 'Bea Example'] },
    }
    expect(
      automaticChoiceSelected(decision, 'accept', {
        kind: 'list',
        value: ['Ada Example', 'Bea Example'],
      }),
    ).toBe(true)
    expect(
      automaticChoiceSelected(decision, 'accept', {
        kind: 'list',
        value: ['Ada Example'],
      }),
    ).toBe(false)
    expect(
      automaticChoiceSelected(decision, 'accept', {
        kind: 'list',
        value: ['Bea Example', 'Ada Example'],
      }),
    ).toBe(false)
  })

  it('maps persisted ignore to the owner no-action choice', () => {
    expect(
      automaticChoiceSelected({ outcome: 'keep_current', selected_value: null }, 'keep_current'),
    ).toBe(true)
    expect(
      automaticChoiceSelected({ outcome: 'ignore', selected_value: null }, 'keep_current'),
    ).toBe(false)
    expect(
      automaticChoiceSelected({ outcome: 'ignore', selected_value: null }, 'accept', {
        kind: 'cover',
        value: 'cover-a',
      }),
    ).toBe(false)
    expect(automaticChoiceSelected({ outcome: 'ignore', selected_value: null }, 'reject')).toBe(
      true,
    )
  })
})

describe('humanChoiceSelected', () => {
  const title = { kind: 'text', value: 'Title' }
  it.each([
    ['the value the owner chose', { outcome: 'accept', selected_value: title }, 'accept', true],
    [
      'the current value the owner kept',
      { outcome: 'keep_current', selected_value: null },
      'keep_current',
      true,
    ],
    [
      'the current value where the owner declined the suggestion',
      { outcome: 'reject', selected_value: null },
      'keep_current',
      false,
    ],
  ] as const)('reads %s', (_name, decision, outcome, selected) => {
    expect(humanChoiceSelected(decision, outcome, outcome === 'accept' ? title : null)).toBe(
      selected,
    )
  })
})
