import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { focusManager } from '@tanstack/react-query'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AmbiguousMutationError,
  ApiError,
  BuildMismatchError,
  CsrfRenewedError,
  NetworkUnavailableError,
  SessionExpiredError,
  UncertainMutationError,
} from '../src/api/http'
import type {
  ActivitySearch,
  ActivityView,
  PreparationView,
  ProviderThrottleEntry,
  ReviewHttp,
} from '../src/api/http'
import descriptionAdviceActivityFixture from './descriptionAdviceActivityFixture.json'
import { activityRoute, normalizeActivitySearch } from '../src/router'
import {
  writesFailingHeading,
  writesFailingParagraph,
  writesFailingPill,
} from '../src/routes/ActivityStatus'
import { formatDay, formatWhen } from '../src/dates'
import { languageName } from '../src/labels'
import { document as settingsDocument, view as settingsView } from './settingsFixtures'
import {
  activity,
  consentOf,
  createHttp,
  createLiveStream,
  idlePreparation,
  openActivityAuthority,
  permissionReadiness,
  readActivity,
  renderRoute,
  wholeText,
  loadRouteModules,
} from './fixtures'

beforeAll(loadRouteModules)

// A row's disclosure ends with the row's own time, as the row shows it.
const rowAt = (seconds: number) => formatWhen(seconds, new Date(), { dayShown: true })

it('keeps navigation available during initial Activity failure and retries the real read', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  let rejectRead!: (error: Error) => void
  http.getActivity = vi
    .fn<ReviewHttp['getActivity']>()
    .mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectRead = reject
        }),
    )
    .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    .mockResolvedValue(activity())
  renderRoute('/activity', http)
  expect(await screen.findByRole('heading', { name: 'Loading activity…' })).toBeVisible()
  expect(screen.getByRole('navigation', { name: 'Primary workspace' })).toBeVisible()
  await act(async () => rejectRead(new ApiError(503, 'unavailable')))
  expect(await screen.findByRole('heading', { name: 'Activity could not be loaded' })).toBeVisible()
  expect(screen.getByRole('link', { name: 'Library' })).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Try again' }))
  await waitFor(() => {
    expect(http.getActivity).toHaveBeenCalledTimes(2)
    expect(screen.getByRole('heading', { name: 'Activity could not be loaded' })).toBeVisible()
  })
  await user.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByRole('heading', { name: 'Activity' })).toBeVisible()
  expect(http.getActivity).toHaveBeenCalledTimes(3)
})

// #1756: a lost read says the server could not be reached, keeps the code out
// of the sentence, and Try again reads again.
it('explains a lost Activity read in plain words and retries it', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getActivity = vi
    .fn<ReviewHttp['getActivity']>()
    .mockRejectedValueOnce(new NetworkUnavailableError())
    .mockResolvedValue(activity())
  renderRoute('/activity', http)
  expect(await screen.findByRole('heading', { name: 'Activity could not be loaded' })).toBeVisible()
  expect(screen.getByRole('alert')).toHaveTextContent(
    'The server could not be reached. Check that Mechanical Librarian is running, then try again.',
  )
  expect(screen.queryByText(/Failed to fetch|Review API request failed/u)).toBeNull()
  expect(screen.getByText('network_unavailable').closest('details')).not.toHaveAttribute('open')
  await user.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByRole('heading', { name: 'Activity' })).toBeVisible()
  expect(http.getActivity).toHaveBeenCalledTimes(2)
})

// #1756: a signed-out failure offers Sign in again, back to this page, and a
// refusal offers nothing to retry.
it.each([
  [
    'signed out',
    new SessionExpiredError(),
    'Your session ended.',
    '401 · session_expired',
    'sign-in',
  ],
  [
    'refused',
    new ApiError(404, 'not_found'),
    'This page is not available.',
    '404 · not_found',
    'none',
  ],
] as const)(
  'shows the %s Activity failure with the right next step',
  async (_name, error, message, detail, action) => {
    // The real app's router uses the browser location; sign-in returns there.
    window.history.pushState({}, '', '/activity')
    const http = createHttp()
    http.getActivity = vi.fn<ReviewHttp['getActivity']>().mockRejectedValue(error)
    renderRoute('/activity', http)
    expect(
      await screen.findByRole('heading', { name: 'Activity could not be loaded' }),
    ).toBeVisible()
    expect(screen.getByRole('alert')).toHaveTextContent(message)
    expect(screen.getByText(detail).closest('details')).not.toHaveAttribute('open')
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    const signIn = screen.queryByRole('link', { name: 'Sign in again' })
    if (action === 'sign-in') expect(signIn).toHaveAttribute('href', '/login?next=%2Factivity')
    else expect(signIn).toBeNull()
    window.history.pushState({}, '', '/')
  },
)

