// A work open in Library while no preparation has read its current book link
// (#2219): its old options are gone, one line says why, and the new ones come
// in place.
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, onTestFinished, vi } from 'vitest'

import { ApiError, PageCsrfTokenStore, ReviewApiClient } from '../src/api/http'
import type { CaseDetailView, LibraryView, LibraryWorkView, ReviewHttp } from '../src/api/http'
import { coalesceMilliseconds, ownerIdleMilliseconds } from '../src/liveInvalidation'
import type * as LiveInvalidation from '../src/liveInvalidation'
import type { LiveUpdate } from '../src/liveUpdates'
import descriptionAdviceFixture from './descriptionAdviceFixture.json'
import { card, linked } from './findThisBookFixtures'
import {
  createHttp,
  createLiveStream,
  detail,
  idlePreparation,
  library,
  loadRouteModules,
  readCaseDetail,
  recordedAcknowledgement,
  renderRoute,
} from './fixtures'
import {
  choiceContext,
  coverAutomaticDecision,
  coverCandidate,
  coverConsideration,
  coverPolicyReport,
  decisionProjection,
} from './wireFixtures'
import closeLinkCapture from './wire/get-review-cases-close-link-suggested-switch.200.json'

// A pending link asks again at most once per Library refresh (1.5 s in the
// product). These journeys only need that pause to outlast the coalescing
// window, so they wait a fifth of it in real time. Only linkPendingArrival
// reads the mocked export; liveInvalidation's own refresh bound keeps 1.5 s.
vi.mock('../src/liveInvalidation', async (original) => ({
  ...(await original<typeof LiveInvalidation>()),
  libraryRefreshMilliseconds: 300,
}))

beforeAll(loadRouteModules)

type Pending = NonNullable<CaseDetailView['linkPending']>
const base = detail.fields[0]
const row = library.works[0]
if (!base || !row) throw new Error('the fixture requires one field and one work')

const dune: Pending = {
  link: { provider: 'hardcover', title: 'Dune', scope: 'work', identifier: null },
  recovery: null,
}
const finding = 'Finding options for Dune from Hardcover…'
const title: CaseDetailView['fields'][number] = {
  ...base,
  pinControl: { pin: 'available', unpin: false },
}
const description: CaseDetailView['fields'][number] = {
  ...base,
  destination: 'description',
  proposalId: 'proposal-2',
  currentValue: 'The old blurb.',
  currentRaw: 'The old blurb.',
  proposedValues: [{ kind: 'text', value: 'A blurb from the wrong book.' }],
  ownerControl: {
    entry: { maxCharacters: 4_000, suggestions: [] },
    subset: null,
    names: null,
    series: null,
    withdraw: null,
    clear: false,
    current: null,
  },
}
const publisher: CaseDetailView['fields'][number] = {
  ...base,
  destination: 'publisher',
  proposalId: 'proposal-3',
  classification: 'owner_decided',
  needsAttention: false,
  currentValue: 'Old House',
  currentRaw: 'Old House',
  proposedValues: [{ kind: 'text', value: 'New House' }],
  humanDecision: {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: 'decision-3',
    destination: 'publisher',
    occurred_at: 1,
    outcome: 'accept',
    proposal_id: 'proposal-3',
    review_case_id: 'case-1',
    selected_value: { kind: 'text', value: 'New House' },
    target_fingerprint: 'fingerprint-1',
  },
}

/** A case beside a recording only the owner's link keeps, as the server sent it (#2220). */
let closeLink: CaseDetailView
beforeAll(async () => {
  const { body } = closeLinkCapture
  closeLink = await new ReviewApiClient({
    csrf: new PageCsrfTokenStore(undefined),
    fetch: vi.fn<typeof fetch>(async () => Response.json(body)),
  }).getCaseDetail(body.review_case_id)
})
const linkLine = 'Only the book you linked supports this value, so it is left to you.'
const runningTimeLine =
  'The recording you linked has a different running time from your files, so this is left to you.'

const waiting = (pending: Pending | null = dune): CaseDetailView => ({
  ...detail,
  linkPending: pending,
  fields: [title, description, publisher],
})
const ready = (): CaseDetailView => ({
  ...waiting(null),
  id: 'case-2',
  fields: [
    title,
    { ...description, proposedValues: [{ kind: 'text', value: 'The right blurb.' }] },
    publisher,
  ],
})

/** The server as the page reads it; a test moves it on and announces it. */
const serve = (opened: CaseDetailView) => {
  const server = {
    cases: { 'case-1': opened } as Record<string, CaseDetailView | undefined>,
    successor: null as string | null,
    works: [
      { ...row, link: { state: 'preparing', source: 'search', provider: 'hardcover' } },
    ] as readonly LibraryWorkView[],
    preparation: idlePreparation,
  }
  const http: ReviewHttp = {
    ...createHttp(),
    getLibrary: vi.fn(async (): Promise<LibraryView> => ({ ...library, works: server.works })),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
      const read = server.cases[id]
      if (!read) throw new ApiError(409, 'stale')
      return read
    }),
    getCaseSuccessor: vi.fn<ReviewHttp['getCaseSuccessor']>(async () => server.successor),
    getPreparation: vi.fn(async () => server.preparation),
  }
  /** A preparation read the link: the case is replaced, as a publish leaves it. */
  const prepared = () => {
    delete server.cases['case-1']
    server.cases['case-2'] = ready()
    server.successor = 'case-2'
    server.works = [
      {
        ...row,
        id: 'case-2',
        reviewCaseId: 'case-2',
        link: { state: 'linked', source: 'search', provider: 'hardcover' },
      },
    ]
  }
  return { http, server, prepared }
}

