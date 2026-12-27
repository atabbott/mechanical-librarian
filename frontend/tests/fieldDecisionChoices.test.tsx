import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ComponentProps } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { ChoiceContextView } from '../src/api/http'
import { choiceRadios } from '../src/choiceGroup'
import { MetadataChoice } from '../src/routes/FieldDecisionChoices'

// A metadata choice card is a button named for its action, and that name
// replaces the card's content, so the card's other lines reach a screen reader
// as its description, as cover cards do (#1837). The value is in the name, so
// it is never described again.
type Props = ComponentProps<typeof MetadataChoice>
const context = (over: Partial<ChoiceContextView> = {}): ChoiceContextView => ({
  alternativeId: 'alternative-title-1',
  evidence: [],
  limitations: [],
  rationale: '',
  recommendation: 'no_recommendation',
  recommendationReason: '',
  selection: 'proposed',
  ...over,
})
const [first, second] = choiceRadios(['current', 'proposed'], () => ({
  checked: false,
  disabled: false,
}))
if (!first || !second) throw new Error('two radios are expected')
const card = (over: Partial<Props> = {}): Props => ({
  context: context(),
  current: false,
  disabled: false,
  expanded: false,
  label: '',
  longDescription: false,
  onChoose: () => undefined,
  radio: second.radio,
  recording: false,
  selected: false,
  toggle: () => undefined,
  value: 'New title',
  ...over,
})
// Every id the description names is on the page.
const expectIdsResolve = (radio: HTMLElement) => {
  for (const id of (radio.getAttribute('aria-describedby') ?? '').split(' ').filter(Boolean))
    expect(document.getElementById(id), id).not.toBeNull()
}

describe('a metadata choice card’s accessible description', () => {
  it('says Recommended, and the source and recommendation lines, but not the value again', () => {
    render(
      <div role="radiogroup" aria-label="Title">
        <MetadataChoice
          {...card({
            context: context({
              rationale: 'Hardcover matched this book.',
              recommendation: 'recommended',
              recommendationReason: 'Two sources agree on this title.',
            }),
          })}
        />
      </div>,
    )
    const radio = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expectIdsResolve(radio)
    expect(radio).toHaveAccessibleName('Choose proposed value: New title')
    expect(radio).toHaveAccessibleDescription(
      'Recommended Hardcover matched this book. Two sources agree on this title.',
    )
    expect(radio).toHaveTextContent(
      /^2RecommendedNew titleHardcover matched this book\.Two sources agree on this title\.$/u,
    )
  })

  it('says a title-and-author source line as the card shows it', () => {
    render(
      <MetadataChoice
        {...card({
          context: context({ matchBasis: 'title_and_author', rationale: 'Open Library' }),
        })}
      />,
    )
    const radio = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expect(radio).toHaveAccessibleDescription('Open Library · same title and author')
  })

  it('says Your choice on the card the owner chose, and nothing on a plain card', () => {
    render(
      <>
        <MetadataChoice
          {...card({
            context: context({ alternativeId: null, selection: 'current' }),
            current: true,
            radio: first.radio,
            value: 'Old title',
          })}
        />
        <MetadataChoice {...card({ selected: true })} />
      </>,
    )
    const plain = screen.getByRole('radio', { name: 'Choose current value: Old title' })
    expect(plain).not.toHaveAttribute('aria-describedby')
    expect(plain).toHaveAccessibleDescription('')
    const chosen = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expectIdsResolve(chosen)
    expect(chosen).toHaveAccessibleDescription('Your choice')
  })

  it('shows and says a note beside a current value that is not valid (#2429)', () => {
    render(
      <MetadataChoice
        {...card({
          context: context({ alternativeId: null, selection: 'current' }),
          current: true,
          note: 'Not a valid ISBN',
          radio: first.radio,
          value: '12345',
        })}
      />,
    )
    const radio = screen.getByRole('radio', { name: 'Choose current value: 12345' })
    expectIdsResolve(radio)
    expect(radio).toHaveAccessibleDescription('Not a valid ISBN')
    expect(radio).toHaveTextContent(/Not a valid ISBN/u)
  })

  it('says Chosen automatically and Pinned, and Pinned alone on a card no decision chose', () => {
    render(
      <>
        <MetadataChoice {...card({ automatic: true, pinned: true, selected: true })} />
        <MetadataChoice
          {...card({
            context: context({ alternativeId: 'alternative-title-2' }),
            pinned: true,
            radio: first.radio,
            value: 'Pinned title',
          })}
        />
      </>,
    )
    const automatic = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expectIdsResolve(automatic)
    expect(automatic).toHaveAccessibleDescription('Chosen automatically · Pinned')
    expect(
      screen.getByRole('radio', { name: 'Choose proposed value: Pinned title' }),
    ).toHaveAccessibleDescription('Pinned')
  })

  it('says a labelled card’s eyebrow with Recommended and its Recording… line', () => {
    render(
      <MetadataChoice
        {...card({
          context: context({
            recommendation: 'recommended',
            recommendationReason: 'Two sources agree on this title.',
          }),
          label: 'Proposed',
          recording: true,
          selected: true,
        })}
      />,
    )
    const radio = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expectIdsResolve(radio)
    expect(radio).toHaveAccessibleDescription('Proposed · Recommended Your choice Recording…')
  })

  it('drops Recommended from the eyebrow of the card Automatic chose, keeping its label', () => {
    render(
      <MetadataChoice
        {...card({
          automatic: true,
          context: context({
            recommendation: 'recommended',
            recommendationReason: 'Your settings choose this value.',
          }),
          label: 'Proposed',
          selected: true,
        })}
      />,
    )
    const radio = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    expectIdsResolve(radio)
    expect(radio).toHaveAccessibleDescription(
      'Proposed Chosen automatically Your settings choose this value.',
    )
  })

  it('leaves the long description’s Choose line out, as the name already says it', () => {
    const description =
      'A complete description with enough plain text to read as a long description on its card.'
    render(
      <MetadataChoice
        {...card({
          context: context({
            rationale: 'Hardcover matched this book.',
            recommendation: 'recommended',
            recommendationReason: 'The fullest description a source gave.',
          }),
          longDescription: true,
          value: description,
        })}
      />,
    )
    const radio = screen.getByRole('radio', { name: 'Choose proposed description' })
    expectIdsResolve(radio)
    expect(radio).toHaveAccessibleDescription(
      'Recommended Hardcover matched this book. The fullest description a source gave.',
    )
    expect(radio).not.toHaveAccessibleDescription(/Choose/u)
    expect(radio).not.toHaveAccessibleDescription(/complete description/u)
  })
})

