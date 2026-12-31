import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ComponentProps, ReactNode } from 'react'
import { DraftContext, useDraftStore } from '../src/sessionDraft'
import { describe, expect, it, vi } from 'vitest'

import { TARGET_DESTINATIONS } from '../src/api/http'
import type { CaseDetailView } from '../src/api/http'
import { fields as policyCatalogue, governingField, policyChapterOf } from '../src/policyFields'
import { ContextualFields } from '../src/routes/ContextualFields'
import { detail } from './fixtures'

// The pin in the No change panel (#1346): a field with nothing to decide is
// pinned from its row and stays in it.
type Field = CaseDetailView['fields'][number]
type Props = ComponentProps<typeof ContextualFields>
const title = detail.fields[0]
if (!title) throw new Error('workspace fixture requires a title field')
const row = (
  destination: Field['destination'],
  value: string,
  over: Partial<Field> = {},
): Field => ({
  ...title,
  classification: 'unsupported',
  classificationCause: 'nothing_to_decide',
  classificationReason: 'Nothing to decide for this field.',
  destination,
  currentValue: value,
  currentRaw: value,
  decisionActions: [],
  editable: false,
  inventoryRole: 'contextual',
  needsAttention: false,
  navigationRole: 'inspect',
  proposalId: `proposal-${destination}`,
  proposedValues: [],
  ownerControl: null,
  pin: null,
  pinControl: { pin: 'available', unpin: false },
  ...over,
})
const pinned = (field: Field, empty = false): Field => ({
  ...field,
  classification: 'human_recorded',
  classificationCause: 'pinned',
  classificationReason:
    'You pinned this value. Mechanical Librarian will not ask about it or change it unless it changes in Audiobookshelf.',
  pin: {
    state: 'in_force',
    value: empty
      ? { destination: field.destination, state: 'missing', value: null, formatted: null }
      : ({
          destination: field.destination,
          state: 'value',
          value: field.currentValue,
          formatted: null,
        } as never),
  },
  pinControl: { pin: 'available', unpin: true },
})
const publisher = row('publisher', 'Example House')
const language = row('language', 'English')
const quiet: Props['controller'] = {
  recording: false,
  checking: false,
  reloadRequired: false,
  statusFor: () => '',
  alertFor: () => false,
  messageFor: () => undefined,
}
function DraftShell({ children }: { children: ReactNode }) {
  const { store } = useDraftStore()
  return <DraftContext.Provider value={store}>{children}</DraftContext.Provider>
}
const show = (fields: Field[], over: Partial<Props> = {}) => {
  const choose = vi.fn<Props['choose']>()
  const props = { fields, controller: quiet, choose, notice: null, ...over }
  const view = render(<ContextualFields {...props} />, { wrapper: DraftShell })
  const details = view.container.querySelector('details')
  if (!details) throw new Error('the panel is missing')
  return {
    choose,
    details,
    again: (next: Partial<Props>) => view.rerender(<ContextualFields {...props} {...next} />),
    remount: (next: Partial<Props>) =>
      view.rerender(<ContextualFields key="successor" {...props} {...next} />),
  }
}
const rowOf = (name: string) => {
  const found = screen
    .getByText(name, { selector: 'strong > span' })
    .closest('.automatic-resolution-row')
  if (!(found instanceof HTMLElement)) throw new Error(`no row for ${name}`)
  return found
}
const openPanel = async (details: HTMLElement) => {
  const summary = details.querySelector('summary')
  if (!summary) throw new Error('the panel has no summary')
  await userEvent.click(summary)
}

