import { waitFor, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import { ApiError, displayValue } from '../src/api/http'
import type {
  CaseDetailView,
  DecisionCommand,
  OwnerControlView,
  ReviewHttp,
  TargetDestination,
} from '../src/api/http'
import { destinationLabel } from '../src/labels'
import {
  createHttp,
  detail,
  library,
  recordedAcknowledgement,
  renderRoute,
  loadRouteModules,
} from './fixtures'

beforeAll(loadRouteModules)

// Entering a book's series, each a name and an optional number (#2110).
type Field = CaseDetailView['fields'][number]
const base = detail.fields[0]
if (!base) throw new Error('workspace fixture requires a title field')
const control = (value: Partial<OwnerControlView>): OwnerControlView => ({
  entry: null,
  subset: null,
  names: null,
  series: null,
  clear: false,
  current: null,
  withdraw: null,
  ...value,
})
interface Series {
  name: string
  sequence: string | null
}
const one = (name: string, sequence: string | null = null): Series => ({ name, sequence })
const seriesControl = (
  current: readonly Series[] | null,
  value: Partial<NonNullable<OwnerControlView['series']>> = {},
) =>
  control({
    series: {
      maxItems: 16,
      maxCharacters: 512,
      maxNumberBytes: 128,
      offered: [],
      previous: null,
      pinned: null,
      ...value,
    },
    current,
  })
const field = (
  destination: TargetDestination,
  currentRaw: unknown,
  ownerControl: OwnerControlView,
  rest: Partial<Field> = {},
): Field => ({
  ...base,
  destination,
  classification: 'unsupported',
  classificationCause: 'nothing_to_decide',
  classificationReason: 'No source offered a different value. You can enter your own.',
  decisionActions: [],
  editable: false,
  needsAttention: false,
  navigationRole: 'inspect',
  currentValue: displayValue(currentRaw),
  currentRaw,
  proposedValues: [],
  proposalId: `proposal-${destination}`,
  targetFingerprint: `fingerprint-${destination}`,
  ownerControl,
  ...rest,
})
// What the store returns once the owner's value is recorded.
const decided = (before: Field, selected: unknown): Field => ({
  ...before,
  classification: 'human_recorded',
  classificationCause: 'human_decided',
  classificationReason: 'You decided this field. You can change it here.',
  humanDecision: {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: `decision-${before.destination}`,
    destination: before.destination,
    occurred_at: 2,
    outcome: 'owner_entered',
    proposal_id: before.proposalId,
    review_case_id: 'case-1',
    selected_value: selected as never,
    target_fingerprint: before.targetFingerprint,
  },
  ownerControl: before.ownerControl ? { ...before.ownerControl, withdraw: 'available' } : null,
  pinControl: { pin: 'available', unpin: false },
})
const quietLibrary = {
  ...library,
  counts: { all: 1, attention: 0, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
  works: library.works.map((work) => ({ ...work, attentionCount: 0 })),
}
// One field before the command, and what the store reads back after it.
const owner = (
  before: Field,
  after?: (command: DecisionCommand) => Field,
  record?: ReviewHttp['recordDecision'],
) => {
  let served = before
  const http = createHttp()
  const recordDecision = vi.fn<ReviewHttp['recordDecision']>(
    record ??
      (async (caseId, command) => {
        served = after ? after(command) : decided(before, command.selectedValue)
        const acknowledgement = recordedAcknowledgement(
          { ...detail, id: caseId },
          {
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply',
            application_reason: null,
            decision_id: 'decision-owner',
            destination: command.destination,
            occurred_at: 2,
            outcome: command.outcome,
            proposal_id: command.proposalId,
            review_case_id: caseId,
            selected_value: command.selectedValue ?? null,
            target_fingerprint: command.targetFingerprint,
          },
        )
        return {
          ...acknowledgement,
          confirmation: { status: 'confirmed', case: { ...detail, fields: [served] } },
        }
      }),
  )
  return {
    ...http,
    getLibrary: vi.fn(async () => quietLibrary),
    getAttention: vi.fn(async () => ({ total: 0, items: [] })),
    getCaseDetail: vi.fn(async () => ({ ...detail, fields: [served] })),
    recordDecision,
  }
}
const open = async (http: ReturnType<typeof owner>, destination: TargetDestination) => {
  renderRoute(`/library?lens=all&preview=case-1&field=${destination}`, http)
  const name = destinationLabel(destination)
  return await screen.findByRole('region', { name: `Your value for ${name}` })
}
const sent = (http: ReturnType<typeof owner>): DecisionCommand[] =>
  http.recordDecision.mock.calls.map(([, command]) => command)

const series = (
  current: readonly Series[] | null,
  value: Partial<NonNullable<OwnerControlView['series']>> = {},
) => field('series', current, seriesControl(current, value))
const WORLD = one('Harbour World', '4')
const TRILOGY = one('The Harbour World Trilogy', '1')
const rowValues = (panel: HTMLElement) =>
  within(panel)
    .getAllByRole('textbox', { name: /^Name, series/u })
    .map((input, index) => [
      (input as HTMLInputElement).value,
      within(panel).getByRole<HTMLInputElement>('textbox', {
        name: `Number (optional), series ${String(index + 1)}`,
      }).value,
    ])
const nameInput = (panel: HTMLElement, row: number) =>
  within(panel).getByRole('textbox', { name: `Name, series ${String(row)}` })
const numberInput = (panel: HTMLElement, row: number) =>
  within(panel).getByRole('textbox', { name: `Number (optional), series ${String(row)}` })
const press = async (user: ReturnType<typeof userEvent.setup>, panel: HTMLElement, name: string) =>
  user.click(within(panel).getByRole('button', { name }))

describe('entering series', () => {
  it('opens with the current series and adds one with no number', async () => {
    const user = userEvent.setup()
    const http = owner(series([WORLD]))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    expect(nameInput(panel, 1)).toHaveFocus()
    expect(rowValues(panel)).toEqual([['Harbour World', '4']])
    await press(user, panel, 'Add a series')
    expect(nameInput(panel, 2)).toHaveFocus()
    await user.keyboard('  Port   Tales ')
    await press(user, panel, 'Record these series')
    expect(sent(http)[0]).toMatchObject({
      destination: 'series',
      outcome: 'owner_entered',
      selectedValue: { kind: 'series', value: [WORLD, one('Port Tales')] },
    })
    const recorded = await within(panel).findByText('You entered Harbour World (4) and Port Tales.')
    await waitFor(() => expect(recorded).toHaveFocus())
  })

  it('opens an empty field with one row', async () => {
    const user = userEvent.setup()
    const http = owner(series(null))
    const panel = await open(http, 'series')
    await press(user, panel, 'Enter series')
    expect(rowValues(panel)).toEqual([['', '']])
    await press(user, panel, 'Record these series')
    expect(within(panel).getByRole('alert')).toHaveTextContent('Enter at least one series.')
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('opens with the current series after a recorded keep', async () => {
    const user = userEvent.setup()
    const before = series([WORLD])
    const decision = decided(before, null)
    const http = owner({
      ...decision,
      humanDecision: decision.humanDecision && {
        ...decision.humanDecision,
        outcome: 'keep_current',
      },
    })
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    expect(rowValues(panel)).toEqual([['Harbour World', '4']])
  })

  it('removes a series and keeps focus in the form', async () => {
    const user = userEvent.setup()
    const http = owner(series([WORLD, TRILOGY]))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Remove series 1, Harbour World')
    expect(nameInput(panel, 1)).toHaveFocus()
    expect(rowValues(panel)).toEqual([['The Harbour World Trilogy', '1']])
    await press(user, panel, 'Record these series')
    expect(sent(http)[0]).toMatchObject({ selectedValue: { kind: 'series', value: [TRILOGY] } })
  })

  it('asks for a series once every one is removed', async () => {
    const user = userEvent.setup()
    const http = owner(series([WORLD]))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Remove series 1, Harbour World')
    expect(within(panel).getByRole('button', { name: 'Add a series' })).toHaveFocus()
    await press(user, panel, 'Record these series')
    expect(within(panel).getByRole('alert')).toHaveTextContent('Enter at least one series.')
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('sends the book’s own series first, as Audiobookshelf keeps them', async () => {
    const user = userEvent.setup()
    const http = owner(series([WORLD, TRILOGY]))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Remove series 1, Harbour World')
    await press(user, panel, 'Add a series')
    await user.type(nameInput(panel, 2), 'Port Tales')
    await press(user, panel, 'Add a series')
    await user.type(nameInput(panel, 3), 'harbour world')
    await user.type(numberInput(panel, 3), '4.5')
    await press(user, panel, 'Record these series')
    expect(sent(http)[0]).toMatchObject({
      selectedValue: {
        kind: 'series',
        value: [one('Harbour World', '4.5'), TRILOGY, one('Port Tales')],
      },
    })
  })

  it.each([
    ['the same series', '', 'Those are already the current series.'],
    [
      'other capitals only',
      'HARBOUR WORLD',
      'Nothing would change. Audiobookshelf keeps the order and capitals of the series a book already has.',
    ],
  ])('sends nothing for %s', async (_, name, message) => {
    const user = userEvent.setup()
    const http = owner(series([WORLD]))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    if (name) {
      await user.clear(nameInput(panel, 1))
      await user.type(nameInput(panel, 1), name)
    }
    await press(user, panel, 'Record these series')
    expect(within(panel).getByRole('alert')).toHaveTextContent(message)
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it.each<[string, readonly Series[], string]>([
    ['a number with no name', [one('', '2')], 'Enter a name for each series.'],
    ['a repeat', [one('HARBOUR WORLD', '5')], 'Enter each series once.'],
    ['a long name', [one('n'.repeat(513))], 'Use up to 512 characters for each name.'],
    [
      'a long number',
      [one('Port Tales', 'é'.repeat(65))],
      'Use a shorter number for “Port Tales”.',
    ],
    [
      'too many',
      Array.from({ length: 16 }, (_, index) => one(`Series ${String(index)}`)),
      'Use up to 16 series.',
    ],
  ])('says what to change for %s', async (_, added, message) => {
    const user = userEvent.setup()
    const shown = vi.mocked(Element.prototype.scrollIntoView).mockClear()
    // The previous series fill the whole form at once.
    const http = owner(series([WORLD], { previous: [WORLD, ...added] }))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await user.click(within(panel).getByRole('button', { name: /^Use previous series/u }))
    await press(user, panel, 'Record these series')
    const alert = within(panel).getByRole('alert')
    expect(alert.textContent.replace(/[\u2066-\u2069]/gu, '')).toBe(message)
    // Several rows can hold the refusal below the screen's edge.
    await waitFor(() => expect(shown).toHaveBeenCalledWith({ block: 'nearest' }))
    expect(shown.mock.contexts).toContain(alert)
    // Only what is wrong is marked: a long number, or else the names.
    const wrong = message.startsWith('Use a shorter number')
    expect(
      [nameInput(panel, 1), numberInput(panel, 1), numberInput(panel, 2)].map((input) =>
        input.getAttribute('aria-invalid'),
      ),
    ).toEqual(wrong ? [null, null, 'true'] : ['true', null, null])
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('fills the form from what sources give, and from the pinned series', async () => {
    const user = userEvent.setup()
    const http = owner(
      series([WORLD], { offered: [TRILOGY, one('Harbour World', '5')], pinned: [one('Pinned')] }),
    )
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Add “The Harbour World Trilogy (1)”')
    expect(rowValues(panel)).toEqual([
      ['Harbour World', '4'],
      ['The Harbour World Trilogy', '1'],
    ])
    expect(nameInput(panel, 2)).toHaveFocus()
    // It is in the form now, so it is not offered twice.
    expect(within(panel).queryByRole('button', { name: /Trilogy \(1\)/u })).toBeNull()
    // A series already there takes the number.
    await press(user, panel, 'Use “Harbour World (5)”')
    expect(rowValues(panel)[0]).toEqual(['Harbour World', '5'])
    await press(user, panel, 'Use pinned series “Pinned”')
    expect(rowValues(panel)).toEqual([['Pinned', '']])
  })

  it('says you already entered these series', async () => {
    const user = userEvent.setup()
    const http = owner(decided(series([WORLD]), { kind: 'series', value: [WORLD, TRILOGY] }))
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Record these series')
    expect(within(panel).getByRole('alert')).toHaveTextContent('You already entered these series.')
  })

  it.each([
    ['owner_value_required', 'Enter at least one series.'],
    [
      'owner_value_invalid',
      'These series cannot be recorded. Enter up to 16 different series, with no links or file paths.',
    ],
    ['owner_value_unchanged', 'Those are already the current series.'],
  ])('says a refusal beside the form for %s', async (code, message) => {
    const user = userEvent.setup()
    const http = owner(series([WORLD]), undefined, async () => {
      throw new ApiError(409, code)
    })
    const panel = await open(http, 'series')
    await press(user, panel, 'Change')
    await press(user, panel, 'Add a series')
    await user.type(nameInput(panel, 2), 'Port Tales')
    await press(user, panel, 'Record these series')
    expect(await within(panel).findByText(message)).toBeVisible()
    expect(rowValues(panel)).toHaveLength(2)
  })
})