const open = async (
  opened: CaseDetailView,
  path = '/library?lens=all&preview=case-1&field=description',
) => {
  const updates = createLiveStream()
  const served = serve(opened)
  const rendered = renderRoute(path, served.http, updates)
  await screen.findByRole('heading', { level: 2, name: 'A Book' })
  let sequence = 0
  const announce = async (...frames: Pick<LiveUpdate, 'topic' | 'subject'>[]) =>
    act(async () => {
      for (const frame of frames) updates.announce({ ...frame, sequence: ++sequence })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
  return { ...served, ...rendered, updates, announce }
}
const published = (subject: string | null): Pick<LiveUpdate, 'topic' | 'subject'>[] => [
  { topic: 'preparation', subject: null },
  { topic: 'library', subject },
  ...(subject === null ? [] : [{ topic: 'case' as const, subject }]),
]
/**
 * Library's search as the server runs it: runs of spaces are read as one, and
 * the text must be in the item. The work is on the page numbered `page`.
 */
const searchedOnPage =
  (page: number, item: string, works: () => LibraryView['works'], lens: LibraryView['works']) =>
  async (search: Parameters<ReviewHttp['getLibrary']>[0]): Promise<LibraryView> => {
    if (!search.q) return { ...library, works: lens }
    const read = Number(search.cursor ?? 1)
    const found = read === page && item.includes(search.q.trim().replace(/\s+/gu, ' '))
    return {
      ...library,
      works: found ? works() : [],
      ...(read < page ? { nextCursor: String(read + 1) } : {}),
    }
  }
/** The items, and the pages, a search finds only when nothing about them is assumed. */
const hardToFind: [string, string, number][] = [
  ['whose ID has two spaces together', 'part  one', 1],
  ['whose ID has another kind of space', 'part\u00a0one', 1],
  ['on the ninth page of its search', 'book', 9],
]
const canvas = () => {
  const element = document.querySelector<HTMLElement>('.decision-canvas')
  if (!element) throw new Error('the decision canvas is required')
  return element
}
const line = () => within(canvas()).getByRole('status')
const tab = (name: RegExp) =>
  within(screen.getByRole('navigation', { name: 'Review fields' })).getByRole('button', { name })

/** Leave the owner idle past the bound, so the page's own refreshes wait. */
const leaveIdle = () => {
  const realNow = performance.now.bind(performance)
  const clock = vi
    .spyOn(performance, 'now')
    .mockImplementation(() => realNow() + ownerIdleMilliseconds + 1)
  onTestFinished(() => {
    clock.mockRestore()
  })
}

/** Every text the work's panel showed while `during` ran. */
const shownDuring = async (during: () => Promise<unknown>) => {
  const seen: string[] = []
  const panel = document.querySelector('.workspace-detail')
  if (!panel) throw new Error('the work panel is required')
  const observer = new MutationObserver(() => seen.push(panel.textContent))
  observer.observe(panel, { childList: true, characterData: true, subtree: true })
  await during()
  observer.disconnect()
  return seen.join('\n')
}

describe('while the link is unread', () => {
  it('shows the current value as text and one waiting line, with nothing to choose', async () => {
    await open(waiting())
    // The field's name, never the question.
    expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveTextContent(/^Description$/u)
    expect(
      within(canvas()).getByRole('region', { name: 'Description current value' }),
    ).toHaveTextContent('Current valueThe old blurb.')
    expect(within(canvas()).getByRole('region', { name: 'New values' })).toHaveTextContent(
      `New values${finding}`,
    )
    expect(line()).toHaveTextContent(finding)
    expect(screen.queryByText('A blurb from the wrong book.')).toBeNull()
    for (const role of ['button', 'radio', 'radiogroup', 'textbox'] as const)
      expect(within(canvas()).queryByRole(role)).toBeNull()
    expect(canvas().querySelector('[data-review-key], .key-badge, .owner-controls')).toBeNull()
    expect(screen.queryByText('Other source values')).toBeNull()
  })

  it.each([
    ['Finding options', dune, idlePreparation],
    ['Paused', dune, { ...idlePreparation, paused: true }],
    ['No options yet', { ...dune, recovery: 'Replace the file.' }, idlePreparation],
  ])(
    'says %s on an undecided tab and leaves an answered one alone',
    async (status, pending, preparation) => {
      const user = userEvent.setup()
      const updates = createLiveStream()
      const { http, server } = serve(waiting(pending))
      server.preparation = preparation
      renderRoute('/library?lens=all&preview=case-1&field=description', http, updates)
      await screen.findByRole('heading', { level: 2, name: 'A Book' })
      await waitFor(() => expect(tab(/^Title/u)).toHaveTextContent(`Title ${status}`))
      expect(tab(/^Description/u)).toHaveTextContent(`Description ${status}`)
      expect(tab(/^Publisher/u)).toHaveTextContent('Publisher Decided')

      // The line stays the same element as the owner moves between fields, so
      // it is announced once.
      const said = line()
      await user.click(tab(/^Publisher/u))
      expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveTextContent(/^Publisher$/u)
      const answer = within(canvas()).getByRole('region', { name: 'Publisher recorded outcome' })
      // Headed as a current value is, in the same place.
      expect(answer).toHaveTextContent(/^Chosen valueNew House$/u)
      expect(answer.querySelector('header')).toHaveTextContent('Chosen value')
      expect(within(canvas()).queryByRole('button')).toBeNull()
      expect(line()).toBe(said)
    },
  )

  it.each<[string, Pending['link'], string]>([
    [
      'a file’s ISBN',
      { provider: null, title: null, scope: 'edition', identifier: '9780441172719' },
      'Finding options for ISBN 9780441172719…',
    ],
    [
      'a file’s ASIN',
      { provider: null, title: null, scope: 'recording', identifier: 'B002V1OF70' },
      'Finding options for ASIN B002V1OF70…',
    ],
    ['a withdrawn link', null, 'Link withdrawn. Finding options again…'],
  ])('names %s', async (_, link, text) => {
    await open(waiting({ link, recovery: null }))
    expect(line()).toHaveTextContent(text)
  })

  it('holds the place of the header’s counts and does not announce them', async () => {
    const { server, announce } = await open(waiting(null))
    const counts = () => {
      const element = document.querySelector('.selected-work-status')
      if (!element) throw new Error('the counts keep their place')
      return element
    }
    expect(counts()).not.toHaveAttribute('aria-hidden')
    server.cases['case-1'] = waiting()
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(counts()).toHaveAttribute('aria-hidden', 'true')
    server.cases['case-1'] = waiting(null)
    await announce({ topic: 'case', subject: 'case-1' })
    await waitFor(() => expect(counts()).not.toHaveAttribute('aria-hidden'))
  })

  // What the old link's options said of it is no answer about the new one.
  it('says nothing of why the old link’s options were left to the owner (#2220)', async () => {
    const said = closeLink.fields.map((field) => field.automaticWithheldReason ?? '')
    expect(said).toContain(runningTimeLine)
    const fields = closeLink.fields.map((field) =>
      field.destination === 'publisher' ? { ...field, automaticWithheldReason: linkLine } : field,
    )
    const { server, announce } = await open(
      { ...closeLink, id: 'case-1', fields },
      '/library?lens=all&preview=case-1&field=publisher',
    )
    expect(canvas()).toHaveTextContent(linkLine)
    server.cases['case-1'] = { ...closeLink, id: 'case-1', fields, linkPending: dune }
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    const user = userEvent.setup()
    await user.click(screen.getByText('Show why'))
    for (const name of ['Publisher', 'Language', 'Narrators', 'Cover']) {
      await user.click(tab(new RegExp(`^${name}`, 'u')))
      expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveTextContent(name)
      expect(document.body).not.toHaveTextContent(/left to you/u)
      expect(within(canvas()).queryByRole('radio')).toBeNull()
    }
  })

  it('says none of it on the Evidence page either (#2220)', async () => {
    const opened = { ...closeLink, id: 'case-1' }
    const evidence = '/review/case-1?subview=evidence'
    renderRoute(evidence, serve(opened).http, createLiveStream())
    expect((await screen.findAllByText(runningTimeLine)).length).toBeGreaterThan(0)
    cleanup()
    renderRoute(evidence, serve({ ...opened, linkPending: dune }).http, createLiveStream())
    await screen.findByRole('region', { name: 'Evidence' })
    await waitFor(() => expect(screen.queryByText('Loading evidence…')).toBeNull())
    expect(document.body).not.toHaveTextContent(/left to you/u)
  })

  it('answers no number, E or U key', async () => {
    const { http, server, router } = await open(waiting())
    for (const key of ['1', '2', '3', 'e', 'u']) fireEvent.keyDown(document.body, { key })
    expect(http.recordDecision).not.toHaveBeenCalled()
    expect(line()).toHaveTextContent(finding)
    expect(server.cases['case-1']?.linkPending).toEqual(dune)
    expect(router.state.location.search.field).toBe('description')
  })

  it.each([
    ['', false],
    [', though Book matching is checking the work too', true],
  ])('moves through fields and on to the next work with J and K%s', async (_, checking) => {
    const updates = createLiveStream()
    const { http, server } = serve({ ...waiting(), checking })
    server.works = [
      ...server.works,
      { ...row, id: 'case-3', reviewCaseId: 'case-3', workId: 'library_work_3', title: 'Other' },
    ]
    server.cases['case-3'] = { ...detail, id: 'case-3', title: 'Other' }
    const { router } = renderRoute('/library?lens=all&preview=case-1', http, updates)
    await screen.findByText(finding)
    // Through the work's fields first, as with its options shown.
    for (const field of ['Description', 'Publisher']) {
      fireEvent.keyDown(document.body, { key: 'j' })
      await waitFor(() =>
        expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveTextContent(field),
      )
    }
    fireEvent.keyDown(document.body, { key: 'k' })
    await waitFor(() =>
      expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveTextContent('Description'),
    )
    fireEvent.keyDown(document.body, { key: 'j' })
    await within(canvas()).findByRole('heading', { name: 'Publisher' })
    fireEvent.keyDown(document.body, { key: 'j' })
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-3'))
  })

  it('shows options as before once a report read the link but its source did not answer', async () => {
    const updates = createLiveStream()
    const { http, server } = serve(waiting(null))
    server.works = [{ ...row, link: { state: 'waiting', source: 'search', provider: 'hardcover' } }]
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('radio', { name: /New title/u })).toBeEnabled()
    expect(document.querySelector('.link-pending')).toBeNull()
  })
})

type Field = CaseDetailView['fields'][number]
const pin = (state: 'in_force'): Pick<Field, 'pin' | 'pinControl'> => ({
  pin: { state, value: { destination: 'publisher', state: 'value', value: 'Old House' } } as never,
  pinControl: { pin: null, unpin: true },
})
/** What Automatic chose from the old link's sources. */
const automatic: Field = {
  ...publisher,
  classification: 'automatic_recorded',
  classificationCause: 'automatic_decided',
  humanDecision: null,
  automaticDecision: {
    ...publisher.humanDecision,
    candidate_id: 'candidate-1',
    outcome: 'candidate',
    supersedes_decision_id: null,
  } as unknown as Field['automaticDecision'],
}

/** The wire's case with adviser output and a compared cover, read as the page reads it. */
const advisedCase = (cover: Record<string, unknown> = {}): CaseDetailView => {
  const read = readCaseDetail({
    ...descriptionAdviceFixture,
    fields: descriptionAdviceFixture.fields.map((field) =>
      field.destination === 'cover'
        ? {
            ...field,
            classification: 'needs_attention',
            classification_cause: 'review_needed',
            current: { ...field.current, state: 'value', value: 'artifact-0' },
            decision_actions: ['keep_current', 'accept'],
            editable: true,
            inventory_role: 'primary',
            needs_attention: true,
            cover_consideration: coverConsideration({
              candidates: [
                coverCandidate({
                  artifact_id: 'artifact-0',
                  deterministic_rank: null,
                  deterministic_rank_key: [1, 0, -10000, -100, -100, 0, 'incumbent-1'],
                  incumbent: true,
                  manual_eligible: false,
                  reference: 'incumbent-1',
                  selectable: false,
                  source_kinds: ['abs'],
                  state: 'excluded',
                }),
                coverCandidate({ ordinal: 1, source_kinds: ['open_library'] }),
              ],
              choice_contexts: [
                choiceContext(),
                choiceContext({
                  alternative_id: 'candidate-1',
                  limitations: ['insufficient_identity_evidence'],
                  selection: 'proposed',
                }),
              ],
              incumbent: { reference: 'incumbent-1', state: 'available' },
              policy: coverPolicyReport(),
              ready: true,
              reviewer_status: 'failed',
              reviewer_failure_code: 'timed_out',
            }),
            ...cover,
          }
        : field,
    ),
  })
  return { ...read, id: 'case-1' }
}
const chosenCover = { kind: 'cover', value: 'artifact-1' }

describe('whose answer stays while the link is unread', () => {
  it('shows the current value, not what Automatic chose from the old sources', async () => {
    const { server, announce } = await open(
      { ...waiting(null), fields: [title, automatic] },
      '/library?lens=all&preview=case-1&field=publisher',
    )
    // The same field once read: Automatic's value and its name on the tab.
    expect(tab(/^Publisher/u)).toHaveTextContent('Publisher Automatic')
    expect(canvas()).toHaveTextContent('Chosen automaticallyNew House')
    server.cases['case-1'] = { ...waiting(), fields: [title, automatic] }
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(tab(/^Publisher/u)).toHaveTextContent('Publisher Finding options')
    expect(
      within(canvas()).getByRole('region', { name: 'Publisher current value' }),
    ).toHaveTextContent(/^Current valueOld House$/u)
    expect(canvas()).not.toHaveTextContent(/Chosen (value|automatically)/u)
    expect(screen.queryByText('New House')).toBeNull()
  })

  it.each<[string, Field, string, string, string]>([
    ['a decision', publisher, 'Decided', 'recorded outcome', 'Chosen valueNew House'],
    [
      'a pinned decision',
      { ...publisher, ...pin('in_force') },
      'Pinned',
      'recorded outcome',
      'Chosen value · PinnedNew House',
    ],
    [
      'a pin over what Automatic chose',
      { ...automatic, ...pin('in_force') },
      'Pinned',
      'current value',
      'Current value · PinnedOld House',
    ],
  ])('keeps %s of the owner’s as theirs', async (_, field, status, region, shown) => {
    await open(
      { ...waiting(), fields: [title, field] },
      '/library?lens=all&preview=case-1&field=publisher',
    )
    expect(tab(/^Publisher/u)).toHaveTextContent(`Publisher ${status}`)
    expect(within(canvas()).getByRole('region', { name: `Publisher ${region}` })).toHaveTextContent(
      shown,
    )
    expect(line()).toHaveTextContent(finding)
    expect(within(canvas()).queryByRole('button')).toBeNull()
  })

  it.each([
    ['human', 'Decided', 'Chosen valueAuthored synthetic description.'],
    ['automatic_policy', 'Finding options', 'Current valueExisting description.'],
  ] as const)(
    'reads the adviser’s description chosen by %s as %s',
    async (origin, status, shown) => {
      const read = advisedCase()
      const fields = read.fields.map((field) => {
        const advice = field.descriptionAdvice
        if (!advice?.candidate) return field
        const { candidate, binding } = advice
        return {
          ...field,
          automaticDecision: null,
          descriptionAdvice: {
            ...advice,
            selected_advice: {
              candidate,
              binding,
              current: true,
              formatted: null,
              visible_text: advice.visible_text,
            },
            selection: { candidate_id: candidate.candidate_id, binding, origin } as never,
          },
        }
      })
      await open({ ...read, fields, linkPending: dune })
      expect(tab(/^Description/u)).toHaveTextContent(`Description ${status}`)
      expect(canvas()).toHaveTextContent(shown)
      expect(within(canvas()).queryByRole('button')).toBeNull()
    },
  )

  it.each<[string, Record<string, unknown>, string, string]>([
    [
      'the owner',
      {
        human_decision: decisionProjection({ outcome: 'accept', selected_value: chosenCover }),
        classification: 'human_recorded',
        classification_cause: 'human_decided',
      },
      'Decided',
      'Chosen valueOpen Library',
    ],
    [
      'Automatic',
      {
        automatic_decision: coverAutomaticDecision({ selected_value: chosenCover }),
        classification: 'automatic_recorded',
        classification_cause: 'automatic_decided',
      },
      'Finding options',
      'Current valueCurrent cover',
    ],
  ])('reads a cover %s chose', async (_, chosen, status, shown) => {
    await open(
      { ...advisedCase({ ...chosen, needs_attention: false }), linkPending: dune },
      '/library?lens=all&preview=case-1&field=cover',
    )
    expect(tab(/^Cover/u)).toHaveTextContent(`Cover ${status}`)
    expect(canvas()).toHaveTextContent(shown)
    expect(within(canvas()).queryByRole('button')).toBeNull()
  })
})

describe('what a waiting field leaves out', () => {
  /** Every choice and control the field's canvas offers, by role and name. */
  const offeredIn = (element: HTMLElement) =>
    (['button', 'radio', 'radiogroup', 'textbox', 'link', 'img'] as const).flatMap((role) =>
      within(element)
        .queryAllByRole(role)
        .map((control) => ({
          role,
          name: control.getAttribute('aria-label') ?? control.textContent,
        })),
    )

  it.each([
    [
      'compared',
      {},
      'Choose a cover',
      [
        { role: 'radiogroup', name: 'Which cover should this work use?' },
        { role: 'radio', name: 'Keep current cover' },
        { role: 'radio', name: 'Choose Open Library cover' },
        { role: 'button', name: 'Evidence for Open Library cover' },
        { role: 'link', name: 'Covers' },
      ],
    ],
    [
      'not yet compared',
      { cover_consideration: null },
      'Prepare cover comparison',
      [{ role: 'button', name: 'Prepare cover comparison' }],
    ],
  ])(
    'offers no choice, inspection or consideration control for a cover %s',
    async (_, cover, region, controls) => {
      const { server, announce } = await open(
        advisedCase(cover),
        '/library?lens=all&preview=case-1&field=cover',
      )
      // The same cover once the link is read.
      await screen.findByRole('region', { name: region })
      expect(offeredIn(canvas())).toEqual(expect.arrayContaining(controls))
      server.cases['case-1'] = { ...advisedCase(cover), linkPending: dune }
      await announce({ topic: 'case', subject: 'case-1' })
      await screen.findByText(finding)
      expect(screen.queryByRole('region', { name: region })).toBeNull()
      expect(offeredIn(canvas())).toEqual([])
      expect(canvas()).toHaveTextContent('Current valueCurrent cover')
    },
  )

  it('offers no adviser choice or request, and no observation', async () => {
    const updates = createLiveStream()
    const { http, server } = serve(advisedCase())
    http.getEvidence = vi.fn<ReviewHttp['getEvidence']>(
      async () =>
        ({
          items: [
            {
              id: 'observation-1',
              destinations: ['description'],
              source: 'Open Library',
              role: 'external_corroboration',
              language: null,
              observation: 'Description: An observed blurb.',
            },
          ],
          nextCursor: undefined,
          missingLineageCount: 0,
        }) as unknown as Awaited<ReturnType<ReviewHttp['getEvidence']>>,
    )
    renderRoute('/library?lens=all&preview=case-1&field=description', http, updates)
    await screen.findByRole('region', { name: 'Other source values' })
    expect(offeredIn(canvas())).toEqual(
      expect.arrayContaining([
        { role: 'radio', name: 'Choose advised value: Authored synthetic description.' },
        { role: 'radio', name: 'Choose proposed value: A qualified description.' },
        { role: 'button', name: 'Retry description advice' },
      ]),
    )
    server.cases['case-1'] = { ...advisedCase(), linkPending: dune }
    act(() => updates.announce({ sequence: 1, topic: 'case', subject: 'case-1' }))
    await screen.findByText(finding)
    expect(screen.queryByRole('region', { name: 'Other source values' })).toBeNull()
    expect(screen.queryByText(/Authored synthetic description|An observed blurb/u)).toBeNull()
    expect(offeredIn(canvas())).toEqual([])
  })
})

describe('when a preparation has read the link', () => {
  it('brings the new options in place, though the owner is idle', async () => {
    const { http, prepared, announce, router } = await open(waiting())
    const pill = await screen.findByRole('button', { name: /Linked, preparing/u })
    // The row says the same words to a screen reader, as its description.
    expect(document.querySelector('button.library-work-row')).toHaveAccessibleDescription(
      /Linked, preparing/u,
    )
    // The route's own first scroll and focus are done.
    await waitFor(() => expect(document.querySelector('[data-restored-path]')).not.toBeNull())
    pill.focus()
    const reads = vi.mocked(http.getLibrary).mock.calls.length
    const scrolled = vi.mocked(window.scrollTo).mockClear()
    const centred = vi.fn()
    screen.getByRole('navigation', { name: 'Review fields' }).scrollTo = centred
    // Idle past the bound, so the page's own Library refresh is deferred.
    leaveIdle()
    prepared()
    const seen = await shownDuring(async () => {
      await announce(...published('case-2'))
      await screen.findByRole('radio', { name: /The right blurb/u })
      await screen.findByRole('button', { name: 'Linked on Hardcover' })
    })
    expect(router.state.location.search).toMatchObject({ preview: 'case-2', field: 'description' })
    expect(seen).not.toContain('Loading selected work')
    expect(seen).not.toContain('could not be loaded')
    expect(screen.queryByText(finding)).toBeNull()
    // The same header control keeps focus, now saying the link is used.
    expect(pill).toHaveFocus()
    expect(scrolled).not.toHaveBeenCalled()
    // The new case can have other tabs, so the open one is brought into view.
    expect(centred).toHaveBeenCalled()
    // The list and the counts follow at once rather than after the idle bound.
    expect(vi.mocked(http.getLibrary).mock.calls.length).toBeGreaterThan(reads)
    expect(tab(/^Description/u)).toHaveTextContent('Description Needs you')
  })

  it('brings them on the fallback polling where no live update gets through', async () => {
    const { http, server, prepared } = serve(waiting())
    server.preparation = { ...idlePreparation, active: true }
    renderRoute('/library?lens=all&preview=case-1&field=description', http)
    await screen.findByText(finding)
    // Past the ask the page makes as it opens.
    await waitFor(() => expect(http.getCaseSuccessor).toHaveBeenCalled())
    prepared()
    server.preparation = idlePreparation
    expect(
      await screen.findByRole('radio', { name: /The right blurb/u }, { timeout: 5_000 }),
    ).toBeVisible()
  }, 10_000)

  it('holds the waiting line when the old case is refused before its successor is known', async () => {
    const { http, prepared, announce } = await open(waiting())
    prepared()
    // The old case is refused at once; what replaced it takes longer to say.
    let answer: (id: string) => void = () => undefined
    const later = new Promise<string>((resolve) => (answer = resolve))
    let asked = 0
    vi.mocked(http.getCaseSuccessor).mockImplementation(() =>
      ++asked === 1 ? Promise.resolve(null) : later,
    )
    const seen = await shownDuring(async () => {
      // A reconnect reads every open case again.
      await announce({ topic: 'resync', subject: null })
      await waitFor(() => expect(asked).toBeGreaterThan(1), { timeout: 3_000 })
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
      expect(line()).toHaveTextContent(finding)
      await act(async () => answer('case-2'))
      await screen.findByRole('radio', { name: /The right blurb/u })
    })
    expect(seen).not.toContain('could not be loaded')
    expect(seen).not.toContain('Loading selected work')
  })

  it('changes nothing once the owner has moved to another work', async () => {
    const updates = createLiveStream()
    const { http, server, prepared } = serve(waiting())
    const other = {
      ...row,
      id: 'case-3',
      reviewCaseId: 'case-3',
      workId: 'library_work_3',
      title: 'Other',
    }
    server.works = [...server.works, other]
    server.cases['case-3'] = { ...detail, id: 'case-3', title: 'Other' }
    const { router } = renderRoute('/library?lens=all&preview=case-1', http, updates)
    await screen.findByText(finding)
    // The successor's answer is held until the owner has moved on.
    let answer: (id: string) => void = () => undefined
    vi.mocked(http.getCaseSuccessor).mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    )
    prepared()
    server.works = [...server.works, other]
    const asked = vi.mocked(http.getCaseSuccessor).mock.calls.length
    act(() => updates.announce({ sequence: 1, topic: 'library', subject: 'case-2' }))
    await waitFor(
      () => expect(vi.mocked(http.getCaseSuccessor).mock.calls.length).toBeGreaterThan(asked),
      { timeout: 3_000 },
    )
    await userEvent.click(screen.getByRole('button', { name: /^Other\./u }))
    const heading = await screen.findByRole('heading', { level: 2, name: 'Other' })
    // The page moves focus to the opened work a frame after showing it.
    const focused = heading.closest<HTMLElement>('[data-route-focus]')
    await waitFor(() => expect(focused).toHaveFocus())
    await act(async () => {
      answer('case-2')
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2))
    })
    expect(router.state.location.search.preview).toBe('case-3')
    expect(screen.getByRole('heading', { level: 2, name: 'Other' })).toBeVisible()
    expect(document.activeElement).toBe(focused)
  })
})