describe('the pin on a field with nothing to decide', () => {
  it('stays closed as before and opens to an outline pin on each unchanged row', async () => {
    const { details } = show([publisher, language])
    expect(details).not.toHaveAttribute('open')
    expect(details.querySelector('summary')).toHaveTextContent(
      /^No change: Publisher, LanguageShow why$/u,
    )
    await openPanel(details)
    expect(details).toHaveAttribute('open')
    // Open, the control says what a press now does; closed, it offers the reasons again.
    expect(details.querySelector('summary')).toHaveTextContent(
      /^No change: Publisher, LanguageHide$/u,
    )
    await openPanel(details)
    expect(details).not.toHaveAttribute('open')
    expect(details.querySelector('summary')).toHaveTextContent(
      /^No change: Publisher, LanguageShow why$/u,
    )
    await openPanel(details)
    for (const [name, value] of [
      ['Publisher', 'Example House'],
      ['Language', 'English'],
    ] as const) {
      const pin = within(rowOf(name)).getByRole('button', { name: 'Pin this value' })
      expect(pin).toHaveAccessibleDescription(`${name} ${value}`)
      expect(pin).not.toHaveClass('is-on')
      expect(pin).not.toHaveAttribute('aria-pressed')
      expect(pin.closest('.context-row-head')).not.toBeNull()
      expect(rowOf(name)).toHaveTextContent('No source offered a different value.')
      expect(rowOf(name)).not.toHaveTextContent('Pinned')
      expect(within(rowOf(name)).getByRole('status')).toBeEmptyDOMElement()
      expect(within(rowOf(name)).queryByRole('alert')).toBeNull()
    }
  })

  it('shows a contextual description as one line of visible text', async () => {
    const { details } = show([row('description', '<p>One <b>bold</b></p><p>Two</p>')])
    await openPanel(details)
    const pin = within(rowOf('Description')).getByRole('button', { name: 'Pin this value' })
    expect(pin).toHaveAccessibleDescription('Description One bold Two')
    expect(rowOf('Description').querySelector('small strong, small p')).toBeNull()
    expect(rowOf('Description')).not.toHaveTextContent('<b>')
  })

  it('shows no pin on a cover, a row the server offers none, a change waiting, or a held row', () => {
    show([
      row('cover', 'Cover on file', { pinControl: null }),
      row('publisher', 'Example House', { pinControl: null }),
      row('language', 'English', { pinControl: { pin: 'change_waiting', unpin: false } }),
      // The server may offer one; a Waiting or Unavailable row keeps its own word.
      row('subtitle', 'A Novel', { classificationCause: 'external_field_failure' }),
      row('asin', 'B000000000', { classificationCause: 'unsupported' }),
      // A changed pin on a suspended field waits in its row with no pin.
      row('isbn', '9780000000002', {
        classificationCause: 'external_field_failure',
        pin: {
          state: 'changed',
          value: { destination: 'isbn', state: 'missing', value: null, formatted: null },
        },
        pinControl: { pin: 'available', unpin: true },
      }),
    ])
    expect(screen.queryByRole('button', { hidden: true })).toBeNull()
    expect(screen.queryByRole('status', { hidden: true })).toBeNull()
    expect(rowOf('Language')).not.toHaveTextContent('A change to this field')
    expect(rowOf('Subtitle')).toHaveTextContent('Waiting')
    expect(rowOf('ISBN')).toHaveTextContent('Waiting')
    expect(rowOf('ISBN')).not.toHaveTextContent('Pinned')
    expect(rowOf('ASIN')).toHaveTextContent('Unavailable')
  })

  it('sends one pin for a press and ignores a press while a command records', async () => {
    const { choose, details, again } = show([publisher, language])
    await openPanel(details)
    const pin = within(rowOf('Language')).getByRole('button', { name: 'Pin this value' })
    await userEvent.click(pin)
    expect(choose).toHaveBeenCalledTimes(1)
    expect(choose).toHaveBeenCalledWith(language, 'pin')
    again({ controller: { ...quiet, recording: true, statusFor: () => 'Pinning…' } })
    // Busy, not disabled: the pin keeps focus and takes no second press.
    expect(pin).toHaveAttribute('aria-disabled', 'true')
    expect(pin).toBeEnabled()
    expect(pin).toHaveFocus()
    await userEvent.click(pin)
    await userEvent.click(within(rowOf('Publisher')).getByRole('button'))
    expect(choose).toHaveBeenCalledTimes(1)
    // What the press is doing is announced in the pressed row alone, and adds no line to it.
    expect(within(rowOf('Language')).getByRole('status')).toHaveTextContent('Pinning…')
    expect(within(rowOf('Language')).getByRole('status')).toHaveClass('sr-only')
    again({ controller: { ...quiet, recording: true, statusFor: () => 'Unpinning…' } })
    expect(within(rowOf('Language')).getByRole('status')).toHaveTextContent('Unpinning…')
    expect(within(rowOf('Language')).getByRole('status')).toHaveClass('sr-only')
    expect(within(rowOf('Publisher')).getByRole('status')).toBeEmptyDOMElement()
    expect(within(rowOf('Publisher')).queryByRole('alert')).toBeNull()
  })

  it('keeps a pinned row in the panel, says Pinned and counts it', async () => {
    const { choose, details, again } = show([publisher, language])
    await openPanel(details)
    await userEvent.click(within(rowOf('Publisher')).getByRole('button'))
    again({
      fields: [pinned(publisher), language],
      controller: { ...quiet, statusFor: () => 'Pinned.' },
    })
    // The refreshed case leaves the panel open and the same button focused.
    expect(details).toHaveAttribute('open')
    const unpin = within(rowOf('Publisher')).getByRole('button', { name: 'Unpin' })
    expect(unpin).toHaveFocus()
    expect(unpin).toHaveClass('is-on')
    expect(rowOf('Publisher')).toHaveClass('is-unchanged')
    expect(within(rowOf('Publisher')).getByText('Pinned')).toHaveClass('status-pill', 'is-accent')
    expect(rowOf('Publisher')).toHaveTextContent('You pinned this value.')
    expect(rowOf('Publisher')).not.toHaveTextContent('Mechanical Librarian will not ask')
    expect(rowOf('Publisher')).not.toHaveTextContent('No source offered a different value.')
    expect(rowOf('Publisher')).not.toHaveTextContent('Unavailable')
    // The word is announced and not printed a second time under the row.
    const status = within(rowOf('Publisher')).getByRole('status')
    expect(status).toHaveTextContent('Pinned.')
    expect(status).toHaveClass('sr-only')
    expect(within(rowOf('Publisher')).getByRole('alert')).toBeEmptyDOMElement()
    expect(within(rowOf('Language')).getByRole('status')).toBeEmptyDOMElement()
    const summary = details.querySelector('summary')
    expect(summary).toHaveTextContent(/^No change: Publisher, Language · 1 pinnedHide$/u)
    // The dot and the count never part from the word at a line end.
    expect(summary?.textContent).toContain('Language ·\u00a01\u00a0pinned')
    again({ fields: [pinned(publisher), pinned(language, true)] })
    expect(summary).toHaveTextContent(/^No change: Publisher, Language · 2 pinnedHide$/u)
    expect(rowOf('Language')).toHaveTextContent('You pinned this field empty.')
    await userEvent.click(within(rowOf('Publisher')).getByRole('button', { name: 'Unpin' }))
    expect(choose).toHaveBeenLastCalledWith(pinned(publisher), 'unpin')
    again({ fields: [publisher, language], controller: { ...quiet, statusFor: () => 'Unpinned.' } })
    expect(summary).toHaveTextContent(/^No change: Publisher, LanguageHide$/u)
    expect(within(rowOf('Publisher')).getByRole('status')).toHaveTextContent('Unpinned.')
    expect(within(rowOf('Publisher')).getByRole('status')).toHaveClass('sr-only')
  })

  it('says a failed pin and a reload lock in the pressed row’s alert', async () => {
    const { details, again } = show([publisher, language])
    await openPanel(details)
    await userEvent.click(within(rowOf('Publisher')).getByRole('button'))
    const failure = 'The pin was not recorded. Press the pin again.'
    again({ controller: { ...quiet, statusFor: () => failure, alertFor: () => true } })
    expect(within(rowOf('Publisher')).getByRole('alert')).toHaveTextContent(failure)
    expect(within(rowOf('Publisher')).getByRole('alert')).not.toHaveClass('sr-only')
    expect(within(rowOf('Publisher')).getByRole('status')).toBeEmptyDOMElement()
    expect(rowOf('Language')).not.toHaveTextContent(failure)
    const lock = 'This work could not be reloaded after your choice.'
    again({
      controller: {
        ...quiet,
        reloadRequired: true,
        messageFor: (destination) => (destination === 'publisher' ? lock : undefined),
      },
    })
    expect(within(rowOf('Publisher')).getByRole('alert')).toHaveTextContent(lock)
    expect(within(rowOf('Publisher')).getByRole('button')).toHaveAttribute('aria-disabled', 'true')
  })

  it('opens on a notice for one of its rows and puts focus on that row’s pin, described by it', async () => {
    const text = 'Not recorded. The work changed. Review it again.'
    const { details, again } = show([publisher, language])
    expect(details).not.toHaveAttribute('open')
    // A notice for a field with a tab of its own is not the panel's.
    again({ notice: { destination: 'title', text } })
    expect(details).not.toHaveAttribute('open')
    again({ notice: { destination: 'language', text } })
    expect(details).toHaveAttribute('open')
    const status = within(rowOf('Language')).getByRole('status')
    expect(status).toHaveTextContent(text)
    expect(status).not.toHaveClass('sr-only')
    const pin = within(rowOf('Language')).getByRole('button', { name: 'Pin this value' })
    await waitFor(() => expect(pin).toHaveFocus())
    expect(pin).toHaveAccessibleDescription(`Language English ${text}`)
    expect(
      within(rowOf('Publisher')).getByRole('button', { name: 'Pin this value' }),
    ).toHaveAccessibleDescription('Publisher Example House')
    expect(within(rowOf('Publisher')).getByRole('status')).toBeEmptyDOMElement()
    // The owner can still close the panel.
    await act(() => openPanel(details))
    expect(details).not.toHaveAttribute('open')
  })

  it('puts focus on the notice itself in a row that has no pin', async () => {
    const text = 'Not recorded. The work changed. Review it again.'
    const { details } = show(
      [publisher, row('language', 'English', { classificationCause: 'external_field_failure' })],
      { notice: { destination: 'language', text } },
    )
    expect(details).toHaveAttribute('open')
    expect(within(rowOf('Language')).queryByRole('button')).toBeNull()
    const status = within(rowOf('Language')).getByRole('status')
    expect(status).toHaveTextContent(text)
    await waitFor(() => expect(status).toHaveFocus())
  })
})

