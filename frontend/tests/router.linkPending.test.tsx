// A work open in Library while no preparation has read its current book link
// (#2219): its old options are gone, one line says why, and the new ones come
// in place.
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, onTestFinished, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { CaseDetailView, LibraryView, LibraryWorkView, ReviewHttp } from '../src/api/http'
import { coalesceMilliseconds, ownerIdleMilliseconds } from '../src/liveInvalidation'
import type { LiveUpdate } from '../src/liveUpdates'
import { linked } from './findThisBookFixtures'
import {
  createHttp,
  createLiveStream,
  detail,
  idlePreparation,
  library,
  loadRouteModules,
  recordedAcknowledgement,
  renderRoute,
} from './fixtures'

beforeAll(loadRouteModules)

type Pending = NonNullable<CaseDetailView['linkPending']>
const base = detail.fields[0]
const row = library.works[0]
if (!base || !row) throw new Error('the fixture requires one field and one work')

const dune: Pending = {
  link: { provider: 'hardcover', title: 'Dune', scope: 'work', identifier: null },
  preparationFailed: false,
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
    ['No options yet', { ...dune, preparationFailed: true }, idlePreparation],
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
      expect(answer).toHaveTextContent('Proposed value chosen')
      expect(answer).toHaveTextContent('Chosen valueNew House')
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
    await open(waiting({ link, preparationFailed: false }))
    expect(line()).toHaveTextContent(text)
  })

  it('answers no number, E or U key', async () => {
    const { http, server, router } = await open(waiting())
    for (const key of ['1', '2', '3', 'e', 'u']) fireEvent.keyDown(document.body, { key })
    expect(http.recordDecision).not.toHaveBeenCalled()
    expect(line()).toHaveTextContent(finding)
    expect(server.cases['case-1']?.linkPending).toEqual(dune)
    expect(router.state.location.search.field).toBe('description')
  })

  it('moves through fields and on to the next work with J and K', async () => {
    const updates = createLiveStream()
    const { http, server } = serve(waiting())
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

describe('when a preparation has read the link', () => {
  it('brings the new options in place, though the owner is idle', async () => {
    const { http, prepared, announce, router } = await open(waiting())
    const pill = await screen.findByRole('button', { name: /Linked, preparing/u })
    // The route's own first scroll and focus are done.
    await waitFor(() => expect(document.querySelector('[data-restored-path]')).not.toBeNull())
    pill.focus()
    const reads = vi.mocked(http.getLibrary).mock.calls.length
    const scrolled = vi.mocked(window.scrollTo).mockClear()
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
    // The list and the counts follow at once rather than after the idle bound.
    expect(vi.mocked(http.getLibrary).mock.calls.length).toBeGreaterThan(reads)
    expect(tab(/^Description/u)).toHaveTextContent('Description Needs you')
  })

  it('brings them on the fallback polling while live updates are down', async () => {
    const updates = createLiveStream()
    const { http, server, prepared } = serve(waiting())
    server.preparation = { ...idlePreparation, active: true }
    renderRoute('/library?lens=all&preview=case-1&field=description', http, updates)
    await screen.findByText(finding)
    act(() => updates.setState('degraded'))
    prepared()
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
    await screen.findByRole('heading', { level: 2, name: 'Other' })
    const focused = document.activeElement
    await act(async () => {
      answer('case-2')
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2))
    })
    expect(router.state.location.search.preview).toBe('case-3')
    expect(screen.getByRole('heading', { level: 2, name: 'Other' })).toBeVisible()
    expect(document.activeElement).toBe(focused)
  })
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
  ])(
    'says why a %s was not read, with the next step the work’s row gives',
    async (_, link, unused) => {
      const pending = { link, preparationFailed: false }
      const { server, announce } = await open(waiting(pending))
      server.cases['case-1'] = waiting({ ...pending, preparationFailed: true })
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
      // Queued again: no longer said to have failed.
      server.cases['case-1'] = waiting(pending)
      await announce(...published(null))
      await waitFor(() => expect(line()).toHaveClass('is-finding'), { timeout: 3_000 })
    },
  )

  it('promises no retry the work’s row does not give', async () => {
    const { http } = await open(waiting({ ...dune, preparationFailed: true }))
    expect(line()).toHaveTextContent(
      /^Preparation could not finish, so the book link is not used yet\.$/u,
    )
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('falls to the list’s own words when the work ends with no case', async () => {
    const { server, announce } = await open(waiting())
    delete server.cases['case-1']
    server.works = [
      { ...row, id: 'report-1', reviewCaseId: undefined } as unknown as LibraryWorkView,
    ]
    await announce(...published(null))
    expect(
      await screen.findByText('This work is not in the current list of works.', undefined, {
        timeout: 3_000,
      }),
    ).toBeVisible()
    expect(screen.queryByText(finding)).toBeNull()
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
    server.cases['case-1'] = waiting({ link: null, preparationFailed: false })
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
      server.cases['case-1'] = waiting({ link: null, preparationFailed: false })
      return {} as never
    })
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
    await user.click(await screen.findByRole('button', { name: /^Withdraw/u }))
    const confirm = screen.queryByRole('button', { name: /^Withdraw/u })
    if (confirm) await user.click(confirm)
    expect(await screen.findByText('Link withdrawn. Finding options again…')).toBeVisible()
  })

  it('reads the case again when only its row says the link is unread', async () => {
    // An identifiers file's frame names no work.
    const { server, announce } = await open(waiting(null))
    const file: Pending = {
      link: { provider: null, title: null, scope: 'edition', identifier: '9780441172719' },
      preparationFailed: false,
    }
    server.cases['case-1'] = waiting(file)
    server.works = [{ ...row, link: { state: 'preparing', source: 'file', provider: null } }]
    await announce({ topic: 'library', subject: null })
    expect(await screen.findByText('Finding options for ISBN 9780441172719…')).toBeVisible()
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