describe('when a read fails as the new options arrive', () => {
  const settled = { timeout: 8_000 }
  const refuse = () => Promise.reject(new ApiError(503, 'unavailable'))

  it('asks again by itself after the successor read fails once', async () => {
    const { http, prepared, announce } = await open(waiting())
    prepared()
    vi.mocked(http.getCaseSuccessor).mockImplementationOnce(refuse)
    await announce(...published('case-2'))
    expect(await screen.findByRole('radio', { name: /right blurb/u }, settled)).toBeVisible()
  }, 10_000)

  it('asks again by itself after the new case’s read fails once', async () => {
    const { http, prepared, announce } = await open(waiting())
    prepared()
    const read = vi.mocked(http.getCaseDetail).getMockImplementation()
    if (!read) throw new Error('the case read is required')
    let failed = 0
    vi.mocked(http.getCaseDetail).mockImplementation((id, ...rest) =>
      id === 'case-2' && failed++ === 0 ? refuse() : read(id, ...rest),
    )
    await announce(...published('case-2'))
    expect(await screen.findByRole('radio', { name: /right blurb/u }, settled)).toBeVisible()
    expect(failed).toBeGreaterThan(1)
  }, 10_000)

  it('holds the waiting line over a refused old case until a retry finds its successor', async () => {
    const { http, prepared, announce } = await open(waiting())
    prepared()
    vi.mocked(http.getCaseSuccessor).mockImplementationOnce(refuse).mockImplementationOnce(refuse)
    const seen = await shownDuring(async () => {
      // A reconnect reads the old case again, which is refused at once.
      await announce({ topic: 'resync', subject: null })
      expect(await screen.findByRole('radio', { name: /right blurb/u }, settled)).toBeVisible()
    })
    expect(seen).not.toContain('could not be loaded')
  }, 10_000)

  it.each<[string, (updates: ReturnType<typeof createLiveStream>) => void]>([
    ['frame', (updates) => updates.announce({ topic: 'activity', subject: null, sequence: 99 })],
    ['focus', () => window.dispatchEvent(new Event('focus'))],
    ['return to the tab', () => document.dispatchEvent(new Event('visibilitychange'))],
  ])(
    'stops after its retries, and the next %s finds the options',
    async (_, again) => {
      const { http, prepared, announce, updates } = await open(waiting())
      prepared()
      vi.mocked(http.getCaseSuccessor).mockImplementation(refuse)
      await announce({ topic: 'resync', subject: null })
      // The old case is refused and left the list, so the page then says that.
      expect(
        await screen.findByText(
          'This work is not in the current list of works.',
          undefined,
          settled,
        ),
      ).toBeVisible()
      const asked = vi.mocked(http.getCaseSuccessor).mock.calls.length
      await act(() => new Promise((resolve) => setTimeout(resolve, 2_000)))
      expect(vi.mocked(http.getCaseSuccessor)).toHaveBeenCalledTimes(asked)
      vi.mocked(http.getCaseSuccessor).mockImplementation(async () => 'case-2')
      act(() => again(updates))
      expect(await screen.findByRole('radio', { name: /right blurb/u }, settled)).toBeVisible()
    },
    20_000,
  )
})