describe('a field set to Ignore', () => {
  it('says its setting leaves it as it is and links Policy, whatever its sources offer', async () => {
    // A router with only the route the link names.
    const root = createRootRoute({ component: () => <Outlet /> })
    const fields = [
      { ...editablePublisher, destination: 'subtitle' as const, notices: ['policy_ignored'] },
      row('authors', 'Current Writer', { notices: ['policy_ignored'] }),
      row('genres', 'Drama', { notices: ['policy_ignored'] }),
      publisher,
    ]
    const router = createRouter({
      routeTree: root.addChildren([
        createRoute({
          getParentRoute: () => root,
          path: '/library',
          component: () => (
            <ContextualFields fields={fields} controller={quiet} choose={vi.fn()} notice={null} />
          ),
        }),
        createRoute({
          getParentRoute: () => root,
          path: '/policy',
          component: () => <h1>Policy</h1>,
        }),
      ]),
      history: createMemoryHistory({ initialEntries: ['/library'] }),
    })
    render(<RouterProvider router={router} />)
    const details = await waitFor(() => {
      const found = document.querySelector('details')
      if (!found) throw new Error('the panel is missing')
      return found
    })
    await openPanel(details)
    expect(
      within(rowOf('Subtitle')).queryByRole('button', { name: 'Edit Subtitle' }),
    ).not.toBeInTheDocument()
    expect(rowOf('Authors')).toHaveTextContent('Current WriterSet to Ignore in Policy.')
    expect(rowOf('Authors')).not.toHaveTextContent('No source offered a different value.')
    expect(rowOf('Publisher')).toHaveTextContent('No source offered a different value.')
    const link = within(rowOf('Authors')).getByRole('link', { name: 'Policy' })
    expect(link).toHaveAttribute('href', '/policy?section=identity')
    // Each links the chapter that holds its own setting.
    expect(within(rowOf('Genres')).getByRole('link', { name: 'Policy' })).toHaveAttribute(
      'href',
      '/policy?section=curation',
    )
    await userEvent.click(link)
    expect(await screen.findByRole('heading', { name: 'Policy' })).toBeInTheDocument()
  })

  it('links the Policy chapter that holds each field', () => {
    for (const destination of TARGET_DESTINATIONS)
      expect(policyCatalogue.map((field) => field.key)).toContain(governingField[destination])
    expect(policyChapterOf('authors')).toBe('identity')
    expect(policyChapterOf('genres')).toBe('curation')
    expect(policyChapterOf('publisher')).toBe('publication')
    expect(policyChapterOf('explicit')).toBe('unsupported')
  })
})