describe('Activity route', () => {
  it('labels real description preparation results without relabeling policy records', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(readActivity(descriptionAdviceActivityFixture))
    renderRoute('/activity', http)
    const failed = await screen.findByText('Description advice could not be prepared')
    const failedRow = failed.closest('article')
    const completedRow = screen
      .getByText('Description advice prepared for review')
      .closest('article')
    if (!failedRow || !completedRow) throw new Error('Expected preparation rows')
    expect(within(failedRow).getByText('Description advice failed')).toBeVisible()
    expect(within(completedRow).getByText('Description advice completed')).toBeVisible()
    expect(screen.getAllByText('Completed')).toHaveLength(2)
    expect(screen.queryByText('Cover review completed')).toBeNull()
    expect(screen.queryByText('Cover review failed')).toBeNull()
  })

  it('notes beside a row what current state adds to its result (#1711)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          { event_id: 'owner-asked-again', note: 'asked_again', work_label: 'Asked Again Work' },
          {
            event_id: 'automatic-held',
            event_type: 'metadata',
            category: 'automatic',
            origin: 'automatic_policy',
            state: 'planned',
            note: 'held_back',
            work_label: 'Held Back Work',
          },
          { event_id: 'plain', work_label: 'Plain Work' },
        ],
      }),
    )
    renderRoute('/activity', http)
    const row = async (label: string) => {
      const article = (await screen.findByText(label)).closest('article')
      if (!article) throw new Error(`Expected the ${label} row`)
      return article
    }
    const asked = await row('Asked Again Work')
    const held = await row('Held Back Work')
    const plain = await row('Plain Work')
    // The recorded result stays; the note sits under it.
    expect(within(asked).getByText('Asked again')).toBeVisible()
    expect(within(held).getByText('Held back')).toBeVisible()
    expect(within(plain).queryByText(/Asked again|Held back/u)).toBeNull()
    // Details carries the sentence, and the disclosure names the note.
    await user.click(within(held).getByRole('button', { name: /held back/u }))
    expect(
      within(held).getByText(
        'Automatic is off, so this is not written until you turn it on again.',
      ),
    ).toBeVisible()
    await user.click(within(asked).getByRole('button', { name: /asked again/u }))
    expect(
      within(asked).getByText('This choice no longer counts, so the field asks you again.'),
    ).toBeVisible()
    expect(
      within(plain).getByRole('button', { name: /^Details for ISBN, Plain Work, / }),
    ).toBeVisible()
  })

  it.each([
    ['asked_again_choices', 'The choices changed after this choice, so the field asks you again.'],
    [
      'asked_again_value',
      'The value in Audiobookshelf changed after this choice, so the field asks you again.',
    ],
    [
      'asked_again_withdrawn',
      'You withdrew a later choice, so this one came back and the field asks you again.',
    ],
    [
      'asked_again_resume',
      'Resume automatic handling did not finish, so the field asks you again.',
    ],
    [
      'asked_again_retired',
      'This choice was not written before the upgrade, so the field asks you again.',
    ],
    ['asked_again', 'This choice no longer counts, so the field asks you again.'],
  ] as const)('says why the record asks again: %s (#2039)', async (note, sentence) => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({ events: [{ event_id: 'owner-asked', note, work_label: 'Asked Work' }] }),
    )
    renderRoute('/activity', http)
    const asked = (await screen.findByText('Asked Work')).closest('article')
    if (!asked) throw new Error('Expected the Asked Work row')
    // Every reason keeps the one short label; Details says why.
    expect(within(asked).getByText('Asked again')).toBeVisible()
    await user.click(within(asked).getByRole('button', { name: /asked again/u }))
    expect(within(asked).getByText(sentence)).toBeVisible()
  })

  it('notes an automatic choice a hold keeps unwritten as held by you', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          {
            event_id: 'automatic-held-by-you',
            event_type: 'metadata',
            category: 'automatic',
            origin: 'automatic_policy',
            state: 'recorded',
            note: 'held',
            work_label: 'Held Work',
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    const held = (await screen.findByText('Held Work')).closest('article')
    if (!held) throw new Error('Expected the Held Work row')
    expect(within(held).getByText('Recorded')).toBeVisible()
    expect(within(held).getByText('Held by you')).toBeVisible()
    await user.click(within(held).getByRole('button', { name: /held by you/u }))
    expect(
      within(held).getByText(
        'Your earlier choice holds this field, so this is not written until you choose Resume automatic handling.',
      ),
    ).toBeVisible()
  })

  const stoppedWrite = (
    note: 'retry_waiting' | 'retry_stopped' | 'retry_spent' | 'title_stopped',
  ) =>
    activity({
      events: [
        {
          event_id: 'effect_event_' + 'b'.repeat(64),
          transition_id: 'effect_plan_' + 'a'.repeat(64),
          change_id: 'effect_plan_' + 'a'.repeat(64),
          state: 'stale',
          failure: 'retry_exhausted',
          note,
          work_label: 'Stopped Work',
        },
      ],
    })
  const stoppedRow = async (user: ReturnType<typeof userEvent.setup>, note: RegExp) => {
    const row = (await screen.findByText('Stopped Work')).closest('article')
    if (!row) throw new Error('Expected the Stopped Work row')
    await user.click(within(row).getByRole('button', { name: note }))
    return row
  }

  it('says a stopped write waits to be tried again, with nothing to press (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('retry_waiting'))
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /waiting to retry/u)
    expect(within(row).getByText('Waiting to retry')).toBeVisible()
    expect(
      within(row).getByText('Mechanical Librarian tries this change again within a day.'),
    ).toBeVisible()
    expect(within(row).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('says a write with no room for another try waits to be chosen again (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('retry_spent'))
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /stopped trying/u)
    expect(within(row).getByText('Stopped trying')).toBeVisible()
    expect(
      within(row).getByText(
        'Mechanical Librarian stopped trying this change. Choose the field again from the work’s page.',
      ),
    ).toBeVisible()
    expect(within(row).queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(http.retryFieldEffect).not.toHaveBeenCalled()
  })

  it('says a stopped cover waits to be chosen again, with nothing to press (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          {
            event_id: 'effect_event_' + 'c'.repeat(64),
            transition_id: 'effect_plan_' + 'd'.repeat(64),
            change_id: 'effect_plan_' + 'd'.repeat(64),
            destination: 'cover',
            field_label: 'Cover',
            state: 'stale',
            failure: 'backup',
            note: 'cover_stopped',
            work_label: 'Stopped Cover Work',
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    const row = (await screen.findByText('Stopped Cover Work')).closest('article')
    if (!row) throw new Error('Expected the Stopped Cover Work row')
    expect(within(row).getByText('Stopped')).toBeVisible()
    await user.click(within(row).getByRole('button', { name: /, stopped,/u }))
    expect(
      within(row).getByText(
        'Mechanical Librarian stopped writing this cover. Choose the cover again from the work’s page.',
      ),
    ).toBeVisible()
    expect(within(row).queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(http.retryFieldEffect).not.toHaveBeenCalled()
  })

  it('says a title left unwritten when its pair stopped waits to be chosen (#2270)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('title_stopped'))
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /, stopped,/u)
    expect(within(row).getByText('Stopped')).toBeVisible()
    expect(
      within(row).getByText(
        'Mechanical Librarian stopped writing this title when its write with the subtitle stopped. Choose the title again from the work’s page.',
      ),
    ).toBeVisible()
    expect(within(row).queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(http.retryFieldEffect).not.toHaveBeenCalled()
  })

  it('tries a write that stopped trying once more from its Details (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('retry_stopped'))
    let answer: (() => void) | undefined
    vi.mocked(http.retryFieldEffect).mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          answer = resolve
        }),
    )
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /stopped trying/u)
    expect(within(row).getByText('Stopped trying')).toBeVisible()
    expect(
      within(row).getByText(
        'Mechanical Librarian tried this change 12 times and stopped. Try it again, or choose the field again.',
      ),
    ).toBeVisible()
    const reads = vi.mocked(http.getActivity).mock.calls.length
    const press = within(row).getByRole('button', { name: 'Try again' })
    await user.click(press)
    expect(press).toHaveTextContent('Trying again…')
    expect(press).toHaveAttribute('aria-disabled', 'true')
    // A second press while the first is sending sends nothing.
    await user.click(press)
    expect(http.retryFieldEffect).toHaveBeenCalledOnce()
    expect(http.retryFieldEffect).toHaveBeenCalledWith('effect_plan_' + 'a'.repeat(64))
    await act(async () => answer?.())
    await waitFor(() =>
      expect(vi.mocked(http.getActivity).mock.calls.length).toBeGreaterThan(reads),
    )
    expect(within(row).queryByRole('alert')).toBeNull()
  })

  it('says a Try again on an earlier build was not sent, with Reload (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('retry_stopped'))
    vi.mocked(http.retryFieldEffect).mockRejectedValue(new BuildMismatchError())
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /stopped trying/u)
    await user.click(within(row).getByRole('button', { name: 'Try again' }))
    expect(await within(row).findByText('This change was not tried again.')).toBeVisible()
    expect(within(row).getByRole('button', { name: 'Reload' })).toHaveFocus()
    expect(within(row).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it("moves focus to the row's Details once Try again has worked (#2245)", async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let retried = false
    vi.mocked(http.getActivity).mockImplementation(() =>
      Promise.resolve(
        retried
          ? activity({
              events: [
                {
                  event_id: 'effect_event_' + 'e'.repeat(64),
                  transition_id: 'effect_plan_' + 'a'.repeat(64),
                  change_id: 'effect_plan_' + 'a'.repeat(64),
                  state: 'verified',
                  work_label: 'Stopped Work',
                },
              ],
            })
          : stoppedWrite('retry_stopped'),
      ),
    )
    vi.mocked(http.retryFieldEffect).mockImplementation(() => {
      retried = true
      return Promise.resolve()
    })
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /stopped trying/u)
    await user.click(within(row).getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull())
    const details = await waitFor(() => {
      const control = document.querySelector<HTMLElement>(
        `[data-activity-focus="details-effect_plan_${'a'.repeat(64)}"]`,
      )
      expect(control).not.toBeNull()
      expect(control).toHaveFocus()
      return control
    })
    expect(details).not.toBe(document.getElementById('activity-ledger-title'))
  })

  it.each([
    [
      'a refusal',
      new ApiError(409, 'not_retryable'),
      'Mechanical Librarian cannot try this change again. Choose the field again.',
    ],
    ['no answer', new AmbiguousMutationError(), 'No answer came back. Try again.'],
    ['a server failure', new ApiError(503, 'persistence'), 'No answer came back. Try again.'],
  ])('says so when Try again meets %s (#2245)', async (_name, failure, line) => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(stoppedWrite('retry_stopped'))
    vi.mocked(http.retryFieldEffect).mockRejectedValue(failure)
    renderRoute('/activity', http)
    const row = await stoppedRow(user, /stopped trying/u)
    await user.click(within(row).getByRole('button', { name: 'Try again' }))
    expect(await within(row).findByRole('alert')).toHaveTextContent(line)
    expect(within(row).getByRole('button', { name: 'Try again' })).not.toHaveAttribute(
      'aria-disabled',
    )
  })

  it('retains authored preparation provenance without offering another choice interface', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          {
            event_id: 'description-attempt-synthetic',
            destination: 'description',
            field_label: 'Description',
            state: 'succeeded',
            origin: 'adviser',
            event_type: 'metadata',
            category: 'automatic',
            change: 'Description advice prepared for review',
            change_detail: 'Description advice prepared for review',
            evidence: [
              {
                label: 'Application',
                value:
                  'Preparation grants no write authority. Review current Description choices in Library.',
              },
              { label: 'Provenance', value: 'Advised · Authored content' },
              { label: 'Adviser', value: 'codex · synthetic-model' },
            ],
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    await screen.findByText('Description advice prepared for review')
    await user.click(screen.getByRole('button', { name: /^Details for /u }))
    expect(screen.getByText('Advised · Authored content')).toBeVisible()
    expect(screen.getByText('codex · synthetic-model')).toBeVisible()
    expect(screen.getByText(/Preparation grants no write authority/)).toBeVisible()
    expect(screen.queryByRole('button', { name: /Choose advised|Retry description/ })).toBeNull()
    expect(screen.queryByRole('radio', { name: /Choose advised/ })).toBeNull()
  })

  it("shows a description's formatting in Activity values, including a cut value", async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          {
            event_id: 'description-write-formatted',
            destination: 'description',
            field_label: 'Description',
            state: 'succeeded',
            origin: 'owner',
            event_type: 'metadata',
            category: 'automatic',
            change: 'Description changed',
            change_detail: 'Description changed',
            evidence: [
              {
                label: 'Previous value',
                value: 'Old words',
                formatted: '<p>Old <b>words</b></p>',
              },
              // The server cuts a long copy as a copy, well nested (#2003).
              {
                label: 'New value',
                value: `New words • More ${'w'.repeat(473)} …`,
                formatted: `<p>New <i>words</i></p><p>More ${'w'.repeat(473)} …</p>`,
              },
              {
                label: 'Selected description',
                value: 'Chosen text',
                formatted: '<p>Chosen <b>text</b></p>',
              },
              // A visible text holding literal markup, with no copy, is text.
              { label: 'Current value', value: 'Literal <b>tags</b> stay' },
              { label: 'Provenance', value: 'Advised · <b>Authored</b> content' },
            ],
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    await screen.findByText('Description changed')
    await user.click(screen.getByRole('button', { name: /^Details for /u }))
    const values = [...document.querySelectorAll('dd .description-formatted')]
    expect(values.map((node) => node.innerHTML)).toEqual([
      '<p>Old <strong>words</strong></p>',
      `<p>New <em>words</em></p><p>More ${'w'.repeat(473)} …</p>`,
      '<p>Chosen <strong>text</strong></p>',
    ])
    expect(screen.getByText('Literal <b>tags</b> stay').closest('dd')).not.toBeNull()
    expect(document.querySelectorAll('dd strong')).toHaveLength(2)
  })

  it('leaves other evidence labels as text', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        events: [
          {
            event_id: 'description-provenance-markup',
            destination: 'description',
            field_label: 'Description',
            state: 'succeeded',
            origin: 'adviser',
            event_type: 'metadata',
            category: 'automatic',
            change: 'Description advice prepared for review',
            change_detail: 'Description advice prepared for review',
            evidence: [{ label: 'Provenance', value: 'Advised · <b>Authored</b> content' }],
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    await screen.findByText('Description advice prepared for review')
    await user.click(screen.getByRole('button', { name: /^Details for /u }))
    expect(screen.getByText('Advised · <b>Authored</b> content')).toBeVisible()
    expect(document.querySelector('dd .description-formatted, dd strong')).toBeNull()
  })

  it('polls idle Activity while mounted and tears the poll down after navigation', async () => {
    vi.useFakeTimers()
    try {
      const http = createHttp()
      const { router, queryClient } = renderRoute('/activity', http)
      await vi.waitFor(() => expect(http.getActivity).toHaveBeenCalledOnce())

      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_100)
      })
      await vi.waitFor(() => expect(http.getActivity).toHaveBeenCalledTimes(2))
      await act(async () => {
        await router.navigate({ to: '/library', search: { lens: 'all' } })
      })
      // Awaiting `navigate` resolves the router, not React's passive-effect
      // cleanup, and it is that cleanup which unsubscribes the Activity query
      // observer and clears its poll interval. Wait for the observer to go
      // rather than assuming the navigation await was enough: on a cold module
      // it is not, and the count then measures a route that is still polling.
      await vi.waitFor(() => {
        const entries = queryClient
          .getQueryCache()
          .getAll()
          .filter((entry) => entry.queryKey[0] === 'activity')
        // The Activity route's own ledger query -- the one carrying its search
        // in the key -- must have no observers left. Library keeps a second,
        // compact activity read for its write handoff, which is a different
        // query on a slower cadence and is not what this measures.
        expect(
          entries
            .filter((entry) => entry.queryKey.length > 2)
            .every((entry) => entry.getObserversCount() === 0),
        ).toBe(true)
        // That compact read has also settled, so the count captured next
        // measures a cadence rather than someone's first fetch.
        expect(entries.every((entry) => entry.state.fetchStatus === 'idle')).toBe(true)
      })
      const callsAfterNavigation = vi.mocked(http.getActivity).mock.calls.length

      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_100)
      })

      expect(http.getActivity).toHaveBeenCalledTimes(callsAfterNavigation)
    } finally {
      vi.useRealTimers()
    }
  })

  it('offers incremental consent from the status section, outside the authority disclosure', async () => {
    const user = userEvent.setup()
    const initial = activity({
      prepared: { automatic: 1, human: 1, total: 2, stale_manifest: 0 },
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 1, human: 1, total: 2, stale_manifest: 0 },
        },
      ],
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'partially_allowed',
          destinations: [
            { destination: 'authors', state: 'allowed', consented: false, prepared: 0 },
            {
              destination: 'subtitle',
              state: 'field_unavailable',
              consented: false,
              prepared: 0,
            },
            { destination: 'title', state: 'allowed', consented: true, prepared: 0 },
          ],
        },
      ],
      events: [],
      paused: false,
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
    }
    renderRoute('/activity', http)

    const consentTrigger = await screen.findByRole('button', { name: 'Review write permissions' })
    expect(consentTrigger.closest('details')).toBeNull()
    expect(consentTrigger.closest('.activity-write-summary')).not.toBeNull()
    expect(consentTrigger).toHaveAttribute('aria-expanded', 'false')
    expect(consentTrigger).toHaveAttribute('aria-controls', 'activity-consent')
    await user.click(consentTrigger)
    expect(screen.getByRole('heading', { name: 'Write permissions' })).toBeVisible()
    // Confirm is the filled primary beside a plain Cancel (#1289).
    const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
    await waitFor(() => expect(confirm).toBeDisabled())
    expect(confirm).toHaveClass('button-primary')
    expect(screen.getByRole('button', { name: 'Cancel' })).not.toHaveClass('button-primary')
  })

  it.each([
    ['a build mismatch', new BuildMismatchError()],
    ['a gateway failure', new ApiError(504, 'gateway_timeout')],
    ['a bad gateway', new ApiError(502, 'bad_gateway')],
  ])(
    'reconciles %s after a committed pause without claiming it failed safely',
    async (_name, failure) => {
      const user = userEvent.setup()
      const initial: ActivityView = activity({
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      })
      let current = initial
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => current),
        activityCommand: vi.fn(async () => {
          throw failure
        }),
      }
      renderRoute('/activity', http)
      await openActivityAuthority(user)
      current = { ...initial, paused: true }
      await user.click(screen.getByRole('button', { name: 'Pause writes' }))

      await waitFor(() =>
        expect(screen.getByRole('alert')).toHaveTextContent('The change was made.'),
      )
      expect(screen.getByRole('alert')).not.toHaveTextContent('failed safely')
      expect(http.activityCommand).toHaveBeenCalledOnce()
      expect(http.getActivity).toHaveBeenCalledTimes(2)
    },
  )

  it.each([
    ['applied', true, 'The change was made.'],
    [
      'unconfirmed',
      false,
      'No answer came back. Check whether the change was made before trying again.',
    ],
  ])('reconciles an ambiguous pause as %s without resending it', async (_name, paused, message) => {
    const user = userEvent.setup()
    const initial: ActivityView = activity({
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
    })
    let current = initial
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => current),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(current)),
      activityCommand: vi.fn(async () => {
        throw new AmbiguousMutationError()
      }),
    }
    renderRoute('/activity', http)
    await openActivityAuthority(user)
    current = { ...initial, paused }
    await user.click(screen.getByRole('button', { name: 'Pause writes' }))

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(message))
    expect(http.activityCommand).toHaveBeenCalledOnce()
    expect(http.getActivity).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['applied', [], 'The change was made.'],
    [
      'unconfirmed',
      [{ connection: 'primary', library: 'fiction', prepared: null }],
      'No answer came back. Check whether the change was made before trying again.',
    ],
  ])(
    'reconciles an undecodable revoke answer as %s without resending it (#1691)',
    async (_name, enabledAfter, message) => {
      const user = userEvent.setup()
      const initial: ActivityView = activity({
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      })
      let current = initial
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => current),
        getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(current)),
        activityCommand: vi.fn(async () => {
          throw new UncertainMutationError({
            operation: 'POST /api/v1/activity/{connection}/{library}/revoke',
            responseStatus: 200,
            at: '/invented',
            reason: 'unknown_key',
          })
        }),
      }
      renderRoute('/activity', http)
      await openActivityAuthority(user)
      current = { ...initial, enabled_libraries: enabledAfter }
      await user.click(screen.getByRole('button', { name: 'Remove write permission for fiction' }))

      await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(message))
      expect(http.activityCommand).toHaveBeenCalledOnce()
      expect(http.activityCommand).toHaveBeenCalledWith(
        'activity/primary/fiction/revoke',
        undefined,
      )
      expect(http.getActivity).toHaveBeenCalledTimes(2)
    },
  )

  it('reports an unresolved ambiguous pause without calling it safe or resending it', async () => {
    const user = userEvent.setup()
    const initial: ActivityView = activity({
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
    })
    let available = true
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => {
        if (!available) throw new Error('offline')
        return initial
      }),
      activityCommand: vi.fn(async () => {
        throw new AmbiguousMutationError()
      }),
    }
    renderRoute('/activity', http)
    await openActivityAuthority(user)
    available = false
    await user.click(screen.getByRole('button', { name: 'Pause writes' }))

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'No answer came back. Check whether the change was made before trying again.',
      ),
    )
    expect(http.activityCommand).toHaveBeenCalledOnce()
  })

  it('asks for a second press after a refreshed session without resending the pause', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        }),
      ),
      activityCommand: vi.fn(async () => {
        throw new CsrfRenewedError()
      }),
    }
    renderRoute('/activity', http)
    await openActivityAuthority(user)
    await user.click(screen.getByRole('button', { name: 'Pause writes' }))

    const authority = screen.getByLabelText('Write controls')
    await waitFor(() =>
      expect(within(authority).getByRole('alert')).toHaveTextContent(
        /^Your session was refreshed\. Press again\.$/,
      ),
    )
    expect(within(authority).getByRole('alert')).toHaveFocus()
    expect(screen.getAllByRole('alert')).toHaveLength(1)
    expect(http.activityCommand).toHaveBeenCalledOnce()
  })

  it('announces a successful pause through a status line already present beside the controls', async () => {
    const user = userEvent.setup()
    let release: (() => void) | undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        }),
      ),
      activityCommand: vi.fn(
        () =>
          new Promise<undefined>((resolve) => {
            release = () => resolve(undefined)
          }),
      ),
    }
    renderRoute('/activity', http)
    await openActivityAuthority(user)
    // Mounted from the first render, not created by the press it reports.
    const authority = screen.getByLabelText('Write controls')
    const line = within(authority).getByRole('status')
    expect(line).toHaveClass('activity-command-status')
    expect(line).toBeEmptyDOMElement()
    await user.click(screen.getByRole('button', { name: 'Pause writes' }))

    expect(within(authority).getByRole('status')).toBe(line)
    expect(line).toBeEmptyDOMElement()
    if (!release) throw new Error('pause must be pending')
    release()
    await waitFor(() => expect(line).toHaveTextContent('The change was made.'))
    expect(within(authority).getByRole('status')).toBe(line)
  })

  it('keeps the reviewed consent selection after a refreshed session so one more press confirms', async () => {
    const user = userEvent.setup()
    const initial: ActivityView = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 0, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      // The verification read on Confirm states the basis that was checked.
      getActivityConsent: vi.fn(async () => consentOf(initial)),
      activityCommand: vi
        .fn<ReviewHttp['activityCommand']>()
        .mockRejectedValueOnce(new CsrfRenewedError())
        .mockResolvedValueOnce(undefined),
    }
    renderRoute('/activity#activity-consent', http)
    const library = await screen.findByRole('checkbox')
    await user.click(library)
    const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
    await user.click(confirm)

    const consent = document.getElementById('activity-consent')
    if (!consent) throw new Error('consent review must stay open')
    await waitFor(() =>
      expect(within(consent).getByRole('alert')).toHaveTextContent(
        /^Your session was refreshed\. Press again\.$/,
      ),
    )
    expect(within(consent).getByRole('checkbox')).toBeChecked()
    expect(confirm).toBeEnabled()
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
    await user.click(confirm)
    await waitFor(() => expect(http.activityCommand).toHaveBeenCalledTimes(2))
    expect(http.activityCommand).toHaveBeenLastCalledWith('activity/consent', {
      grants: [{ library: 'fiction', destinations: ['title'] }],
    })
    expect(await screen.findByText('The change was made.')).toBeInTheDocument()
  })

  // A lost answer, and a committed answer the browser cannot read (#1691).
  it.each([
    ['a lost answer', new AmbiguousMutationError()],
    [
      'an undecodable answer',
      new UncertainMutationError({
        operation: 'POST /api/v1/activity/consent',
        responseStatus: 200,
        at: '/invented',
        reason: 'unknown_key',
      }),
    ],
  ])('keeps ambiguous consent unconfirmed without resending after %s', async (_name, failure) => {
    const user = userEvent.setup()
    const initial: ActivityView = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 0, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
    })
    let current = initial
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => current),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(current)),
      // The read on Confirm sees the reviewed basis, so the ambiguous POST is reached.
      getActivityConsent: vi.fn(async () => consentOf(initial)),
      activityCommand: vi.fn(async () => {
        throw failure
      }),
    }
    const { router } = renderRoute('/activity#activity-consent', http)
    await user.click(await screen.findByRole('checkbox'))
    current = { ...initial, capabilities: [] }
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'No answer came back. Check whether the change was made before trying again.',
      ),
    )
    expect(http.activityCommand).toHaveBeenCalledOnce()
    expect(router.state.location.hash).toBe('activity-consent')
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeVisible()
  })

  it('clears protected consent selection when current eligibility changes', async () => {
    const user = userEvent.setup()
    const partial: ActivityView = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      enabled_libraries: [],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
    })
    let current = partial
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => current),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(current)),
    }
    const { queryClient } = renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const choice = await screen.findByRole('checkbox')
    await user.click(choice)
    expect(choice).toBeChecked()

    current = {
      ...partial,
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: true, prepared: 0 }],
        },
      ],
    }
    await queryClient.invalidateQueries({ queryKey: ['activity'] })
    await waitFor(() => expect(screen.queryByRole('checkbox')).toBeNull())
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
    // The discard says why, in the panel's own status line, and focus that
    // fell with the checkbox lands on the control that starts the next check.
    const review = screen.getByRole('region', { name: 'Write permissions' })
    expect(within(review).getByRole('status')).toHaveTextContent(
      /^Your library settings changed\. Check write permissions again\.$/,
    )
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Check write permissions' })).toHaveFocus(),
    )

    current = partial
    await queryClient.invalidateQueries({ queryKey: ['activity'] })
    await user.click(screen.getByRole('button', { name: 'Check write permissions' }))
    const restored = await screen.findByRole('checkbox')
    expect(restored).toBeEnabled()
    expect(restored).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
  })

  it('keeps unavailable consent disabled in the protected authority view', async () => {
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'blocked',
          prepared: { automatic: 2, human: 0, total: 2, stale_manifest: 0 },
        },
      ],
      enabled_libraries: [],
      capabilities: [
        {
          connection: 'primary',
          library: 'blocked',
          state: 'connection_unavailable',
          destinations: [
            {
              destination: 'authors',
              state: 'connection_unavailable',
              consented: false,
              prepared: 0,
            },
            {
              destination: 'title',
              state: 'connection_unavailable',
              consented: false,
              prepared: 0,
            },
          ],
        },
      ],
      events: [],
      paused: false,
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
    }
    renderRoute('/activity', http)

    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(await screen.findByRole('checkbox')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
  })

  it('bounds unknown ledger types neutrally', async () => {
    const unknown = 'unexpected_origin_' + 'x'.repeat(100)
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          configured_libraries: [],
          enabled_libraries: [],
          capabilities: [],
          paused: false,
          events: [
            {
              work_id: 'book-1',
              library: 'fiction',
              destination: 'title',
              state: 'verified',
              origin: 'automatic_policy',
              occurred_at: null,
              failure: null,
              work_label: 'Work details unavailable',
            },
            {
              event_type: 'unknown',
              category: 'recovery',
              change: 'Recorded',
              change_detail: 'Recorded',
              work_id: 'book-2',
              library: 'fiction',
              destination: 'subtitle',
              state: 'stale',
              origin: unknown,
              occurred_at: null,
              failure: null,
              work_label: 'Work details unavailable',
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    // An unclassifiable record reads as Recovery rather than as the internal
    // origin token it arrived with, which is never shown at all.
    const rows = await screen.findAllByText('Hold or retry')
    expect(rows.some((node) => node.className.includes('cm-activity-category'))).toBe(true)
    expect(document.body.textContent).not.toContain(unknown)
  })

  it.each([
    [
      'prepared',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        events: [{ work_label: 'Prepared work', state: 'planned' }],
      },
      'Planned',
    ],
    [
      'applying',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Applying work', state: 'applying' }],
      },
      'Writing',
    ],
    [
      'waiting',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Waiting work', state: 'retryable' }],
      },
      'Waiting to retry',
    ],
    [
      'stale',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Stale work', state: 'stale' }],
      },
      'Closed',
    ],
    [
      'item changed',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Changed work', state: 'stale', failure: 'target_changed' }],
      },
      'Closed because the work changed',
    ],
    [
      'connection-waiting',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Unreached work', state: 'stale', failure: 'connection' }],
      },
      'Waiting to retry',
    ],
    [
      'connection-exhausted',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Exhausted work', state: 'stale', failure: 'connection_exhausted' }],
      },
      'Closed',
    ],
    [
      'stopped',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Stopped work', state: 'abandoned' }],
      },
      'Stopped',
    ],
    [
      'verified',
      {
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        events: [{ work_label: 'Verified work', state: 'verified' }],
      },
      'Written and checked',
    ],
    [
      'no change',
      {
        events: [
          { work_label: 'Unchanged work', state: 'no_change_required', origin: 'automatic_policy' },
        ],
      },
      'No change needed',
    ],
    [
      'accepted',
      { events: [{ work_label: 'Accepted work', state: 'accept', origin: 'human' }] },
      'Accepted',
    ],
    [
      'kept current',
      { events: [{ work_label: 'Kept work', state: 'keep_current', origin: 'human' }] },
      'Kept current',
    ],
    [
      'went back on a write',
      {
        events: [
          {
            work_label: 'Went back work',
            state: 'went_back',
            origin: 'human',
            change: 'Anarres → The Dispossessed',
          },
        ],
      },
      // A keep that went back on the case's own write never reads Kept (#1523).
      'Went back',
    ],
    [
      'rejected',
      { events: [{ work_label: 'Rejected work', state: 'reject', origin: 'human' }] },
      'Rejected',
    ],
    [
      'owner-entered',
      { events: [{ work_label: 'Entered work', state: 'owner_entered', origin: 'human' }] },
      'Entered by you',
    ],
    [
      'withdrawn',
      {
        events: [
          {
            work_label: 'Withdrawn work',
            state: 'withdraw',
            origin: 'human',
            change: 'Withdrawn',
          },
        ],
      },
      // The server's change already says Withdrawn; the result does not
      // repeat it (#1286).
      'Recorded',
    ],
    [
      'completed automatic cover advice',
      {
        events: [
          {
            work_label: 'Cover work',
            destination: 'cover',
            state: 'completed',
            origin: 'automatic_pipeline',
          },
        ],
      },
      'Cover review completed',
    ],
    [
      'unavailable owner cover retry',
      {
        events: [
          {
            work_label: 'Cover work',
            destination: 'cover',
            state: 'unavailable',
            origin: 'owner_retry',
          },
        ],
      },
      'Cover review unavailable',
    ],
    [
      'failed owner cover retry',
      {
        events: [
          {
            work_label: 'Cover work',
            destination: 'cover',
            state: 'failed',
            origin: 'owner_retry',
          },
        ],
      },
      'Cover review failed',
    ],
    // The server's change already says Pinned or Unpinned; the result does
    // not repeat it (#1346).
    [
      'pinned',
      { events: [{ work_label: 'Pinned work', state: 'pin', origin: 'human', change: 'Pinned' }] },
      'Recorded',
    ],
    [
      'unpinned',
      {
        events: [
          { work_label: 'Unpinned work', state: 'unpin', origin: 'human', change: 'Unpinned' },
        ],
      },
      'Recorded',
    ],
  ])('keeps the protected ledger row truthful for %s work', async (_name, current, rowStatus) => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity(current)),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'No action needed' })).toBeVisible()
    expect(screen.getAllByText(rowStatus).at(-1)).toBeVisible()
    const change =
      current.events[0] && 'change' in current.events[0] ? current.events[0].change : ''
    if (change) expect(screen.getAllByText(change)).toHaveLength(1)
  })

  it.each([
    [
      1,
      'A stopped change needs you',
      'This change won’t retry on its own. Open Details to see what to do.',
    ],
    [
      2,
      '2 stopped changes need you',
      'These changes won’t retry on their own. Open Details to see what to do.',
    ],
  ])(
    'never reads calm while %i changes wait on the owner',
    async (owner_action_required, heading, detail) => {
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => activity({ owner_action_required })),
      }
      renderRoute('/activity', http)

      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      expect(screen.getByText(detail)).toBeVisible()
      expect(screen.getByText('Action needed')).toBeVisible()
      expect(screen.queryByText('No action needed')).toBeNull()
      expect(screen.queryByRole('heading', { name: 'No action needed' })).toBeNull()
    },
  )

  it.each([
    ['alone', {}, false],
    ['while writes are paused', { paused: true }, false],
    ['while a connection notice holds', {}, true],
  ] as const)(
    'says once that writes are failing %s (#2711, #2752)',
    async (_name, rest, notice) => {
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => activity({ ...rest, writes_failing: true })),
      }
      if (notice) vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('paused'))
      renderRoute('/activity', http)

      expect(await screen.findByRole('heading', { name: writesFailingHeading })).toBeVisible()
      expect(
        screen.getAllByText(
          'Writes have kept failing for at least 30 minutes. Nothing is being written to Audiobookshelf. Mechanical Librarian tries again every few seconds, and writes the waiting changes once a try works. Things to check: the disk that holds /data has free space, and no other program has the database open. The container log names the error on a line marked field_application_pass_failed.',
        ),
      ).toHaveLength(1)
      expect(screen.getAllByText(writesFailingPill)).toHaveLength(1)
      expect(screen.queryByText('No action needed')).toBeNull()
    },
  )

  it.each([
    [1, '1 change waits until its work is prepared again. Resume preparation to continue.'],
    [2, '2 changes wait until their works are prepared again. Resume preparation to continue.'],
  ])('says %i changes wait for paused preparation (#2260)', async (waiting, paragraph) => {
    const http = preparationHttp(waiting)
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Preparation is paused' })).toBeVisible()
    expect(screen.getAllByText(paragraph)).toHaveLength(1)
    expect(screen.getAllByText('Preparation paused')).toHaveLength(1)
    expect(screen.queryByText('No action needed')).toBeNull()
  })

  it('resumes paused preparation from the status, which then takes focus (#2260)', async () => {
    const user = userEvent.setup()
    const http = preparationHttp(2)
    const running = { ...(await http.getPreparation()), paused: false }
    renderRoute('/activity', http)

    const resume = await screen.findByRole('button', { name: 'Resume preparation' })
    vi.mocked(http.preparationAction).mockRejectedValueOnce(new Error('offline'))
    await user.click(resume)
    expect(await screen.findByRole('alert')).toBeVisible()
    expect(resume).toHaveFocus()

    vi.mocked(http.getPreparation).mockResolvedValue(running)
    await user.click(resume)
    expect(vi.mocked(http.preparationAction).mock.calls).toEqual([['resume'], ['resume']])
    const heading = await screen.findByRole('heading', { name: 'No action needed' })
    expect(screen.queryByRole('button', { name: 'Resume preparation' })).toBeNull()
    expect(heading).toHaveFocus()
  })

  it('gives focus to the page when resuming takes the whole status away (#2260)', async () => {
    const user = userEvent.setup()
    // The write card says what waits for permission, so paused preparation is
    // all the status has to say.
    const view = activity({
      configured_libraries: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
      })),
      capabilities: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        state: 'allowed',
        destinations: [
          { destination: 'title', state: 'allowed', consented: library === 'fiction', prepared: 1 },
        ],
      })),
      consented_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      waiting: { ...activity().waiting, awaiting_permission: 1, awaiting_preparation: 1 },
    })
    const http: ReviewHttp = {
      ...preparationHttp(1),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
      getActivityConsent: vi.fn(async () => consentOf(view)),
    }
    const running = { ...(await http.getPreparation()), paused: false }
    renderRoute('/activity', http)

    const resume = await screen.findByRole('button', { name: 'Resume preparation' })
    expect(document.getElementById('activity-status-title')).toBeVisible()
    vi.mocked(http.getPreparation).mockResolvedValue(running)
    await user.click(resume)
    await waitFor(() => expect(resume).not.toBeInTheDocument())
    expect(document.getElementById('activity-status-title')).toBeNull()
    expect(document.querySelector('[data-route-focus]')).toHaveFocus()
  })

  it('drops a press in the masthead while Activity’s resume is under way (#2260)', async () => {
    const user = userEvent.setup()
    const http = preparationHttp(2)
    const paused: PreparationView = {
      ...(await http.getPreparation()),
      libraries: [
        {
          blocked: 0,
          recorded: 0,
          not_matched: 0,
          checked: 0,
          connection: 'primary',
          library: 'books',
          library_id: 'books',
          ready: 0,
          rescan_requested: false,
          discovery_failure: null,
          next_scan_at: null,
          scan_id: null,
          state: 'idle',
          total: 0,
          stages: [],
        },
      ],
    }
    vi.mocked(http.getPreparation).mockResolvedValue(paused)
    let release: () => void = () => undefined
    vi.mocked(http.preparationAction)
      .mockReset()
      .mockReturnValueOnce(
        new Promise((resolve) => {
          release = () => resolve(paused)
        }),
      )
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: 'Resume preparation' }))
    await user.click(screen.getByRole('button', { name: 'Preparation paused' }))
    const popover = await screen.findByRole('region', { name: 'Background activity' })
    const masthead = within(popover).getByRole('button', { name: 'Resume' })
    expect(masthead).toHaveAttribute('aria-disabled', 'true')
    await user.click(masthead)
    expect(http.preparationAction).toHaveBeenCalledTimes(1)

    release()
    await waitFor(() => expect(masthead).toHaveAttribute('aria-disabled', 'false'))
  })

  it('offers no resume for preparation that stopped until a restart (#2260)', async () => {
    const http = preparationHttp(2)
    const stopped = { ...(await http.getPreparation()), recovery_required: true }
    vi.mocked(http.getPreparation).mockResolvedValue(stopped)
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Preparation is paused' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Resume preparation' })).toBeNull()
  })

  it.each([
    ['nothing waits for it', 0, {}, true, 'No action needed'],
    ['preparation runs', 2, {}, false, 'No action needed'],
    ['writes are paused', 2, { paused: true }, true, 'Writes are paused'],
    ['writes are failing', 2, { writes_failing: true }, true, writesFailingHeading],
  ] as const)(
    'leaves paused preparation unsaid while %s (#2260)',
    async (_name, waiting, rest, paused, heading) => {
      renderRoute('/activity', preparationHttp(waiting, rest, paused))

      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      expect(screen.queryByText('Preparation is paused')).toBeNull()
      expect(screen.queryByText('Preparation paused')).toBeNull()
    },
  )

  it('says nothing of failing writes once they clear (#2711)', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity({ writes_failing: false })),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'No action needed' })).toBeVisible()
    expect(screen.queryByText(writesFailingHeading)).toBeNull()
    expect(screen.queryByText(writesFailingParagraph)).toBeNull()
    expect(screen.queryByText(writesFailingPill)).toBeNull()
  })

  it.each([
    ['no filter', '/activity'],
    ['a search', '/activity?q=title'],
    ['an event type', '/activity?eventType=review&rangeDays=7&page=5'],
  ])('opens stopped changes beyond %s and clears the filter (#1542)', async (_name, path) => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search?: ActivitySearch) =>
        activity({
          owner_action_required: 1,
          events: search?.result === 'stopped' ? stoppedWrite('retry_stopped').events : [],
        }),
      ),
    }
    renderRoute(path, http)
    const link = await screen.findByRole('link', { name: 'View stopped changes' })
    const events = screen.getByRole('heading', { name: 'Events' })
    expect(link.compareDocumentPosition(events) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    await user.click(link)
    expect(await screen.findByText('Stopped Work')).toBeVisible()
    expect(screen.getByText('Stopped changes · Last 90 days')).toBeVisible()
    expect(vi.mocked(http.getActivity).mock.calls.at(-1)?.[0]).toEqual({
      eventType: 'all',
      rangeDays: 90,
      page: 1,
      pageSize: 25,
      result: 'stopped',
    })
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Events' })).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Clear filter' }))
    await waitFor(() => expect(screen.queryByText('Stopped Work')).toBeNull())
    expect(vi.mocked(http.getActivity).mock.calls.at(-1)?.[0]).toEqual({
      eventType: 'all',
      rangeDays: 90,
      page: 1,
      pageSize: 25,
    })
  })

  it('stays calm when nothing waits on the owner', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity({ owner_action_required: 0 })),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'No action needed' })).toBeVisible()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^No action needed$/u)
    expect(screen.getAllByText('No action needed')).toHaveLength(2)
    expect(
      screen.queryByText(
        'Guarded work continues automatically. Recovery controls appear only when your decision is required.',
      ),
    ).toBeNull()
  })

  it('keeps failed outcomes bounded in ledger rows', async () => {
    const failures = [
      'target_changed',
      'target_failure',
      'backup',
      'authority_superseded',
      'readback',
      'retry_exhausted',
    ]
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: failures.map((failure, index) => ({
            work_id: `book-${String(index)}`,
            library: 'fiction',
            destination: 'title',
            state: 'abandoned',
            origin: 'human',
            occurred_at: null,
            failure,
            work_label: `Work ${String(index)}`,
          })),
        }),
      ),
    }
    renderRoute('/activity', http)

    expect(await screen.findAllByText('Stopped')).toHaveLength(failures.length)
    for (const failure of failures) expect(document.body.textContent).not.toContain(failure)
  })

  it('renders duplicate activity events without duplicate React keys', async () => {
    const duplicate = {
      work_id: 'book-1',
      library: 'fiction',
      destination: 'title',
      state: 'verified',
      occurred_at: '2026-08-10T00:00:00Z',
    }
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [duplicate, duplicate].map((event) => ({
            ...event,
            occurred_at: null,
            origin: '',
            failure: null,
            work_label: 'Work details unavailable',
          })),
        }),
      ),
    }
    renderRoute('/activity', http)

    await screen.findAllByText('Work details unavailable')
    await screen.findAllByText('Written and checked')
    expect(error).not.toHaveBeenCalledWith(expect.stringContaining('same key'), expect.anything())
    error.mockRestore()
  })

  it('keeps recovery visible without retry authority', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          suspensions: [
            {
              connection: 'primary',
              destination: 'title',
              reason: 'unexpected_effect_behavior',
              scope: 'destination',
              updated_at: 1,
            },
            {
              connection: 'primary',
              destination: 'authors',
              reason: 'unexpected_effect_behavior',
              scope: 'destination',
              updated_at: 1,
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    expect(
      await screen.findByRole('heading', { name: 'Some writes or lookups are on hold' }),
    ).toBeVisible()
    await openActivityAuthority(user)
    // Each field hold names its field and says it lasts a day (#2188).
    expect(
      screen.getByText(
        'Writes to the title are held because an earlier write behaved unexpectedly, so the field waits before trying again.',
      ),
    ).toBeVisible()
    expect(
      screen.getByText(
        'Writes to the authors are held because an earlier write behaved unexpectedly, so the field waits before trying again.',
      ),
    ).toBeVisible()
    expect(screen.queryByRole('button', { name: /retry/i })).toBeNull()
    expect(screen.getByRole('button', { name: 'Pause writes' })).toBeVisible()
  })

  it('projects all durable provider-recovery phases with safe scope and work units', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          provider_recovery: [
            {
              state: 'waiting',
              failure_reasons: ['burst_throttled', 'quota_exhausted', 'transient'],
              affected_count: 2,
              next_eligible_at: 1,
              dispatch_reasons: ['missing_corroboration', 'blanket_scan'],
            },
            {
              state: 'checking',
              affected_count: 1,
              next_eligible_at: null,
              dispatch_reasons: [],
              failure_reasons: [],
            },
            {
              state: 'fanout',
              affected_count: 3,
              next_eligible_at: null,
              dispatch_reasons: [],
              failure_reasons: [],
            },
            {
              state: 'recovered',
              affected_count: 1,
              next_eligible_at: null,
              dispatch_reasons: [],
              failure_reasons: [],
            },
            {
              state: 'dormant',
              affected_count: 2,
              next_eligible_at: null,
              dispatch_reasons: [],
              failure_reasons: [],
            },
            {
              state: 'exhausted',
              affected_count: 1,
              next_eligible_at: null,
              dispatch_reasons: [],
              failure_reasons: [],
            },
          ],
        }),
      ),
    }
    renderRoute('/activity#activity-library-progress', http)

    expect(await screen.findByRole('heading', { name: 'Source retries' })).toBeVisible()
    expect(screen.getByText('Waiting to retry').parentElement).toHaveTextContent('2 sources')
    expect(screen.getByText('Waiting to retry').parentElement).toHaveTextContent(
      'Too many requests at once; Request quota used up; Did not answer',
    )
    expect(screen.getByText('Waiting to retry').parentElement).toHaveTextContent('next retry')
    expect(screen.getByText('Waiting to retry').parentElement).toHaveTextContent(
      'Priority: needs a second source, general retry',
    )
    expect(screen.getByText('Checking the source').parentElement).toHaveTextContent('1 source')
    expect(screen.getByText('Retrying', { selector: 'strong' }).parentElement).toHaveTextContent(
      '3 works',
    )
    expect(screen.getByText('Recovered').parentElement).toHaveTextContent('1 source')
    expect(screen.getByText('Recovered').parentElement).not.toHaveTextContent('Priority:')
    expect(screen.getByText('Needs a settings change').parentElement).toHaveTextContent('2 sources')
    expect(screen.getByText('No automatic retry remains').parentElement).toHaveTextContent(
      '1 source',
    )
    expect(screen.queryByRole('button', { name: /provider.*retry/i })).toBeNull()
  })

  it('retains distinct recovery facts without a completion estimate', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          suspensions: [
            {
              connection: 'primary',
              destination: 'title',
              reason: 'unexpected_effect_behavior',
              scope: 'destination',
              updated_at: 1,
            },
            {
              connection: 'primary',
              destination: 'subtitle',
              reason: 'field_unavailable',
              scope: 'destination',
              updated_at: 1,
            },
            {
              connection: 'secondary',
              destination: null,
              reason: 'connection_unavailable',
              scope: 'connection',
              updated_at: 1,
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    await openActivityAuthority(user)
    expect(await screen.findAllByText(/^Writes (to the \w+ )?are held because /u)).toHaveLength(3)
    expect(
      screen.getByText('Writes are held because the library connection needs checking.'),
    ).toBeVisible()
    expect(
      screen.getByText('Writes to the subtitle are held because the library does not expose it.'),
    ).toBeVisible()
    expect(screen.queryByText(/Recovery:/u)).toBeNull()
    expect(screen.queryByRole('progressbar')).toBeNull()
  })

  it('retains backup-disabled consent beside existing history', async () => {
    const user = userEvent.setup()
    const initial = activity({
      prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
      events: [
        {
          work_id: 'book-1',
          library: 'fiction',
          destination: 'title',
          state: 'verified',
          origin: 'human',
          occurred_at: null,
          failure: null,
          work_label: 'Recorded work',
        },
      ],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial, false)),
    }
    renderRoute('/activity', http)

    expect(await screen.findByText('Recorded work')).toBeVisible()
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(await screen.findByRole('checkbox')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
  })

  it('does not invent a pause control after revocation', async () => {
    const user = userEvent.setup()
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
      events: [
        {
          work_id: 'book-1',
          library: 'fiction',
          destination: 'title',
          state: 'verified',
          origin: 'human',
          occurred_at: null,
          failure: null,
          work_label: 'Recorded work',
        },
      ],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
    }
    renderRoute('/activity', http)

    expect(await screen.findByText('Recorded work')).toBeVisible()
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(await screen.findByRole('heading', { name: 'Write permissions' })).toBeVisible()
    expect(await screen.findByRole('checkbox')).toBeDisabled()
    expect(screen.queryByRole('button', { name: /pause writes|resume writes/i })).toBeNull()
  })

  it('requires an explicit resume for current waiting work while paused', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          paused: true,
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          current_waiting: {
            destination: 'title',
            library: 'fiction',
            state: 'retryable',
            work_id: 'current-work',
            work_label: 'Current waiting work',
          },
        }),
      ),
    }
    renderRoute('/activity#activity-library-progress', http)

    expect(await screen.findByRole('heading', { name: 'Writes paused' })).toBeVisible()
    expect(screen.getByText('Nothing is checked or written until you resume writes.')).toBeVisible()
    expect(
      screen.queryByText('The current value is checked again before anything is written.'),
    ).toBeNull()
    await openActivityAuthority(user)
    expect(screen.getByRole('button', { name: 'Resume writes' })).toBeVisible()
  })

  it('reads work, exact change, and result in order, and announces the change as a sentence', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'owner-set',
              category: 'owner',
              event_type: 'review',
              field_label: 'Title',
              library: 'fiction',
              destination: 'title',
              state: 'verified',
              origin: 'human',
              occurred_at: 1,
              work_label: 'Paper Moons over Larkspur Station',
              change: 'Paper Moons: Larkspur → Paper Moons over Larkspur Station',
              change_detail:
                'Set Title from Paper Moons: Larkspur to Paper Moons over Larkspur Station',
              evidence: [
                { label: 'Previous value', value: 'Paper Moons: Larkspur' },
                { label: 'New value', value: 'Paper Moons over Larkspur Station' },
                { label: 'Chosen by', value: 'Library owner' },
                {
                  label: 'Confirmed in Audiobookshelf',
                  value: 'Confirmed as Paper Moons over Larkspur Station',
                },
              ],
            },
            {
              event_id: 'policy-activated',
              category: 'policy',
              event_type: 'policy',
              field_label: 'Policy',
              library: 'Library policy',
              destination: 'policy',
              state: 'completed',
              origin: 'policy',
              occurred_at: 1,
              work_label: 'Library policy',
              change: '2 changes activated',
              change_detail: '2 changes activated',
              policy_changes: [
                {
                  field: 'Title layout',
                  setting: 'Setting',
                  previous: 'Ask me',
                  next: 'Automatic',
                },
                {
                  field: 'Description fill',
                  setting: 'Option',
                  previous: 'Safe plain text',
                  next: 'Google Books text',
                },
              ],
              evidence: [
                { label: 'Changed by', value: 'Library owner' },
                { label: 'Active policy', value: 'Updated with all 2 changes' },
              ],
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    await screen.findByRole('heading', { name: 'Activity' })
    // The row is read in the order the ticket names: work, field, exact
    // change, result. The arrow the column shows is hidden from the
    // announcement, which carries the same change as a whole sentence.
    expect(screen.getByText('Title · fiction')).toBeVisible()
    // The sentence is text in the cell, not a label on it (#1288).
    const announced = screen.getByText(
      'Set Title from Paper Moons: Larkspur to Paper Moons over Larkspur Station',
    ).parentElement
    expect(announced).toHaveClass('cm-activity-change')
    expect(announced).not.toHaveAttribute('aria-label')
    expect(announced?.querySelector('[aria-hidden="true"]')).toHaveTextContent(
      'Paper Moons: Larkspur → Paper Moons over Larkspur Station',
    )
    expect(screen.getByText('Written and checked')).toBeVisible()

    // A verified write whose authority was human is Your choice, not a
    // Review, and no row repeats its own lifecycle back at it.
    const categories = screen
      .getAllByText(/^(Your choice|Policy change)$/)
      .filter((node) => node.className.includes('cm-activity-category'))
    expect(categories.map((node) => node.textContent)).toEqual(['Your choice', 'Policy change'])

    // Only the Policy record carries the exact From/To; the owner change keeps
    // the compact detail density beside it.
    const disclosureFor = (work: string) =>
      within(
        screen.getByText(work).closest('article') ?? document.createElement('article'),
      ).getByRole('button', { name: /^Details for /u })
    await user.click(disclosureFor('Paper Moons over Larkspur Station'))
    expect(screen.getByText('Confirmed in Audiobookshelf')).toBeVisible()
    expect(screen.queryByRole('region', { name: /policy changes/ })).toBeNull()
    await user.click(screen.getByRole('button', { name: /^Hide details for /u }))
    await user.click(disclosureFor('Library policy'))
    const table = screen.getByLabelText('2 policy changes')
    expect(table).toHaveTextContent('Title layout')
    expect(table).toHaveTextContent('Setting')
    expect(table).toHaveTextContent('Ask me')
    expect(table).toHaveTextContent('Automatic')
    expect(table).toHaveTextContent('Google Books text')
  })

  it('names a language row’s languages in its change and Details (#1490)', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'owner-language',
              destination: 'language',
              field_label: 'Language',
              change: 'en → en-GB',
              change_detail: 'Set Language from en to en-GB',
              evidence: [
                { label: 'Previous value', value: 'en' },
                { label: 'New value', value: 'en-GB' },
                { label: 'Chosen by', value: 'Library owner' },
              ],
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    await screen.findByRole('heading', { name: 'Activity' })
    const [english, british] = [languageName('en'), languageName('en-GB')]
    expect(english).toBe('English (en)')
    expect(screen.getByText(`${english} → ${british}`)).toBeInTheDocument()
    expect(screen.getByText(`Set Language from ${english} to ${british}`)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /^Details for /u }))
    expect(screen.getByText(english)).toBeVisible()
    expect(screen.getByText(british)).toBeVisible()
  })

  it('opens and closes a record from the keyboard with a truthful disclosure label', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'keyboard',
              change: 'Not set → Earthsea Cycle',
              evidence: [{ label: 'Previous value', value: 'Not set' }],
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    await screen.findByRole('heading', { name: 'Activity' })
    // The route moves focus to its own heading on arrival. Wait for that to
    // settle before taking the keyboard, or the press lands on the heading.
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
    const disclosure = screen.getByRole('button', { name: /^Details for /u })
    disclosure.focus()
    await user.keyboard('{Enter}')
    expect(disclosure).toHaveAttribute('aria-expanded', 'true')
    expect(disclosure).toHaveAccessibleName(
      `Hide details for ISBN, Paper Moons: Larkspur, ${rowAt(1785742465)}`,
    )
    expect(screen.getByText('Previous value')).toBeVisible()
    disclosure.focus()
    await user.keyboard('{Enter}')
    expect(disclosure).toHaveAttribute('aria-expanded', 'false')
    expect(disclosure).toHaveAccessibleName(
      `Details for ISBN, Paper Moons: Larkspur, ${rowAt(1785742465)}`,
    )
    expect(screen.queryByText('Previous value')).toBeNull()
  })

  it('offers a reload, not another try, when recorded transitions meet a newer build', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [{ event_id: 'lifecycle', transition_id: 'effect_plan_' + 'a'.repeat(64) }],
        }),
      ),
      getActivityTransitions: vi.fn(async () => {
        throw new BuildMismatchError()
      }),
    }
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    expect(await screen.findByText('The steps were not loaded.', { exact: false })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(screen.queryByText('The steps could not be loaded.', { exact: false })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('offers a reload, not another try, when more recorded transitions meet a newer build', async () => {
    const user = userEvent.setup()
    const transitions = Array.from({ length: 20 }, (_, index) => ({
      event_id: `transition-${String(index + 1)}`,
      occurred_at: index + 1,
      sequence: index + 1,
      state: 'planned',
      failure: null,
    }))
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [{ event_id: 'lifecycle', transition_id: 'effect_plan_' + 'a'.repeat(64) }],
        }),
      ),
      getActivityTransitions: vi.fn(async (_eventId: string, afterSequence?: number) => {
        if (afterSequence === 20) throw new BuildMismatchError()
        return { events: transitions, has_more: true }
      }),
    }
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    await user.click(await screen.findByRole('button', { name: 'Load more steps' }))
    const lead = await screen.findByText('More steps were not loaded.', {
      exact: false,
    })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    expect(screen.getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(screen.queryByText('More steps could not be loaded.', { exact: false })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  describe('a transitions retry hands focus to what replaced it (#1742)', () => {
    const transitionId = 'effect_plan_' + 'a'.repeat(64)
    const page = (from: number, count: number) =>
      Array.from({ length: count }, (_, index) => ({
        event_id: `transition-${String(from + index + 1)}`,
        occurred_at: from + index + 1,
        sequence: from + index + 1,
        state: 'planned',
        failure: null,
      }))
    const render = async (getActivityTransitions: ReviewHttp['getActivityTransitions']) => {
      const user = userEvent.setup()
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () =>
          activity({ events: [{ event_id: 'lifecycle', transition_id: transitionId }] }),
        ),
        getActivityTransitions: vi.fn(getActivityTransitions),
      }
      renderRoute('/activity', http)
      await user.click(await screen.findByRole('button', { name: /^Details for /u }))
      return user
    }

    it.each(['mismatch', 'success', 'held read'] as const)(
      'moves focus after the recorded transitions Try again meets a %s',
      async (outcome) => {
        let reads = 0
        let release: () => void = () => undefined
        const user = await render(async () => {
          reads += 1
          if (reads === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          if (outcome === 'held read')
            await new Promise<void>((resolve) => {
              release = resolve
            })
          return { events: page(0, 3), has_more: false }
        })
        const alert = await screen.findByRole('alert')
        await user.click(within(alert).getByRole('button', { name: 'Try again' }))
        if (outcome === 'held read') {
          // A first-read retry renders the loading line in place of Try again.
          const loading = await screen.findByText('Loading steps…')
          expect(document.body).not.toHaveFocus()
          expect(document.activeElement).toContainElement(loading)
          release()
        }
        const target =
          outcome === 'mismatch'
            ? await screen.findByRole('button', { name: 'Reload' })
            : await screen.findByRole('list', { name: 'Steps' })
        await waitFor(() => expect(target).toHaveFocus())
        expect(document.body).not.toHaveFocus()
      },
    )

    it('keeps Load more steps focusable while it reads', async () => {
      let release: () => void = () => undefined
      let moreReads = 0
      const user = await render(async (_eventId, afterSequence) => {
        if (afterSequence === undefined) return { events: page(0, 20), has_more: true }
        moreReads += 1
        await new Promise<void>((resolve) => {
          release = resolve
        })
        return { events: page(20, 5), has_more: false }
      })
      const more = await screen.findByRole('button', { name: 'Load more steps' })
      await user.click(more)
      const loading = await screen.findByRole('button', { name: 'Loading steps…' })
      expect(loading).toBe(more)
      expect(loading).not.toBeDisabled()
      expect(loading).toHaveAttribute('aria-disabled', 'true')
      expect(loading).toHaveFocus()
      // A press while it reads is ignored.
      await user.click(loading)
      expect(moreReads).toBe(1)
      await act(async () => release())
    })

    it.each(['mismatch', 'last page'] as const)(
      'moves focus after the more transitions Try again meets a %s',
      async (outcome) => {
        let more = 0
        const user = await render(async (_eventId, afterSequence) => {
          if (afterSequence === undefined) return { events: page(0, 20), has_more: true }
          more += 1
          if (more === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          return { events: page(20, 5), has_more: false }
        })
        await user.click(await screen.findByRole('button', { name: 'Load more steps' }))
        const alert = await screen.findByRole('alert')
        await user.click(within(alert).getByRole('button', { name: 'Try again' }))
        if (outcome === 'mismatch') {
          const reload = await screen.findByRole('button', {
            name: 'Reload',
          })
          await waitFor(() => expect(reload).toHaveFocus())
        } else {
          const list = screen.getByRole('list', { name: 'Steps' })
          await waitFor(() => expect(list.querySelectorAll('li')).toHaveLength(25))
          await waitFor(() => expect(list.querySelectorAll('li')[20]).toHaveFocus())
        }
        expect(document.body).not.toHaveFocus()
      },
    )
  })

  it('reads an open history again after Try again works (#2245)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const plan = 'effect_plan_' + 'a'.repeat(64)
    const step = (index: number, state: string) => ({
      event_id: `transition-${String(index)}`,
      occurred_at: index,
      sequence: index,
      state,
      failure: state === 'stale' ? 'retry_exhausted' : null,
    })
    let retried = false
    vi.mocked(http.getActivity).mockImplementation(() =>
      Promise.resolve(
        activity({
          events: [
            retried
              ? {
                  event_id: 'effect_event_' + 'e'.repeat(64),
                  transition_id: plan,
                  change_id: plan,
                  state: 'verified',
                  work_label: 'Stopped Work',
                }
              : {
                  event_id: 'effect_event_' + 'b'.repeat(64),
                  transition_id: plan,
                  change_id: plan,
                  state: 'stale',
                  failure: 'retry_exhausted',
                  note: 'retry_stopped',
                  work_label: 'Stopped Work',
                },
          ],
        }),
      ),
    )
    vi.mocked(http.getActivityTransitions).mockImplementation(() =>
      Promise.resolve({
        events: retried
          ? [step(1, 'planned'), step(2, 'stale'), step(3, 'retryable'), step(4, 'verified')]
          : [step(1, 'planned'), step(2, 'stale')],
        has_more: false,
      }),
    )
    vi.mocked(http.retryFieldEffect).mockImplementation(() => {
      retried = true
      return Promise.resolve()
    })
    renderRoute('/activity', http)
    const row = (await screen.findByText('Stopped Work')).closest('article')
    if (!row) throw new Error('Expected the Stopped Work row')
    await user.click(within(row).getByRole('button', { name: /stopped trying/u }))
    const history = await within(row).findByRole('list', { name: 'Steps' })
    expect(history.querySelectorAll('li')).toHaveLength(2)
    await user.click(within(row).getByRole('button', { name: 'Try again' }))
    await waitFor(() =>
      expect(screen.getByRole('list', { name: 'Steps' }).querySelectorAll('li')).toHaveLength(4),
    )
  })

  it('drops a Load more read for the history its row moved past (#2245)', async () => {
    const user = userEvent.setup()
    const plan = 'effect_plan_' + 'a'.repeat(64)
    const step = (index: number) => ({
      event_id: `transition-${String(index)}`,
      occurred_at: index,
      sequence: index,
      state: 'planned',
      failure: null,
    })
    const range = (start: number, count: number) =>
      Array.from({ length: count }, (_, index) => step(start + index))
    const row = (event_id: string) =>
      activity({ events: [{ event_id, transition_id: plan, change_id: plan }] })
    let answerMore: (() => void) | undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => row('effect_event_' + '1'.repeat(64))),
      getActivityTransitions: vi.fn((_eventId: string, afterSequence?: number) =>
        afterSequence === undefined
          ? Promise.resolve({ events: range(1, 20), has_more: true })
          : new Promise<{ events: ReturnType<typeof range>; has_more: boolean }>((resolve) => {
              answerMore = () => resolve({ events: range(21, 5), has_more: false })
            }),
      ),
    }
    const stream = createLiveStream()
    renderRoute('/activity', http, stream)
    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    await screen.findByRole('list', { name: 'Steps' })
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    await waitFor(() => expect(answerMore).toBeDefined())
    vi.mocked(http.getActivity).mockResolvedValue(row('effect_event_' + '2'.repeat(64)))
    await act(async () => stream.announce({ sequence: 1, subject: null, topic: 'activity' }))
    await waitFor(() =>
      expect(
        vi
          .mocked(http.getActivityTransitions)
          .mock.calls.filter(([, after]) => after === undefined),
      ).toHaveLength(2),
    )
    await act(async () => answerMore?.())
    const list = screen.getByRole('list', { name: 'Steps' })
    // The page read after the old history's last event is not added.
    expect(list.querySelectorAll('li')).toHaveLength(21)
    expect(screen.getByRole('button', { name: 'Load more steps' })).toBeVisible()
  })

  it("moves focus to the row's disclosure when a reread removes the focused transition (#2245)", async () => {
    const user = userEvent.setup()
    const plan = 'effect_plan_' + 'a'.repeat(64)
    const transitions = Array.from({ length: 25 }, (_, index) => ({
      event_id: `transition-${String(index + 1)}`,
      occurred_at: index + 1,
      sequence: index + 1,
      state: 'planned',
      failure: null,
    }))
    const row = (event_id: string) =>
      activity({ events: [{ event_id, transition_id: plan, change_id: plan }] })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => row('effect_event_' + '1'.repeat(64))),
      getActivityTransitions: vi.fn(async (_eventId: string, afterSequence?: number) => {
        const start = afterSequence ?? 0
        const events = transitions.slice(start, start + 20)
        return { events, has_more: start + events.length < transitions.length }
      }),
    }
    const stream = createLiveStream()
    renderRoute('/activity', http, stream)
    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    // The last page moves focus to the first transition it added.
    await waitFor(() => expect(lifecycle.querySelectorAll('li')[20]).toHaveFocus())
    vi.mocked(http.getActivity).mockResolvedValue(row('effect_event_' + '2'.repeat(64)))
    await act(async () => stream.announce({ sequence: 1, subject: null, topic: 'activity' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Hide details for /u })).toHaveFocus(),
    )
  })

  it('reads an open history again from its first page when its row moves (#2245)', async () => {
    const user = userEvent.setup()
    let length = 25
    const transitions = () =>
      Array.from({ length }, (_, index) => ({
        event_id: `transition-${String(index + 1)}`,
        occurred_at: index + 1,
        sequence: index + 1,
        state: 'planned',
        failure: null,
      }))
    const row = (event_id: string) =>
      activity({
        events: [
          {
            event_id,
            transition_id: 'effect_plan_' + 'a'.repeat(64),
            change_id: 'effect_plan_' + 'a'.repeat(64),
          },
        ],
      })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => row('effect_event_' + '1'.repeat(64))),
      getActivityTransitions: vi.fn(async (_eventId: string, afterSequence?: number) => {
        const start = afterSequence ?? 0
        const events = transitions().slice(start, start + 20)
        return { events, has_more: start + events.length < length }
      }),
    }
    const stream = createLiveStream()
    renderRoute('/activity', http, stream)
    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    await waitFor(() => expect(lifecycle.querySelectorAll('li')).toHaveLength(25))
    // A frame that leaves the row as it was keeps the pages it loaded.
    const reads = vi.mocked(http.getActivity).mock.calls.length
    await act(async () => stream.announce({ sequence: 1, subject: null, topic: 'activity' }))
    await waitFor(() =>
      expect(vi.mocked(http.getActivity).mock.calls.length).toBeGreaterThan(reads),
    )
    expect(http.getActivityTransitions).toHaveBeenCalledTimes(2)
    expect(lifecycle.querySelectorAll('li')).toHaveLength(25)
    // The worker adds an event past the loaded page: the row moves, and the
    // history is read again from its first page.
    length = 26
    vi.mocked(http.getActivity).mockResolvedValue(row('effect_event_' + '2'.repeat(64)))
    await act(async () => stream.announce({ sequence: 2, subject: null, topic: 'activity' }))
    await waitFor(() => expect(http.getActivityTransitions).toHaveBeenCalledTimes(3))
    const reread = screen.getByRole('list', { name: 'Steps' })
    await waitFor(() => expect(reread.querySelectorAll('li')).toHaveLength(21))
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    await waitFor(() => expect(reread.querySelectorAll('li')).toHaveLength(26))
  })

  it('reaches every bounded lifecycle transition and recovers a disclosure read', async () => {
    const user = userEvent.setup()
    const transitions = Array.from({ length: 25 }, (_, index) => ({
      event_id: `transition-${String(index + 1)}`,
      occurred_at: index + 1,
      sequence: index + 1,
      state: index === 24 ? 'verified' : 'planned',
      failure: null,
    }))
    let failFirst = true
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [{ event_id: 'lifecycle', transition_id: 'effect_plan_' + 'a'.repeat(64) }],
        }),
      ),
      getActivityTransitions: vi.fn(async (_eventId: string, afterSequence?: number) => {
        if (failFirst) {
          failFirst = false
          throw new ApiError(503, 'unavailable')
        }
        const start = afterSequence ?? 0
        const events = transitions.slice(start, start + 20)
        return { events, has_more: start + events.length < transitions.length }
      }),
    }
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The steps could not be loaded.')
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    expect(lifecycle.querySelectorAll('li')).toHaveLength(21)
    expect(lifecycle.querySelector('li')?.textContent).toMatch(/\u00a0· Planned$/u)
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    await waitFor(() => expect(lifecycle.querySelectorAll('li')).toHaveLength(25))
    expect(http.getActivityTransitions).toHaveBeenLastCalledWith(
      'effect_plan_' + 'a'.repeat(64),
      20,
    )
  })

  it('states each lifecycle transition in one flow with its advice kind', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'cover-advice',
              destination: 'cover',
              origin: 'adviser',
              state: 'completed',
              transition_id: 'effect_plan_' + 'c'.repeat(64),
            },
          ],
        }),
      ),
      getActivityTransitions: vi.fn(async () => ({
        events: ['failed', 'completed'].map((state, index) => ({
          event_id: `transition-${state}`,
          occurred_at: 1786000000 + index,
          sequence: index + 1,
          state,
          failure: null,
        })),
        has_more: false,
      })),
    }
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    const lines = [...lifecycle.querySelectorAll('li')].map((item) => item.textContent)
    expect(lines).toHaveLength(2)
    // One recorded time, in the one format (#1286), then the state.
    expect(lines[0]).toMatch(/^[^·\s][^·]*\u00a0· Cover review failed$/u)
    expect(lines[1]).toMatch(/^[^·\s][^·]*\u00a0· Cover review completed$/u)
    for (const line of lines) expect(line).not.toMatch(/(?:^|[ \n])·/u)
  })

  it.each([
    ['connection', 'Waiting to retry'],
    ['connection_exhausted', 'Closed'],
    ['target_changed', 'Closed because the work changed'],
    ['matching_changed', 'Closed because Book matching changed'],
  ])('labels each lifecycle stale from its own %s failure', async (failure, latest) => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'connection-wait',
              state: 'stale',
              failure,
              transition_id: 'effect_plan_' + 'd'.repeat(64),
            },
          ],
        }),
      ),
      getActivityTransitions: vi.fn(async () => ({
        events: [
          ['planned', null],
          ['stale', 'connection'],
          ['planned', null],
          ['stale', failure],
        ].map(([state, transitionFailure], index) => ({
          event_id: `transition-${String(index)}`,
          occurred_at: 1786000000 + index,
          sequence: index + 1,
          state: state ?? '',
          failure: transitionFailure ?? null,
        })),
        has_more: false,
      })),
    }
    renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    const lines = [...lifecycle.querySelectorAll('li')].map((item) =>
      item.textContent.split('\u00a0· ').at(-1),
    )
    // Each recorded stale reads from the failure it was recorded with (#1402).
    expect(lines).toEqual(['Planned', 'Waiting to retry', 'Planned', latest])
  })

  it('keeps an open lifecycle disclosure through a refreshed latest event', async () => {
    const user = userEvent.setup()
    const transitionId = 'effect_plan_' + 'b'.repeat(64)
    const transitions = (start: number, count: number) =>
      Array.from({ length: count }, (_, index) => ({
        event_id: `transition-${String(start + index)}`,
        occurred_at: start + index,
        sequence: start + index,
        state: 'planned',
        failure: null,
      }))
    let current = activity({
      events: [
        { change_id: 'stable-change', event_id: 'latest-event', transition_id: transitionId },
      ],
    })
    let continuationFailures = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => current),
      getActivityTransitions: vi.fn(async (_eventId: string, afterSequence?: number) => {
        if (afterSequence === undefined) return { events: transitions(1, 20), has_more: true }
        if (afterSequence === 20) return { events: transitions(21, 2), has_more: true }
        ++continuationFailures
        throw new ApiError(503, 'unavailable')
      }),
    }
    const { queryClient } = renderRoute('/activity', http)

    await user.click(await screen.findByRole('button', { name: /^Details for /u }))
    const lifecycle = await screen.findByRole('list', { name: 'Steps' })
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    await waitFor(() => expect(lifecycle.querySelectorAll('li')).toHaveLength(23))
    await user.click(screen.getByRole('button', { name: 'Load more steps' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('More steps could not be loaded.')
    const disclosure = screen.getByRole('button', { name: /^Hide details for /u })
    disclosure.focus()

    current = activity({
      events: [
        { change_id: 'stable-change', event_id: 'new-latest-event', transition_id: transitionId },
      ],
    })
    await queryClient.invalidateQueries({ queryKey: ['activity'] })

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Hide details for /u })).toHaveFocus(),
    )
    // The record gained an event, so its history is read again from its first
    // page; the pages and the failure that followed the old one go (#2245).
    await waitFor(() => expect(lifecycle.querySelectorAll('li')).toHaveLength(21))
    expect(
      vi.mocked(http.getActivityTransitions).mock.calls.filter(([, after]) => after === undefined),
    ).toHaveLength(2)
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getByRole('button', { name: 'Load more steps' })).toBeVisible()
    expect(screen.getByRole('button', { name: /^Hide details for /u })).toHaveFocus()
    expect(continuationFailures).toBe(1)
  })

  it('does not request lifecycle transitions for human, policy, or no-change rows', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityTransitions: vi.fn(async () => ({ events: [], has_more: false })),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            { event_id: 'human-row', origin: 'human' },
            { event_id: 'policy-row', category: 'policy', origin: 'policy' },
            { event_id: 'no-change-row', state: 'no_change_required' },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    for (const button of await screen.findAllByRole('button', { name: /^Details for /u }))
      await user.click(button)

    expect(http.getActivityTransitions).not.toHaveBeenCalled()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  // A prepared change an earlier version decided cannot be written, so granting
  // permission would not apply it: Activity counts it beside Awaiting
  // permission, per library, instead of inside it (#1261).
  const earlierVersionLines = (list: HTMLElement) =>
    within(list)
      .getAllByRole('term')
      .map((term) => `${term.textContent}=${term.nextElementSibling?.textContent ?? ''}`)
  const earlierVersionCapability = (library: string, prepared: number) => ({
    connection: 'primary',
    library,
    state: 'allowed' as const,
    destinations: [
      { destination: 'authors' as const, state: 'allowed' as const, consented: false, prepared },
    ],
  })

  it('counts the changes an earlier version decided beside Waiting for permission (#1261)', async () => {
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 3, human: 1, total: 4, stale_manifest: 2 },
        },
      ],
      // A destination counts what its permission would carry (#1261).
      capabilities: [earlierVersionCapability('fiction', 2)],
      waiting: {
        applying: 0,
        awaiting_permission: 2,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    renderRoute('/activity#activity-library-progress', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    })

    const card = await screen.findByRole('region', { name: 'Writes off' })
    expect(card).toBeVisible()
    const list = screen.getByText('Waiting for permission').closest('dl')
    if (!list) throw new Error('the waiting reasons are missing')
    expect(earlierVersionLines(list).slice(1, 3)).toEqual([
      'Waiting for permission=2',
      'Not written because the rules changed=2',
    ])
    expect(screen.getAllByText('Not written because the rules changed')).toHaveLength(1)
  })

  it('names the library of each earlier-version count when several are configured (#1261)', async () => {
    // Every prepared change is one an earlier version decided, so nothing
    // awaits permission and the status list carries the counts.
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 2, human: 0, total: 2, stale_manifest: 2 },
        },
        {
          connection: 'primary',
          library: 'audio',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
        {
          connection: 'primary',
          library: 'poetry',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 1 },
        },
      ],
      capabilities: [
        earlierVersionCapability('fiction', 2),
        earlierVersionCapability('audio', 1),
        earlierVersionCapability('poetry', 1),
      ],
    })
    renderRoute('/activity#activity-library-progress', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    })

    const reason = await screen.findByText('Waiting for permission')
    const list = reason.closest('dl')
    if (!list) throw new Error('the waiting reasons are missing')
    expect(earlierVersionLines(list).slice(1, 4)).toEqual([
      'Waiting for permission=0',
      'Not written in fiction because the rules changed=2',
      'Not written in poetry because the rules changed=1',
    ])
    expect(screen.queryByText('Not written in audio because the rules changed')).toBeNull()
  })

  it('states no earlier-version count while none is prepared (#1261)', async () => {
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [earlierVersionCapability('fiction', 1)],
      waiting: {
        applying: 0,
        awaiting_permission: 1,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    renderRoute('/activity#activity-library-progress', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    })

    expect(await screen.findByText('Waiting for permission')).toBeVisible()
    expect(screen.queryByText(/because the rules changed/u)).toBeNull()
  })

  it('offers only the prepared changes permission would write (#1261)', async () => {
    // Two of the four prepared changes were decided by an earlier version:
    // the offer's heading, its per-field count and Waiting for permission all
    // say the two permission would write.
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 3, human: 1, total: 4, stale_manifest: 2 },
        },
      ],
      capabilities: [earlierVersionCapability('fiction', 2)],
      waiting: {
        applying: 0,
        awaiting_permission: 2,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    const user = userEvent.setup()
    renderRoute('/activity', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    })

    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const heading = await screen.findByRole('heading', {
      name: 'Writes off',
    })
    const card = heading.closest('section')
    if (!card) throw new Error('the write card is missing')
    expect(card).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Progress' }))
    const list = screen.getByText('Waiting for permission').closest('dl')
    if (!list) throw new Error('the waiting reasons are missing')
    expect(earlierVersionLines(list).slice(1, 3)).toEqual([
      'Waiting for permission=2',
      'Not written because the rules changed=2',
    ])
    expect(screen.queryByText(/4 prepared changes/u)).toBeNull()
    // The permission review counts the same two, for the library and its field.
    await user.click(screen.getByRole('button', { name: 'Write permissions' }))
    const fiction = await screen.findByRole('list', { name: 'fiction fields' })
    expect(fiction).toHaveTextContent('Included · 2 prepared')
    expect(fiction.closest('.activity-consent-library')?.querySelector('label')).toHaveTextContent(
      /^fiction2 prepared · /u,
    )
  })

  it('offers no library whose only prepared changes an earlier version decided (#1261)', async () => {
    // Permission for fiction would write nothing, so the review does not offer
    // it, while audio's one change it would write is offered.
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 2, human: 0, total: 2, stale_manifest: 2 },
        },
        {
          connection: 'primary',
          library: 'audio',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [earlierVersionCapability('fiction', 0), earlierVersionCapability('audio', 1)],
      waiting: {
        applying: 0,
        awaiting_permission: 1,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    const user = userEvent.setup()
    renderRoute('/activity', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    })

    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const fiction = await screen.findByRole('checkbox', { name: /^fiction0 prepared · /u })
    expect(fiction).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: /^audio1 prepared · /u })).toBeEnabled()
  })

  it('never says no action is required while its own prepared work awaits consent', async () => {
    const user = userEvent.setup()
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 2, human: 1, total: 3, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 3 }],
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 3,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
      current_waiting: {
        destination: 'title',
        library: 'fiction',
        state: 'planned',
        work_id: 'book-1',
        work_label: 'The Lathe of Heaven',
      },
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
    }
    renderRoute('/activity', http)

    // The offer and the status panel read the same consent state, so the page
    // cannot claim calm directly above the count that refutes it (#639).
    expect(await screen.findByText('Writes off')).toBeVisible()
    // No library writes yet, so nothing at all is written (#1765).
    expect(
      within(screen.getByRole('region', { name: 'Writes off' })).getByText(
        /Nothing is written until you give permission\./u,
      ),
    ).toBeVisible()
    expect(screen.queryByText('Nothing else is written until you give permission.')).toBeNull()
    expect(
      screen.queryByRole('heading', { name: 'Prepared work needs your permission' }),
    ).toBeNull()
    expect(screen.getAllByText(/\d+ waiting for permission\./u)).toHaveLength(1)
    for (const calm of [
      'No action needed',
      'The current value is checked again before anything is written.',
      'Guarded work continues automatically. Recovery controls appear only when your decision is required.',
    ])
      expect(screen.queryByText(calm)).toBeNull()
    expect(screen.getByText('Action needed')).toBeVisible()
    await user.click(
      within(
        screen.getByRole('region', {
          name: 'Writes off',
        }),
      ).getByRole('button', { name: 'Review write permissions' }),
    )
    expect(screen.getByRole('heading', { name: 'Write permissions' })).toBeVisible()
    expect(http.activityCommand).not.toHaveBeenCalled()
    await user.click(await screen.findByRole('checkbox', { name: /fiction/ }))
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('heading', { name: 'Write permissions' })).toBeNull()
    expect(screen.getAllByText(/\d+ waiting for permission\./u)).toHaveLength(1)
    expect(screen.queryByText('Prepared work needs your permission')).toBeNull()
    expect(http.activityCommand).not.toHaveBeenCalled()
    await user.click(
      within(
        screen.getByRole('region', {
          name: 'Writes off',
        }),
      ).getByRole('button', { name: 'Review write permissions' }),
    )
    await user.click(await screen.findByRole('checkbox', { name: /fiction/ }))
    vi.mocked(http.activityCommand).mockRejectedValueOnce(new ApiError(409, 'capability'))
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
    expect(
      await screen.findByText(
        'The fields that can be written changed after your check, so no permission was given. Check write permissions again.',
      ),
    ).toBeVisible()
    expect(http.activityCommand).toHaveBeenCalledTimes(1)
    const failure = screen.getByRole('alert')
    expect(failure).toHaveFocus()
    expect(failure.closest('#activity-consent')).not.toBeNull()
    expect(screen.getAllByRole('alert')).toHaveLength(1)
    // The readiness live region stays mounted while it has nothing to say, so
    // its next line is announced; it is hidden from view while empty (#1765).
    const readiness = document.querySelector(
      '#activity-consent .activity-permission-check > p[role="status"]',
    )
    expect(readiness).not.toBeNull()
    expect(readiness).toBeEmptyDOMElement()
    await user.click(screen.getByRole('button', { name: 'Check write permissions' }))
    await user.click(await screen.findByRole('checkbox', { name: /fiction/ }))
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
    await waitFor(() => expect(http.activityCommand).toHaveBeenCalledTimes(2))
    expect(http.activityCommand).toHaveBeenLastCalledWith('activity/consent', {
      grants: [{ library: 'fiction', destinations: ['title'] }],
    })
  })

  it('returns to a calm status once every prepared change has permission', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          configured_libraries: [
            {
              connection: 'primary',
              library: 'fiction',
              prepared: { automatic: 2, human: 1, total: 3, stale_manifest: 0 },
            },
          ],
          capabilities: [
            {
              connection: 'primary',
              library: 'fiction',
              state: 'allowed',
              destinations: [
                { destination: 'title', state: 'allowed', consented: true, prepared: 3 },
              ],
            },
          ],
          waiting: {
            applying: 0,
            awaiting_permission: 0,
            awaiting_preparation: 0,
            held_for_recovery: 0,
            retrying: 0,
            scheduled: 3,
          },
        }),
      ),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'No action needed' })).toBeVisible()
    expect(
      screen.queryByRole('heading', { name: 'Prepared work needs your permission' }),
    ).toBeNull()
  })

  it.each([
    [
      'a lapse',
      [{ connection: 'primary', library: 'fiction', reason: 'policy_changed' as const }],
      'Nothing is written until you give permission again.',
    ],
    [
      'no permission at all',
      [],
      'No library has write permission. Nothing is written until you give it.',
    ],
  ])('never reports calm while no library holds permission: %s (#1370)', async (_, lapsed, why) => {
    const view = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 0 }],
        },
      ],
      lapsed_consents: lapsed,
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => view),
      getActivityConsent: vi.fn(async () => consentOf(view)),
    }
    renderRoute('/activity', http)

    // A lapse opens the consent card, in its existing slot, with the reason;
    // with nothing waiting, the status copy is hidden rather than restating
    // it (#1370, #1765).
    const reason =
      'Write permission for fiction lapsed because it was given under a policy that is no longer active.'
    if (lapsed.length) {
      const card = await screen.findByRole('region', { name: 'Writes off' })
      expect(card).toHaveTextContent(reason)
      expect(within(card).getByText(reason)).toBeVisible()
      expect(screen.getAllByText(reason, { exact: false })).toHaveLength(1)
      expect(screen.queryByRole('heading', { name: 'Writes are off' })).toBeNull()
      expect(screen.queryByText(why)).toBeNull()
      expect(document.querySelector('.cm-activity-status h2')).toBeNull()
      expect(document.querySelector('.cm-activity-status p')).toBeNull()
    } else {
      expect(await screen.findByRole('heading', { name: 'Writes are off' })).toBeVisible()
      expect(await screen.findByText(why)).toBeVisible()
    }
    for (const calm of [
      'No action needed',
      'Guarded work continues automatically. Recovery controls appear only when your decision is required.',
    ])
      expect(screen.queryByText(calm)).toBeNull()
  })

  it('states a lapse beside a library that kept its permission (#1370)', async () => {
    const view = activity({
      configured_libraries: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
      })),
      capabilities: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        state: 'allowed',
        destinations: [
          { destination: 'title', state: 'allowed', consented: library === 'fiction', prepared: 0 },
        ],
      })),
      consented_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      lapsed_consents: [{ connection: 'primary', library: 'history', reason: 'policy_changed' }],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => view),
      getActivityConsent: vi.fn(async () => consentOf(view)),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Some writes are off' })).toBeVisible()
    expect(
      screen.getByText(
        'Write permission for history lapsed because it was given under a policy that is no longer active.',
      ),
    ).toBeVisible()
    expect(screen.getByText('Action needed')).toBeVisible()
    for (const calm of [
      'No action needed',
      'Guarded work continues automatically. Recovery controls appear only when your decision is required.',
    ])
      expect(screen.queryByText(calm)).toBeNull()
  })

  it('never reads calm beside a lapse while Settings is still loading (#1370)', async () => {
    const view = activity({
      configured_libraries: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
      })),
      capabilities: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        state: 'allowed',
        destinations: [
          { destination: 'title', state: 'allowed', consented: library === 'fiction', prepared: 0 },
        ],
      })),
      consented_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      lapsed_consents: [{ connection: 'primary', library: 'history', reason: 'policy_changed' }],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => view),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      // The Settings read never settles, so the names are never ready.
      getSettings: vi.fn(() => new Promise<never>(() => undefined)),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Some writes are off' })).toBeVisible()
    await waitFor(() => expect(http.getSettings).toHaveBeenCalled())
    // The status is not a live region, so it states the lapse by its slug.
    expect(
      screen.getByText(
        'Write permission for history lapsed because it was given under a policy that is no longer active.',
      ),
    ).toBeVisible()
    for (const calm of [
      'No action needed',
      'Guarded work continues automatically. Recovery controls appear only when your decision is required.',
    ])
      expect(screen.queryByText(calm)).toBeNull()
  })

  it('keeps the protected ledger query, evidence, and owner controls bounded', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          ledger: {
            event_type: 'all',
            page: 1,
            page_count: 3,
            page_size: 25,
            query: null,
            range_days: 30,
            total: 51,
          },
          current_waiting: {
            destination: 'title',
            library: 'fiction',
            state: 'retryable',
            work_id: 'current-work',
            work_label: 'Current waiting work',
          },
          events: [
            {
              event_id: 'event-proof',
              event_type: 'safety',
              category: 'recovery',
              change: 'Prepared change paused',
              change_detail: 'Prepared change paused',
              field_label: 'Title',
              evidence: [
                { label: 'Prepared value', value: 'A Wizard of Earthsea' },
                {
                  label: 'Why it stopped',
                  value: 'The current value changed after this was prepared',
                },
              ],
              work_id: 'book-1',
              library: 'fiction',
              destination: 'title',
              state: 'verified',
              origin: 'human',
              occurred_at: 1,
              failure: null,
              work_label: 'Recorded work',
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Activity' })).toBeVisible()
    expect(screen.getByRole('heading', { name: 'No action needed' })).toBeVisible()
    await openActivityAuthority(user)
    expect(screen.getByRole('button', { name: 'Pause writes' })).toBeVisible()
    // The single ambiguous number is gone: waiting is now stated as the four
    // different next steps an owner has (#639).
    expect(screen.queryByText('Waiting to retry')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Progress' }))
    for (const reason of ['Waiting for permission', 'Ready to write', 'Retrying', 'Held'])
      expect(screen.getByText(reason)).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Events' }))
    // The row reads work, field, exact change, result -- and the disclosure
    // says which of its two states it is in (#636).
    expect(screen.getByText('Prepared change paused')).toBeVisible()
    expect(screen.getByText('Title · fiction')).toBeVisible()
    await user.click(screen.getByRole('button', { name: /^Details for /u }))
    expect(screen.getByText('Prepared value')).toBeVisible()
    expect(screen.getByText('The current value changed after this was prepared')).toBeVisible()
    expect(screen.queryByText('Durable evidence')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Progress' }))
    expect(screen.getByText(wholeText('Current waiting work · Title update'))).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Events' }))
    await user.click(screen.getByRole('button', { name: /^Hide details for /u }))
    const pageInput = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await user.clear(pageInput)
    await user.type(pageInput, '3')
    await user.click(screen.getByRole('button', { name: 'Policy changes' }))
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ eventType: 'policy', page: 1 }),
        expect.anything(),
        'foreground',
      ),
    )
    expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(1)
    await user.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ eventType: 'policy', page: 2 }),
        expect.anything(),
        'foreground',
      ),
    )
  })

  it.each([
    ['after the stale restore is queued', true],
    ['before the final navigation resolves', false],
  ])(
    'keeps Inspect focused when Activity All navigation completes %s',
    async (_ordering, restoreQueued) => {
      const user = userEvent.setup()
      const frames: FrameRequestCallback[] = []
      const requestFrame = vi
        .spyOn(window, 'requestAnimationFrame')
        .mockImplementation((callback) => {
          frames.push(callback)
          return frames.length
        })
      const cancelFrame = vi
        .spyOn(window, 'cancelAnimationFrame')
        .mockImplementation(() => undefined)
      let releaseNavigation: (() => void) | undefined
      let restoreNavigation: (() => void) | undefined
      const view = (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 1,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 1,
          },
          events: [
            {
              evidence: [{ label: 'Previous value', value: 'Not set' }],
              work_label: 'Focused activity',
            },
          ],
        })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn((search: ActivitySearch) => Promise.resolve(view(search))),
      }
      try {
        const { router } = renderRoute('/activity', http)
        await screen.findByRole('heading', { name: 'Activity' })
        frames.length = 0
        // The filter buttons are announced as one named group (WCAG 1.3.1).
        const filters = screen.getByRole('group', { name: 'Filter activity by type' })
        expect(within(filters).getAllByRole('button')).toHaveLength(5)
        await user.click(within(filters).getByRole('button', { name: 'Your choices' }))
        await waitFor(() =>
          expect(http.getActivity).toHaveBeenLastCalledWith(
            expect.objectContaining({ eventType: 'review' }),
            expect.anything(),
            'foreground',
          ),
        )
        const originalNavigate = router.navigate.bind(router)
        const delayedNavigate = vi.spyOn(router, 'navigate').mockImplementation(async (options) => {
          const result = await originalNavigate(options)
          return await new Promise<typeof result>((resolve) => {
            releaseNavigation = () => resolve(result)
          })
        })
        restoreNavigation = () => delayedNavigate.mockRestore()
        await user.click(screen.getByRole('button', { name: 'All' }))
        await waitFor(() => expect(releaseNavigation).toBeTypeOf('function'))
        if (restoreQueued) {
          act(() => {
            releaseNavigation?.()
          })
          await waitFor(() => expect(frames).not.toHaveLength(0))
          act(() => {
            frames.shift()?.(0)
          })
        }
        const inspect = screen.getByRole('button', { name: /^Details for /u })
        act(() => {
          inspect.focus()
        })
        expect(inspect).toHaveFocus()
        if (!restoreQueued)
          act(() => {
            releaseNavigation?.()
          })
        await act(async () => {
          await Promise.resolve()
        })
        act(() => {
          while (frames.length) frames.shift()?.(0)
        })
        expect(inspect).toHaveFocus()
        await user.keyboard('{Enter}')
        expect(inspect).toHaveAttribute('aria-expanded', 'true')
        expect(screen.getByText('Previous value')).toBeVisible()
      } finally {
        requestFrame.mockRestore()
        cancelFrame.mockRestore()
        restoreNavigation?.()
      }
    },
  )

  it('preserves Activity drafts and control focus across interleaved route completion', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 3,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 75,
          },
        }),
      ),
    }
    renderRoute('/activity', http)

    await screen.findByRole('heading', { name: 'Activity' })
    await waitFor(() =>
      expect(document.getElementById('main-content')).toHaveAttribute('data-route-focus-identity'),
    )
    const search = screen.getByRole('searchbox', { name: 'Search activity' })
    await user.click(search)
    vi.useFakeTimers()
    try {
      fireEvent.change(search, { target: { value: 'a' } })
      fireEvent.change(search, { target: { value: 'ab' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(250)
      })
      expect(search).toHaveValue('ab')
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'ab', page: 1 }),
        expect.anything(),
        'foreground',
      )
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveFocus()

      fireEvent.change(search, { target: { value: '' } })
      fireEvent.change(search, { target: { value: 'desktop' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(250)
      })
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'desktop', page: 1 }),
        expect.anything(),
        'foreground',
      )
      expect(search).toHaveValue('desktop')
      expect(search).toHaveFocus()
    } finally {
      vi.useRealTimers()
    }

    const next = screen.getByRole('button', { name: 'Next' })
    await user.click(next)
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'desktop', page: 2 }),
        expect.anything(),
        'foreground',
      ),
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Next' })).toHaveFocus())

    const page = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await user.clear(page)
    await user.type(page, '99{Enter}')
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ page: 3 }),
        expect.anything(),
        'foreground',
      ),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveFocus(),
    )

    const currentPage = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await user.clear(currentPage)
    await user.type(currentPage, '2{Escape}')
    expect(http.getActivity).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 3 }),
      expect.anything(),
      'foreground',
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(3),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveFocus(),
    )

    const dateRange = screen.getByRole('combobox', { name: 'Activity date range' })
    await user.click(dateRange)
    await user.click(screen.getByRole('option', { name: 'Last 90 days' }))
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'Activity date range' })).toHaveFocus(),
    )

    const escapedPage = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await user.clear(escapedPage)
    await user.type(escapedPage, '2{Escape}')
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveFocus(),
    )

    const rows = screen.getByRole('combobox', { name: 'Events per activity page' })
    await user.click(rows)
    await user.click(screen.getByRole('option', { name: '50 per page' }))
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'Events per activity page' })).toHaveFocus(),
    )

    await user.click(screen.getByRole('button', { name: 'Last' }))
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(3),
    )
    const previous = screen.getByRole('button', { name: 'Previous' })
    act(() => {
      previous.click()
      previous.click()
    })
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(1),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveFocus(),
    )

    await user.click(screen.getByRole('button', { name: 'Last' }))
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(3),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveFocus(),
    )

    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ page: 3, pageSize: 50 }),
        expect.anything(),
        'foreground',
      ),
    )
  })

  it('keeps Page jump focus when the current Activity date range is chosen', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 3,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 75,
          },
        }),
      ),
    }
    const { router } = renderRoute('/activity?rangeDays=90', http)

    await screen.findByRole('heading', { name: 'Activity' })
    const navigate = vi.spyOn(router, 'navigate')
    const requests = vi.mocked(http.getActivity).mock.calls.length
    const dateRange = screen.getByRole('combobox', { name: 'Activity date range' })
    await user.click(dateRange)
    await user.click(screen.getByRole('option', { name: 'Last 90 days' }))

    expect(dateRange).toHaveFocus()
    expect(navigate).not.toHaveBeenCalled()
    expect(http.getActivity).toHaveBeenCalledTimes(requests)

    const page = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await user.click(page)
    await user.clear(page)
    await user.type(page, '2{Escape}')
    expect(page).toHaveValue(1)
    expect(page).toHaveFocus()
  })

  it('keeps Page jump focus when a search change lands after the owner moved into it', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 3,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 75,
          },
        }),
      ),
    }
    const { router } = renderRoute('/activity?page=2', http)

    await screen.findByRole('heading', { name: 'Activity' })
    const page = screen.getByRole('spinbutton', { name: 'Activity page number' })
    await waitFor(() => expect(page).toHaveValue(2))
    await waitFor(() =>
      expect(document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/activity',
      ),
    )
    await user.click(page)
    await user.clear(page)
    await user.type(page, '3')
    // A range chosen a moment earlier resolves only now (#1554).
    await act(() =>
      router.navigate({
        to: '/activity',
        search: { eventType: 'all', rangeDays: 90, page: 1, pageSize: 25 },
      }),
    )

    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(1),
    )
    expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toBe(page)
    expect(page).toHaveFocus()
  })

  it('lets no pending Activity search pull the owner back once another route is loading', async () => {
    const { router } = renderRoute('/activity', createHttp())
    const search = await screen.findByRole('searchbox', { name: 'Search activity' })
    vi.useFakeTimers()
    try {
      fireEvent.change(search, { target: { value: 'late' } })
      await act(async () => {
        const leaving = router.navigate({ to: '/settings', search: { group: 'connection' } })
        // Activity is still painted while the Settings route loads.
        vi.advanceTimersByTime(250)
        await leaving
      })
    } finally {
      vi.useRealTimers()
    }
    expect(router.state.location.pathname).toBe('/settings')
    expect(router.state.location.search).toEqual({ group: 'connection' })
  })

  it('does not let an unmounted Activity focus callback target a fresh Activity route', async () => {
    const frames = new Map<number, FrameRequestCallback>()
    let nextFrame = 1
    const requestFrame = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback) => {
        const frame = nextFrame++
        frames.set(frame, callback)
        return frame
      })
    const cancelFrame = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((frame) => {
      frames.delete(frame)
    })
    try {
      const getActivity = vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 3,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 75,
          },
        }),
      )
      const { router } = renderRoute('/activity', { ...createHttp(), getActivity })
      await screen.findByRole('heading', { name: 'Activity' })

      fireEvent.click(screen.getByRole('button', { name: 'Next' }))
      await waitFor(() =>
        expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2),
      )
      const outer = [...frames.entries()].at(-1)
      expect(outer).toBeDefined()
      await act(async () => {
        outer?.[1](0)
      })
      const staleInner = [...frames.entries()].at(-1)
      expect(staleInner).toBeDefined()

      await act(async () => {
        await router.navigate({ to: '/library', search: { lens: 'all' } })
      })
      await screen.findByRole('heading', { level: 2, name: 'Works' })
      await act(async () => {
        await router.navigate({
          to: '/activity',
          search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
        })
      })
      await screen.findByRole('heading', { name: 'Activity' })
      const freshSearch = screen.getByRole('searchbox', { name: 'Search activity' })
      freshSearch.focus()

      await act(async () => {
        staleInner?.[1](0)
      })
      expect(freshSearch).toHaveFocus()
    } finally {
      requestFrame.mockRestore()
      cancelFrame.mockRestore()
    }
  })

  it('commits the next page edit once after an Escape cancellation', async () => {
    const user = userEvent.setup()
    const getActivity = vi.fn(async (search: ActivitySearch) =>
      activity({
        ledger: {
          event_type: search.eventType,
          page: search.page,
          page_count: 3,
          page_size: search.pageSize,
          query: search.q ?? null,
          range_days: search.rangeDays,
          total: 75,
        },
      }),
    )
    renderRoute('/activity', { ...createHttp(), getActivity })

    const heading = await screen.findByRole('heading', { name: 'Activity' })
    const focusTarget = heading.closest<HTMLElement>('[data-route-focus]')
    expect(focusTarget).not.toBeNull()
    await waitFor(() => expect(focusTarget).toHaveFocus())
    const page = screen.getByRole('spinbutton', { name: 'Activity page number' })
    const callsBeforeEscape = getActivity.mock.calls.length
    await user.clear(page)
    await user.type(page, '2{Escape}')
    expect(page).toHaveValue(1)
    expect(page).toHaveFocus()
    expect(getActivity).toHaveBeenCalledTimes(callsBeforeEscape)

    await user.clear(page)
    await user.type(page, '2')
    await user.click(screen.getByRole('searchbox', { name: 'Search activity' }))
    await waitFor(() =>
      expect(getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ page: 2 }),
        expect.anything(),
        'foreground',
      ),
    )
    expect(getActivity.mock.calls.filter(([search]) => search.page === 2)).toHaveLength(1)
  })

  it.each([
    ['a', 'ab'],
    ['ab', 'a'],
  ] as const)(
    'keeps the latest Activity query draft when deferred replacements complete %s then %s',
    async (first, second) => {
      const deferred = new Map<string, { resolve: (value: ActivityView) => void }>()
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn((search: ActivitySearch) => {
          if (search.q !== 'a' && search.q !== 'ab')
            return Promise.resolve(
              activity({
                ledger: {
                  event_type: search.eventType,
                  page: search.page,
                  page_count: 3,
                  page_size: search.pageSize,
                  query: search.q ?? null,
                  range_days: search.rangeDays,
                  total: 75,
                },
              }),
            )
          return new Promise<ActivityView>((resolve) => {
            deferred.set(search.q ?? '', { resolve })
          })
        }),
      }
      renderRoute('/activity', http)
      await screen.findByRole('heading', { name: 'Activity' })
      vi.useFakeTimers()
      try {
        const query = screen.getByRole('searchbox', { name: 'Search activity' })
        fireEvent.change(query, { target: { value: 'a' } })
        await act(async () => {
          await vi.advanceTimersByTimeAsync(150)
        })
        expect(deferred.has('a')).toBe(true)
        fireEvent.change(query, { target: { value: 'ab' } })
        await act(async () => {
          await vi.advanceTimersByTimeAsync(150)
        })
        expect(deferred.has('ab')).toBe(true)

        act(() => {
          deferred.get(first)?.resolve(
            activity({
              ledger: {
                event_type: 'all',
                page: 1,
                page_count: 3,
                page_size: 25,
                query: first,
                range_days: 30,
                total: 75,
              },
            }),
          )
        })
        act(() => {
          deferred.get(second)?.resolve(
            activity({
              ledger: {
                event_type: 'all',
                page: 1,
                page_count: 3,
                page_size: 25,
                query: second,
                range_days: 30,
                total: 75,
              },
            }),
          )
        })

        await act(async () => {
          await vi.advanceTimersByTimeAsync(1)
        })
        expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('ab')
      } finally {
        vi.useRealTimers()
      }
    },
  )

  it.each([
    ['hides', 1, 1, false],
    ['shows', 1, 2, true],
    ['shows', 2, 1, true],
  ] as const)('%s the pager on page %i of %i', async (_verb, page, pageCount, shown) => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn((search: ActivitySearch) =>
        Promise.resolve(
          activity({
            ledger: {
              event_type: search.eventType,
              page,
              page_count: pageCount,
              page_size: search.pageSize,
              query: search.q ?? null,
              range_days: search.rangeDays,
              total: pageCount,
            },
          }),
        ),
      ),
    }
    renderRoute(`/activity?page=${String(page)}`, http)
    await screen.findByRole('heading', { name: 'Activity' })
    await waitFor(() => expect(http.getActivity).toHaveBeenCalled())
    // One page needs no page controls; a later page keeps them to go back.
    expect(await screen.findByText(`of ${String(pageCount)} events`)).toBeVisible()
    const pager = screen.queryByRole('navigation', { name: 'Activity pages' })
    if (shown) expect(pager).toBeVisible()
    else expect(pager).toBeNull()
  })

  it('hands focus to the page size when a refetch leaves one page and the pager goes', async () => {
    let pageCount = 2
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn((search: ActivitySearch) =>
        Promise.resolve(
          activity({
            ledger: {
              event_type: search.eventType,
              page: 1,
              page_count: pageCount,
              page_size: search.pageSize,
              query: search.q ?? null,
              range_days: search.rangeDays,
              total: pageCount,
            },
          }),
        ),
      ),
    }
    const { queryClient } = renderRoute('/activity', http)
    const pager = await screen.findByRole('navigation', { name: 'Activity pages' })
    const next = within(pager).getByRole('button', { name: 'Next' })
    next.focus()
    expect(next).toHaveFocus()

    pageCount = 1
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() =>
      expect(screen.queryByRole('navigation', { name: 'Activity pages' })).toBeNull(),
    )
    // Focus stays beside where it was, never on the document.
    expect(screen.getByRole('combobox', { name: 'Events per activity page' })).toHaveFocus()
  })

  it('preserves the next query debounce when the prior response is acknowledged', async () => {
    let resolveFirst!: (value: ActivityView) => void
    const view = (search: ActivitySearch) =>
      activity({
        ledger: {
          event_type: search.eventType,
          page: search.page,
          page_count: 1,
          page_size: search.pageSize,
          query: search.q ?? null,
          range_days: search.rangeDays,
          total: search.q === 'ab' ? 0 : 1,
        },
      })
    const getActivity = vi.fn((search: ActivitySearch) =>
      search.q === 'a'
        ? new Promise<ActivityView>((resolve) => {
            resolveFirst = resolve
          })
        : Promise.resolve(view(search)),
    )
    renderRoute('/activity', { ...createHttp(), getActivity })
    await screen.findByRole('heading', { name: 'Activity' })
    const query = screen.getByRole('searchbox', { name: 'Search activity' })
    query.focus()
    vi.useFakeTimers()
    try {
      fireEvent.change(query, { target: { value: 'a' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      expect(resolveFirst).toBeDefined()
      fireEvent.change(query, { target: { value: 'ab' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
        resolveFirst(view({ q: 'a', eventType: 'all', page: 1, pageSize: 25, rangeDays: 30 }))
        await vi.advanceTimersByTimeAsync(1)
      })
      expect(query).toHaveValue('ab')
      expect(query).toHaveFocus()
      expect(getActivity.mock.calls.some(([search]) => search.q === 'ab')).toBe(false)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(100)
      })
      expect(getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'ab', page: 1 }),
        expect.anything(),
        'foreground',
      )
      expect(query).toHaveValue('ab')
      expect(query).toHaveFocus()
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps slow sequential search editing focused when a prior dropdown replacement settles late', async () => {
    const deferred = new Map<string, { resolve: (value: ActivityView) => void }>()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn((search: ActivitySearch) => {
        const key = search.q ?? `rows-${String(search.pageSize)}`
        if (search.pageSize !== 50 && !search.q?.startsWith('desktop'))
          return Promise.resolve(
            activity({
              ledger: {
                event_type: search.eventType,
                page: search.page,
                page_count: 3,
                page_size: search.pageSize,
                query: search.q ?? null,
                range_days: search.rangeDays,
                total: 75,
              },
            }),
          )
        return new Promise<ActivityView>((resolve) => {
          deferred.set(key, { resolve })
        })
      }),
    }
    const user = userEvent.setup({ delay: 175 })
    renderRoute('/activity', http)

    await screen.findByRole('heading', { name: 'Activity' })
    const rows = screen.getByRole('combobox', { name: 'Events per activity page' })
    await user.click(rows)
    await user.click(screen.getByRole('option', { name: '50 per page' }))
    await waitFor(() => expect(deferred.has('rows-50')).toBe(true))

    const search = screen.getByRole('searchbox', { name: 'Search activity' })
    await user.click(search)
    await user.type(search, 'desktop')
    await waitFor(() => expect(deferred.has('desktop')).toBe(true))
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('desktop')
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveFocus()

    act(() => {
      deferred.get('rows-50')?.resolve(
        activity({
          ledger: {
            event_type: 'all',
            page: 1,
            page_count: 3,
            page_size: 50,
            query: null,
            range_days: 30,
            total: 75,
          },
        }),
      )
    })
    await waitFor(() =>
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('desktop'),
    )
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveFocus()

    act(() => {
      deferred.get('desktop')?.resolve(
        activity({
          ledger: {
            event_type: 'all',
            page: 1,
            page_count: 3,
            page_size: 50,
            query: 'desktop',
            range_days: 30,
            total: 75,
          },
        }),
      )
    })
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'desktop' }),
        expect.anything(),
        'foreground',
      ),
    )
  }, 10_000)

  it('retains the Activity search draft through a pending same-query page-size replacement', async () => {
    expect(activityRoute.options.pendingMs).toBe(Infinity)
    let resolveRows: ((value: ActivityView) => void) | undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn((search: ActivitySearch) => {
        if (search.q === 'ab' && search.pageSize === 50)
          return new Promise<ActivityView>((resolve) => {
            resolveRows = resolve
          })
        return Promise.resolve(
          activity({
            ledger: {
              event_type: search.eventType,
              page: search.page,
              page_count: 3,
              page_size: search.pageSize,
              query: search.q ?? null,
              range_days: search.rangeDays,
              total: 75,
            },
          }),
        )
      }),
    }
    const user = userEvent.setup()
    renderRoute('/activity?q=ab', http)

    const search = await screen.findByRole('searchbox', { name: 'Search activity' })
    const rows = screen.getByRole('combobox', { name: 'Events per activity page' })
    await user.click(rows)
    await user.click(screen.getByRole('option', { name: '50 per page' }))
    await waitFor(() => expect(resolveRows).toBeTypeOf('function'))
    search.focus()
    await user.clear(search)
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toBe(search)
    expect(search).toHaveValue('')
    expect(search).toHaveFocus()

    act(() => {
      resolveRows?.(
        activity({
          ledger: {
            event_type: 'all',
            page: 1,
            page_count: 3,
            page_size: 50,
            query: 'ab',
            range_days: 30,
            total: 75,
          },
        }),
      )
    })
    await waitFor(() => expect(search).toHaveValue(''))
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toBe(search)
    expect(search).toHaveFocus()

    await user.type(search, 'desktop')
    expect(search).toHaveValue('desktop')
    expect(search).toHaveFocus()
    await waitFor(() =>
      expect(http.getActivity).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'desktop' }),
        expect.anything(),
        'foreground',
      ),
    )
  })

  it('uses memory-history traversal, rather than synthetic popstate, as Activity query and page authority', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: search.eventType,
            page: search.page,
            page_count: 3,
            page_size: search.pageSize,
            query: search.q ?? null,
            range_days: search.rangeDays,
            total: 75,
          },
        }),
      ),
    }
    const user = userEvent.setup()
    const { router } = renderRoute('/activity?q=first&page=1', http)

    await screen.findByRole('heading', { name: 'Activity' })
    await router.navigate({
      to: '/activity',
      search: { eventType: 'all', q: 'second', rangeDays: 30, page: 2, pageSize: 25 },
    })
    await waitFor(() =>
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('second'),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2),
    )

    const editingSearch = screen.getByRole('searchbox', { name: 'Search activity' })
    await user.clear(editingSearch)
    await user.type(editingSearch, 'editing')
    act(() => router.history.back())
    await waitFor(() =>
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('first'),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(1),
    )

    act(() => router.history.forward())
    await waitFor(() =>
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('second'),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2),
    )

    await router.navigate({
      to: '/activity',
      search: { eventType: 'all', q: 'second', rangeDays: 30, page: 3, pageSize: 25 },
    })
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(3),
    )
    act(() => router.history.back())
    await waitFor(() =>
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('second'),
    )
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2),
    )

    fireEvent.popState(window)
    expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('second')
    expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2)
  })

  it('gives a traversal target authority over an abandoned local page identity', async () => {
    const deferred = new Map<number, (value: ActivityView) => void>()
    const getActivity = vi.fn((search: ActivitySearch) => {
      if (search.page === 1)
        return Promise.resolve(
          activity({
            ledger: {
              event_type: search.eventType,
              page: 1,
              page_count: 3,
              page_size: search.pageSize,
              query: search.q ?? null,
              range_days: search.rangeDays,
              total: 75,
            },
          }),
        )
      return new Promise<ActivityView>((resolve) => {
        deferred.set(search.page, resolve)
      })
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity,
    }
    const user = userEvent.setup()
    const { router } = renderRoute('/activity?q=canonical&page=1', http)

    await screen.findByRole('heading', { name: 'Activity' })
    await user.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(deferred.has(2)).toBe(true))
    await user.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(deferred.has(3)).toBe(true))
    act(() => {
      deferred.get(3)?.(
        activity({
          ledger: {
            event_type: 'all',
            page: 3,
            page_count: 3,
            page_size: 25,
            query: 'canonical',
            range_days: 30,
            total: 75,
          },
        }),
      )
    })
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(3),
    )

    vi.useFakeTimers()
    try {
      fireEvent.change(screen.getByRole('searchbox', { name: 'Search activity' }), {
        target: { value: 'draft' },
      })
      act(() => router.history.back())
      await act(async () => {
        await vi.advanceTimersByTimeAsync(151)
      })
      expect(getActivity.mock.calls.some(([search]) => search.q === 'draft')).toBe(false)
      expect(router.state.location.search).toMatchObject({ q: 'canonical', page: 2 })
      act(() => {
        deferred.get(2)?.(
          activity({
            ledger: {
              event_type: 'all',
              page: 2,
              page_count: 3,
              page_size: 25,
              query: 'canonical',
              range_days: 30,
              total: 75,
            },
          }),
        )
      })
      await act(async () => {
        await Promise.resolve()
      })
      expect(screen.getByRole('searchbox', { name: 'Search activity' })).toHaveValue('canonical')
      expect(screen.getByRole('spinbutton', { name: 'Activity page number' })).toHaveValue(2)
      expect(router.state.location.search).toMatchObject({ q: 'canonical', page: 2 })
    } finally {
      vi.useRealTimers()
    }
  })
})