describe('when no new options come', () => {
  it('says preparation is paused though the owner is idle, and finding again as it resumes', async () => {
    const { server, announce } = await open(waiting())
    leaveIdle()
    server.preparation = { ...idlePreparation, paused: true }
    await announce({ topic: 'preparation', subject: null })
    await waitFor(() =>
      expect(line()).toHaveTextContent('Options will appear when preparation resumes.'),
    )
    expect(line()).toHaveClass('is-paused')
    expect(line()).not.toHaveClass('is-finding')
    server.preparation = idlePreparation
    await announce({ topic: 'preparation', subject: null })
    await waitFor(() => expect(line()).toHaveTextContent(finding), { timeout: 3_000 })
  })

  it.each<[string, Pending['link'], string]>([
    ['link', dune.link, 'the book link is not used yet'],
    ['withdrawal', null, 'there are no new options yet'],
  ])('says why a %s was not read, with the next step', async (_, link, unused) => {
    const pending = { link, recovery: null }
    const { server, announce } = await open(waiting(pending))
    server.cases['case-1'] = waiting({ ...pending, recovery: 'Replace the file.' })
    server.works = [
      {
        ...row,
        link: link && { state: 'preparation_failed', source: 'search', provider: 'hardcover' },
        preparation: {
          attempt: 1,
          checkGivenUp: false,
          diagnosticReference: 'diagnostic-1',
          mediaHealth: [],
          reason: 'The file could not be read.',
          recovery: 'Replace the file.',
        } as unknown as LibraryWorkView['preparation'],
      },
    ]
    await announce(...published(null))
    await waitFor(() =>
      expect(line()).toHaveTextContent(
        `Preparation could not finish, so ${unused}. Replace the file.`,
      ),
    )
    expect(line()).toHaveClass('is-failed')
    // Tried again, which only a preparation frame announces.
    server.cases['case-1'] = waiting(pending)
    await announce({ topic: 'preparation', subject: null })
    await waitFor(() => expect(line()).toHaveClass('is-finding'), { timeout: 3_000 })
  })

  it('gives a work the list does not hold its next step, beside a choice refused meanwhile', async () => {
    const user = userEvent.setup()
    const updates = createLiveStream()
    const { http, server } = serve(waiting(null))
    server.works = []
    http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
      server.cases['case-1'] = waiting({ ...dune, recovery: 'Replace the file.' })
      throw new ApiError(409, 'link_changed')
    })
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    await user.click(await screen.findByRole('radio', { name: /New title/u }))
    const why = 'Preparation could not finish, so the book link is not used yet. Replace the file.'
    await waitFor(() => expect(line()).toHaveTextContent(why))
    expect(within(canvas()).getByRole('alert')).toHaveTextContent(
      'Not recorded. The book link changed.',
    )
  })

  describe('when the work ends with no case (#2220)', () => {
    const withdrawn = 'Link withdrawn. Finding options again…'
    const nothing = 'Nothing to decide for this work.'
    const { target } = waiting()
    const caseless = {
      ...row,
      reviewCaseId: undefined,
      id: 'library_work_1',
      workId: 'library_work_1',
      detailKind: 'report',
      findOffered: true,
      detailUrl: `/api/v1/library/report?${new URLSearchParams({
        connection: target.connection,
        library: target.library,
        item: target.item,
      }).toString()}`,
      link: null,
      summary: { state: 'no_decision_recorded', reason: nothing, fields: [] },
    } as unknown as LibraryWorkView
    const report = {
      ...target,
      reportId: 'report-1',
      chapters: [],
      evidence: [],
      mediaHealth: [],
      sidecarsSetAside: [],
      coverPresent: false,
    } as unknown as Awaited<ReturnType<ReviewHttp['getReportDetail']>>

    const openWithdrawn = async (
      lens: LibraryView['works'] = [caseless],
      opened = waiting({ link: null, recovery: null }),
    ) => {
      const served = await open(opened)
      const { http, server } = served
      expect(line()).toHaveTextContent(withdrawn)
      server.works = [{ ...row, link: null, findOffered: true }]
      await served.announce({ topic: 'library', subject: 'case-1' })
      await screen.findByRole('button', { name: 'Find this book' })
      http.getReportDetail = vi.fn(async () => report)
      await waitFor(() => expect(document.querySelector('[data-restored-path]')).not.toBeNull())
      const ended = () => {
        delete server.cases['case-1']
        vi.mocked(http.getLibrary).mockImplementation(async (search) => ({
          ...library,
          works: search.q === target.item ? [caseless] : lens,
        }))
      }
      return { ...served, ended }
    }

    it.each<[string, LibraryView['works']]>([
      ['', [caseless]],
      [', though its lens no longer lists it', []],
    ])('shows the work as it opens without one, though the owner is idle%s', async (_, lens) => {
      const { http, queryClient, router, announce, ended } = await openWithdrawn(lens)
      // Its evidence as last read, before this preparation.
      queryClient.setQueryData(['library-report', caseless.detailUrl], report)
      const scrolled = vi.mocked(window.scrollTo).mockClear()
      screen.getByRole('button', { name: 'Find this book' }).focus()
      leaveIdle()
      ended()
      const seen = await shownDuring(async () => {
        await announce(...published(null))
        await screen.findByText(nothing, undefined, { timeout: 3_000 })
      })
      expect(router.state.location.search).toMatchObject({ lens: 'all', work: 'library_work_1' })
      expect(router.state.location.search.preview).toBeUndefined()
      expect(router.state.location.search.field).toBeUndefined()
      expect(seen).not.toMatch(/could not be loaded|Loading selected work|not in the current list/u)
      expect(document.body).not.toHaveTextContent(/Finding options/u)
      expect(document.querySelector('.decision-canvas, .field-filmstrip')).toBeNull()
      expect(screen.getByRole('button', { name: 'Find this book' })).toHaveFocus()
      expect(scrolled).not.toHaveBeenCalled()
      await waitFor(() => expect(http.getReportDetail).toHaveBeenCalled())
    })

    it.each(hardToFind)('finds a work %s', async (_, item, page) => {
      const { http, router, announce, ended } = await openWithdrawn([], {
        ...waiting({ link: null, recovery: null }),
        target: { ...target, item },
      })
      ended()
      const { connection, library: name } = target
      const address = new URLSearchParams({ connection, library: name, item })
      const works = () => [{ ...caseless, detailUrl: `/api/v1/library/report?${address}` }]
      vi.mocked(http.getLibrary).mockImplementation(searchedOnPage(page, item, works, []))
      await announce(...published(null))
      await screen.findByText(nothing, undefined, { timeout: 3_000 })
      expect(router.state.location.search).toMatchObject({ work: 'library_work_1' })
    })

    it('gives focus lost with a field to the work’s header', async () => {
      const { announce, ended } = await openWithdrawn()
      tab(/^Title/u).focus()
      ended()
      await announce(...published(null))
      await screen.findByText(nothing, undefined, { timeout: 3_000 })
      expect(document.querySelector('.selected-work-header')).toHaveFocus()
    })

    it('moves nothing once the owner is on another work', async () => {
      const { server, router, announce, ended } = await openWithdrawn()
      server.cases['case-3'] = { ...detail, id: 'case-3', title: 'Other' }
      await act(() =>
        router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-3' } }),
      )
      await screen.findByRole('heading', { level: 2, name: 'Other' })
      await waitFor(() =>
        expect(document.querySelector('#main-content [data-route-focus]')).toHaveFocus(),
      )
      const focused = document.activeElement
      ended()
      await announce(...published(null))
      await act(() => new Promise((resolve) => setTimeout(resolve, 500)))
      expect(router.state.location.search).toMatchObject({ preview: 'case-3' })
      expect(router.state.location.search.work).toBeUndefined()
      expect(document.activeElement).toBe(focused)
    })

    /** The work's row, held while the page looks for it, as `answer` leaves it. */
    const holdSearch = (http: ReviewHttp, answer: () => LibraryView['works']) => {
      const read = vi.mocked(http.getLibrary).getMockImplementation()
      if (!read) throw new Error('the library read is required')
      let release: (() => void) | undefined
      const held = new Promise<void>((resolve) => (release = resolve))
      const asked = vi.fn()
      vi.mocked(http.getLibrary).mockImplementation(async (search, ...rest) => {
        if (search.q !== target.item) return read(search, ...rest)
        asked()
        await held
        return { ...library, works: answer() }
      })
      return { asked, release: () => act(async () => release?.()) }
    }

    it('waits for a dialog opened while it looks for the work', async () => {
      const user = userEvent.setup()
      const { http, router, announce, ended } = await openWithdrawn()
      http.getOwnerLinkView = vi.fn<ReviewHttp['getOwnerLinkView']>(async () => ({
        schema_version: 'owner-link-view-v3',
        offered: true,
        link: null,
        prefill: { title: 'A Book', authors: [], isbn: null, asin: null },
        sources: [{ provider: 'open_library', lanes: ['title_authors'], marketplaces: null }],
      }))
      ended()
      const { asked, release } = holdSearch(http, () => [caseless])
      await announce(...published(null))
      await waitFor(() => expect(asked).toHaveBeenCalled(), { timeout: 3_000 })
      await user.click(screen.getByRole('button', { name: 'Find this book' }))
      const dialog = await screen.findByRole('dialog')
      const author = await within(dialog).findByRole('textbox', { name: /^Author/u })
      await user.type(author, 'Jane Example')
      await release()
      await act(() => new Promise((resolve) => setTimeout(resolve, 500)))
      expect(author).toBeVisible()
      expect(author).toHaveValue('Jane Example')
      expect(router.state.location.search).toMatchObject({ preview: 'case-1' })
      await user.click(within(dialog).getByRole('button', { name: 'Close' }))
      await screen.findByText(nothing, undefined, { timeout: 4_000 })
      expect(router.state.location.search).toMatchObject({ work: 'library_work_1' })
    }, 10_000)

    it('brings a new case made while it looks for the work', async () => {
      const { http, router, prepared, announce, ended } = await openWithdrawn([])
      ended()
      const { asked, release } = holdSearch(http, () => [{ ...caseless, reviewCaseId: 'case-2' }])
      const seen = await shownDuring(async () => {
        await announce(...published(null))
        await waitFor(() => expect(asked).toHaveBeenCalled(), { timeout: 3_000 })
        prepared()
        await release()
        await screen.findByText('The right blurb.', undefined, { timeout: 3_000 })
      })
      expect(router.state.location.search).toMatchObject({ preview: 'case-2' })
      expect(seen).not.toMatch(/not in the current list/u)
    })

    it('falls to the list’s own words when the work left Library too', async () => {
      const { http, announce, ended } = await openWithdrawn([])
      ended()
      vi.mocked(http.getLibrary).mockImplementation(async () => ({ ...library, works: [] }))
      await announce(...published(null))
      expect(
        await screen.findByText('This work is not in the current list of works.', undefined, {
          timeout: 3_000,
        }),
      ).toBeVisible()
      expect(screen.queryByText(withdrawn)).toBeNull()
    })
  })
})