// #1527: the editor uses the existing command, without selecting a ribbon field.
const editablePublisher = row('publisher', 'Example House', {
  ownerControl: {
    entry: { maxCharacters: 512, suggestions: [] },
    subset: null,
    names: null,
    series: null,
    current: 'Example House',
    clear: true,
    withdraw: null,
  },
})

const controlForPublisher = editablePublisher.ownerControl
if (!controlForPublisher) throw new Error('publisher requires an owner control')

describe('the focused contextual editor', () => {
  it('opens only after disclosure, preserves a closed draft, records once and restores focus', async () => {
    const view = show([editablePublisher])
    expect(view.details).not.toHaveAttribute('open')
    await openPanel(view.details)
    const edit = screen.getByRole('button', { name: 'Edit Publisher' })
    await userEvent.click(edit)
    const input = screen.getByRole('textbox', { name: 'Your value for Publisher' })
    expect(input).toHaveValue('Example House')
    await userEvent.clear(input)
    await userEvent.type(input, 'New House')
    await userEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(edit).toHaveFocus()
    await userEvent.click(edit)
    expect(screen.getByRole('dialog', { name: 'Edit Publisher' })).toBeVisible()
    expect(screen.getByRole('textbox')).toHaveValue('New House')
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.type(screen.getByRole('textbox'), 'New House')
    await userEvent.dblClick(screen.getByRole('button', { name: 'Record this value' }))
    expect(view.choose).toHaveBeenCalledExactlyOnceWith(editablePublisher, 'owner_entered', {
      kind: 'text',
      value: 'New House',
    })
  })

  it('drops a refused value’s message once the value changes', async () => {
    const view = show([editablePublisher])
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.click(screen.getByRole('button', { name: 'Record this value' }))
    expect(screen.getByText('That is already the current value.')).toBeVisible()
    await userEvent.type(screen.getByRole('textbox'), ' Two')
    expect(screen.queryByText('That is already the current value.')).toBeNull()
  })

  it('compares original, current and draft and requires explicit review after a change', async () => {
    const view = show([editablePublisher])
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.type(screen.getByRole('textbox'), 'My House')
    const refreshed = {
      ...editablePublisher,
      targetFingerprint: 'new-target',
      currentRaw: 'Other House',
      ownerControl: { ...controlForPublisher, current: 'Other House' },
    }
    view.again({ fields: [refreshed] })
    expect(
      within(screen.getByRole('dialog')).getByText('Example House', { selector: 'bdi' }),
    ).toBeVisible()
    expect(screen.getByText('Other House', { selector: 'bdi' })).toBeVisible()
    expect(screen.getByRole('textbox')).toHaveValue('My House')
    expect(screen.getByRole('button', { name: 'Record this value' })).toBeDisabled()
    expect(view.choose).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'I reviewed the current value' }))
    // The pressed button is gone, so the draft holds focus inside the dialog.
    expect(screen.getByRole('textbox')).toHaveFocus()
    expect(view.choose).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Record this value' }))
    expect(view.choose).toHaveBeenCalledExactlyOnceWith(refreshed, 'owner_entered', {
      kind: 'text',
      value: 'My House',
    })
  })

  it('keeps the reviewed value as the base when the draft comes back to it', async () => {
    const view = show([editablePublisher])
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.type(screen.getByRole('textbox'), ' Two')
    view.again({
      fields: [
        {
          ...editablePublisher,
          targetFingerprint: 'new-target',
          ownerControl: { ...controlForPublisher, current: 'Other House' },
        },
      ],
    })
    await userEvent.click(screen.getByRole('button', { name: 'I reviewed the current value' }))
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.type(screen.getByRole('textbox'), 'Other House')
    expect(screen.getByRole('textbox')).toHaveValue('Other House')
    expect(screen.queryByRole('button', { name: 'I reviewed the current value' })).toBeNull()
    expect(screen.queryByText(/Kept in this tab/u)).toBeNull()
  })

  it('tries again the choice of the field it edits', async () => {
    const retry = vi.fn()
    const view = show([editablePublisher], {
      controller: { ...quiet, canRetry: true, retry },
      entryProgress: () =>
        ({
          phase: 'failed',
          command: {
            outcome: 'owner_entered',
            selectedValue: { kind: 'text', value: 'New House' },
          },
        }) as never,
    })
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.type(screen.getByRole('textbox'), 'New House')
    await userEvent.click(screen.getByRole('button', { name: 'Try the same choice again' }))
    expect(retry).toHaveBeenCalledExactlyOnceWith('publisher')
  })

  it('clears through the existing empty envelope and discards explicitly', async () => {
    const view = show([editablePublisher])
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.click(screen.getByRole('button', { name: 'Clear publisher' }))
    expect(view.choose).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog', { name: 'Clear publisher?' })).toBeVisible()
    await userEvent.click(screen.getByRole('button', { name: 'Clear publisher' }))
    expect(view.choose).toHaveBeenCalledExactlyOnceWith(editablePublisher, 'owner_entered', {
      kind: 'empty',
      value: null,
    })
    await userEvent.click(screen.getByRole('button', { name: 'Keep editing' }))
    await userEvent.click(screen.getByRole('button', { name: 'Discard draft' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it.each([
    { name: 'pinned', value: pinned(editablePublisher) },
    {
      name: 'waiting',
      value: { ...editablePublisher, classificationCause: 'external_field_failure' as const },
    },
    { name: 'held', value: { ...editablePublisher, manualHold: true } },
    { name: 'unsupported', value: { ...editablePublisher, ownerControl: null } },
    {
      name: 'alternative',
      value: { ...editablePublisher, proposedValues: [{ kind: 'text', value: 'Other' }] },
    },
    { name: 'other destination', value: { ...editablePublisher, destination: 'title' as const } },
  ])('offers no Edit for $name', async ({ value }) => {
    const view = show([value])
    await openPanel(view.details)
    expect(screen.queryByRole('button', { name: /Edit/ })).not.toBeInTheDocument()
    expect(view.choose).not.toHaveBeenCalled()
  })
})

it('keeps a contextual draft across case replacement and reviews its new binding', async () => {
  const view = show([editablePublisher], { detail: { ...detail, fields: [editablePublisher] } })
  await openPanel(view.details)
  await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
  await userEvent.clear(screen.getByRole('textbox'))
  await userEvent.type(screen.getByRole('textbox'), 'My House')
  await userEvent.click(screen.getByRole('button', { name: 'Close' }))
  view.remount({ detail: { ...detail, id: 'successor-case', fields: [editablePublisher] } })
  await userEvent.click(screen.getByText('No change: Publisher'))
  await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
  expect(screen.getByRole('textbox')).toHaveValue('My House')
  expect(screen.getByRole('button', { name: 'Record this value' })).toBeDisabled()
  expect(view.choose).not.toHaveBeenCalled()
  await userEvent.click(screen.getByRole('button', { name: 'Discard draft' }))
  await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
  expect(screen.getByRole('textbox')).toHaveValue('Example House')
})

it('offers the guarded previous value as an editable draft only', async () => {
  const field = {
    ...editablePublisher,
    ownerControl: {
      ...controlForPublisher,
      entry: {
        maxCharacters: 512,
        suggestions: [{ rule: 'previous' as const, value: 'Earlier House' }],
      },
    },
  }
  const view = show([field])
  await openPanel(view.details)
  await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
  await userEvent.click(screen.getByRole('button', { name: 'Use previous value Earlier House' }))
  expect(screen.getByRole('textbox')).toHaveValue('Earlier House')
  expect(view.choose).not.toHaveBeenCalled()
})

it.each(['Close', 'Escape'])(
  'allows %s out of a reconciliation lock without losing the draft',
  async (exit) => {
    const view = show([editablePublisher])
    await openPanel(view.details)
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    await userEvent.clear(screen.getByRole('textbox'))
    await userEvent.type(screen.getByRole('textbox'), 'New House')
    view.again({
      controller: {
        ...quiet,
        reloadRequired: true,
        messageFor: () => 'Choose Reload this work before choosing again.',
      },
    })
    expect(screen.getByRole('button', { name: 'Record this value' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Close' })).toBeEnabled()
    if (exit === 'Escape') await userEvent.keyboard('{Escape}')
    else await userEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    view.again({ controller: quiet })
    await userEvent.click(screen.getByRole('button', { name: 'Edit Publisher' }))
    expect(screen.getByRole('textbox')).toHaveValue('New House')
    expect(view.choose).not.toHaveBeenCalled()
  },
)