it.each([
  'The source supplied no ISBN',
  'The ISBN source could not be reached',
  'The source ISBN was malformed or incomplete',
  'The sources supplied conflicting ISBNs',
  'The supplied ISBN was not sufficiently associated with this recording',
])('explains an unchanged ISBN without offering a write: %s', async (reason) => {
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue(
    activity({
      events: [
        {
          event_id: 'shadow_outcome_set_synthetic:isbn',
          destination: 'isbn',
          field_label: 'ISBN',
          state: 'unchanged',
          origin: 'automatic_policy',
          event_type: 'metadata',
          category: 'automatic',
          change: 'Left ISBN unchanged',
          change_detail: 'Left ISBN unchanged',
          evidence: [
            { label: 'Why it stayed unchanged', value: reason },
            { label: 'Outcome', value: 'No ISBN change was prepared at this evaluation' },
          ],
        },
      ],
    }),
  )
  renderRoute('/activity', http)
  await screen.findByText('Left ISBN unchanged')
  await userEvent.setup().click(screen.getByRole('button', { name: /^Details for /u }))
  expect(screen.getByText(reason)).toBeVisible()
  expect(screen.getByText('No ISBN change was prepared at this evaluation')).toBeVisible()
  expect(screen.queryByRole('button', { name: /Apply ISBN|Retry ISBN/ })).toBeNull()
})