describe('when the link is written while the work is open', () => {
  it('hides the options as the link is chosen, and names the new link when it changes', async () => {
    const { server, announce } = await open(waiting(null))
    expect(await screen.findByRole('radio', { name: /wrong book/u })).toBeVisible()
    server.cases['case-1'] = waiting()
    await announce({ topic: 'library', subject: 'case-1' }, { topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    server.cases['case-1'] = waiting({
      ...dune,
      link: { provider: 'open_library', title: 'Emma', scope: 'work', identifier: null },
    })
    await announce({ topic: 'library', subject: 'case-1' }, { topic: 'case', subject: 'case-1' })
    await waitFor(() =>
      expect(line()).toHaveTextContent('Finding options for Emma from Open Library…'),
    )
    server.cases['case-1'] = waiting({ link: null, recovery: null })
    await announce({ topic: 'library', subject: 'case-1' }, { topic: 'case', subject: 'case-1' })
    await waitFor(() => expect(line()).toHaveTextContent('Link withdrawn. Finding options again…'))
  })

  it('reads the case again as the dialog closes, with no live update', async () => {
    const user = userEvent.setup()
    const updates = createLiveStream()
    const { http, server } = serve(waiting(null))
    server.works = [{ ...row, link: { state: 'linked', source: 'search', provider: 'hardcover' } }]
    const view = {
      schema_version: 'owner-link-view-v1',
      offered: true,
      link: linked(),
      prefill: { title: 'Dune', authors: [], isbn: null, asin: null },
      sources: [],
    } as unknown as Awaited<ReturnType<ReviewHttp['getOwnerLinkView']>>
    http.getOwnerLinkView = vi.fn(async () => view)
    http.withdrawOwnerLink = vi.fn(async () => {
      server.cases['case-1'] = waiting({ link: null, recovery: null })
      return {} as never
    })
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
    await user.click(await screen.findByRole('button', { name: /^Withdraw/u }))
    const confirm = screen.queryByRole('button', { name: /^Withdraw/u })
    if (confirm) await user.click(confirm)
    expect(await screen.findByText('Link withdrawn. Finding options again…')).toBeVisible()
  })

  /** The link as the dialog changes it: the search finds one book, and choosing it writes. */
  const changeable = (http: ReviewHttp, state: 'linked' | 'preparing', chosen: () => void) => {
    const source = {
      provider: 'open_library' as const,
      lanes: ['title_authors' as const],
      marketplaces: null,
    }
    const view = {
      schema_version: 'owner-link-view-v3' as const,
      offered: true,
      link: linked({ state }),
      prefill: { title: 'A Book', authors: [], isbn: null, asin: null },
      sources: [source],
    }
    http.getOwnerLinkView = vi.fn<ReviewHttp['getOwnerLinkView']>(async () => ({ ...view }))
    http.searchOwnerLink = vi.fn<ReviewHttp['searchOwnerLink']>(async () => ({
      schema_version: 'owner-search-v1',
      search_id: 'search-1',
      provider: 'open_library',
      lane: 'title_authors',
      marketplace: null,
      cards: [card({ title: 'Emma' })],
      more: false,
      dropped: 0,
    }))
    http.chooseOwnerLink = vi.fn<ReviewHttp['chooseOwnerLink']>(async () => {
      view.link = linked({ state: 'preparing' })
      chosen()
      return {
        action: 'replace',
        link_row_id: `owner_link_${'b'.repeat(64)}`,
        scan_requested: true,
        schema_version: 'owner-link-change-v1',
      }
    })
    return view
  }
  const change = async (pill: string) => {
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: pill }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Change the link' }))
    await user.type(within(dialog).getByRole('textbox', { name: /^Author/u }), 'Jane Example')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Emma' }))
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  }

  /** Title with its options, once opening the work has moved the focus to its header. */
  const openTitle = async () => {
    const opened = await open(waiting(null), '/library?lens=all&preview=case-1&field=title')
    await screen.findByRole('radio', { name: /New title/u })
    await waitFor(() =>
      expect(document.querySelector('#main-content [data-route-focus]')).toHaveFocus(),
    )
    return opened
  }

  it.each<[string, () => HTMLElement]>([
    ['a value', () => screen.getByRole('radio', { name: /New title/u })],
    ['a button', () => canvas().querySelector('button') as HTMLElement],
    ['the question', () => within(canvas()).getByRole('heading', { level: 3 })],
  ])('takes focus from %s to the waiting field’s name, and leaves it there', async (_, control) => {
    const { server, prepared, announce } = await openTitle()
    control().focus()
    expect(control()).toHaveFocus()
    const scrolled = vi.mocked(window.scrollTo).mockClear()
    server.cases['case-1'] = waiting()
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(within(canvas()).getByRole('heading', { level: 3, name: 'Title' })).toHaveFocus()
    // The new options come to the same field, whose name keeps the focus.
    prepared()
    await announce(...published('case-2'))
    await screen.findAllByRole('radio', {}, { timeout: 4_000 })
    expect(within(canvas()).getByRole('heading', { level: 3 })).toHaveFocus()
    expect(scrolled).not.toHaveBeenCalled()
  })

  it.each<[string, () => HTMLElement]>([
    ['a field tab', () => tab(/^Title/u)],
    ['the pill', () => screen.getByRole('button', { name: /^Linked/u })],
    ['a work in the list', () => screen.getByRole('button', { name: /^A Book\./u })],
    ['the search', () => screen.getByRole('searchbox')],
  ])('leaves focus on %s as the options go', async (_, control) => {
    const { server, announce } = await openTitle()
    const held = control()
    held.focus()
    server.cases['case-1'] = waiting()
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(held).toHaveFocus()
  })

  it('moves no focus the owner had already taken off the options', async () => {
    const { server, announce } = await openTitle()
    const value = screen.getByRole('radio', { name: /New title/u })
    value.focus()
    value.blur()
    expect(document.body).toHaveFocus()
    server.cases['case-1'] = waiting()
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(document.body).toHaveFocus()
  })

  it('names the new link when it is changed from the pill while the work waits', async () => {
    const { http, server } = await open(waiting())
    changeable(http, 'preparing', () => {
      server.cases['case-1'] = waiting({
        ...dune,
        link: { provider: 'open_library', title: 'Emma', scope: 'work', identifier: null },
      })
    })
    await change('Linked, preparing')
    expect(http.chooseOwnerLink).toHaveBeenCalledOnce()
    await waitFor(() =>
      expect(line()).toHaveTextContent('Finding options for Emma from Open Library…'),
    )
    expect(screen.queryByText(finding)).toBeNull()
  })

  const used = { state: 'linked', source: 'search', provider: 'hardcover' } as const
  const usedPill = () =>
    screen.findByRole('button', { name: 'Linked on Hardcover' }, { timeout: 3_000 })

  it('says a changed link is used once its row does, though it reads as it did before', async () => {
    const { http, server, announce } = await open(waiting(null))
    server.works = [{ ...row, link: used }]
    await announce({ topic: 'library', subject: 'case-1' })
    changeable(http, 'linked', () => {
      server.cases['case-1'] = waiting()
    })
    await change('Linked on Hardcover')
    expect(await screen.findByRole('button', { name: 'Linked, preparing' })).toBeVisible()
    server.works = [{ ...row, link: { ...used, state: 'preparing' } }]
    await announce({ topic: 'library', subject: 'case-1' })
    await waitFor(() => expect(http.getLibrary).toHaveBeenCalled())
    await act(() => new Promise((resolve) => setTimeout(resolve, 1_600)))
    server.cases['case-1'] = waiting(null)
    server.works = [{ ...row, link: used }]
    await announce(...published('case-1'))
    expect(await usedPill()).toBeVisible()
  }, 10_000)

  it.each([
    ['its row never said it was preparing', true],
    ['the list does not hold the work', false],
  ])(
    'says a changed link is used when %s',
    async (_, isListed) => {
      const { http, server, announce, prepared } = await open(waiting(null))
      server.works = isListed ? [{ ...row, link: used }] : []
      const view = changeable(http, 'linked', () => {
        server.cases['case-1'] = waiting()
      })
      await announce({ topic: 'library', subject: 'case-1' })
      await usedPill()
      await change('Linked on Hardcover')
      expect(await screen.findByRole('button', { name: 'Linked, preparing' })).toBeVisible()
      prepared()
      if (!isListed) server.works = []
      view.link = linked({ state: 'linked' })
      await announce(...published('case-2'))
      expect(await usedPill()).toBeVisible()
    },
    10_000,
  )

  const file: Pending = {
    link: { provider: null, title: null, scope: 'edition', identifier: '9780441172719' },
    recovery: null,
  }

  it('reads the case again when only its row says so, where no live update gets through', async () => {
    const { http, server } = serve(waiting(null))
    server.works = [{ ...row, link: null }]
    server.preparation = { ...idlePreparation, active: true }
    renderRoute('/library?lens=all&preview=case-1&field=description', http)
    await screen.findByRole('radio', { name: /wrong book/u })
    server.cases['case-1'] = waiting(file)
    server.works = [{ ...row, link: { state: 'preparing', source: 'file', provider: null } }]
    server.preparation = { ...idlePreparation, active: true, paused: true }
    expect(
      await screen.findByText('Options will appear when preparation resumes.', undefined, {
        timeout: 5_000,
      }),
    ).toBeVisible()
    expect(screen.queryByRole('radio')).toBeNull()
  }, 10_000)

  it.each<[string, Pending, readonly LibraryWorkView[], string]>([
    [
      'its import is withdrawn',
      { link: null, recovery: null },
      [{ ...row, link: null }],
      'Link withdrawn. Finding options again…',
    ],
    [
      'a file links it and the list does not hold it',
      file,
      [],
      'Finding options for ISBN 9780441172719…',
    ],
  ])('hides the options of an open work when %s', async (_, pending, works, text) => {
    const updates = createLiveStream()
    const { http, server } = serve(waiting(null))
    server.works = works.length
      ? [{ ...row, link: { state: 'linked', source: 'file', provider: null } }]
      : []
    renderRoute('/library?lens=all&preview=case-1&field=description', http, updates)
    await screen.findByRole('radio', { name: /wrong book/u })
    server.cases['case-1'] = waiting(pending)
    server.works = works
    // A file names too many works to list, so its frames name none.
    act(() => {
      for (const [index, topic] of (['library', 'case', 'activity'] as const).entries())
        updates.announce({ sequence: index + 1, topic, subject: null })
    })
    expect(await screen.findByText(text)).toBeVisible()
    expect(screen.queryByRole('radio')).toBeNull()
  })

  it('says a choice sent as the link changed was not recorded', async () => {
    const user = userEvent.setup()
    const { http, server } = await open(
      waiting(null),
      '/library?lens=all&preview=case-1&field=title',
    )
    http.recordDecision = vi.fn()
    vi.mocked(http.recordDecision).mockImplementation(async () => {
      server.cases['case-1'] = waiting()
      throw new ApiError(409, 'link_changed')
    })
    await user.click(await screen.findByRole('radio', { name: /New title/u }))
    expect(await within(canvas()).findByRole('alert')).toHaveTextContent(
      'Not recorded. The book link changed.',
    )
    expect(within(canvas()).queryByRole('button')).toBeNull()
    expect(line()).toHaveTextContent(finding)
  })

  it('replaces a finished work’s summary with the waiting line', async () => {
    const user = userEvent.setup()
    const only = { ...waiting(null), fields: [title] }
    const { http, server, announce } = await open(only, '/library?lens=all&preview=case-1')
    http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (_, command) => {
      const done = recordedAcknowledgement(only, {
        invalidation_sequences: [],
        schema_version: 'human-decision-ack-v2',
        actor: 'owner',
        application: 'apply',
        application_reason: null,
        decision_id: 'decision-1',
        destination: command.destination,
        occurred_at: 1,
        outcome: command.outcome,
        proposal_id: command.proposalId,
        review_case_id: 'case-1',
        selected_value: command.selectedValue ?? null,
        target_fingerprint: command.targetFingerprint,
      })
      if ('confirmation' in done && done.confirmation.status === 'confirmed')
        server.cases['case-1'] = done.confirmation.case
      return done
    })
    await user.click(await screen.findByRole('radio', { name: /New title/u }))
    await waitFor(() => expect(document.querySelector('.review-complete')).not.toBeNull())
    server.cases['case-1'] = { ...(server.cases['case-1'] ?? only), linkPending: dune }
    await announce({ topic: 'case', subject: 'case-1' })
    await screen.findByText(finding)
    expect(document.querySelector('.review-complete')).toBeNull()
  })
})