// Hover anywhere on the card previews its choice, so all of it chooses, except
// its other controls and the evidence it opened (#2217).
describe('a click on a metadata choice card', () => {
  const description = 'A full description of the book. '.repeat(20).trim()
  const open = (over: Partial<Props> = {}) => {
    const onChoose = vi.fn()
    const toggle = vi.fn()
    const onPress = vi.fn()
    render(
      <MetadataChoice
        {...card({
          context: context({
            evidence: [
              {
                language: null,
                observation: 'Description: What the source says.',
                role: 'external_corroboration',
                source: 'Hardcover',
              },
            ],
          }),
          evidenceName: 'Evidence for proposed description 1',
          expanded: true,
          longDescription: true,
          onChoose,
          pin: { on: false, busy: false, onPress },
          toggle,
          value: description,
          ...over,
        })}
      />,
    )
    const radio = screen.getByRole('radio')
    const article = radio.closest('article')
    if (!article) throw new Error('the choice is expected in its card')
    const part = (selector: string) => {
      const found = article.querySelector(selector)
      if (!found) throw new Error(`${selector} is expected in the card`)
      return found
    }
    return { article, onChoose, onPress, part, radio, toggle }
  }
  afterEach(() => getSelection()?.removeAllRanges())

  it.each<[string, Partial<Props>]>([
    ['proposed', {}],
    ['current', { current: true }],
    ['advised', { label: 'Description adviser' }],
    ['before-your-change', { beforeChange: true, current: true }],
    ['formatted', { formatted: `<p>${description}</p>` }],
  ])('chooses a long %s description from its text', async (_, over) => {
    const { onChoose, part, radio } = open(over)
    await userEvent.click(part('.description-value p'))
    expect(onChoose).toHaveBeenCalledTimes(1)
    // As a press on the choice itself leaves it.
    expect(radio).toHaveFocus()
  })

  it.each(['.description-choice-content', '.choice-foot'])(
    'chooses from the empty space in %s, once',
    async (selector) => {
      const { onChoose, part } = open()
      await userEvent.click(part(selector))
      expect(onChoose).toHaveBeenCalledTimes(1)
    },
  )

  it('chooses once from the choice itself', async () => {
    const { onChoose, radio } = open()
    await userEvent.click(radio)
    expect(onChoose).toHaveBeenCalledTimes(1)
  })

  it('chooses nothing from the second click of a double-click', async () => {
    const { onChoose, part, radio } = open()
    await userEvent.dblClick(part('.description-value p'))
    expect(onChoose).toHaveBeenCalledTimes(1)
    await userEvent.dblClick(radio)
    expect(onChoose).toHaveBeenCalledTimes(2)
  })

  it('leaves every other control and the open evidence to their own job', async () => {
    const { onChoose, onPress, part, toggle } = open()
    await userEvent.click(screen.getByRole('button', { name: 'Read full description' }))
    await userEvent.click(screen.getByRole('button', { name: 'Show less description' }))
    await userEvent.click(
      // Open, the control reads "Hide evidence" and is named for it (WCAG 2.5.3).
      screen.getByRole('button', { name: 'Hide evidence for proposed description 1' }),
    )
    expect(toggle).toHaveBeenCalledTimes(1)
    await userEvent.click(screen.getByRole('button', { name: 'Pin this value' }))
    expect(onPress).toHaveBeenCalledTimes(1)
    await userEvent.click(part('.choice-evidence li p'))
    expect(onChoose).not.toHaveBeenCalled()
  })

  it('quotes the words in the file under the value they gave, and nothing where there are none', () => {
    const row = { language: null, role: 'local_presence', source: 'Local library record' } as const
    const { part } = open({
      context: context({
        evidence: [
          {
            ...row,
            observation: 'ISBN: 0306406152',
            passage: { basis: 'opening_matter', text: 'ISBN 0306406152 (ebook)' },
          },
          { ...row, observation: 'ASIN: B0XXXXXXXX', passage: null },
        ],
      }),
    })
    const lines = Array.from(part('.choice-evidence').querySelectorAll('li'), (item) =>
      Array.from(item.querySelectorAll('p'), (line) => line.textContent),
    )
    expect(lines).toEqual([
      ['ISBN: 0306406152', 'Opening pages: “ISBN 0306406152 (ebook)”'],
      ['ASIN: B0XXXXXXXX'],
    ])
  })

  it.each(['begun', 'let go'])(
    'does not choose when a press dragged across the card is %s on another control',
    async (end) => {
      const { article, onChoose, part } = open()
      const pin = screen.getByRole('button', { name: 'Pin this value' })
      const foot = part('.choice-foot')
      const user = userEvent.setup()
      await user.pointer({ keys: '[MouseLeft>]', target: end === 'begun' ? pin : foot })
      await user.pointer({ keys: '[/MouseLeft]', target: end === 'begun' ? foot : pin })
      // A browser sends the click to what the press and the release share.
      article.click()
      expect(onChoose).not.toHaveBeenCalled()
    },
  )

  it('does not choose while text is selected by dragging', async () => {
    const { onChoose, part } = open()
    const text = part('.description-value p')
    await userEvent.pointer([
      { keys: '[MouseLeft>]', target: text, offset: 2, coords: { clientX: 10, clientY: 10 } },
      { target: text, offset: 12, coords: { clientX: 90, clientY: 10 } },
      { keys: '[/MouseLeft]', target: text, coords: { clientX: 90, clientY: 10 } },
    ])
    expect(getSelection()?.toString()).toBe('full descr')
    expect(onChoose).not.toHaveBeenCalled()
    await userEvent.click(text)
    expect(onChoose).toHaveBeenCalledTimes(1)
  })

  it('still chooses when an unsteady click selects a letter', async () => {
    const { onChoose, part } = open()
    const target = part('.description-value p')
    const user = userEvent.setup()
    await user.pointer([
      { keys: '[MouseLeft>]', target, offset: 2, coords: { clientX: 10, clientY: 10 } },
      { target, offset: 3, coords: { clientX: 13, clientY: 10 } },
    ])
    expect(getSelection()?.toString()).toBe('f')
    await user.pointer({ keys: '[/MouseLeft]', target, coords: { clientX: 13, clientY: 10 } })
    expect(onChoose).toHaveBeenCalledTimes(1)
  })

  it.each<[string, Partial<Props>]>([
    ['an unavailable', { disabled: true }],
    ['a pinned', { pinned: true }],
  ])('records nothing from %s card, nor shows it can', async (_, over) => {
    const { article, onChoose, part } = open(over)
    await userEvent.click(part('.description-value p'))
    await userEvent.click(part('.choice-foot'))
    expect(onChoose).not.toHaveBeenCalled()
    expect(article).not.toHaveClass('is-choosable')
  })

  it('keeps one radio and no control inside another', () => {
    const { article, radio } = open()
    expect(article).toHaveClass('is-choosable')
    expect(article).not.toHaveAttribute('role')
    expect(article).not.toHaveAttribute('tabindex')
    expect(screen.getAllByRole('radio')).toEqual([radio])
    expect(article.querySelector('button button, button a, a button')).toBeNull()
  })
})