it('skips speculative Activity data work and starts its required navigation read in foreground', async () => {
  const reads: {
    signal: AbortSignal | undefined
    purpose: string | undefined
    resolve: (value: ActivityView) => void
  }[] = []
  const http = createHttp()
  http.getActivity = vi.fn<ReviewHttp['getActivity']>(
    (_search, signal, purpose) =>
      new Promise((resolve, reject) => {
        reads.push({ signal, purpose, resolve })
        signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
      }),
  )
  const { router } = renderRoute('/library?lens=all', http)
  expect(await screen.findByRole('heading', { name: 'Works' })).toBeVisible()
  // Library's notice reads only the consent state, in the foreground (#1236).
  await waitFor(() => expect(http.getActivityConsent).toHaveBeenCalledTimes(1))
  expect(vi.mocked(http.getActivityConsent).mock.calls[0]?.[1]).toBe('foreground')
  expect(http.getActivity).not.toHaveBeenCalled()
  await router.preloadRoute({
    to: '/activity',
    search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
  })
  expect(reads).toHaveLength(0)
  let navigation: Promise<void> | undefined
  act(() => {
    navigation = router.navigate({
      to: '/activity',
      search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
    })
  })
  await waitFor(() => expect(reads).toHaveLength(1))
  expect(reads[0]?.purpose).toBe('foreground')
  expect(reads[0]?.signal?.aborted).toBe(false)
  await act(async () => {
    reads[0]?.resolve(activity())
    await navigation
  })
  expect(await screen.findByRole('heading', { name: 'Activity' })).toBeVisible()
  expect(http.getActivity).toHaveBeenCalledTimes(1)
})