describe('when a work opened with no case is linked', () => {
  const address = { connection: 'primary', library: 'ebooks', item: 'item-9' }
  const caseless = {
    ...row,
    reviewCaseId: undefined,
    id: 'library_work_9',
    workId: 'library_work_9',
    detailKind: 'report',
    findOffered: true,
    detailUrl: '/api/v1/library/report?connection=primary&library=ebooks&item=item-9',
    link: { state: 'preparing', source: 'search', provider: 'hardcover' },
    summary: {
      state: 'no_decision_recorded',
      reason: 'Nothing to decide for this work.',
      fields: [],
    },
  } as unknown as LibraryWorkView
  const other = { ...row, id: 'case-3', reviewCaseId: 'case-3', workId: 'work-3', title: 'Other' }
  const used = { state: 'linked', source: 'search', provider: 'hardcover' } as const
  const nothing = 'Nothing to decide for this work.'

  const openWork = async (link: LibraryWorkView['link'] = caseless.link, opened = caseless) => {
    const updates = createLiveStream()
    const served = serve(waiting())
    const { http, server } = served
    server.works = [{ ...opened, link }, other]
    server.cases = { 'case-3': { ...detail, id: 'case-3', title: 'Other' } }
    // The lens the page shows; a search in every lens finds any of its works.
    const lens = { works: undefined as readonly LibraryWorkView[] | undefined }
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => ({
      ...library,
      works: search.q === address.item ? server.works : (lens.works ?? server.works),
    }))
    // The server says at once that a preparation has read the link, whatever
    // the list on screen still shows. Each preparation leaves its own report.
    const view: {
      state: NonNullable<LibraryWorkView['link']>['state'] | null
      report: string
    } = { state: link?.state ?? null, report: 'report-1' }
    http.getReportDetail = vi.fn(
      async () =>
        ({
          ...address,
          reportId: view.report,
          chapters: [],
          evidence: [],
          mediaHealth: [],
          sidecarsSetAside: [],
          coverPresent: false,
        }) as unknown as Awaited<ReturnType<ReviewHttp['getReportDetail']>>,
    )
    http.getOwnerLinkView = vi.fn<ReviewHttp['getOwnerLinkView']>(async () => ({
      schema_version: 'owner-link-view-v3',
      offered: true,
      link: view.state && linked({ state: view.state }),
      prefill: { title: 'A Book', authors: ['Ada'], isbn: null, asin: null },
      sources: [
        {
          provider: 'open_library' as const,
          lanes: ['title_authors' as const],
          marketplaces: null,
        },
      ],
    }))
    const searches = () =>
      vi.mocked(http.getLibrary).mock.calls.filter(([search]) => search.q === address.item).length
    const { router } = renderRoute('/library?lens=all&work=library_work_9', http, updates)
    const entry = await screen.findByRole('button', { name: /^Linked|^Find this book$/u })
    await waitFor(() => expect(document.querySelector('[data-restored-path]')).not.toBeNull())
    entry.focus()
    const given = (link: LibraryWorkView['link'] = used) => {
      const first = ready()
      server.cases['case-2'] = { ...first, target: { ...first.target, ...address } }
      view.state = used.state
      server.works = [
        { ...row, id: 'case-2', reviewCaseId: 'case-2', workId: 'library_work_9', link },
        other,
      ]
    }
    let sequence = 0
    const announce = (subject: string | null) =>
      act(() => {
        for (const frame of published(subject)) updates.announce({ ...frame, sequence: ++sequence })
      })
    return { http, server, lens, router, view, searches, given, announce }
  }

  it.each([
    ['', false],
    [', though the owner is idle', true],
  ])('brings its first case in place%s', async (_, idle) => {
    const { router, given, announce } = await openWork()
    const scrolled = vi.mocked(window.scrollTo).mockClear()
    if (idle) leaveIdle()
    given()
    const seen = await shownDuring(async () => {
      announce('case-2')
      await screen.findByRole('navigation', { name: 'Review fields' }, { timeout: 3_000 })
      // The pill of the new page, which is another element, has the focus.
      expect(document.activeElement).toHaveTextContent(/^Linked/u)
      await screen.findByRole('button', { name: 'Linked on Hardcover' })
    })
    expect(screen.getByRole('button', { name: 'Linked on Hardcover' })).toHaveFocus()
    expect(router.state.location.search).toMatchObject({ lens: 'all', preview: 'case-2' })
    expect(router.state.location.search.work).toBeUndefined()
    expect(screen.queryByText(nothing)).toBeNull()
    expect(seen).not.toContain('Loading selected work')
    expect(scrolled).not.toHaveBeenCalled()
  })

  it('brings the options of a recording whose running time only the owner accepted (#2220)', async () => {
    const { server, router, given, announce } = await openWork()
    given()
    server.cases['case-2'] = {
      ...closeLink,
      id: 'case-2',
      target: { ...closeLink.target, ...address },
    }
    announce('case-2')
    await screen.findByRole('navigation', { name: 'Review fields' }, { timeout: 3_000 })
    expect(router.state.location.search).toMatchObject({ lens: 'all', preview: 'case-2' })
    const user = userEvent.setup()
    await user.click(tab(/^Language/u))
    expect(within(canvas()).getByRole('radio', { name: /English/u })).toBeEnabled()
    await user.click(tab(/^Cover/u))
    expect(canvas()).toHaveTextContent('Switch suggested')
    expect(canvas()).toHaveTextContent('You can keep the current cover or choose another one.')
    expect(within(canvas()).getAllByRole('radio')).toHaveLength(3)
    expect(canvas()).toHaveTextContent(runningTimeLine)
  })

  it('finds its first case past a first page of works whose item ids contain its own', async () => {
    const { http, router, server, given, announce } = await openWork()
    leaveIdle()
    given()
    const asked: (string | undefined)[] = []
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => {
      if (search.q !== address.item) return { ...library, works: [other] }
      asked.push(search.cursor)
      return search.cursor === 'page-2'
        ? { ...library, works: server.works }
        : { ...library, works: [other], nextCursor: 'page-2' }
    })
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 3_000,
    })
    expect(asked.slice(0, 2)).toEqual([undefined, 'page-2'])
  })

  it('brings its first case though the lens it was opened in no longer lists it', async () => {
    const { router, lens, given, announce } = await openWork()
    given()
    lens.works = [other]
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 3_000,
    })
    expect(await screen.findByRole('navigation', { name: 'Review fields' })).toBeVisible()
    expect(document.activeElement).not.toBe(document.body)
  })

  it.each([
    ['stays listed', false],
    ['leaves the lens', true],
  ])('keeps focus off the page body when its focused row %s', async (_, leaves) => {
    const { router, lens, given, announce } = await openWork()
    screen.getByRole('button', { name: /^A Book\./u }).focus()
    given()
    if (leaves) lens.works = [other]
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 3_000,
    })
    if (leaves)
      await waitFor(() => expect(screen.queryByRole('button', { name: /^A Book\./u })).toBeNull())
    await act(() => new Promise((resolve) => setTimeout(resolve, 500)))
    if (leaves) expect(document.activeElement).not.toBe(document.body)
    else expect(screen.getByRole('button', { name: /^A Book\./u })).toHaveFocus()
  })

  it.each(hardToFind)('brings the first case of a work %s', async (_, item, page) => {
    const address = new URLSearchParams({ connection: 'primary', library: 'ebooks', item })
    const opened = { ...caseless, detailUrl: `/api/v1/library/report?${address}` }
    const { http, router, server, given, announce } = await openWork(caseless.link, opened)
    given()
    vi.mocked(http.getLibrary).mockImplementation(
      searchedOnPage(page, item, () => server.works, [opened, other]),
    )
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 4_000,
    })
  })

  it('waits for an open dialog before it replaces the page under it', async () => {
    const { router, given, announce } = await openWork()
    await userEvent.click(screen.getByRole('button', { name: 'Linked, preparing' }))
    const dialog = await screen.findByRole('dialog')
    given()
    announce('case-2')
    await act(() => new Promise((resolve) => setTimeout(resolve, 2_000)))
    expect(dialog).toBeInTheDocument()
    expect(router.state.location.search.preview).toBeUndefined()
    await userEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 4_000,
    })
    await waitFor(() => expect(document.activeElement).toHaveTextContent(/^Linked/u))
  }, 10_000)

  it('searches Library for its case only once its link is read, however many works change', async () => {
    const { http, router, view, searches, announce } = await openWork()
    // Idle, so the list on screen goes on saying the link is being prepared.
    leaveIdle()
    const asked = () => vi.mocked(http.getOwnerLinkView).mock.calls.length
    const elsewhere = async (subject: string | null) => {
      const before = asked()
      announce(subject)
      await waitFor(() => expect(asked()).toBe(before + 1), { timeout: 3_000 })
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
    }
    await elsewhere('case-31')
    await elsewhere('case-32')
    await elsewhere(null)
    expect(searches()).toBe(0)
    // Read, with no case: one search says so, and no later frame repeats it.
    view.state = used.state
    await elsewhere('case-33')
    expect(searches()).toBe(1)
    await elsewhere('case-34')
    await elsewhere(null)
    expect(searches()).toBe(1)
    expect(router.state.location.search.work).toBe('library_work_9')
    expect(http.getCaseDetail).not.toHaveBeenCalled()
  }, 20_000)

  it('brings a case a later preparation records under the same link, though its row is hidden', async () => {
    const { http, router, view, lens, searches, given, announce } = await openWork()
    leaveIdle()
    const asked = () => vi.mocked(http.getOwnerLinkView).mock.calls.length
    const settled = async (subject: string | null) => {
      const before = asked()
      announce(subject)
      await waitFor(() => expect(asked()).toBe(before + 1), { timeout: 3_000 })
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
    }
    view.state = used.state
    view.report = 'report-2'
    await settled(null)
    expect(searches()).toBe(1)
    // Other works' cases are no news of this one.
    await settled('case-33')
    expect(searches()).toBe(1)
    given()
    view.report = 'report-3'
    lens.works = [other]
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 3_000,
    })
    expect(searches()).toBe(2)
  }, 15_000)

  it('brings the case of a work linked while a search hides its row', async () => {
    const user = userEvent.setup()
    const { http, router, server, lens, view, searches, given, announce } = await openWork(null)
    lens.works = [other]
    await act(() =>
      router.navigate({
        to: '/library',
        search: { lens: 'all', q: 'other', work: 'library_work_9' },
      }),
    )
    await waitFor(() => expect(screen.queryByRole('button', { name: /^A Book\./u })).toBeNull())
    http.searchOwnerLink = vi.fn<ReviewHttp['searchOwnerLink']>(async () => ({
      schema_version: 'owner-search-v1',
      search_id: 'search-1',
      provider: 'open_library',
      lane: 'title_authors',
      marketplace: null,
      cards: [card({ title: 'Emma' })],
      more: false,
      dropped: 0,
    }))
    http.chooseOwnerLink = vi.fn<ReviewHttp['chooseOwnerLink']>(async () => {
      view.state = 'preparing'
      server.works = [caseless, other]
      return {
        action: 'link',
        link_row_id: `owner_link_${'b'.repeat(64)}`,
        scan_requested: true,
        schema_version: 'owner-link-change-v1',
      }
    })
    await user.click(screen.getByRole('button', { name: 'Find this book' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Emma' }))
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    expect(await screen.findByRole('button', { name: 'Linked, preparing' })).toHaveFocus()
    expect(searches()).toBe(0)
    given()
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 4_000,
    })
    expect(screen.queryByText(nothing)).toBeNull()
    expect(document.activeElement).toHaveTextContent(/^Linked/u)
  }, 15_000)

  it.each([
    ['its row has left the lens', false],
    ['the owner is idle and its row is still listed', true],
  ])(
    'brings a case its source gave only later, when %s',
    async (_, idle) => {
      const { http, router, server, lens, view, searches, given, announce } = await openWork()
      if (idle) leaveIdle()
      // The source did not answer, so the link was read and gave no case yet.
      view.state = 'waiting'
      server.works = [{ ...caseless, link: { ...used, state: 'waiting' } }, other]
      announce(null)
      await waitFor(() => expect(searches()).toBe(1), { timeout: 4_000 })
      if (!idle) await screen.findByRole('button', { name: 'Linked, waiting for Hardcover' })
      const listed = vi.mocked(http.getLibrary).mock.calls.length
      given()
      if (!idle) lens.works = [other]
      announce('case-2')
      await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
        timeout: 4_000,
      })
      expect(searches()).toBe(2)
      // It did not wait for, or depend on, the list on screen being read again.
      if (idle)
        expect(vi.mocked(http.getLibrary).mock.calls[listed]?.[0]).toMatchObject({
          q: address.item,
        })
      expect(screen.queryByText(nothing)).toBeNull()
      expect(document.activeElement).toHaveTextContent(/^Linked/u)
    },
    15_000,
  )

  it('never searches Library for an open work with no link', async () => {
    const { http, router, searches, announce } = await openWork(null)
    const asked = () => vi.mocked(http.getOwnerLinkView).mock.calls.length
    await waitFor(() => expect(asked()).toBe(1), { timeout: 3_000 })
    for (const subject of ['case-31', null]) {
      const before = asked()
      // Several at once, as a scan sends them, are one read of its own link.
      announce(subject)
      announce(subject)
      await waitFor(() => expect(asked()).toBe(before + 1), { timeout: 3_000 })
      await act(() => new Promise((resolve) => setTimeout(resolve, 100)))
      expect(asked()).toBe(before + 1)
    }
    expect(searches()).toBe(0)
    expect(router.state.location.search.work).toBe('library_work_9')
    expect(screen.getByText(nothing)).toBeVisible()
  }, 15_000)

  it('searches again when the case it found could not be read', async () => {
    const { http, router, searches, given, announce } = await openWork()
    leaveIdle()
    given()
    vi.mocked(http.getCaseDetail).mockRejectedValueOnce(new Error('unavailable'))
    announce('case-2')
    await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'), {
      timeout: 5_000,
    })
    expect(searches()).toBe(2)
  }, 10_000)

  it.each([
    ['another work', 'library_work_8', 'Eight'],
    ['a work Library does not list', 'library_work_missing', null],
    ['no selection', undefined, null],
  ])('moves route focus when the address changes to %s', async (_, next, title) => {
    const { server, router } = await openWork()
    const eight = { ...caseless, id: 'library_work_8', workId: 'library_work_8', title: 'Eight' }
    server.works = [caseless, eight, other]
    await act(() => router.navigate({ to: '/library', search: { lens: 'all', cursor: 'two' } }))
    await act(() =>
      router.navigate({
        to: '/library',
        search: { lens: 'all', cursor: 'two', work: 'library_work_9' },
      }),
    )
    const pill = await screen.findByRole('button', { name: 'Linked, preparing' })
    pill.focus()
    await act(() =>
      router.navigate({
        to: '/library',
        search: { lens: 'all', cursor: 'two', ...(next ? { work: next } : {}) },
      }),
    )
    const target = () => document.querySelector('#main-content [data-route-focus]')
    await waitFor(() => {
      if (title) expect(target()).toHaveTextContent(title)
      else expect(target()).toHaveClass('library-header')
      expect(target()).toHaveFocus()
    })
    expect(router.state.location.search.work).toBe(title ? next : undefined)
  })

  it('moves nothing once the owner is on another work', async () => {
    const { http, router, given, announce } = await openWork()
    given()
    // Its case is held until the owner has moved on.
    let answer: () => void = () => undefined
    const read = vi.mocked(http.getCaseDetail).getMockImplementation()
    if (!read) throw new Error('the case read is required')
    vi.mocked(http.getCaseDetail).mockImplementation(async (id, ...rest) => {
      if (id === 'case-2') await new Promise<void>((resolve) => (answer = resolve))
      return read(id, ...rest)
    })
    announce('case-2')
    await waitFor(
      () =>
        expect(http.getCaseDetail).toHaveBeenCalledWith(
          'case-2',
          expect.anything(),
          expect.anything(),
        ),
      { timeout: 3_000 },
    )
    await userEvent.click(screen.getByRole('button', { name: /^Other\./u }))
    await screen.findByRole('heading', { level: 2, name: 'Other' })
    // Opening the other work moves the focus once, to its header.
    await waitFor(() =>
      expect(document.querySelector('#main-content [data-route-focus]')).toHaveFocus(),
    )
    const focused = document.activeElement
    await act(async () => {
      answer()
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2))
    })
    expect(router.state.location.search.preview).toBe('case-3')
    expect(document.activeElement).toBe(focused)
  })

  it('keeps the page and its words when preparation gives it no case', async () => {
    const { http, server, router, view, announce } = await openWork()
    view.state = used.state
    server.works = [{ ...caseless, link: used }, other]
    announce(null)
    const pill = await screen.findByRole('button', { name: 'Linked on Hardcover' })
    expect(pill).toHaveFocus()
    expect(screen.getByText(nothing)).toBeVisible()
    expect(router.state.location.search.work).toBe('library_work_9')
    expect(http.getCaseDetail).not.toHaveBeenCalled()
  })
})