it.each([
  ['cancel', 'activity-consent'],
  ['success', 'activity-consent'],
  ['cancel', 'activity-consent'],
  ['cancel', 'other-section'],
])('closes %s from #%s without reopening on remount', async (close, hash) => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getActivity = vi.fn(async () =>
    activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 1 }],
        },
      ],
    }),
  )
  const ready = permissionReadiness(await http.getActivity())
  vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(await http.getActivity()))
  vi.mocked(http.getActivity).mockClear()
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(ready)
  const { router } = renderRoute(
    `/activity?eventType=policy&rangeDays=7&page=1&pageSize=50#${hash}`,
    http,
  )
  if (hash !== 'activity-consent') {
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
  }
  await screen.findByRole('button', { name: 'Cancel' })
  if (close === 'success') {
    await user.click(await screen.findByRole('checkbox'))
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
    await waitFor(() =>
      expect(http.activityCommand).toHaveBeenCalledExactlyOnceWith('activity/consent', {
        grants: [{ library: 'fiction', destinations: ['title'] }],
      }),
    )
  } else if (close === 'toggle') {
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
  } else await user.click(screen.getByRole('button', { name: 'Cancel' }))
  const closedHash = ''
  await waitFor(() => expect(router.state.location.hash).toBe(closedHash))
  expect(router.state.location.search).toEqual({
    eventType: 'policy',
    rangeDays: 7,
    page: 1,
    pageSize: 50,
  })
  expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
  const search = { eventType: 'policy', rangeDays: 7, page: 1, pageSize: 50 } as const
  await act(async () => {
    await router.navigate({ to: '/library', search: { lens: 'all' } })
  })
  await screen.findByRole('heading', { level: 2, name: 'Works' })
  await act(async () => {
    await router.navigate({ to: '/activity', search, hash: closedHash })
  })
  await screen.findByRole('heading', { name: 'Activity' })
  expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
  if (close !== 'success') expect(http.activityCommand).not.toHaveBeenCalled()
})

const permissionHistory = activity({
  configured_libraries: [
    {
      connection: 'primary',
      library: 'fiction',
      prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
    },
  ],
  capabilities: [
    {
      connection: 'primary',
      library: 'fiction',
      state: 'allowed',
      destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 1 }],
    },
  ],
})

it.each([false, 'error'] as const)(
  'keeps %s readiness distinct and requires explicit retry',
  async (outcome) => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    if (outcome === 'error')
      vi.mocked(http.getActivityPermissionReadiness).mockRejectedValueOnce(
        new ApiError(503, 'unavailable'),
      )
    else
      vi.mocked(http.getActivityPermissionReadiness).mockResolvedValueOnce(
        permissionReadiness(permissionHistory, outcome),
      )
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
      permissionReadiness(permissionHistory),
    )
    renderRoute('/activity', http)
    expect(http.getActivityPermissionReadiness).not.toHaveBeenCalled()
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(
      await screen.findByText(
        outcome === false
          ? 'The backup check did not pass. Check again before turning writes on.'
          : 'The check before giving permission did not run, so none was given. Try again.',
      ),
    ).toBeVisible()
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
    // Every check that has run reads Check again, whatever it found (#1765).
    expect(screen.queryByRole('button', { name: 'Retry permission check' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Check again' }))
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeEnabled())
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(http.activityCommand).not.toHaveBeenCalled()
  },
)

// Under fake timers: runs the clock a millisecond at a time until `check` holds.
const tickUntil = async (check: () => void) => {
  for (let tick = 0; tick < 100; tick += 1) {
    try {
      check()
      return
    } catch {
      await act(() => vi.advanceTimersByTimeAsync(1))
    }
  }
  check()
}
// Under fake timers: opens the permission check and runs the frame it waits for.
const openPermissionCheck = async (http: ReviewHttp) => {
  const open = await vi.waitFor(
    () => screen.getByRole('button', { name: 'Review write permissions' }),
    { interval: 0 },
  )
  fireEvent.click(open)
  await tickUntil(() => expect(http.getActivityPermissionReadiness).toHaveBeenCalled())
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
}

it.each([
  { settles: true, said: 'Backup checked.' },
  {
    settles: false,
    said: 'The backup check did not finish. Check again before turning writes on.',
  },
])(
  'asks three times more while the backup is being read, then says: $said (#2990)',
  async ({ settles, said }) => {
    vi.useFakeTimers()
    try {
      const http = createHttp()
      const readiness = vi.mocked(http.getActivityPermissionReadiness)
      vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
      readiness.mockResolvedValue(permissionReadiness(permissionHistory, null))
      renderRoute('/activity', http)
      await openPermissionCheck(http)
      for (const [asked, wait] of [500, 1_000, 2_000].entries()) {
        expect(screen.getByText('Checking the backup and write permissions…')).toBeVisible()
        if (asked === 2 && settles)
          readiness.mockResolvedValue(permissionReadiness(permissionHistory))
        await act(() => vi.advanceTimersByTimeAsync(wait - 1))
        expect(readiness).toHaveBeenCalledTimes(asked + 1)
        await act(() => vi.advanceTimersByTimeAsync(1))
        expect(readiness).toHaveBeenCalledTimes(asked + 2)
      }
      await tickUntil(() => expect(screen.getByText(said)).toBeVisible())
      await act(() => vi.advanceTimersByTimeAsync(10_000))
      expect(readiness).toHaveBeenCalledTimes(4)
      if (settles) expect(screen.getByRole('checkbox')).toBeEnabled()
      else {
        expect(screen.getByRole('checkbox')).toBeDisabled()
        readiness.mockResolvedValue(permissionReadiness(permissionHistory))
        fireEvent.click(screen.getByRole('button', { name: 'Check again' }))
        await tickUntil(() => expect(screen.getByRole('checkbox')).toBeEnabled())
        expect(screen.getByRole('checkbox')).not.toBeChecked()
      }
    } finally {
      vi.useRealTimers()
    }
  },
)

it('checks again once Activity shows the first prepared change (#2995)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const none = { automatic: 0, human: 0, total: 0, stale_manifest: 0 }
  const empty = {
    ...permissionHistory,
    configured_libraries: permissionHistory.configured_libraries.map((item) => ({
      ...item,
      prepared: none,
    })),
  }
  vi.mocked(http.getActivity).mockResolvedValue(empty)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(empty))
  const { queryClient } = renderRoute('/activity', http)
  await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
  await screen.findByText('Backup checked.')
  expect(screen.getByRole('checkbox')).toBeDisabled()
  const refresh = () =>
    act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
  // Nothing new: the check is not repeated.
  await refresh()
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  // A check that still counts nothing is not repeated on every update.
  await refresh()
  await waitFor(() => expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2))
  await refresh()
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
    permissionReadiness(permissionHistory),
  )
  await user.click(screen.getByRole('button', { name: 'Check again' }))
  await waitFor(() => expect(screen.getByRole('checkbox')).toBeEnabled())
  expect(screen.getByRole('checkbox')).not.toBeChecked()
})

it('reads Activity again as preparation moves while a checked library has no change (#2995)', async () => {
  vi.useFakeTimers()
  try {
    const http = createHttp()
    const updates = createLiveStream()
    const reads = vi.mocked(http.getActivity)
    const readiness = vi.mocked(http.getActivityPermissionReadiness)
    const empty = {
      ...permissionHistory,
      configured_libraries: permissionHistory.configured_libraries.map((item) => ({
        ...item,
        prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
      })),
    }
    reads.mockResolvedValue(empty)
    readiness.mockResolvedValue(permissionReadiness(empty))
    renderRoute('/activity', http, updates)
    await openPermissionCheck(http)
    const checkedAt = performance.now()
    await tickUntil(() => expect(screen.getByText('Backup checked.')).toBeVisible())
    expect(screen.getByRole('checkbox')).toBeDisabled()
    const move = () =>
      act(() => {
        updates.announce({ sequence: 1, subject: null, topic: 'preparation' })
        updates.announce({ sequence: 2, subject: null, topic: 'library' })
      })
    const readFiveSecondsAfter = async (from: number) => {
      const before = reads.mock.calls.length
      await act(() => vi.advanceTimersByTimeAsync(from + 4_999 - performance.now()))
      expect(reads).toHaveBeenCalledTimes(before)
      await act(() => vi.advanceTimersByTimeAsync(1))
      expect(reads).toHaveBeenCalledTimes(before + 1)
    }
    // The check itself asks once, for a change prepared while it ran.
    await readFiveSecondsAfter(checkedAt)
    const settled = reads.mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(20_000))
    expect(reads).toHaveBeenCalledTimes(settled)
    expect(readiness).toHaveBeenCalledOnce()
    reads.mockResolvedValue(permissionHistory)
    readiness.mockResolvedValue(permissionReadiness(permissionHistory))
    move()
    await readFiveSecondsAfter(performance.now())
    await tickUntil(() => expect(screen.getByRole('checkbox')).toBeEnabled())
    expect(readiness).toHaveBeenCalledTimes(2)
    // Every checked library has a change now, so preparation reads nothing more.
    const prepared = reads.mock.calls.length
    move()
    await act(() => vi.advanceTimersByTimeAsync(20_000))
    expect(reads).toHaveBeenCalledTimes(prepared)
    expect(readiness).toHaveBeenCalledTimes(2)
  } finally {
    vi.useRealTimers()
  }
})

describe('write-permission readiness on an earlier build (#1742)', () => {
  const reloadName = 'Reload'
  const staleLead = (lead: string) => {
    const element = screen.getByText(lead, { exact: false })
    expect(element).not.toHaveAttribute('role')
    expect(element.closest('[role="alert"]')).toBeNull()
    return element
  }

  it('offers the reload when the readiness check meets a newer build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    vi.mocked(http.getActivityPermissionReadiness).mockRejectedValue(new BuildMismatchError())
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    await screen.findByRole('button', { name: reloadName })
    expect(staleLead('The permission check was not loaded.')).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull()
    expect(
      screen.queryByText(
        /^The check before giving permission did not run, so none was given\. Try again\.$/u,
      ),
    ).toBeNull()
  })

  it('moves focus to the reload when Check again meets a newer build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    vi.mocked(http.getActivityPermissionReadiness)
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockRejectedValue(new BuildMismatchError())
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    await user.click(await screen.findByRole('button', { name: 'Check again' }))
    const reload = await screen.findByRole('button', { name: reloadName })
    await waitFor(() => expect(reload).toHaveFocus())
    expect(document.body).not.toHaveFocus()
  })

  it('offers the reload, and sends no grant, when Confirm re-reads the basis on a newer build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
      permissionReadiness(permissionHistory),
    )
    vi.mocked(http.getActivityConsent).mockRejectedValue(new BuildMismatchError())
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeEnabled())
    await user.click(screen.getByRole('checkbox'))
    const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
    await user.click(confirm)
    const reload = await screen.findByRole('button', { name: reloadName })
    staleLead('The check was not run again, so no permission was given.')
    await waitFor(() => expect(reload).toHaveFocus())
    expect(confirm).toHaveAttribute('aria-disabled', 'true')
    await user.click(confirm)
    expect(http.getActivityConsent).toHaveBeenCalledOnce()
    expect(http.activityCommand).not.toHaveBeenCalled()
    expect(screen.queryByText('No answer came back.', { exact: false })).toBeNull()
    expect(
      screen.queryByText(
        /^The check before giving permission did not run, so none was given\. Try again\.$/u,
      ),
    ).toBeNull()
  })
})

it('keeps history usable during checking and discards a late result after close and reopen', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue({
    ...permissionHistory,
    waiting: { ...permissionHistory.waiting, awaiting_permission: 1 },
  })
  let finish!: (value: ReturnType<typeof permissionReadiness>) => void
  let signal: AbortSignal | undefined
  vi.mocked(http.getActivityPermissionReadiness)
    .mockImplementationOnce((requestSignal) => {
      signal = requestSignal
      return new Promise((resolve) => {
        finish = resolve
      })
    })
    .mockResolvedValue(permissionReadiness(permissionHistory, false))
  renderRoute('/activity', http)
  const summary = await screen.findByRole('region', {
    name: 'Writes off',
  })
  const trigger = within(summary).getByRole('button', { name: 'Review write permissions' })
  await user.click(trigger)
  expect(await screen.findByText('Checking the backup and write permissions…')).toBeVisible()
  expect(screen.queryByRole('searchbox', { name: 'Search activity' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Events' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toHaveAttribute(
    'aria-disabled',
    'true',
  )
  expect(http.getActivity).toHaveBeenCalledOnce()
  await user.click(screen.getByRole('button', { name: 'Cancel' }))
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Review write permissions' })).toHaveFocus(),
  )
  expect(signal?.aborted).toBe(true)
  await user.click(screen.getByRole('button', { name: 'Review write permissions' }))
  await screen.findByText('The backup check did not pass. Check again before turning writes on.')
  await act(async () => finish(permissionReadiness(permissionHistory)))
  expect(screen.getByRole('checkbox')).toBeDisabled()
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2)
})

// Changes that wait for their works to be prepared again (#2260).
const preparationHttp = (
  awaiting_preparation: number,
  rest: Parameters<typeof activity>[0] = {},
  paused = true,
): ReviewHttp => ({
  ...createHttp(),
  getActivity: vi.fn(async () =>
    activity({ ...rest, waiting: { ...activity().waiting, awaiting_preparation } }),
  ),
  getPreparation: vi.fn(async () => ({ ...idlePreparation, paused })),
})

const pausedConnection = (state: 'paused' | 'recovered'): PreparationView => ({
  ...idlePreparation,
  schema_version: 'review-preparation-v3',
  recovery_required: false,
  active: false,
  actionable: false,
  paused: false,
  libraries: [],
  connections: [
    {
      connection: 'primary',
      code: 'unavailable',
      state,
      affected: 1,
      updated_at: 1,
      next_check_at: null,
    },
  ],
})

/** One Activity page with a hand-driven live stream and a checked, ticked draft. */
const renderDraft = async (history: ActivityView = permissionHistory) => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue(history)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(history))
  vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(history))
  const stream = createLiveStream()
  const rendered = renderRoute('/activity', http, stream)
  await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
  await user.click(await screen.findByRole('checkbox', { name: /fiction/i }))
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeEnabled()
  return { ...rendered, http, stream, user }
}

it.each([
  'activity',
  'case',
  'library',
  'preparation',
  'resync',
  'history',
  'visibility',
  'focus',
  'offline',
  'connection',
  'stream-state',
  'connection-condition',
  'filter-change',
  'same-basis retry',
] as const)('keeps a selected permission draft on %s', async (cause) => {
  const { http, queryClient, stream, user } = await renderDraft()
  const reads = vi.mocked(http.getActivity).mock.calls.length
  await act(async () => {
    if (cause === 'history') await queryClient.invalidateQueries({ queryKey: ['activity'] })
    else if (cause === 'visibility') document.dispatchEvent(new Event('visibilitychange'))
    else if (cause === 'focus') {
      focusManager.setFocused(false)
      focusManager.setFocused(undefined)
    } else if (cause === 'offline') {
      // A flap rather than a lasting loss, which would pause every later query.
      window.dispatchEvent(new Event('offline'))
      window.dispatchEvent(new Event('online'))
    } else if (cause === 'connection') stream.setState('degraded')
    else if (cause === 'stream-state') {
      stream.setState('degraded')
      stream.setState('live')
    } else if (cause === 'connection-condition') {
      vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('paused'))
      await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
      vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('recovered'))
      await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
    } else if (cause !== 'filter-change' && cause !== 'same-basis retry')
      stream.announce({ sequence: 1, subject: null, topic: cause })
  })
  if (cause === 'filter-change') {
    await user.click(screen.getByRole('button', { name: 'Events' }))
    await user.click(screen.getByRole('button', { name: 'Your choices' }))
    await waitFor(() => expect(http.getActivity).toHaveBeenCalledTimes(reads + 1))
    await user.click(screen.getByRole('button', { name: 'Write permissions' }))
  }
  if (cause === 'same-basis retry') {
    await user.click(screen.getByRole('button', { name: 'Check again' }))
    await waitFor(() => expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2))
  }
  if (cause === 'history' || cause === 'activity')
    await waitFor(() => expect(http.getActivity).toHaveBeenCalledTimes(reads + 1))
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeEnabled(),
  )
  expect(screen.getByRole('checkbox')).toBeChecked()
  expect(screen.queryByText(basisChanged)).toBeNull()
  // The surviving draft grants exactly what was ticked, and nothing more.
  await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
  await waitFor(() =>
    expect(http.activityCommand).toHaveBeenCalledExactlyOnceWith('activity/consent', {
      grants: [{ library: 'fiction', destinations: ['title'] }],
    }),
  )
})

it('keeps keyboard focus on Check again while its check runs, and ignores a second press', async () => {
  const { http, user } = await renderDraft()
  let finish!: (value: ReturnType<typeof permissionReadiness>) => void
  vi.mocked(http.getActivityPermissionReadiness).mockImplementationOnce(
    () => new Promise((resolve) => (finish = resolve)),
  )
  const retry = screen.getByRole('button', { name: 'Check again' })
  retry.focus()
  await user.keyboard('{Enter}')
  await screen.findByText('Checking the backup and write permissions…')
  expect(retry).toHaveFocus()
  expect(retry).toHaveAttribute('aria-disabled', 'true')
  await user.keyboard('{Enter}')
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2)
  await act(async () => finish(permissionReadiness(permissionHistory)))
  await waitFor(() => expect(retry).not.toHaveAttribute('aria-disabled'))
  expect(retry).toHaveFocus()
  expect(screen.getByRole('checkbox')).toBeChecked()
})

it('holds the ticks behind a connection condition and frees them on recovery', async () => {
  const { http, queryClient } = await renderDraft()
  vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('paused'))
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
  })
  await waitFor(() => expect(screen.getByRole('checkbox')).toBeDisabled())
  expect(screen.getByRole('checkbox')).toBeChecked()
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
  vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('recovered'))
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
  })
  await waitFor(() => expect(screen.getByRole('checkbox')).toBeEnabled())
  expect(screen.getByRole('checkbox')).toBeChecked()
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeEnabled()
})

it('keeps the ticks when a re-check finds a different write plan (#1336)', async () => {
  const { http, user } = await renderDraft()
  const review = screen.getByRole('region', { name: 'Write permissions' })
  expect(
    within(review).getByText(
      '1 change is prepared so far. Permission also covers changes prepared after you give it.',
    ),
  ).toBeVisible()
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
    ...permissionReadiness(permissionHistory),
    plan: {
      total: 3,
      groups: [{ library: 'fiction', destination: 'title', kind: 'automatic', count: 3, rows: [] }],
    },
  })

  await user.click(screen.getByRole('button', { name: 'Check again' }))

  expect(
    await within(review).findByText(
      '3 changes are prepared so far. Permission also covers changes prepared after you give it.',
    ),
  ).toBeVisible()
  expect(screen.getByRole('checkbox')).toBeChecked()
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeEnabled()
})

it('saves the write plan file from the permission review without granting anything (#1336)', async () => {
  const { http, user } = await renderDraft()
  const saved: string[] = []
  const created = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:plan')
  const revoked = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    saved.push(this.download)
  })
  try {
    await user.click(screen.getByRole('button', { name: 'Download CSV' }))

    await waitFor(() => expect(saved).toEqual(['mechanical-librarian-write-plan.csv']))
    expect(http.downloadActivityWritePlan).toHaveBeenCalledWith(
      'csv',
      expect.any(AbortSignal),
      expect.any(Function),
    )
    // The saved file's URL outlives the click; it is let go a minute later.
    expect(revoked).not.toHaveBeenCalled()
    expect(http.activityCommand).not.toHaveBeenCalled()
    expect(screen.getByRole('checkbox')).toBeChecked()
  } finally {
    created.mockRestore()
    revoked.mockRestore()
    click.mockRestore()
  }
})

it('lists each field’s prepared changes under it in the permission review (#1336)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(permissionHistory))
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
    ...permissionReadiness(permissionHistory),
    plan: {
      total: 1,
      groups: [
        {
          library: 'fiction',
          destination: 'title',
          kind: 'automatic',
          count: 1,
          rows: [
            {
              work: 'Real Tigers',
              authors: 'Mick Herron',
              current: 'Not set',
              new: 'Real Tigers',
              reason: 'Title and subtitle: Separate title and subtitle',
              sources: ['Hardcover'],
            },
          ],
        },
      ],
    },
  })
  renderRoute('/activity', http, createLiveStream())
  await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))

  const fields = await screen.findByRole('list', { name: /fields$/ })
  const title = within(fields).getByText('Title').closest('li') as HTMLElement
  const group = within(title).getByRole('group')
  // A small plan starts open and lists every change where its field is decided.
  expect(group).toHaveAttribute('open')
  expect(within(title).getByText('Chosen automatically')).toBeVisible()
  expect(within(title).getByText('1 change')).toBeVisible()
  expect(within(title).getByText('Real Tigers', { selector: 'strong *' })).toBeVisible()
  expect(within(title).getByText('Not set')).toBeVisible()
  expect(
    within(title).getByText('Title and subtitle: Separate title and subtitle · Hardcover'),
  ).toBeVisible()
  // The ticks are untouched by reading the plan.
  expect(screen.getByRole('checkbox')).not.toBeChecked()
})

it('groups the digits of prepared counts in the permission review (#1336)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const ready = permissionReadiness(permissionHistory)
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(permissionHistory))
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
    ...ready,
    capabilities: ready.capabilities.map((item) => ({
      ...item,
      destinations: item.destinations.map((entry) => ({ ...entry, prepared: 1100 })),
    })),
  })
  renderRoute('/activity', http, createLiveStream())
  await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))

  // The field lines agree with the plan's grouped counts beside them.
  const fields = await screen.findAllByRole('list', { name: /fields$/ })
  expect(fields[0]).toHaveTextContent('1,100 prepared')
  expect(fields[0]).not.toHaveTextContent('1100 prepared')
})

const basisChanged = 'Your library settings changed. Check write permissions again.'
const grantedHistory: ActivityView = {
  ...permissionHistory,
  capabilities: permissionHistory.capabilities.map((item) => ({
    ...item,
    destinations: item.destinations.map((entry) => ({ ...entry, consented: true })),
  })),
}

it.each(['consent', 'policy'] as const)(
  'discards the draft when Confirm finds the %s changed, and sends nothing',
  async (change) => {
    const { http, user } = await renderDraft()
    if (change === 'consent')
      vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(grantedHistory))
    else
      vi.mocked(http.getPolicyState).mockResolvedValue({
        ...(await createHttp().getPolicyState()),
        policy_id: 'policy-2',
      })
    const consentReads = vi.mocked(http.getActivityConsent).mock.calls.length
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
    const review = screen.getByRole('region', { name: 'Write permissions' })
    await waitFor(() => expect(within(review).getByRole('status')).toHaveTextContent(basisChanged))
    expect(http.getActivityConsent).toHaveBeenCalledTimes(consentReads + 1)
    expect(http.activityCommand).not.toHaveBeenCalled()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
    const check = screen.getByRole('button', { name: 'Check write permissions' })
    await waitFor(() => expect(check).toHaveFocus())
    // A new check starts a new draft; the discarded ticks are not carried over.
    await user.click(check)
    expect(await screen.findByRole('checkbox')).not.toBeChecked()
    // The check's line and the write plan's download line (#1336).
    for (const line of within(review).getAllByRole('status'))
      expect(line).not.toHaveTextContent(basisChanged)
  },
)

it('keeps the draft when the verification read fails, so Confirm can be pressed again', async () => {
  const { http, user } = await renderDraft()
  vi.mocked(http.getActivityConsent).mockRejectedValueOnce(new ApiError(503, 'unavailable'))
  const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
  await user.click(confirm)
  const review = screen.getByRole('region', { name: 'Write permissions' })
  await waitFor(() =>
    expect(within(review).getByRole('alert')).toHaveTextContent(
      /^The check before giving permission did not run, so none was given\. Try again\.$/,
    ),
  )
  expect(http.activityCommand).not.toHaveBeenCalled()
  expect(screen.getByRole('checkbox')).toBeChecked()
  expect(confirm).toBeEnabled()
  await user.click(confirm)
  await waitFor(() =>
    expect(http.activityCommand).toHaveBeenCalledExactlyOnceWith('activity/consent', {
      grants: [{ library: 'fiction', destinations: ['title'] }],
    }),
  )
})

it('states the requirement beside Confirm and the scope only over included destinations', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const excludedOnly: ActivityView = {
    ...permissionHistory,
    capabilities: permissionHistory.capabilities.map((item) => ({
      ...item,
      state: 'not_ready' as const,
      destinations: item.destinations.map((entry) => ({
        ...entry,
        state: 'insufficient_permission' as const,
      })),
    })),
  }
  let finish!: (value: ReturnType<typeof permissionReadiness>) => void
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  vi.mocked(http.getActivityPermissionReadiness)
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve
        }),
    )
    .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    .mockResolvedValueOnce(permissionReadiness(excludedOnly))
    .mockResolvedValue(permissionReadiness(permissionHistory))
  renderRoute('/activity', http)
  const scope = /^Only included fields are written\./
  await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
  const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
  expect(confirm).toHaveAccessibleDescription('Choose the libraries to include, then confirm.')
  expect(confirm.previousElementSibling).toHaveTextContent(
    'Choose the libraries to include, then confirm.',
  )
  expect(await screen.findByText('Checking the backup and write permissions…')).toBeVisible()
  expect(screen.queryByText(scope)).toBeNull()
  await waitFor(() => expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce())
  await act(async () => finish(permissionReadiness(permissionHistory)))
  expect(await screen.findByText(scope)).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Check again' }))
  await screen.findByText(
    'The check before giving permission did not run, so none was given. Try again.',
  )
  expect(screen.queryByText(scope)).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Check again' }))
  await screen.findByText('Excluded: the connection lacks permission for it')
  expect(screen.queryByText(scope)).toBeNull()
  expect(confirm).toHaveAccessibleDescription('Choose the libraries to include, then confirm.')
})

it('announces success through a page status already mounted and moves focus to it', async () => {
  const { http, user } = await renderDraft({
    ...permissionHistory,
    waiting: { ...permissionHistory.waiting, awaiting_permission: 1 },
  })
  const page = document.querySelector('.cm-activity-route > .activity-command-status')
  expect(page).toBeInstanceOf(HTMLElement)
  expect(page).toHaveAttribute('role', 'status')
  expect(page).toBeEmptyDOMElement()
  vi.mocked(http.getActivity).mockResolvedValue({
    ...grantedHistory,
    enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
    waiting: { ...permissionHistory.waiting, scheduled: 1 },
  })
  await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
  await waitFor(() => expect(page).toHaveTextContent('The change was made.'))
  expect(document.querySelector('.cm-activity-route > .activity-command-status')).toBe(page)
  await waitFor(() => expect(page).toHaveFocus())
  expect(screen.queryByRole('region', { name: 'Write permissions' })).toBeNull()
  // It reads directly under the card, and the next Tab continues from there.
  expect(document.querySelector('.activity-write-summary')).toBeVisible()
  await user.tab()
  expect(document.activeElement?.closest('.cm-activity-status')).not.toBeNull()
})

it('keeps focus on a busy Confirm and sends one grant for a double press', async () => {
  const { http } = await renderDraft()
  let finish!: () => void
  vi.mocked(http.activityCommand).mockImplementation(
    () => new Promise<never>((resolve) => (finish = () => resolve(undefined as never))),
  )
  const confirm = screen.getByRole('button', { name: 'Confirm write permissions' })
  confirm.focus()
  // Both presses land before the pending state can render.
  act(() => {
    confirm.click()
    confirm.click()
  })
  await waitFor(() => expect(http.activityCommand).toHaveBeenCalledOnce())
  expect(confirm).toHaveAttribute('aria-disabled', 'true')
  expect(confirm).toBeEnabled()
  expect(confirm).toHaveFocus()
  await userEvent.setup().keyboard('{Enter}')
  expect(http.activityCommand).toHaveBeenCalledOnce()
  await act(async () => finish())
  expect(http.activityCommand).toHaveBeenCalledOnce()
})

it('says so when a retry finds another basis and clears the ticks', async () => {
  const { http, user } = await renderDraft()
  const changed = {
    ...permissionHistory,
    capabilities: permissionHistory.capabilities.map((item) => ({
      ...item,
      destinations: item.destinations.map((entry) => ({ ...entry, state: 'not_ready' as const })),
    })),
  }
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(changed))
  const retry = screen.getByRole('button', { name: 'Check again' })
  await user.click(retry)
  const review = screen.getByRole('region', { name: 'Write permissions' })
  await waitFor(() =>
    expect(within(review).getAllByRole('status')[0]).toHaveTextContent(basisChanged),
  )
  expect(within(review).queryAllByRole('checkbox', { checked: true })).toHaveLength(0)
  expect(screen.getByRole('button', { name: 'Confirm write permissions' })).toBeDisabled()
  expect(retry).toHaveFocus()
})

const waitingFor = (waiting: Partial<ActivityView['waiting']>): ActivityView => ({
  ...permissionHistory,
  waiting: { ...permissionHistory.waiting, ...waiting },
})

it('leaves focus on a shell control when the entry moves', async () => {
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue({
    ...waitingFor({ scheduled: 1 }),
    enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
  })
  const { queryClient } = renderRoute('/activity', http)
  const status = await screen.findByRole('button', { name: 'Review write permissions' })
  status.focus()
  // The owner moves to a control in the shell, outside the Activity route.
  const shell = screen.getByRole('button', { name: /Use (dark|light) mode/ })
  expect(shell.closest('.cm-activity-route')).toBeNull()
  shell.focus()
  vi.mocked(http.getActivity).mockResolvedValue(waitingFor({ awaiting_permission: 1 }))
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['activity'] })
  })
  await waitFor(() => expect(status).toBeInTheDocument())
  await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
  expect(shell).toHaveFocus()
})

it.each([
  ['off', waitingFor({ awaiting_permission: 1 }), 'card'],
  ['enabled', waitingFor({ scheduled: 1 }), 'status'],
  ['applying', waitingFor({ applying: 1, scheduled: 1 }), 'status'],
  ['complete without consent', permissionHistory, 'status'],
  ['connection condition', waitingFor({ awaiting_permission: 1 }), 'status'],
  ['no libraries', activity(), 'none'],
] as const)(
  'exposes one review entry outside any disclosure in state %s',
  async (name, history, owner) => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue({
      ...history,
      enabled_libraries:
        name === 'enabled' || name === 'applying'
          ? [{ connection: 'primary', library: 'fiction', prepared: null }]
          : [],
    })
    if (name === 'connection condition')
      vi.mocked(http.getPreparation).mockResolvedValue(pausedConnection('paused'))
    renderRoute('/activity', http)
    await screen.findByRole('heading', { name: 'Activity' })
    // The shell's connection notice says it; the status panel keeps its review
    // entry but adds no heading of its own (#1765).
    if (name === 'connection condition') {
      const notice = await screen.findByRole('region', { name: 'Library connection' })
      expect(await within(notice).findByText('Library connection failed')).toBeVisible()
      expect(document.querySelector('.cm-activity-status h2')).toBeNull()
    }
    // The card waits for the one Settings read that names its libraries (#1286).
    const entries =
      owner === 'none'
        ? screen.queryAllByRole('button', { name: 'Review write permissions' })
        : await screen.findAllByRole('button', { name: 'Review write permissions' })
    expect(entries).toHaveLength(owner === 'none' ? 0 : 1)
    expect(document.querySelectorAll('[data-consent-entry]')).toHaveLength(entries.length)
    for (const entry of entries) {
      expect(entry.closest('details')).toBeNull()
      expect(entry.closest('.activity-write-summary')).not.toBeNull()
    }
    for (const disclosure of document.querySelectorAll('details'))
      expect(
        within(disclosure as HTMLElement).queryByRole('button', { name: /Review write/ }),
      ).toBeNull()
  },
)

it('keeps the card as the entry while writes are enabling', async () => {
  const { http, user } = await renderDraft(waitingFor({ awaiting_permission: 1 }))
  vi.mocked(http.activityCommand).mockImplementation(() => new Promise(() => undefined))
  await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))
  await waitFor(() => expect(http.activityCommand).toHaveBeenCalledOnce())
  const entries = document.querySelectorAll('[data-consent-entry]')
  expect(entries).toHaveLength(0)
  expect(screen.getByRole('region', { name: 'Turning writes on…' })).toBeVisible()
  expect(screen.queryAllByRole('button', { name: 'Review write permissions' })).toHaveLength(0)
})

it('moves focus to the new entry when the focused one leaves', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const enabled = {
    ...waitingFor({ scheduled: 1 }),
    enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
  }
  vi.mocked(http.getActivity).mockResolvedValue(enabled)
  const { queryClient } = renderRoute('/activity', http)
  const status = await screen.findByRole('button', { name: 'Review write permissions' })
  expect(status.closest('.activity-write-summary')).not.toBeNull()
  expect(status).not.toHaveClass('button-primary')
  await user.click(status)
  await user.click(await screen.findByRole('button', { name: 'Cancel' }))
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Review write permissions' })).toHaveFocus(),
  )
  const returnedEntry = screen.getByRole('button', { name: 'Review write permissions' })
  vi.mocked(http.getActivity).mockResolvedValue(waitingFor({ awaiting_permission: 1 }))
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['activity'] })
  })
  await waitFor(() => expect(returnedEntry).toBeInTheDocument())
  const card = screen.getByRole('button', { name: 'Review write permissions' })
  expect(card.closest('.activity-write-summary')).not.toBeNull()
  // The card's entry is the filled primary; the status section's is plain (#1289).
  expect(card).not.toHaveClass('button-primary')
  await waitFor(() => expect(card).toHaveFocus())
})

it.each([false, true])(
  'checks the Library handoff after entering history settles (empty=%s)',
  async (empty) => {
    const user = userEvent.setup()
    const http = createHttp()
    const history = {
      ...permissionHistory,
      waiting: { ...permissionHistory.waiting, awaiting_permission: 1 },
      events: empty ? [] : permissionHistory.events,
    }
    let finishHistory!: (value: ActivityView) => void
    let finishPermissions!: (value: ReturnType<typeof permissionReadiness>) => void
    let signal: AbortSignal | undefined
    vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(history))
    vi.mocked(http.getActivity)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishHistory = resolve
          }),
      )
      .mockResolvedValue(history)
    vi.mocked(http.getActivityPermissionReadiness).mockImplementation((requestSignal) => {
      signal = requestSignal
      return new Promise((resolve) => {
        finishPermissions = resolve
      })
    })
    const { queryClient } = renderRoute('/library', http)
    await user.click(await screen.findByRole('link', { name: 'Review write permissions' }))
    await waitFor(() => expect(http.getActivity).toHaveBeenCalledTimes(1))
    expect(http.getActivityPermissionReadiness).not.toHaveBeenCalled()
    await act(async () => finishHistory(history))
    const review = await screen.findByRole('region', { name: 'Write permissions' })
    await waitFor(() => expect(review).toHaveFocus())
    await screen.findByText('Checking the backup and write permissions…')
    // The busy text is drawn from the query's optimistic state, one effect
    // before the request itself starts.
    await waitFor(() => expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce())
    expect(signal?.aborted).toBe(false)
    // The busy check stays in the tab order, announced as unavailable, so a
    // keyboard owner who pressed it never loses focus to <body>.
    await user.tab()
    expect(within(review).getByRole('button', { name: 'Check again' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(within(review).getByRole('button', { name: 'Check again' })).toHaveFocus()
    await user.tab()
    expect(within(review).getByRole('button', { name: 'Cancel' })).toHaveFocus()
    await act(async () => finishPermissions(permissionReadiness(history)))
    expect(await screen.findByRole('checkbox')).toBeEnabled()
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
    await user.click(screen.getByRole('checkbox'))
    // History settling during a retry leaves the basis alone, so the retry
    // runs to completion and the ticks survive it (#1279).
    await user.click(within(review).getByRole('button', { name: 'Check again' }))
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    expect(signal?.aborted).toBe(false)
    await act(async () => finishPermissions(permissionReadiness(history)))
    await waitFor(() =>
      expect(
        within(review).getByRole('button', { name: 'Confirm write permissions' }),
      ).toBeEnabled(),
    )
    expect(screen.getByRole('checkbox')).toBeChecked()
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledTimes(2)
    expect(http.activityCommand).not.toHaveBeenCalled()
  },
)

describe('Activity checks rows and filter notice (#1281)', () => {
  const key = `report_${'c'.repeat(64)}`
  // Ledger day headings share the one date formatter (#1286).
  const dayOf = (seconds: number) => formatDay(seconds)
  const check = (
    id: string,
    destination: string,
    field: string,
    change: string,
    extra: Partial<ActivityView['events'][number]> = {},
  ): Partial<ActivityView['events'][number]> => ({
    event_id: id,
    check_group: key,
    category: 'automatic',
    event_type: 'metadata',
    origin: 'automatic_policy',
    destination,
    field_label: field,
    state: 'recorded',
    change,
    change_detail: change,
    occurred_at: 1786000000,
    work_label: 'Synthetic checked work',
    library: 'fiction',
    evidence: [
      { label: 'Chosen by', value: 'Automatic policy' },
      { label: 'Policy setting', value: 'Title layout: Leave as it is' },
    ],
    ...extra,
  })
  const checkedTitle = check('check-title', 'title', 'Title', 'Kept Secret History', {
    state: 'no_change_required',
  })
  const keptTitle = check('check-title-kept', 'title', 'Title', 'Kept Secret History')
  const keptIsbn = check('check-isbn', 'isbn', 'ISBN', 'Left ISBN unchanged')
  const keptGenres = check('check-genres', 'genres', 'Genres', 'Kept Mystery', {
    occurred_at: 1785800000,
  })
  const members = [checkedTitle, keptTitle, keptIsbn, keptGenres]
  const byId = (id: string) => {
    const node = document.getElementById(id)
    if (!node) throw new Error(`Expected #${id}`)
    return node
  }
  const change = {
    event_id: 'owner-write',
    field_label: 'Subtitle',
    destination: 'subtitle',
    change: 'Old → New',
    change_detail: 'Set Subtitle from Old to New',
    occurred_at: 1786000000,
  }
  const ownerKeep = {
    event_id: 'owner-keep',
    state: 'keep_current',
    field_label: 'Title',
    destination: 'title',
    change: 'Kept Secret History',
    change_detail: 'Kept Title as Secret History',
    occurred_at: 1786000000,
  }
  const ledger = () => {
    const events = document.querySelector('.cm-activity-events')
    if (!events) throw new Error('Expected the ledger')
    return events
  }
  const checksRow = () => {
    const row = ledger().querySelector('article.is-checks')
    if (!(row instanceof HTMLElement)) throw new Error('Expected a checks row')
    return row
  }

  it('gathers one preparation into a checks row that leaves every change in place', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({ events: [checkedTitle, change, keptTitle, ownerKeep, keptIsbn, keptGenres] }),
    )
    renderRoute('/activity', http)
    await screen.findByText('Checked 3 fields, no changes')
    const row = checksRow()
    expect(within(row).getByText('Automatic choice')).toBeVisible()
    expect(within(row).getByText('Synthetic checked work')).toBeVisible()
    expect(within(row).getByText('fiction')).toBeVisible()
    expect(within(row).getByText('No change needed')).toBeVisible()
    // The sentence is the row's own text in the accessibility tree, with no
    // label on a generic element: only the disclosure button carries a name,
    // and that name starts with its visible text (#1286).
    expect(within(row).getByText('Checked 3 fields, no changes').closest('[aria-label]')).toBeNull()
    expect(
      within(row).getByText('Checked 3 fields, no changes').closest('[aria-hidden]'),
    ).toBeNull()
    expect([...row.querySelectorAll('[aria-label]')].map((node) => node.tagName)).toEqual([
      'BUTTON',
    ])
    expect(within(row).getByRole('button', { name: /^Details for / })).toHaveAccessibleName(
      'Details for Synthetic checked work checks',
    )
    // The checks row leads at its newest member's place; the change and the
    // owner keep between members stay rows of their own, in order.
    const order = [...ledger().querySelectorAll(':scope > .cm-activity-event-group > article')].map(
      (article) => {
        // The change is announced as its whole sentence, as text (#1288).
        const change = article.querySelector('.cm-activity-change')
        return (change?.querySelector('.sr-only') ?? change)?.textContent
      },
    )
    expect(order).toEqual([
      'Checked 3 fields, no changes',
      'Set Subtitle from Old to New',
      'Kept Title as Secret History',
    ])
    expect(screen.getAllByRole('heading', { level: 3 }).map((node) => node.textContent)).toEqual([
      dayOf(1786000000),
    ])

    const toggle = within(row).getByRole('button', { name: /^Details for /u })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle).toHaveAttribute('aria-controls', `activity-checks-${key}`)
    expect(document.getElementById(`activity-checks-${key}`)).toBeNull()
    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(toggle).toHaveTextContent('Hide details')
    const list = document.getElementById(`activity-checks-${key}`)
    if (!list) throw new Error('Expected the members')
    expect(list).toHaveClass('cm-activity-checks')
    expect(screen.getByRole('list', { name: 'Synthetic checked work checks' })).toBe(list)
    expect(list.previousElementSibling).toBe(row)
    expect(row.contains(list)).toBe(false)
    // One row per checked field (#1425).
    const memberRows = [...list.querySelectorAll(':scope > li > article')]
    expect(
      memberRows.map((article) => {
        const change = article.querySelector('.cm-activity-change')
        return (change?.querySelector('[aria-hidden]') ?? change)?.textContent
      }),
    ).toEqual(['Kept Secret History', 'Left ISBN unchanged', 'Kept Mystery'])
    expect(memberRows[2]?.querySelector('time')).toHaveTextContent(dayOf(1785800000))
    expect(memberRows[0]?.querySelector('time')).not.toHaveTextContent(dayOf(1786000000))

    const isbn = memberRows[1] as HTMLElement
    await user.click(within(isbn).getByRole('button', { name: /^Details for /u }))
    expect(within(isbn).getByText('Automatic policy')).toBeVisible()
    expect(within(isbn).getByText('Title layout: Leave as it is')).toBeVisible()
    await user.click(within(isbn).getByRole('button', { name: /^Hide details for /u }))
    expect(within(isbn).queryByText('Automatic policy')).toBeNull()

    // Every durable record is reachable exactly once, as a row, a member, or
    // inside its field's Details.
    await user.click(
      within(memberRows[0] as HTMLElement).getByRole('button', { name: /^Details for /u }),
    )
    const controls = [...ledger().querySelectorAll('[aria-controls^="activity-evidence-"]')].map(
      (control) => control.getAttribute('aria-controls')?.replace('activity-evidence-', ''),
    )
    expect(controls.sort()).toEqual([
      'check-genres',
      'check-isbn',
      'check-title',
      'check-title-kept',
      'owner-keep',
      'owner-write',
    ])

    await user.click(toggle)
    expect(toggle).toHaveFocus()
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(document.getElementById(`activity-checks-${key}`)).toBeNull()
  })

  it('opens onto one row per field, its paired decision inside that row’s Details (#1425)', async () => {
    const user = userEvent.setup()
    let current = activity({ events: [checkedTitle, change, keptTitle, keptIsbn, keptGenres] })
    const http: ReviewHttp = { ...createHttp(), getActivity: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/activity', http)
    await screen.findByText('Checked 3 fields, no changes')
    const toggle = within(checksRow()).getByRole('button', { name: /^Details for /u })
    await user.click(toggle)
    const list = byId(`activity-checks-${key}`)
    const fields = [...list.querySelectorAll<HTMLElement>(':scope > li > article')]
    expect(fields).toHaveLength(3)
    expect(fields.map((row) => row.querySelector('.cm-activity-work > span')?.textContent)).toEqual(
      ['Title · fiction', 'ISBN · fiction', 'Genres · fiction'],
    )
    const [title] = fields
    if (!title) throw new Error('Expected the Title row')
    // The field leads with what the check found; its recorded decision is not
    // a row of its own until that field's Details opens.
    expect(within(title).getByText('No change needed')).toBeVisible()
    expect(within(title).queryByText('Automatic choice', { selector: 'b' })).toBeNull()
    expect(
      document.querySelector('[aria-controls="activity-evidence-check-title-kept"]'),
    ).toBeNull()

    const details = within(title).getByRole('button', { name: /^Details for /u })
    expect(details).toHaveAttribute('aria-controls', 'activity-evidence-check-title')
    await user.click(details)
    const evidence = byId('activity-evidence-check-title')
    const paired = within(evidence).getByRole('button', { name: /^Details for /u })
    expect(paired).toHaveAttribute('aria-controls', 'activity-evidence-check-title-kept')
    // The paired decision says what it is and how it relates to the check, so
    // the field is not read as listed twice (#1286).
    expect(within(evidence).getByText('Automatic choice', { selector: 'b' })).toBeVisible()
    expect(
      within(evidence).getByText(
        'This check confirmed the automatic choice below. Nothing was written.',
      ),
    ).toBeVisible()
    expect(paired).toHaveAccessibleName(/^Details for Title, .*, automatic choice, [^,]+$/u)
    expect(details).toHaveAccessibleName(/^Hide details for Title, /u)
    // The nested list names what it holds (#1288).
    expect(
      within(evidence).getByRole('list', { name: 'Choices this Title check confirmed' }),
    ).toContainElement(paired)
    await user.click(paired)
    expect(paired).toHaveAttribute('aria-expanded', 'true')
    // Both open, the field and its decision still name apart (#1286 X4).
    expect(paired).toHaveAccessibleName(/^Hide details for Title, .*, automatic choice, [^,]+$/u)
    const opened = screen
      .getAllByRole('button', { name: /details for /iu })
      .map((button) => button.getAttribute('aria-label'))
    expect(new Set(opened).size).toBe(opened.length)
    expect(
      within(byId('activity-evidence-check-title-kept')).getByText('Title layout: Leave as it is'),
    ).toBeVisible()
    // Opening the decision keeps its field open; closing it returns to the field.
    expect(details).toHaveAttribute('aria-expanded', 'true')
    await user.click(paired)
    expect(document.getElementById('activity-evidence-check-title-kept')).toBeNull()
    expect(paired).toHaveFocus()
    expect(byId('activity-evidence-check-title')).toBeVisible()
    await user.click(details)
    expect(details).toHaveAttribute('aria-expanded', 'false')
    expect(document.getElementById('activity-evidence-check-title')).toBeNull()
    expect(screen.getAllByText('Checked 3 fields, no changes')).toHaveLength(1)

    // A focused decision a refetch removes hands focus to its group's toggle.
    await user.click(details)
    within(byId('activity-evidence-check-title'))
      .getByRole('button', { name: /^Details for /u })
      .focus()
    current = activity({ events: [checkedTitle, change, keptIsbn, keptGenres] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() =>
      expect(within(byId('activity-evidence-check-title')).queryByRole('button')).toBeNull(),
    )
    await waitFor(() => expect(toggle).toHaveFocus())
  })

  it('leads a field with its check even when its decision is listed first (#1425)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({ events: [keptTitle, checkedTitle, keptIsbn, keptGenres] }),
    )
    renderRoute('/activity', http)
    await screen.findByText('Checked 3 fields, no changes')
    await user.click(within(checksRow()).getByRole('button', { name: /^Details for /u }))
    const [title] = byId(`activity-checks-${key}`).querySelectorAll<HTMLElement>(
      ':scope > li > article',
    )
    if (!title) throw new Error('Expected the Title row')
    expect(title.querySelector(':scope > b')).toHaveTextContent('No change needed')
    const details = within(title).getByRole('button', { name: /^Details for /u })
    expect(details).toHaveAttribute('aria-controls', 'activity-evidence-check-title')
    await user.click(details)
    const paired = byId('activity-evidence-check-title').querySelector(':scope article')
    expect(paired?.querySelector(':scope > b')).toHaveTextContent('Automatic choice')
  })

  it('counts each page of a split preparation by its own members and closes on paging', async () => {
    const user = userEvent.setup()
    const others = (page: number, count: number) =>
      Array.from({ length: count }, (_, index) => ({
        event_id: `other-${String(page)}-${String(index)}`,
        occurred_at: 1786000000,
      }))
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async (search: ActivitySearch) =>
        activity({
          ledger: {
            event_type: 'all',
            page: search.page,
            page_count: 2,
            page_size: 25,
            query: null,
            range_days: 30,
            total: 30,
          },
          events:
            search.page === 1
              ? [...others(1, 23), checkedTitle, keptIsbn]
              : [
                  keptTitle,
                  keptGenres,
                  check('check-tags', 'tags', 'Tags', 'Kept Spy'),
                  ...others(2, 2),
                ],
        }),
      ),
    }
    renderRoute('/activity', http)
    await screen.findByText('Checked 2 fields, no changes')
    expect(screen.getByText('of 30 events').previousElementSibling).toHaveTextContent('1–25')
    expect(screen.getByText('Show', { selector: '.cm-activity-page-size > span' })).toBeVisible()
    await user.click(within(checksRow()).getByRole('button', { name: /^Details for /u }))
    await user.click(screen.getByRole('button', { name: 'Next' }))
    await screen.findByText('Checked 3 fields, no changes')
    expect(screen.getByText('of 30 events').previousElementSibling).toHaveTextContent('26–30')
    expect(within(checksRow()).getByRole('button', { name: /^Details for /u })).toHaveAttribute(
      'aria-expanded',
      'false',
    )
    expect(ledger().querySelectorAll('article.is-checks')).toHaveLength(1)
  })

  it('keeps focus through a refetch and moves it to the ledger heading when its row leaves', async () => {
    const user = userEvent.setup()
    let current = activity({ events: [change, ...members] })
    const http: ReviewHttp = { ...createHttp(), getActivity: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/activity', http)
    await user.click(
      within(await waitFor(checksRow)).getByRole('button', { name: /^Details for /u }),
    )
    const [, member] = within(byId(`activity-checks-${key}`)).getAllByRole('button', {
      name: /^Details for /u,
    })
    if (!member) throw new Error('Expected a second member')
    member.focus()

    current = activity({
      events: [
        { ...change, event_id: 'newer-write', change_id: 'newer-write' },
        change,
        ...members,
      ],
    })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() =>
      expect(ledger().querySelectorAll(':scope > .cm-activity-event-group')).toHaveLength(3),
    )
    expect(member).toHaveFocus()
    expect(checksRow().querySelector('button')).toHaveAttribute('aria-expanded', 'true')

    current = activity({ events: [change] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() => expect(ledger().querySelector('article.is-checks')).toBeNull())
    await waitFor(() => expect(document.getElementById('activity-ledger-title')).toHaveFocus())
    expect(document.activeElement).not.toBe(document.body)

    // A standalone row's Details falls back the same way.
    current = activity({ events: [change, ownerKeep] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    const keep = await screen.findByText('Kept Secret History')
    const keepDetails = within(keep.closest('article') ?? keep).getByRole('button', {
      name: /^Details for /u,
    })
    keepDetails.focus()
    current = activity({ events: [change] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() => expect(screen.queryByText('Kept Secret History')).toBeNull())
    await waitFor(() => expect(document.getElementById('activity-ledger-title')).toHaveFocus())
  })

  it('still restores focus after the window blurred while a control kept it', async () => {
    const user = userEvent.setup()
    let current = activity({ events: [change, ...members] })
    const http: ReviewHttp = { ...createHttp(), getActivity: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/activity', http)
    await user.click(
      within(await waitFor(checksRow)).getByRole('button', { name: /^Details for /u }),
    )
    const [member] = within(byId(`activity-checks-${key}`)).getAllByRole('button', {
      name: /^Details for /u,
    })
    if (!member) throw new Error('Expected a member')
    member.focus()
    // Switching tabs blurs the control while it stays the active element.
    await act(async () => {
      member.dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: null }))
      await Promise.resolve()
    })
    expect(member).toHaveFocus()

    current = activity({ events: [change] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() => expect(ledger().querySelector('article.is-checks')).toBeNull())
    await waitFor(() => expect(document.getElementById('activity-ledger-title')).toHaveFocus())
    expect(document.activeElement).not.toBe(document.body)
  })

  it('moves focus to the group toggle when a refetch removes a focused member', async () => {
    const user = userEvent.setup()
    let current = activity({ events: [change, ...members] })
    const http: ReviewHttp = { ...createHttp(), getActivity: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/activity', http)
    const toggle = within(await waitFor(checksRow)).getByRole('button', { name: /^Details for /u })
    await user.click(toggle)
    const [, member] = within(byId(`activity-checks-${key}`)).getAllByRole('button', {
      name: /^Details for /u,
    })
    if (!member) throw new Error('Expected a second member')
    member.focus()

    current = activity({ events: [change, checkedTitle, keptTitle, keptGenres] })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['activity'] })
    })
    await waitFor(() => expect(member).not.toBeInTheDocument())
    expect(checksRow()).toBeInTheDocument()
    await waitFor(() => expect(toggle).toHaveFocus())
  })

  it('reaches the checks toggle and then its members by keyboard', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(activity({ events: members }))
    renderRoute('/activity', http)
    const toggle = within(await waitFor(checksRow)).getByRole('button', { name: /^Details for /u })
    toggle.focus()
    await user.keyboard('{Enter}')
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await user.tab()
    const list = byId(`activity-checks-${key}`)
    expect(within(list).getAllByRole('button', { name: /^Details for /u })[0]).toHaveFocus()
    await user.tab()
    expect(within(list).getAllByRole('button', { name: /^Details for /u })[1]).toHaveFocus()
  })

  it.each([
    ['an unknown filter', { eventType: 'owner_choice' }, 'unrecognised'],
    [
      'an unknown result beside a known filter',
      { result: 'invalid', eventType: 'review' },
      'unrecognised',
    ],
    ['a kept flag', { eventType: 'all', filter: 'unrecognised' }, 'unrecognised'],
    ['a known filter', { eventType: 'policy' }, undefined],
    ['all', { eventType: 'all' }, undefined],
    ['no filter', {}, undefined],
  ])('normalises %s once and for all', (_name, raw, flag) => {
    const once = normalizeActivitySearch(raw)
    expect(once.filter).toBe(flag)
    const again: Record<string, unknown> = { ...once }
    expect(normalizeActivitySearch(again)).toEqual(once)
    expect(once.eventType).toBe('eventType' in raw && raw.eventType === 'policy' ? 'policy' : 'all')
  })

  const notice = 'That activity filter is not recognised. Showing all events.'
  const watchNotice = () => {
    const seen: string[] = []
    const observer = new MutationObserver(() => {
      const region = document.querySelector('.cm-activity-filter-notice')
      if (region && seen.length === 0) seen.push(region.textContent)
    })
    observer.observe(document.body, { childList: true, subtree: true })
    return { seen, stop: () => observer.disconnect() }
  }
  const noticeRegion = () => {
    const region = document.querySelector('.cm-activity-filter-notice')
    if (!region) throw new Error('Expected the notice region')
    return region
  }
  const paged = (): ReviewHttp => ({
    ...createHttp(),
    getActivity: vi.fn(async (search: ActivitySearch) =>
      activity({
        ledger: {
          event_type: search.eventType,
          page: search.page,
          page_count: 2,
          page_size: search.pageSize,
          query: search.q ?? null,
          range_days: search.rangeDays,
          total: 30,
        },
        events: [change],
      }),
    ),
  })

  it('says an unknown filter shows all events, from a status region mounted first', async () => {
    const watched = watchNotice()
    const { router } = renderRoute('/activity?eventType=owner_choice', paged())
    await waitFor(() => expect(noticeRegion()).toHaveTextContent(notice))
    watched.stop()
    expect(watched.seen).toEqual([''])
    expect(noticeRegion()).toHaveAttribute('role', 'status')
    expect(noticeRegion().previousElementSibling).toHaveClass('cm-activity-tools')
    expect(screen.getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true')
    expect(router.state.location.search).toMatchObject({ eventType: 'all', filter: 'unrecognised' })
  })

  it.each(['policy', 'all', 'review'])('shows no notice for the known filter %s', async (value) => {
    renderRoute(`/activity?eventType=${value}`, paged())
    await screen.findByRole('heading', { name: 'Activity' })
    await new Promise((resolve) => requestAnimationFrame(resolve))
    expect(noticeRegion()).toHaveTextContent('')
  })

  it('keeps the notice on reload while the address carries the flag', async () => {
    renderRoute('/activity?eventType=all&filter=unrecognised', paged())
    await waitFor(() => expect(noticeRegion()).toHaveTextContent(notice))
  })

  it.each([
    [
      'a chip',
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('button', { name: 'Your choices' }))
      },
    ],
    [
      'a search',
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.type(screen.getByRole('searchbox', { name: 'Search activity' }), 'moons')
      },
    ],
    [
      'a date range',
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('combobox', { name: 'Activity date range' }))
        await user.click(screen.getByRole('option', { name: 'Last 90 days' }))
      },
    ],
    [
      'a page size',
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('combobox', { name: 'Events per activity page' }))
        await user.click(screen.getByRole('option', { name: '50 per page' }))
      },
    ],
    [
      'a page',
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('button', { name: 'Next' }))
      },
    ],
  ])('clears the notice after %s', async (_name, navigate) => {
    const user = userEvent.setup()
    const { router } = renderRoute('/activity?eventType=owner_choice', paged())
    await waitFor(() => expect(noticeRegion()).toHaveTextContent(notice))
    await navigate(user)
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('filter'))
    await waitFor(() => expect(noticeRegion()).toHaveTextContent(''))
    expect(noticeRegion()).toBeInTheDocument()
  })

  it('names write-card fields the way the ledger names them', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const history = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 4, human: 0, total: 4, stale_manifest: 0 },
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 4,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { destination: 'isbn', state: 'allowed', consented: false, prepared: 3 },
            { destination: 'publishedYear', state: 'allowed', consented: false, prepared: 1 },
          ],
        },
      ],
    })
    vi.mocked(http.getActivity).mockResolvedValue(history)
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(history))
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const destinations = await screen.findByRole('list', {
      name: 'fiction fields',
    })
    expect(
      within(destinations)
        .getAllByRole('listitem')
        .map((item) => item.querySelector('span')?.textContent),
    ).toEqual(['ISBN', 'Publication year'])
  })
})

describe('owner language in Activity (#1286)', () => {
  const [shelf] = settingsDocument.libraries
  if (!shelf) throw new Error('the settings fixture configures a library')
  const settingsNamed = () => ({
    ...settingsView(),
    document: {
      ...settingsDocument,
      libraries: [
        { ...shelf, name: 'fiction', display_name: 'Fiction Shelf' },
        { ...shelf, name: 'history', display_name: 'History Room' },
      ],
    },
  })
  const libraries = (consented: readonly string[]) =>
    activity({
      configured_libraries: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
      })),
      capabilities: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        state: 'allowed' as const,
        destinations: [
          {
            destination: 'title' as const,
            state: 'allowed' as const,
            consented: consented.includes(library),
            prepared: 1,
          },
        ],
      })),
      consented_libraries: consented.map((library) => ({
        connection: 'primary',
        library,
        prepared: null,
      })),
      enabled_libraries: consented.map((library) => ({
        connection: 'primary',
        library,
        prepared: null,
      })),
      waiting: {
        applying: 0,
        awaiting_permission: 1,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })

  it('names retained permission without claiming writes are on while mixed libraries are paused', async () => {
    const user = userEvent.setup()
    const view = { ...libraries(['fiction']), paused: true }
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => settingsNamed()),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    expect(
      await screen.findByRole('heading', {
        name: 'Writes are paused for Fiction Shelf. History Room needs permission',
      }),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review write permissions' }))
    const fields = await screen.findByRole('list', { name: 'Fiction Shelf fields' })
    expect(within(fields).getByText('Permission granted · 1 prepared')).toBeVisible()
    const library = fields.closest<HTMLElement>('.activity-consent-library')
    if (!library) throw new Error('the fields belong to a permission library')
    expect(within(library).getByText('1 prepared · Permission granted')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Hide fields for Fiction Shelf' }))
    expect(within(library).getByText('Permission granted: Title')).toBeVisible()
    expect(library).not.toHaveTextContent('Writes on')
    expect(http.activityCommand).not.toHaveBeenCalled()
  })

  it('names libraries by their Settings name in consent, review and revoke', async () => {
    const user = userEvent.setup()
    const view = libraries(['fiction'])
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => settingsNamed()),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)

    // Partial consent says which library holds permission and which waits.
    expect(
      await screen.findByText('Writes are on for Fiction Shelf. History Room needs permission', {
        exact: false,
      }),
    ).toBeVisible()
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(await screen.findByRole('list', { name: 'History Room fields' })).toBeVisible()
    expect(screen.getByRole('list', { name: 'Fiction Shelf fields' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await openActivityAuthority(user)
    const remove = screen.getByRole('button', { name: 'Remove write permission for Fiction Shelf' })
    expect(remove).toBeVisible()
    expect(remove).toHaveClass('button-danger')
    // No library slug reaches the owner.
    for (const slug of ['fiction', 'history'])
      expect(screen.queryByText(new RegExp(`\\b${slug}\\b`, 'u'))).toBeNull()
  })

  it('says readiness once, and names a held library as held, not as needing permission (#1286 X11, X12)', async () => {
    const user = userEvent.setup()
    const base = libraries(['fiction'])
    const view = {
      ...base,
      configured_libraries: [
        ...base.configured_libraries,
        {
          connection: 'primary',
          library: 'research',
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        },
      ],
      capabilities: [
        ...base.capabilities,
        {
          connection: 'primary',
          library: 'research',
          state: 'not_ready' as const,
          destinations: [
            {
              destination: 'title' as const,
              state: 'unexpected_effect_behavior' as const,
              consented: false,
              prepared: 1,
            },
          ],
        },
      ],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => ({
        ...settingsNamed(),
        document: {
          ...settingsNamed().document,
          libraries: [
            ...settingsNamed().document.libraries,
            { ...shelf, name: 'research', display_name: 'Research Shelf' },
          ],
        },
      })),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    const heading = await screen.findByText(
      'Writes are on for Fiction Shelf. History Room needs permission. Writes to Research Shelf are held',
      { exact: false },
    )
    expect(heading).not.toHaveTextContent(/Research Shelf needs/u)
    const card = heading.closest('section')
    if (!card) throw new Error('the consent card is a section')
    expect(within(card).queryByText(/readiness/iu)).toBeNull()
    expect(within(card).getAllByText(/until you give permission/u)).toHaveLength(1)
    // Fiction Shelf already writes, so the card says nothing else is (#1765).
    expect(
      within(card).getByText(/Nothing else is written until you give permission\./u),
    ).toBeVisible()
    expect(within(card).queryByText('Nothing is written until you give permission.')).toBeNull()
    // The review says the same: the held library is held, not waiting.
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    await screen.findByRole('list', { name: 'Research Shelf fields' })
    const label = (name: string) => screen.getByText(name, { selector: 'strong' }).closest('label')
    expect(label('Research Shelf')).toHaveTextContent('1 prepared · Writes held')
    expect(label('Research Shelf')).not.toHaveTextContent('Not ready yet')
    expect(label('History Room')).toHaveTextContent(/· Ready$/u)
  })

  it('shows an already-consented library as writes enabled', async () => {
    const user = userEvent.setup()
    const view = libraries(['fiction'])
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => settingsNamed()),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    await screen.findByRole('list', { name: 'Fiction Shelf fields' })
    const label = (name: string) => screen.getByText(name, { selector: 'strong' }).closest('label')
    expect(label('Fiction Shelf')).toHaveTextContent('Writes on')
    expect(label('Fiction Shelf')).not.toHaveTextContent(/· Ready$/u)
    expect(label('History Room')).toHaveTextContent(/· Ready$/u)
  })

  it('reads a library as writes enabled once every destination that can be is consented (#1286 X8)', async () => {
    const user = userEvent.setup()
    const base = libraries(['fiction'])
    const view = {
      ...base,
      capabilities: base.capabilities.map((item) =>
        item.library === 'fiction'
          ? {
              ...item,
              state: 'partially_allowed' as const,
              destinations: [
                {
                  destination: 'title' as const,
                  state: 'allowed' as const,
                  consented: true,
                  prepared: 2,
                },
                {
                  destination: 'genres' as const,
                  state: 'allowed' as const,
                  consented: true,
                  prepared: 1,
                },
                {
                  destination: 'cover' as const,
                  state: 'field_unavailable' as const,
                  consented: false,
                  prepared: 0,
                },
              ],
            }
          : item,
      ),
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => settingsNamed()),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const list = await screen.findByRole('list', {
      name: 'Fiction Shelf fields',
    })
    const label = screen.getByText('Fiction Shelf', { selector: 'strong' }).closest('label')
    expect(label).toHaveTextContent('Writes on')
    expect(label).not.toHaveTextContent('Some fields are ready')
    expect(within(list).getAllByText(/^Writes on · \d+ prepared$/u)).toHaveLength(2)
    expect(within(list).queryByText(/^Included/u)).toBeNull()
    expect(within(list).getByText(/^Excluded: /u)).toBeVisible()
  })

  it('never reads a consented but suspended destination as writes enabled (#1286 B1)', async () => {
    const user = userEvent.setup()
    const base = libraries(['fiction', 'history'])
    // Consent outlives a later suspension: Fiction keeps one writable
    // destination beside a consented one now held, and History's only
    // consented destination is held.
    const view = {
      ...base,
      capabilities: base.capabilities.map((item) =>
        item.library === 'fiction'
          ? {
              ...item,
              state: 'partially_allowed' as const,
              destinations: [
                {
                  destination: 'title' as const,
                  state: 'allowed' as const,
                  consented: true,
                  prepared: 2,
                },
                {
                  destination: 'genres' as const,
                  state: 'unexpected_effect_behavior' as const,
                  consented: true,
                  prepared: 1,
                },
              ],
            }
          : {
              ...item,
              state: 'not_ready' as const,
              destinations: [
                {
                  destination: 'title' as const,
                  state: 'unexpected_effect_behavior' as const,
                  consented: true,
                  prepared: 1,
                },
              ],
            },
      ),
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getSettings: vi.fn(async () => settingsNamed()),
      getActivity: vi.fn(async () => view),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const fiction = await screen.findByRole('list', {
      name: 'Fiction Shelf fields',
    })
    const history = screen.getByRole('list', {
      name: 'History Room fields',
    })
    expect(within(fiction).getAllByText(/^Writes on · \d+ prepared$/u)).toHaveLength(1)
    expect(
      within(fiction).getByText(
        'Writes held: an earlier write behaved unexpectedly, so the field waits before trying again',
      ),
    ).toBeVisible()
    expect(within(history).queryByText(/Writes on/u)).toBeNull()
    expect(
      within(history).getByText(
        'Writes held: an earlier write behaved unexpectedly, so the field waits before trying again',
      ),
    ).toBeVisible()
    const label = (name: string) => screen.getByText(name, { selector: 'strong' }).closest('label')
    expect(label('Fiction Shelf')).toHaveTextContent('Writes on')
    expect(label('History Room')).toHaveTextContent('1 prepared · Writes held')
    expect(label('History Room')).not.toHaveTextContent('Writes on')
  })

  it('says Check again after a successful check', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
      permissionReadiness(permissionHistory),
    )
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    expect(await screen.findByRole('button', { name: 'Check again' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry permission check' })).toBeNull()
  })

  it('states the lapse exclusion reason for a destination with nothing prepared', async () => {
    const user = userEvent.setup()
    const view = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'history',
          prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'history',
          state: 'not_ready',
          destinations: [
            { destination: 'title', state: 'not_ready', consented: false, prepared: 0 },
          ],
        },
      ],
      lapsed_consents: [{ connection: 'primary', library: 'history', reason: 'policy_changed' }],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => view),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(view)),
    }
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
    const destinations = await screen.findByRole('list', {
      name: 'history fields',
    })
    expect(destinations).toHaveTextContent(
      'Excluded: nothing is prepared for it yet, and you can give permission again once a change is prepared',
    )
    expect(destinations).not.toHaveTextContent('it is not ready yet')
  })

  it.each([
    [
      'waiting without a remedy',
      { state: 'waiting' as const, remedy: null },
      'A source is limited',
      'A source is limiting lookups',
    ],
    [
      'needing an API key',
      { state: 'waiting' as const, remedy: 'add_api_key' as const },
      'Action needed',
      'A source needs you',
    ],
  ])('a first provider throttle is never calm: %s', async (_name, overrides, header, heading) => {
    const throttle: ProviderThrottleEntry = {
      library: 'fiction',
      adapter: 'google_books',
      reasons: ['burst_throttled'],
      deferred: 3,
      next_retry_at: null,
      notice_at: null,
      untried: false,
      ...overrides,
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity()),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: false,
        actionable: false,
        paused: false,
        libraries: [],
        provider_throttling: {
          generation: 1,
          retry: 'available',
          entries: [throttle],
          answered: [],
        },
      })),
    }
    renderRoute('/activity', http)
    expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(header)
    expect(screen.getByRole('link', { name: 'Check sources in Settings' })).toHaveAttribute(
      'href',
      '/settings?group=providers',
    )
    // The calm sentinels stay exactly as they are elsewhere.
    for (const calm of ['No action needed']) expect(screen.queryByText(calm)).toBeNull()
  })

  // A reviewer service out of credit is said after a limiting source, with
  // when its next question goes through (#2279).
  it.each([
    [
      'out of credit',
      [{ service: 'anthropic', reason: 'quota_exhausted', next_check_at: 'later' }],
      'Anthropic is out of credit',
      'Books are prepared without its advice until you add credit to your Anthropic account. Next automatic retry {when}.',
      'Check Anthropic in Settings',
    ],
    [
      'at its spending limit, retry due',
      [{ service: 'openai', reason: 'spend_limit_reached', next_check_at: 'past' }],
      'OpenAI reached its spending limit',
      'Books are prepared without its advice until you raise the spending limit on your OpenAI account or the limit resets. Retry due now.',
      'Check OpenAI in Settings',
    ],
    [
      'asking about no cover',
      [{ service: 'openrouter', reason: 'quota_exhausted', next_check_at: null }],
      'OpenRouter is out of credit',
      'Books are prepared without its advice until you add credit to your OpenRouter account.',
      'Check OpenRouter in Settings',
    ],
    [
      'two services',
      [
        { service: 'anthropic', reason: 'quota_exhausted', next_check_at: 'later' },
        { service: 'openai', reason: 'spend_limit_reached', next_check_at: null },
      ],
      'Reviewer questions are paused',
      'Anthropic is out of credit and OpenAI reached its spending limit. Books are prepared without their advice.',
      'Check reviewers in Settings',
    ],
  ] as const)(
    'says a reviewer service is paused: %s',
    async (_name, paused, heading, paragraph, link) => {
      const now = Math.floor(Date.now() / 1000)
      const later = now + 7_200
      const pauses = paused.map((pause) => ({
        ...pause,
        next_check_at:
          pause.next_check_at === 'later'
            ? later
            : pause.next_check_at === 'past'
              ? now - 60
              : null,
      }))
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => activity()),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          reviewer_pauses: pauses,
        })),
      }
      renderRoute('/activity', http)
      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      expect(
        screen.getByText(paragraph.replace('{when}', formatWhen(later, new Date()))),
      ).toBeVisible()
      expect(screen.getByRole('link', { name: link })).toHaveAttribute(
        'href',
        '/settings?group=reviewer',
      )
      expect(document.querySelector('.cm-activity-calm')).toHaveTextContent('Action needed')
    },
  )

  it('names a limiting source before a paused reviewer service', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity()),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        provider_throttling: {
          generation: 1,
          retry: 'available',
          entries: [
            {
              library: 'fiction',
              adapter: 'google_books',
              reasons: ['burst_throttled'],
              deferred: 3,
              next_retry_at: null,
              notice_at: null,
              untried: false,
              state: 'waiting',
              remedy: null,
            },
          ],
          answered: [],
        },
        reviewer_pauses: [{ service: 'anthropic', reason: 'quota_exhausted', next_check_at: null }],
      })),
    }
    renderRoute('/activity', http)
    expect(
      await screen.findByRole('heading', { name: 'A source is limiting lookups' }),
    ).toBeVisible()
    expect(screen.queryByText('Anthropic is out of credit')).toBeNull()
    expect(screen.queryByRole('link', { name: 'Check Anthropic in Settings' })).toBeNull()
  })

  // The owner's own pause and a lapse come before a paused reviewer service,
  // in the heading and in the pill (#2279).
  it.each(['paused', 'lapse'] as const)(
    'names %s writes before a paused reviewer service',
    async (state) => {
      const view =
        state === 'paused'
          ? activity({
              paused: true,
              enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
            })
          : activity({
              configured_libraries: ['fiction', 'history'].map((library) => ({
                connection: 'primary',
                library,
                prepared: { automatic: 0, human: 0, stale_manifest: 0, total: 0 },
              })),
              capabilities: ['fiction', 'history'].map((library) => ({
                connection: 'primary',
                library,
                state: 'allowed',
                destinations: [
                  {
                    destination: 'title',
                    state: 'allowed',
                    consented: library === 'fiction',
                    prepared: 0,
                  },
                ],
              })),
              consented_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
              enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
              lapsed_consents: [
                { connection: 'primary', library: 'history', reason: 'policy_changed' },
              ],
            })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => view),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          reviewer_pauses: [
            { service: 'anthropic', reason: 'quota_exhausted', next_check_at: null },
          ],
        })),
      }
      renderRoute('/activity', http)
      await waitFor(() => expect(http.getPreparation).toHaveBeenCalled())
      if (state === 'paused') {
        expect(await screen.findByRole('heading', { name: 'Writes are paused' })).toBeVisible()
        expect(
          screen.getByText(
            'No new write starts until you resume writes. Writes already under way finish.',
          ),
        ).toBeVisible()
        expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Writes paused$/u)
      } else {
        expect(await screen.findByRole('heading', { name: 'Some writes are off' })).toBeVisible()
        expect(
          screen.getByText(
            'Write permission for history lapsed because it was given under a policy that is no longer active.',
          ),
        ).toBeVisible()
        expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Action needed$/u)
      }
      expect(screen.queryByText('Anthropic is out of credit')).toBeNull()
      expect(screen.queryByText(/Books are prepared without its advice/u)).toBeNull()
      expect(screen.queryByRole('link', { name: 'Check Anthropic in Settings' })).toBeNull()
    },
  )

  // A reviewer task at its daily limit is said after a paused reviewer
  // service, with a pill of its own and no link: it lifts by itself (#2773).
  it.each([
    [
      'cover comparisons',
      ['cover_observation'],
      'Cover comparisons reached their daily limit',
      'Mechanical Librarian reached its daily limit of 5,000 cover comparisons at {reached}. Books are prepared without them until {resume}. Each comparison left out is then asked for again.',
    ],
    [
      'description suggestions',
      ['description_rewrite'],
      'Description suggestions reached their daily limit',
      'Mechanical Librarian reached its daily limit of 5,000 description suggestions at {reached}. Books are prepared without them until {resume}. Each suggestion left out is then asked for again.',
    ],
    [
      'both',
      ['cover_observation', 'description_rewrite'],
      'Reviewer questions reached their daily limits',
      'Books are prepared without cover comparisons and description suggestions until {resume}. Each one left out is then asked for again.',
    ],
  ] as const)(
    'says a reviewer task reached its daily limit: %s',
    async (_name, tasks, heading, paragraph) => {
      const now = Math.floor(Date.now() / 1000)
      const reached = now - 7_200
      const resume = now + 18_000
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => activity()),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          reviewer_limits: tasks.map((task) => ({
            task,
            limit: 5_000,
            reached_at: reached,
            resumes_at: resume,
          })),
        })),
      }
      renderRoute('/activity', http)
      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      expect(
        screen.getByText(
          paragraph
            .replace('{reached}', formatWhen(reached, new Date()))
            .replace('{resume}', formatWhen(resume, new Date())),
        ),
      ).toBeVisible()
      expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(
        /^Daily limit reached$/u,
      )
      expect(screen.queryByRole('link', { name: /in Settings$/u })).toBeNull()
    },
  )

  it('names a paused reviewer service before a daily limit', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () => activity()),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        reviewer_pauses: [{ service: 'anthropic', reason: 'quota_exhausted', next_check_at: null }],
        reviewer_limits: [
          {
            task: 'cover_observation',
            limit: 5_000,
            reached_at: Math.floor(Date.now() / 1000) - 7_200,
            resumes_at: Math.floor(Date.now() / 1000) + 18_000,
          },
        ],
      })),
    }
    renderRoute('/activity', http)
    expect(await screen.findByRole('heading', { name: 'Anthropic is out of credit' })).toBeVisible()
    expect(screen.queryByText('Cover comparisons reached their daily limit')).toBeNull()
    expect(screen.queryByText(/daily limit of 5,000 cover comparisons/u)).toBeNull()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Action needed$/u)
  })

  // The owner acts on writes being off and not on a daily limit, so the
  // limit gives way; and a limit whose questions have resumed since the view
  // was read is over. The third case is the control: the same limit is said.
  it.each([
    ['writes are off', 'consent_required', 18_000, 'Writes are off', /^Writes are off$/u],
    ['its questions have resumed', 'none', -60, 'No action needed', /^No action needed$/u],
    [
      'control',
      'none',
      18_000,
      'Cover comparisons reached their daily limit',
      /^Daily limit reached$/u,
    ],
  ] as const)(
    'says a daily limit only while it holds and nothing needs the owner: %s',
    async (name, state, resumes, heading, pill) => {
      const now = Math.floor(Date.now() / 1000)
      const view =
        state === 'none'
          ? activity()
          : activity({
              configured_libraries: [
                {
                  connection: 'primary',
                  library: 'fiction',
                  prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
                },
              ],
              capabilities: [
                {
                  connection: 'primary',
                  library: 'fiction',
                  state: 'allowed',
                  destinations: [
                    { destination: 'title', state: 'allowed', consented: false, prepared: 0 },
                  ],
                },
              ],
            })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () => view),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          reviewer_limits: [
            {
              task: 'cover_observation',
              limit: 5_000,
              reached_at: now - 7_200,
              resumes_at: now + resumes,
            },
          ],
        })),
      }
      const { queryClient } = renderRoute('/activity', http)
      await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBeDefined())
      expect(await screen.findByRole('heading', { name: heading })).toBeVisible()
      await waitFor(() =>
        expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(pill),
      )
      if (name !== 'control') expect(screen.queryByText(/daily limit/iu)).toBeNull()
    },
  )

  it('leaves writes being off to the permission card beside a daily limit', async () => {
    const now = Math.floor(Date.now() / 1000)
    const initial = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 2, human: 0, total: 2, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented: false, prepared: 2 }],
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 2,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    const { queryClient } = renderRoute('/activity', {
      ...createHttp(),
      getActivity: vi.fn(async () => initial),
      getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(initial)),
      getActivityConsent: vi.fn(async () => consentOf(initial)),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        reviewer_limits: [
          {
            task: 'cover_observation',
            limit: 5_000,
            reached_at: now - 7_200,
            resumes_at: now + 18_000,
          },
        ],
      })),
    })
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBeDefined())
    expect(await screen.findByRole('region', { name: 'Writes off' })).toBeVisible()
    expect(document.querySelector('.cm-activity-status h2')).toBeNull()
    expect(screen.queryByText(/daily limit/iu)).toBeNull()
  })

  it('gives every disclosure in a page a distinct accessible name', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            { event_id: 'isbn-a', work_label: 'First Book' },
            { event_id: 'isbn-b', work_label: 'Second Book' },
            {
              event_id: 'title-a',
              work_label: 'First Book',
              destination: 'title',
              field_label: 'Title',
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)
    const disclosures = await screen.findAllByRole('button', { name: /^Details for /u })
    const names = disclosures.map((button) => button.getAttribute('aria-label'))
    expect(names).toEqual([
      `Details for ISBN, First Book, ${rowAt(1785742465)}`,
      `Details for ISBN, Second Book, ${rowAt(1785742465)}`,
      `Details for Title, First Book, ${rowAt(1785742465)}`,
    ])
    expect(new Set(names).size).toBe(names.length)
    // The visible text stays inside the name (WCAG 2.5.3).
    for (const button of disclosures) expect(button).toHaveTextContent('Details')
    const [first] = disclosures
    if (!first) throw new Error('Expected a disclosure')
    await user.click(first)
    expect(first).toHaveAccessibleName(`Hide details for ISBN, First Book, ${rowAt(1785742465)}`)
  })

  it('names two policy events on one work distinctly', async () => {
    const policyEvent = (
      eventId: string,
      occurredAt: number,
    ): Partial<ActivityView['events'][number]> => ({
      event_id: eventId,
      category: 'policy',
      event_type: 'policy',
      field_label: 'Policy',
      library: 'Library policy',
      destination: 'policy',
      state: 'completed',
      origin: 'policy',
      occurred_at: occurredAt,
      work_label: 'Library policy',
      change: '1 change activated',
      change_detail: '1 change activated',
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [policyEvent('policy-late', 1785742465), policyEvent('policy-early', 1785735265)],
        }),
      ),
    }
    renderRoute('/activity', http)
    const disclosures = await screen.findAllByRole('button', { name: /^Details for Policy/u })
    const names = disclosures.map((button) => button.getAttribute('aria-label'))
    expect(names).toEqual([
      `Details for Policy, Library policy, ${rowAt(1785742465)}`,
      `Details for Policy, Library policy, ${rowAt(1785735265)}`,
    ])
    expect(new Set(names).size).toBe(2)
  })

  it.each([
    [1, '1 held'],
    [2, '2 held'],
  ])('counts %i held in the write controls summary', async (count, summary) => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
          suspensions: (['title', 'authors'] as const).slice(0, count).map((destination) => ({
            connection: 'primary',
            destination,
            reason: 'unexpected_effect_behavior' as const,
            scope: 'destination' as const,
            updated_at: 1,
          })),
        }),
      ),
    }
    renderRoute('/activity', http)
    expect(await screen.findByText(summary)).toBeVisible()
  })

  it.each([
    [1, '1 source needs a settings change before lookups retry.', '1 held'],
    [2, '2 sources need a settings change before lookups retry.', '2 held'],
  ])(
    'sends %i dormant source to Settings from the status (#1765)',
    async (count, paragraph, summary) => {
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () =>
          activity({
            enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
            provider_recovery: [
              {
                state: 'dormant',
                affected_count: count,
                next_eligible_at: null,
                dispatch_reasons: [],
                failure_reasons: [],
              },
            ],
          }),
        ),
      }
      renderRoute('/activity', http)
      expect(
        await screen.findByRole('heading', { name: 'Some writes or lookups are on hold' }),
      ).toBeVisible()
      const status = document.querySelector('.cm-activity-status')
      if (!(status instanceof HTMLElement)) throw new Error('the status panel renders')
      expect(within(status).getByText(paragraph)).toBeVisible()
      expect(
        within(status).getByRole('link', { name: 'Check sources in Settings' }),
      ).toHaveAttribute('href', '/settings?group=providers')
      expect(screen.getAllByRole('link', { name: 'Check sources in Settings' })).toHaveLength(1)
      expect(screen.queryByText(/a fix in Settings/u)).toBeNull()
      expect(screen.getByText(summary)).toBeVisible()
    },
  )

  it.each([
    ['nothing to recover', 0, null],
    ['one item to recover', 1, '1 held'],
  ])(
    'while paused, the controls line counts recovery only: %s (#1765)',
    async (_name, count, summary) => {
      const http: ReviewHttp = {
        ...createHttp(),
        getActivity: vi.fn(async () =>
          activity({
            paused: true,
            enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
            suspensions: (['title'] as const).slice(0, count).map((destination) => ({
              connection: 'primary',
              destination,
              reason: 'unexpected_effect_behavior' as const,
              scope: 'destination' as const,
              updated_at: 1,
            })),
          }),
        ),
      }
      renderRoute('/activity', http)
      await screen.findByRole('heading', { name: 'Activity' })
      const disclosure = await screen.findByText('Write controls', { selector: 'strong' })
      const line = disclosure.parentElement?.querySelector('small') ?? null
      if (summary === null) {
        // Paused is said by the status heading; the line adds nothing.
        expect(await screen.findByRole('heading', { name: 'Writes are paused' })).toBeVisible()
        expect(line).toBeNull()
        expect(screen.getAllByText('Writes are paused')).toHaveLength(1)
        expect(screen.queryByText(/^\d+ held$/u)).toBeNull()
      } else {
        expect(line).toHaveTextContent(new RegExp(`^${summary}$`, 'u'))
        expect(screen.getByText(summary)).toBeVisible()
        expect(screen.queryByText('Writes are paused')).toBeNull()
      }
    },
  )
})

// Activity's Library progress card (#1335): after the status box and above the
// Ledger, with its own states; ActivityPage only places it.
describe('Library progress on Activity', () => {
  const card = () => screen.findByRole('region', { name: 'Library progress' })

  it('follows the status box and links its totals to their lenses', async () => {
    const http = createHttp()
    http.getLibraryProgress = vi.fn(async () => ({
      totals: {
        all: 2026,
        attention: 174,
        clear: 1840,
        notMatched: 9,
        failed: 3,
        flagged: 0,
        new: 0,
      },
      libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          libraryDisplayName: 'Fiction',
          counts: {
            all: 26,
            attention: 6,
            clear: 20,
            notMatched: 0,
            failed: 0,
            flagged: 0,
            new: 0,
          },
        },
        {
          connection: 'primary',
          library: 'audiobooks',
          libraryDisplayName: 'audiobooks',
          counts: {
            all: 2000,
            attention: 168,
            clear: 1820,
            notMatched: 9,
            failed: 3,
            flagged: 0,
            new: 0,
          },
        },
      ],
      fields: [{ destination: 'cover' as const, needYou: 120 }],
    }))
    renderRoute('/activity#activity-library-progress', http)
    await screen.findByRole('heading', { name: 'Activity' })
    const region = await card()
    // In the page's document order the card comes right after the status box;
    // the stylesheet keeps it above the Ledger at every width.
    expect(region.parentElement).toHaveAttribute('id', 'activity-library-progress')
    expect(region.previousElementSibling).toHaveClass('cm-activity-status')
    await waitFor(() =>
      expect(region).toHaveTextContent(
        '1,840 of 2,026 works settled · 174 need you · 3 could not finish · 9 not matched',
      ),
    )
    const totals = region.querySelector<HTMLElement>('.library-progress-line')
    if (!totals) throw new Error('no totals line')
    expect(
      within(totals)
        .getAllByRole('link')
        .map((link) => link.getAttribute('href')),
    ).toEqual([
      '/library?lens=no_attention_needed',
      '/library?lens=needs_attention&attention=open',
      '/library?lens=preparation_failed',
      '/library?lens=not_matched',
    ])
    expect(within(region).getByText('By library')).toBeVisible()
    expect(within(region).getByText('Fields that need you')).toBeVisible()
    const scoped = within(region)
      .getAllByRole('link')
      .map((link) => link.getAttribute('href'))
    expect(scoped).toContain('/library?lens=all&attention=open&attentionField=cover')
    expect(scoped.some((href) => href?.includes('attentionLibrary='))).toBe(true)
  })

  it('shows placeholders while counting, then a retry line after a failed read', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let fail: (error: Error) => void = () => undefined
    http.getLibraryProgress = vi
      .fn<ReviewHttp['getLibraryProgress']>()
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            fail = reject
          }),
      )
      .mockResolvedValue({
        totals: { all: 1, attention: 0, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        libraries: [],
        fields: [],
      })
    renderRoute('/activity#activity-library-progress', http)
    const region = await card()
    expect(within(region).getByRole('status')).toHaveTextContent('Counting works…')
    expect(region).toHaveTextContent('… of … works settled · … need you')
    expect(region).not.toHaveTextContent(/\d/u)
    await act(async () => fail(new ApiError(503, 'unavailable')))
    const alert = await within(region).findByRole('alert')
    expect(alert).toHaveTextContent('Library progress could not be loaded.')
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(region).toHaveTextContent('1 of 1 work settled · 0 need you'))
  })

  it('is absent while Library has no works', async () => {
    const http = createHttp()
    http.getLibraryProgress = vi.fn(async () => ({
      totals: { all: 0, attention: 0, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      libraries: [],
      fields: [],
    }))
    renderRoute('/activity#activity-library-progress', http)
    await screen.findByRole('heading', { name: 'Activity' })
    await waitFor(() => expect(http.getLibraryProgress).toHaveBeenCalled())
    await waitFor(() =>
      expect(screen.queryByRole('region', { name: 'Library progress' })).toBeNull(),
    )
  })

  it('takes focus when Activity opens at its hash, and keeps the route otherwise', async () => {
    const { router } = renderRoute(
      '/activity?eventType=all&rangeDays=30&page=1&pageSize=25#activity-library-progress',
    )
    const region = await card()
    await waitFor(() => expect(region).toHaveTextContent('0 of 1 work settled'))
    await waitFor(() => expect(document.getElementById('activity-library-progress')).toHaveFocus())
    // Route-ready focus has run and does not take it back.
    await new Promise((resolve) => window.setTimeout(resolve, 50))
    expect(document.getElementById('activity-library-progress')).toHaveFocus()
    expect(router.state.location.hash).toBe('activity-library-progress')
  })

  it('leaves focus to the route when Activity opens without the hash', async () => {
    renderRoute('/activity')
    await screen.findByRole('heading', { name: 'Activity' })
    expect(screen.queryByRole('region', { name: 'Library progress' })).toBeNull()
    await waitFor(() =>
      expect(document.querySelector('.cm-activity-route [data-route-focus]')).toHaveFocus(),
    )
    expect(screen.getByRole('button', { name: 'Events' })).toHaveAttribute('aria-pressed', 'true')
  })
})

// Status sentences while writes are paused: each is said only in the state it
// is true in (#2260, #2607).
describe('Activity while writes are paused', () => {
  // One library holding write permission for its title, one prepared change
  // consented and planned, and writes paused by the owner.
  const pausedWithPlanned = (scheduled: number): ActivityView =>
    activity({
      paused: true,
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: scheduled, human: 0, total: scheduled, stale_manifest: 0 },
        },
      ],
      enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { destination: 'title', state: 'allowed', consented: true, prepared: scheduled },
          ],
        },
      ],
      counts: { planned: scheduled },
      waiting: {
        applying: 0,
        awaiting_permission: 0,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled,
      },
    })

  it('keeps an empty permitted queue paused without claiming writes are on', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(pausedWithPlanned(0))
    renderRoute('/activity', http)
    const summary = await screen.findByRole('region', { name: 'Writes paused' })
    expect(within(summary).getByRole('heading', { name: 'Writes paused' })).toBeVisible()
    expect(summary).not.toHaveTextContent('0 prepared changes wait')
    expect(summary).not.toHaveTextContent('Writes on')
    expect(screen.getAllByRole('heading', { name: 'Writes are paused' })).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Resume writes' })).toBeEnabled()
  })

  it('the pill does not say writes are on while writes are paused (#2260)', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(pausedWithPlanned(1))
    renderRoute('/activity', http)
    expect(await screen.findByRole('heading', { name: 'Writes are paused' })).toBeVisible()
    expect(
      screen.getByText(
        'No new write starts until you resume writes. Writes already under way finish.',
      ),
    ).toBeVisible()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Writes paused$/u)
  })

  it.each([
    [1, '1 prepared change waits until you resume writes.'],
    [3, '3 prepared changes wait until you resume writes.'],
  ])(
    'the write card says %i prepared changes wait for Resume writes (#2260)',
    async (scheduled, line) => {
      const http = createHttp()
      vi.mocked(http.getActivity).mockResolvedValue(pausedWithPlanned(scheduled))
      renderRoute('/activity', http)
      const card = await screen.findByRole('region', { name: 'Writes paused' })
      expect(within(card).getByText(line)).toBeVisible()
      expect(card).not.toHaveTextContent('Writes on')
      expect(card).not.toHaveTextContent(
        'Mechanical Librarian is starting to write the prepared changes.',
      )
      // The disabled button reads as the pill does, not as writes on.
      expect(document.querySelector('.cm-activity-calm')).toHaveTextContent('Writes paused')
      expect(within(card).queryByRole('button', { name: 'Writes on' })).toBeNull()
    },
  )

  it('the write card still says writes are starting once writes are resumed (#2260)', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue({ ...pausedWithPlanned(1), paused: false })
    renderRoute('/activity', http)
    const card = await screen.findByRole('region', { name: 'Writes on' })
    expect(
      within(card).getByText('Mechanical Librarian is starting to write the prepared changes.'),
    ).toBeVisible()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent('Writes on')
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Writes on$/u)
  })

  // Writes paused, then the owner removed permission for the only library that
  // held it: the pause stays (revoke does not clear it), and nothing holds
  // permission now. Resume writes alone would write nothing, so the page
  // leads with giving permission; a later grant still waits for Resume.
  it('with no library holding permission, giving permission is the next step', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        paused: true,
        configured_libraries: [
          {
            connection: 'primary',
            library: 'fiction',
            prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
          },
        ],
        enabled_libraries: [],
        capabilities: [
          {
            connection: 'primary',
            library: 'fiction',
            state: 'allowed',
            destinations: [
              { destination: 'title', state: 'allowed', consented: false, prepared: 0 },
            ],
          },
        ],
      }),
    )
    renderRoute('/activity', http)
    expect(await screen.findByRole('heading', { name: 'Writes are off' })).toBeVisible()
    expect(
      screen.getByText('No library has write permission. Nothing is written until you give it.'),
    ).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Writes are paused' })).toBeNull()
    expect(
      screen.queryByText(
        'No new write starts until you resume writes. Writes already under way finish.',
      ),
    ).toBeNull()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Writes are off$/u)
    expect(screen.queryByRole('button', { name: 'Resume writes' })).toBeNull()
  })

  // Changes scheduled before fiction's permission lapsed: no library can write
  // them, paused or not, so giving permission is the next step (#1370).
  const lapsedWithPlanned = (paused: boolean, consented: boolean): ActivityView =>
    activity({
      ...pausedWithPlanned(2),
      paused,
      enabled_libraries: consented
        ? [{ connection: 'primary', library: 'fiction', prepared: null }]
        : [],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [{ destination: 'title', state: 'allowed', consented, prepared: 2 }],
        },
      ],
      lapsed_consents: [{ connection: 'primary', library: 'fiction', reason: 'policy_changed' }],
    })

  it.each([true, false])(
    'changes scheduled before a lapse wait for permission, not for writes (paused: %s, #1370)',
    async (paused) => {
      const http = createHttp()
      vi.mocked(http.getActivity).mockResolvedValue(lapsedWithPlanned(paused, false))
      renderRoute('/activity', http)
      const card = await screen.findByRole('region', { name: 'Writes off' })
      expect(within(card).getByRole('button', { name: 'Review write permissions' })).toBeEnabled()
      expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^Writes are off$/u)
      expect(screen.queryByText('Writes on')).toBeNull()
      expect(screen.queryByText(/starting to write/u)).toBeNull()
      expect(screen.queryByRole('button', { name: 'Writes on' })).toBeNull()
      expect(screen.queryByRole('button', { name: 'Writes paused' })).toBeNull()
    },
  )

  it('changes scheduled beside a library that still holds permission are written (#1370)', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(lapsedWithPlanned(false, true))
    renderRoute('/activity', http)
    const card = await screen.findByRole('region', { name: 'Writes on' })
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent('Writes on')
    expect(
      within(card).getByText('Mechanical Librarian is starting to write the prepared changes.'),
    ).toBeVisible()
  })

  it.each([
    [false, 'Nothing is checked or written until you resume writes.'],
    [true, null],
  ])(
    'the waiting item says it waits for resume only beside a library that writes it (lapsed: %s)',
    async (lapsed, line) => {
      const http = createHttp()
      vi.mocked(http.getActivity).mockResolvedValue({
        ...(lapsed ? lapsedWithPlanned(true, false) : pausedWithPlanned(2)),
        current_waiting: {
          destination: 'title',
          library: 'fiction',
          state: 'planned',
          work_id: 'current-work',
          work_label: 'Current waiting work',
        },
      })
      renderRoute('/activity#activity-library-progress', http)
      const title = await screen.findByText('Current waiting work')
      const row = title.closest<HTMLElement>('.cm-activity-waiting')
      if (!row) throw new Error('the waiting item renders as its row')
      if (line) expect(within(row).getByText(line)).toBeVisible()
      else {
        // Resuming would write nothing here, so the row says nothing of it.
        expect(row.querySelector('span:not(.cm-activity-pulse)')).toBeNull()
        expect(
          screen.queryByText('Nothing is checked or written until you resume writes.'),
        ).toBeNull()
      }
    },
  )

  it('a write already under way is not said to wait for resume (#2607)', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(
      activity({
        paused: true,
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        counts: { reconciling: 1 },
        waiting: {
          applying: 1,
          awaiting_permission: 0,
          awaiting_preparation: 0,
          held_for_recovery: 0,
          retrying: 0,
          scheduled: 0,
        },
        current_waiting: {
          destination: 'title',
          library: 'fiction',
          state: 'reconciling',
          work_id: 'current-work',
          work_label: 'Current waiting work',
        },
      }),
    )
    renderRoute('/activity#activity-library-progress', http)
    // The status says writes under way finish: this one is under way (its
    // read-back runs while paused).
    expect(
      await screen.findByText(
        'No new write starts until you resume writes. Writes already under way finish.',
      ),
    ).toBeVisible()
    expect(
      screen.getByText('This write is already under way and finishes while writes are paused.'),
    ).toBeVisible()
    expect(screen.queryByText('Nothing is checked or written until you resume writes.')).toBeNull()
  })
})

it('switches genuine Activity views, keeps a current permission draft and preserves event search in history', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
    permissionReadiness(permissionHistory),
  )
  const { router } = renderRoute('/activity?q=before', http)
  await screen.findByRole('heading', { name: 'Activity' })
  const views = screen.getByRole('group', { name: 'Activity views' })
  expect(within(views).getByRole('button', { name: 'Events' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  const search = screen.getByRole('searchbox', { name: 'Search activity' })
  fireEvent.change(search, { target: { value: 'new draft' } })
  await user.click(within(views).getByRole('button', { name: 'Write permissions' }))
  expect(screen.queryByRole('searchbox', { name: 'Search activity' })).toBeNull()
  const checkbox = await screen.findByRole('checkbox')
  await user.click(checkbox)
  expect(http.activityCommand).not.toHaveBeenCalled()
  await user.click(within(views).getByRole('button', { name: 'Progress' }))
  expect(screen.queryByRole('checkbox')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Confirm write permissions' })).toBeNull()
  expect(await screen.findByRole('region', { name: 'Library progress' })).toBeVisible()
  act(() => router.history.back())
  expect(await screen.findByRole('checkbox')).toBeChecked()
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
  await user.click(within(views).getByRole('button', { name: 'Events' }))
  expect(await screen.findByRole('searchbox', { name: 'Search activity' })).toHaveValue('new draft')
  expect(router.state.location.search.q).toBe('new draft')
  expect(screen.queryByRole('region', { name: 'Library progress' })).toBeNull()
  await user.click(within(views).getByRole('button', { name: 'Write permissions' }))
  expect(await screen.findByRole('checkbox')).toBeChecked()
  await user.click(screen.getByRole('button', { name: 'Cancel' }))
  await user.click(within(views).getByRole('button', { name: 'Write permissions' }))
  expect(await screen.findByRole('checkbox')).not.toBeChecked()
  expect(http.activityCommand).not.toHaveBeenCalled()
})

it.each([
  [false, 'body'],
  [true, 'body'],
  [false, 'elsewhere'],
  [true, 'closed view'],
] as const)(
  'keeps permission selections and command focus after paused=%s with focus on %s',
  async (paused, focus) => {
    const user = userEvent.setup()
    const enabled = {
      connection: 'primary',
      library: 'already-enabled',
      prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
    }
    let current: ActivityView = {
      ...permissionHistory,
      paused,
      configured_libraries: [...permissionHistory.configured_libraries, enabled],
      consented_libraries: [enabled],
      enabled_libraries: [enabled],
      capabilities: [
        ...permissionHistory.capabilities,
        {
          connection: 'primary',
          library: 'already-enabled',
          state: 'allowed' as const,
          destinations: [
            { destination: 'title', state: 'allowed' as const, consented: true, prepared: 0 },
          ],
        },
      ],
    }
    const http = createHttp()
    vi.mocked(http.getActivity).mockImplementation(async () => current)
    vi.mocked(http.getActivityConsent).mockImplementation(async () => consentOf(current))
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(current))
    let finish!: () => void
    vi.mocked(http.activityCommand).mockImplementation(
      () =>
        new Promise<undefined>((resolve) => {
          finish = () => {
            current = { ...current, paused: !paused }
            // The command answers 204; the subsequent Activity read supplies state.
            resolve(undefined)
          }
        }),
    )
    renderRoute('/activity', http)
    await screen.findByRole('heading', { name: 'Activity' })
    const views = screen.getByRole('group', { name: 'Activity views' })
    await user.click(within(views).getByRole('button', { name: 'Write permissions' }))
    await user.click(await screen.findByRole('checkbox', { name: /fiction/ }))
    await user.click(within(views).getByRole('button', { name: paused ? 'Events' : 'Progress' }))
    await openActivityAuthority(user)
    const command = screen.getByRole('button', { name: paused ? 'Resume writes' : 'Pause writes' })
    if (paused) {
      command.focus()
      await user.keyboard('{Enter}')
    } else await user.click(command)
    await waitFor(() => expect(command).toBeDisabled())
    // Chromium drops focus when native disabled is applied; jsdom needs that
    // transition explicitly. A newer focus choice must still win.
    command.blur()
    expect(document.body).toHaveFocus()
    const elsewhere = screen.getByRole('link', { name: 'Settings' })
    if (focus === 'elsewhere') elsewhere.focus()
    if (focus === 'closed view') {
      await user.click(within(views).getByRole('button', { name: 'Progress' }))
      expect(document.querySelector('.cm-activity-authority')).not.toHaveAttribute('open')
      ;(document.activeElement as HTMLElement).blur()
    }
    await act(async () => finish())
    await waitFor(() =>
      expect(document.querySelector('.cm-activity-authority button')).not.toBeDisabled(),
    )
    const outcome = screen.getByText('The change was made.')
    if (focus === 'body') expect(outcome).toHaveFocus()
    else if (focus === 'elsewhere') expect(elsewhere).toHaveFocus()
    else expect(document.body).toHaveFocus()
    await user.click(within(views).getByRole('button', { name: 'Events' }))
    await user.click(within(views).getByRole('button', { name: 'Progress' }))
    expect(document.getElementById('activity-library-progress')).toHaveFocus()
    await user.click(within(views).getByRole('button', { name: 'Write permissions' }))
    expect(await screen.findByRole('checkbox', { name: /fiction/ })).toBeChecked()
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
    expect(http.activityCommand).toHaveBeenCalledOnce()
  },
)

it('announces changing write counts politely without including the review action', async () => {
  let current = {
    ...permissionHistory,
    waiting: { ...permissionHistory.waiting, awaiting_permission: 1 },
  }
  const http = { ...createHttp(), getActivity: vi.fn(async () => current) }
  const { queryClient } = renderRoute('/activity', http)
  const summary = await screen.findByRole('region', { name: 'Writes off' })
  const live = summary.querySelector('[aria-live]')
  await waitFor(() => expect(live).toHaveAttribute('aria-live', 'polite'))
  expect(live).toHaveTextContent('1 waiting for permission.')
  expect(live).toHaveAttribute('aria-atomic', 'true')
  const review = within(summary).getByRole('button', { name: 'Review write permissions' })
  expect(live?.contains(review)).toBe(false)
  current = { ...current, waiting: { ...current.waiting, awaiting_permission: 2 } }
  await act(() => queryClient.invalidateQueries({ queryKey: ['activity'] }))
  await waitFor(() => expect(live).toHaveTextContent('2 waiting for permission.'))
  expect(live).not.toHaveTextContent('Review write permissions')
})

it('counts checked plan groups and expands a large library independently of permission selection', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const history = {
    ...permissionHistory,
    waiting: { ...permissionHistory.waiting, awaiting_permission: 99 },
  }
  vi.mocked(http.getActivity).mockResolvedValue(history)
  const readiness = permissionReadiness(history)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
    ...readiness,
    capabilities: readiness.capabilities.map((library) => ({
      ...library,
      destinations: [
        ...library.destinations,
        { destination: 'authors', state: 'allowed', consented: false, prepared: 0 },
        { destination: 'subtitle', state: 'field_unavailable', consented: false, prepared: 0 },
      ],
    })),
    plan: {
      total: 70,
      groups: [
        { library: 'fiction', destination: 'title', kind: 'human', count: 10, rows: [] },
        { library: 'fiction', destination: 'title', kind: 'automatic', count: 60, rows: [] },
      ],
    },
  })
  renderRoute('/activity#activity-consent', http)
  const expand = await screen.findByRole('button', { name: 'View fields for fiction' })
  expect(expand).toHaveAttribute('aria-expanded', 'false')
  expect(screen.queryByRole('list', { name: 'fiction fields' })).toBeNull()
  const summary = screen.getByLabelText('fiction prepared changes')
  expect(within(summary).getByText('By you').nextElementSibling).toHaveTextContent('10')
  expect(within(summary).getByText('Automatic').nextElementSibling).toHaveTextContent('60')
  expect(within(summary).getByText('Prepared').nextElementSibling).toHaveTextContent('70')
  expect(screen.getByText(/Included: Title, Authors/)).toHaveTextContent('Subtitle: Excluded')
  await user.click(expand)
  expect(screen.getByRole('checkbox')).not.toBeChecked()
  expect(screen.getByRole('list', { name: 'fiction fields' })).toHaveTextContent(
    'Included · 0 prepared',
  )
  expect(screen.getByLabelText('Authors prepared changes')).toHaveTextContent('Prepared0')
  await user.click(screen.getByRole('checkbox'))
  expect(screen.getByRole('button', { name: 'Hide fields for fiction' })).toHaveAttribute(
    'aria-expanded',
    'true',
  )
  expect(http.activityCommand).not.toHaveBeenCalled()
})

it.each([
  ['Review write permissions', 'activity-consent', 'button'],
  ['View upgrade details', 'activity-library-progress', 'link'],
  ['Preparing libraries · View progress', 'activity-library-progress', 'link'],
] as const)('keeps pending search ownership when %s opens a view', async (name, hash, role) => {
  const http = createHttp()
  vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
    permissionReadiness(permissionHistory),
  )
  vi.mocked(http.getPreparation).mockResolvedValue({
    ...idlePreparation,
    active: name.startsWith('Preparing'),
  })
  vi.mocked(http.getUpgradeNotice).mockResolvedValue({
    schema_version: 'upgrade-notice-v6',
    notice: name.startsWith('Preparing')
      ? null
      : {
          regeneration_id: 'upgrade-1',
          preparing: false,
          kept: 1,
          asked_again: 1,
          not_yet_checked: 0,
          set_aside: [],
          set_aside_total: 0,
          policy_check_settled: false,
          reviewer_requests: 0,
          writes_kept_for_readback: 0,
          added_destinations: [],
          restore_point_kept: false,
          reset: [],
          changed_options: [],
        },
  })
  const { router } = renderRoute('/activity?page=3&q=before', http)
  const shortcut = await screen.findByRole(role, { name })
  fireEvent.change(screen.getByRole('searchbox', { name: 'Search activity' }), {
    target: { value: 'Orchard' },
  })
  fireEvent.click(shortcut)
  await waitFor(() => expect(router.state.location.hash).toBe(hash))
  await act(() => new Promise((resolve) => setTimeout(resolve, 200)))
  expect(router.state.location.hash).toBe(hash)
  expect(router.state.location.search.q).toBe('Orchard')
  expect(router.state.location.search.page).toBe(1)
  expect(screen.queryByRole('searchbox', { name: 'Search activity' })).toBeNull()
  expect(http.activityCommand).not.toHaveBeenCalled()
})

describe('the review of the separated Activity views (#3024)', () => {
  const view = (name: string) =>
    within(screen.getByRole('group', { name: 'Activity views' })).getByRole('button', { name })
  const heldPermission = {
    connection: 'primary',
    library: 'already-enabled',
    prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
  }
  const besideHeld = (rest: Partial<ActivityView> = {}): ActivityView => ({
    ...permissionHistory,
    configured_libraries: [...permissionHistory.configured_libraries, heldPermission],
    consented_libraries: [heldPermission],
    enabled_libraries: [heldPermission],
    capabilities: [
      ...permissionHistory.capabilities,
      {
        connection: 'primary',
        library: 'already-enabled',
        state: 'allowed',
        destinations: [{ destination: 'title', state: 'allowed', consented: true, prepared: 0 }],
      },
    ],
    ...rest,
  })

  it('waits for the owner to check again after a selection cleared on another view, then says what failed', async () => {
    const { http, queryClient, user } = await renderDraft()
    await user.click(view('Events'))
    const changed = besideHeld()
    vi.mocked(http.getActivity).mockResolvedValue(changed)
    await act(() => queryClient.invalidateQueries({ queryKey: ['activity'] }))
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
      ...permissionReadiness(changed),
      backup_ready: false,
    })
    await user.click(view('Write permissions'))
    const review = await screen.findByRole('region', { name: 'Write permissions' })
    expect(within(review).getByRole('status')).toHaveTextContent(basisChanged)
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
    expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()

    await user.click(within(review).getByRole('button', { name: 'Check write permissions' }))
    expect(
      await within(review).findByText(
        'The backup check did not pass. Check again before turning writes on.',
      ),
    ).toBeVisible()
    expect(within(review).queryByText(basisChanged)).toBeNull()
  })

  it.each([
    [false, 'Writes on'],
    [true, 'Writes paused'],
  ] as const)(
    'does not say permission is unavailable once every field has it, paused=%s',
    async (paused, heading) => {
      const user = userEvent.setup()
      const http = createHttp()
      const complete = {
        ...permissionHistory,
        paused,
        configured_libraries: [heldPermission],
        consented_libraries: [heldPermission],
        enabled_libraries: [heldPermission],
        capabilities: besideHeld().capabilities.slice(1),
      }
      vi.mocked(http.getActivity).mockResolvedValue(complete)
      vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
        permissionReadiness(complete),
      )
      renderRoute('/activity', http)
      await user.click(await screen.findByRole('button', { name: 'Review write permissions' }))
      expect(await screen.findByText('Backup checked.')).toBeVisible()
      expect(screen.getByRole('region', { name: heading })).toBeVisible()
      expect(screen.queryByText('No field can be given permission yet.')).toBeNull()
    },
  )

  it('says on Progress that preparation stopped and how to resume it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getPreparation).mockResolvedValue({
      ...idlePreparation,
      active: true,
      recovery_required: true,
    })
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('link', { name: /^Preparation stopped/ }))
    const notice = await screen.findByRole('region', { name: 'Preparation stopped' })
    expect(notice).toHaveTextContent(
      'Restart Mechanical Librarian to resume preparation. Prepared works can still be reviewed.',
    )
    expect(screen.queryByText('Preparing libraries')).toBeNull()
  })

  const fictionRun = {
    ...idlePreparation,
    active: true,
    libraries: [
      {
        connection: 'primary',
        library: 'fiction',
        state: 'processing',
        total: 2_000,
        checked: 1_200,
        blocked: 0,
        scan_id: null,
        next_scan_at: null,
        discovery_failure: null,
      },
    ],
  } as unknown as PreparationView

  it('says on Progress how far running preparation has got', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getPreparation).mockResolvedValue(fictionRun)
    renderRoute('/activity', http)
    await user.click(await screen.findByRole('link', { name: /^Preparing libraries/ }))
    const line = await screen.findByText('Preparing libraries', { selector: 'strong' })
    expect(line.parentElement).toHaveTextContent(
      'Preparing libraries · 1,200 of 2,000 works checked',
    )
  })

  it.each([
    ['paused', { paused: true }],
    [
      'held by a connection check',
      {
        connections: [
          {
            connection: 'primary',
            state: 'checking',
            code: null,
            affected: 3,
            next_check_at: null,
            updated_at: 1,
          },
        ],
      },
    ],
  ])('does not say libraries are being prepared while preparation is %s', async (_name, rest) => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getPreparation).mockResolvedValue({
      ...fictionRun,
      ...rest,
    } as unknown as PreparationView)
    renderRoute('/activity', http)
    await screen.findByRole('heading', { name: 'Activity' })
    expect(screen.queryByRole('link', { name: /^Preparing libraries/ })).toBeNull()
    await user.click(view('Progress'))
    await screen.findByRole('region', { name: 'Library progress' })
    expect(screen.queryByText('Preparing libraries', { selector: 'strong' })).toBeNull()
  })

  it.each([409, 503])(
    'keeps the selection, and shows the failure in Write controls, when Pause fails with %i after the view changed',
    async (status) => {
      const { http, user } = await renderDraft(besideHeld())
      await user.click(view('Events'))
      await openActivityAuthority(user)
      let fail!: () => void
      vi.mocked(http.activityCommand).mockImplementation(
        () =>
          new Promise((_resolve, reject) => {
            fail = () => reject(new ApiError(status, 'refused'))
          }),
      )
      await user.click(screen.getByRole('button', { name: 'Pause writes' }))
      await user.click(view('Progress'))
      const controls = () => document.querySelector('.cm-activity-authority')
      expect(controls()).not.toHaveAttribute('open')
      await act(async () => fail())
      const alert = await within(controls() as HTMLElement).findByRole('alert')
      await waitFor(() => expect(alert).toHaveFocus())
      expect(alert).not.toBeEmptyDOMElement()
      expect(controls()).toHaveAttribute('open')
      await user.click(view('Write permissions'))
      expect(await screen.findByRole('checkbox', { name: /fiction/ })).toBeChecked()
      expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
    },
  )

  it('returns focus to Events when Back closes the view that held it, and not on arrival', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(
      permissionReadiness(permissionHistory),
    )
    const { router } = renderRoute('/activity', http)
    await screen.findByRole('heading', { name: 'Activity' })
    expect(document.getElementById('activity-ledger-title')).not.toHaveFocus()
    await user.click(view('Write permissions'))
    ;(await screen.findByRole('checkbox')).focus()
    act(() => router.history.back())
    await waitFor(() => expect(document.getElementById('activity-ledger-title')).toHaveFocus())
  })

  it('announces nothing by a library’s internal name while Settings is still read', async () => {
    const http = createHttp()
    vi.mocked(http.getActivity).mockResolvedValue(permissionHistory)
    let settle!: () => void
    vi.mocked(http.getSettings).mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          settle = () => reject(new ApiError(503, 'unavailable'))
        }),
    )
    renderRoute('/activity', http)
    const live = (await screen.findByRole('region', { name: 'Writes off' })).querySelector(
      '[aria-live]',
    )
    expect(live).toHaveAttribute('aria-live', 'off')
    await act(async () => settle())
    await waitFor(() => expect(live).toHaveAttribute('aria-live', 'polite'))
  })
})
