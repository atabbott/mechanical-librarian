import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { onlineManager } from '@tanstack/react-query'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AmbiguousMutationError,
  ApiError,
  BuildMismatchError,
  ResponseDecodeError,
  ReviewApiClient,
  UncertainMutationError,
} from '../src/api/http'
import type {
  PolicyActivationRequest,
  PolicyCommandBody,
  PolicyCommandPath,
  PolicyDraft,
  PolicyStateView,
  PolicyPreviewView,
  PreparationView,
  ReviewHttp,
  PreviewPostureView,
} from '../src/api/http'
import { normalizePolicySearch } from '../src/router'
import { rebasePolicyDraft } from '../src/policyDraft'
import {
  createHttp,
  activity,
  consentOf,
  permissionReadiness,
  createLiveStream,
  focusSettled,
  idlePreparation,
  inertAudiobookQualification,
  renderRoute,
  loadRouteModules,
} from './fixtures'
import { savedDocument, view } from './settingsFixtures'
import { policyProfile } from './wireFixtures'

beforeAll(loadRouteModules)

// The real client answering every request with `body`, so a test sees what the
// page makes of an answer the client cannot read (#1692).
const answeringClient = (body: unknown, status = 200) =>
  new ReviewApiClient({
    buildIdentity: 'a'.repeat(64),
    csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
    fetch: vi.fn<typeof fetch>(async () => Response.json(body, { status })),
  })
// The same, answering every request with text that is not JSON (#1731).
const textClient = (status = 200) =>
  new ReviewApiClient({
    buildIdentity: 'a'.repeat(64),
    csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
    fetch: vi.fn<typeof fetch>(
      async () => new Response('Saved', { status, headers: { 'content-type': 'text/plain' } }),
    ),
  })
// The same, losing every request on the network (#1754).
const lostClient = () =>
  new ReviewApiClient({
    buildIdentity: 'a'.repeat(64),
    csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
    fetch: vi.fn<typeof fetch>(async () => {
      throw new TypeError('Failed to fetch')
    }),
  })

// A scripted `policyCommand` mock receives the page's path and body untyped;
// this hands both to the real client unchanged.
const sendThrough = (transport: ReviewApiClient, path: string, body?: unknown) =>
  transport.policyCommand(path as PolicyCommandPath, body as PolicyCommandBody<PolicyCommandPath>)

const comparisons = (fields: PolicyPreviewView['libraries'][number]['cases'][number]['fields']) =>
  fields.map((draft) => ({
    active: { ...draft, desired_value: draft.current_value, qualified_value: draft.current_value },
    draft,
    active_destination: 'ask',
    draft_destination: 'automatic',
    changed: draft.desired_value !== draft.current_value,
    // The library field: one policy field can govern two (#1524).
    destination:
      { contributor_names: 'narrators', title_layout: 'title' }[draft.field] ?? draft.field,
  }))

// The preview's listed rows, each as its work (or, for a rule no sampled work
// reached, its field) and the group it stands under.
const groupedRows = () =>
  [...document.querySelectorAll('#policy-preview-outcomes .write-plan-row')].map(
    (row) =>
      `${(row.querySelector('strong') ?? row.closest('.write-plan-field')?.querySelector('h4') ?? row.closest('.policy-preview-library')?.querySelector('h3'))?.textContent ?? ''}: ${row.closest('details')?.querySelector('.write-plan-chooser')?.textContent ?? ''}`,
  )
// One listed row's three labelled values, each with any sentence beneath it.
const rowValues = (row: Element): Record<string, (string | null)[]> =>
  Object.fromEntries(
    [...row.querySelectorAll('.write-plan-values > div')].map(
      (cell): [string, (string | null)[]] => [
        cell.querySelector('dt')?.textContent ?? '',
        [...(cell.querySelector('dd')?.childNodes ?? [])].map((node) => node.textContent),
      ],
    ),
  )

describe('Policy route', () => {
  it('keeps pending edits between visits and restores focus when keeping or discarding a draft', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const commands = vi.spyOn(http, 'policyCommand')
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await waitFor(() => expect(title).not.toBeInTheDocument())
    const link = screen.getByRole('link', { name: 'Policy' })
    expect(link).toHaveAccessibleDescription('Unsaved draft in this tab')
    await user.click(link)
    const restored = await screen.findByRole('region', { name: 'Title and subtitle' })
    expect(within(restored).getByRole('button', { name: 'Ignore' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.getByText('Draft has unreviewed changes.')).toBeInTheDocument()
    const discard = () => screen.getByRole('button', { name: 'Discard changes' })
    await user.click(discard())
    const keep = screen.getByRole('button', { name: 'Keep editing' })
    expect(keep).toHaveFocus()
    expect(screen.getByText('Discard 1 draft change?')).toBeVisible()
    await user.click(keep)
    await waitFor(() => expect(discard()).toHaveFocus())
    await user.click(discard())
    await user.click(discard())
    await waitFor(() => expect(document.getElementById('policy-identity')).toHaveFocus())
    expect(within(restored).getByRole('button', { name: 'Ask me' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(link).not.toHaveAccessibleDescription()
    expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeDisabled()
    expect(commands).not.toHaveBeenCalled()
  })

  it('selects a chapter from the compact picker and names the edits behind it', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/policy?section=curation')
    const tags = await screen.findByRole('region', { name: 'Tags' })
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('combobox', { name: 'Policy section' }))
    expect(screen.getByRole('option', { name: 'Curation · 1 changed' })).toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'Identity' }))
    await waitFor(() => expect(document.getElementById('policy-identity')).toHaveFocus())
    expect(router.state.location.search).toMatchObject({ section: 'identity' })
    expect(screen.getByRole('button', { name: 'Discard changes' })).toBeEnabled()
  })

  it('retains distinct edits and takes both parts of a conflicting field from the newer policy', () => {
    const base = { name: 'Default', options: {}, destinations: {} }
    const draft = {
      name: 'Custom policy',
      options: { title_layout: 'title_and_subtitle' },
      destinations: { tags: 'ignore' },
    }
    const active = { name: 'Updated', options: {}, destinations: { title_layout: 'ignore' } }
    expect(rebasePolicyDraft(base, draft, active)).toEqual({
      name: 'Custom policy',
      options: {},
      destinations: { title_layout: 'ignore', tags: 'ignore' },
    })
    expect(rebasePolicyDraft(base, { ...draft, destinations: {} }, active)).toEqual(active)
  })

  // #1756: a state read the client cannot decode names the page and says in
  // plain words what happened; the status and code are Technical detail.
  it('names Policy and explains an unreadable state read in plain words', async () => {
    const user = userEvent.setup()
    // The real client decodes the invented document and refuses it.
    const transport = answeringClient({ invented: true })
    const failure = await transport.getPolicyState().catch((error: unknown) => error)
    expect(failure).toBeInstanceOf(ResponseDecodeError)
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyState: vi.fn(() => transport.getPolicyState()),
    }
    renderRoute('/policy?section=curation', http)

    expect(await screen.findByRole('heading', { name: 'Policy could not be loaded' })).toBeVisible()
    expect(screen.getByRole('alert')).toHaveTextContent(
      'The server sent an answer this page could not read. Try again.',
    )
    expect(screen.queryByText(/Review API request failed/u)).toBeNull()
    expect(screen.queryByText(/workspace could not be loaded/u)).toBeNull()
    // The heading names the page; no eyebrow label above it (#1756).
    expect(screen.queryByText('Review unavailable')).toBeNull()
    const technical = screen.getByText('Technical detail')
    const details = technical.closest('details')
    expect(details).not.toBeNull()
    expect(details).not.toHaveAttribute('open')
    await user.click(technical)
    expect(within(details as HTMLElement).getByText('502 · invalid_response')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeVisible()
  })

  it('explains empty-series filling, fill and explicit add/replace representations and provider numbering limits', async () => {
    renderRoute('/policy?section=publication')
    const series = await screen.findByRole('region', { name: 'Series' })
    expect(
      within(series).getByText('Fill an empty Series, add to it, or replace the current list.'),
    ).toBeVisible()
    await userEvent.setup().click(within(series).getByText('What this changes'))
    expect(within(series).getByText(/One source can be enough for a series/u)).toBeVisible()
    expect(within(series).getByText(/is not checked for each work/u)).toBeVisible()
    expect(within(series).getByText('Main series:')).toBeVisible()
    expect(within(series).getByText('First series a source gives:')).toBeVisible()
    expect(within(series).getByText('Every series:')).toBeVisible()
    expect(within(series).getByText('Add series:')).toBeVisible()
    expect(within(series).getByText('Replace with the sources’ series:')).toBeVisible()
    // Each of the three fills an ebook with the whole list (#3074).
    expect(
      within(series).getAllByText(
        /An ebook gets every series a source lists, and an audiobook gets only the first\. /u,
      ),
    ).toHaveLength(3)
    // An option line names its option in plain text, not as a bold key (#1765).
    expect(within(series).queryByText('Main series:', { selector: 'strong' })).toBeNull()
  })

  // The three genre choices, each read through the genre list (#1347).
  const genresState = (option: 'fill_empty' | 'add' | 'replace'): PolicyStateView => ({
    schema_version: 'metadata-policy-notebook-v2',
    policy_id: 'policy-1',
    profile: { name: 'Default', options: { genres: option }, destinations: { genres: 'ask' } },
    rich_qualification: (['fill_empty', 'add', 'replace'] as const).map((value) => ({
      automatic_available: true,
      candidate_sha256: 'a'.repeat(64),
      disposition: 'passing_automatic',
      field: 'genres',
      operation_scope: value === 'fill_empty' ? 'fill' : value,
      option: value,
    })),
    audiobook_qualification: [
      ...(['fill_empty', 'add', 'replace'] as const).flatMap((value) =>
        (value === 'fill_empty'
          ? (['fill', 'preserve'] as const)
          : (['fill', 'preserve', 'normalize', 'add', 'replace'] as const)
        ).map((operation) => ({
          automatic_available: true,
          destination: 'genres' as const,
          field: 'genres' as const,
          identity: `genres:${value}:audiobook_genres_${operation}`,
          operation,
          option: value,
          record_sha256: 'd'.repeat(64),
        })),
      ),
      ...inertAudiobookQualification,
    ],
  })
  it.each([
    [
      'fill_empty',
      'Fill only',
      'Fills empty genres.',
      'Fills empty genres, or genres that name only the format.',
    ],
    [
      'add',
      'Tidy and add',
      'Renames, removes and adds genres through your genre list.',
      'Renames, removes and adds genres through your genre list.',
    ],
    [
      'replace',
      'Replace',
      "Replaces genres with the sources' genres.",
      "Replaces genres with the sources' genres.",
    ],
  ] as const)(
    'says what Automatic does to genres under %s, for ebooks and audiobooks',
    async (option, label, ebooks, audiobooks) => {
      const user = userEvent.setup()
      renderRoute('/policy?section=curation', {
        ...createHttp(),
        getPolicyState: vi.fn(async () => genresState(option)),
      })
      const genres = await screen.findByRole('region', { name: 'Genres' })
      expect(
        within(genres).getByText("Use the sources' genres, named as your genre list names them."),
      ).toBeVisible()
      expect(within(genres).getByRole('combobox', { name: 'Genres option' })).toHaveTextContent(
        label,
      )
      const scope = genres.querySelector('.cm-policy-media-scope')
      // One line where both kinds of book read the same.
      expect(scope?.textContent).toBe(
        ebooks === audiobooks
          ? `Automatic on ebooks and audiobooks: ${ebooks}`
          : `Automatic on ebooks: ${ebooks}Automatic on audiobooks: ${audiobooks}`,
      )
      // The qualification's operation words never show for genres.
      expect(within(genres).queryByText('Audiobook operations')).toBeNull()
      // The operations' own words never reach the genres line.
      expect(scope?.textContent).not.toMatch(/keep current|normalise|Add only/u)
      await user.click(within(genres).getByText('What this changes'))
      expect(
        within(genres).getByText(
          'When two sources share no genre, Automatic leaves the genres to you.',
        ),
      ).toBeVisible()
      expect(
        [...genres.querySelectorAll('.cm-policy-disclosures li')].map((item) => item.textContent),
      ).toEqual([
        'Fill only: Fills Genres when it is empty or, on an audiobook, names only the format, such as Audiobook. Makes no change to genres already set.',
        "Tidy and add: Renames your genres as your genre list names them, and adds the sources' genres when a source gives any. Removes names the list leaves out, keeps unknown names and never empties Genres.",
        "Replace: Puts the sources' genres in place of the current ones. Makes no change when no source gives a genre.",
      ])
    },
  )

  it('says the two-sources sentence only on Genres', async () => {
    const user = userEvent.setup()
    renderRoute('/policy?section=curation', {
      ...createHttp(),
      getPolicyState: vi.fn(async () => genresState('add')),
    })
    const tags = await screen.findByRole('region', { name: 'Tags' })
    await user.click(within(tags).getByText('What this changes'))
    expect(within(tags).queryByText(/share no genre/u)).toBeNull()
  })

  it('normalizes Policy deep links to the four protected semantic chapters', () => {
    expect(normalizePolicySearch({ section: 'publication' })).toEqual({ section: 'publication' })
    expect(normalizePolicySearch({ section: 'curation' })).toEqual({ section: 'curation' })
    expect(normalizePolicySearch({ section: 'unsupported' })).toEqual({ section: 'unsupported' })
    expect(normalizePolicySearch({ section: 'effects' })).toEqual({ section: 'identity' })
  })

  const transition = (overrides: Record<string, unknown> = {}) => ({
    schema_version: 'metadata-policy-transition-v2' as const,
    transition_id: 'policy_transition_1',
    from_policy_id: 'policy-a',
    to_policy_id: 'policy-a',
    generation: 1,
    state: 'completed',
    completed: 0,
    total: 0,
    failed: 0,
    acknowledged: false,
    origin: 'baseline',
    items_present: false,
    ...overrides,
  })

  it('never reports the bootstrap baseline as a completed owner activation', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyTransition: vi.fn(async () => transition() as never),
    }
    renderRoute('/policy', http)

    expect(await screen.findByRole('heading', { name: 'Library policy' })).toBeVisible()
    // The fresh container's seeded generation-1 row is the active baseline, not
    // an update the owner completed over zero items.
    expect(await screen.findByText(/^Active policy$/u)).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Activation complete' })).toBeNull()
    expect(screen.queryByText(/Policy update complete/u)).toBeNull()
    expect(screen.queryByText(/0 of 0/u)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Dismiss update' })).toBeNull()
  })

  it('keeps an owner activation that still needs attention visible in any session', async () => {
    const failing = transition({
      generation: 2,
      origin: 'activation',
      state: 'completed_with_failures',
      completed: 9,
      total: 11,
      failed: 2,
      items_present: true,
    })
    let read: (value: never) => void = () => undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyTransition: vi.fn(
        () =>
          new Promise<never>((resolve) => {
            read = resolve
          }),
      ),
    }
    renderRoute('/policy', http)

    // The live region exists, empty, before the finished transition is read,
    // so its arrival is an announced insertion rather than a mount.
    expect(await screen.findByRole('heading', { name: 'Library policy' })).toBeVisible()
    await waitFor(() => expect(http.getPolicyTransition).toHaveBeenCalled())
    const region = document.querySelector('.cm-policy-route > section > [role="status"]')
    expect(region).toBeEmptyDOMElement()
    expect(region?.parentElement).not.toHaveAttribute('class')
    expect(screen.queryByRole('region', { name: 'Policy activation progress' })).toBeNull()
    read(failing as never)
    const heading = await screen.findByRole('heading', {
      name: 'Activation completed with failures',
    })
    expect(heading).toBeVisible()
    expect(heading.closest('[role="status"]')).toBe(region)
    expect(screen.getByRole('button', { name: 'Retry failed works' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Dismiss update' })).toBeVisible()
    expect(screen.getByText(/^Active policy$/u)).toBeVisible()
  })

  // A regeneration keeps the failed count and removes the per-work rows, so
  // nothing is left to retry; the notice and its dismissal stay (#2039).
  it('hides Retry when the failed works have no rows left to retry', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyTransition: vi.fn(
        async () =>
          transition({
            generation: 2,
            origin: 'activation',
            state: 'completed_with_failures',
            completed: 9,
            total: 11,
            failed: 2,
            items_present: false,
          }) as never,
      ),
    }
    renderRoute('/policy', http)

    expect(
      await screen.findByRole('heading', { name: 'Activation completed with failures' }),
    ).toBeVisible()
    expect(screen.getByText('9 of 11 undecided works checked.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Dismiss update' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry failed works' })).toBeNull()
  })

  it('announces activation progress and its failure from one status region', async () => {
    let reads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyTransition: vi.fn(async () => {
        reads += 1
        return transition({
          generation: 2,
          origin: 'activation',
          ...(reads === 1
            ? { state: 'processing', completed: 3, total: 11 }
            : { state: 'completed_with_failures', completed: 9, total: 11, failed: 2 }),
        }) as never
      }),
    }
    renderRoute('/policy', http)

    const processing = await screen.findByRole('heading', { name: 'Applying updated policy' })
    const region = processing.closest('[role="status"]')
    expect(region).toHaveTextContent(/^Applying updated policy3 of 11 undecided works checked\.$/u)
    const failed = await screen.findByRole(
      'heading',
      { name: 'Activation completed with failures' },
      { timeout: 4_000 },
    )
    // The same live region is updated in place, so the change is announced
    // once, and no other status repeats the reconciliation.
    expect(failed.closest('[role="status"]')).toBe(region)
    expect(region).toHaveTextContent(
      /^Activation completed with failures9 of 11 undecided works checked\.$/u,
    )
    expect(
      screen.getAllByRole('status').filter((node) => node.textContent.includes('checked')),
    ).toEqual([region])
  })

  it('does not carry a clean completion into an unrelated session', async () => {
    const settled = transition({ generation: 2, origin: 'activation', completed: 11, total: 11 })
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyTransition: vi.fn(async () => settled as never),
    }
    renderRoute('/policy', http)

    expect(await screen.findByText(/^Active policy$/u)).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Activation complete' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Dismiss update' })).toBeNull()
  })

  it('returns every draft signal to Draft matches active policy after an exact revert', async () => {
    const user = userEvent.setup()
    renderRoute('/policy?section=curation')

    const tags = await screen.findByRole('region', { name: 'Tags' })
    const curation = screen.getByRole('button', { name: /^Curation/u })
    expect(curation).not.toHaveAccessibleDescription()
    expect(curation.querySelector('.cm-change-count')).toBeNull()
    expect(screen.queryByText('Changed fields')).toBeNull()
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))

    expect(curation).toHaveAccessibleDescription('1 changed field')
    expect(curation.querySelector('.cm-change-count')).toHaveTextContent('1')
    expect(within(tags).getByText('Draft changed')).toHaveClass('status-pill', 'is-notice')
    expect(screen.getByText('Changed fields')).toBeVisible()
    expect(screen.getByText('Draft has unreviewed changes.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Validate and preview' })).toHaveClass(
      'button-primary',
    )

    await user.click(within(tags).getByRole('button', { name: 'Ask me' }))

    expect(curation).not.toHaveAccessibleDescription()
    expect(curation.querySelector('.cm-change-count')).toBeNull()
    expect(screen.queryByText('Changed fields')).toBeNull()
    expect(screen.getByText('Draft matches the active policy.')).toBeVisible()
    // The tray is the one visible status; the sr-only live region is excluded.
    expect(screen.getAllByText(/^Draft matches (the )?active policy\.?$/u)).toHaveLength(2)
    expect(screen.getByText('Draft matches the active policy')).toBeVisible()
    expect(screen.getByText(/^Active policy$/u)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeDisabled()
  })

  describe('a failed snapshot save', () => {
    const run = async (failing: string, failure: Error) => {
      const user = userEvent.setup()
      const policyCommand = vi.fn<(path: string, body: unknown) => Promise<unknown>>(
        async (path) => {
          if (path === failing) throw failure
          return {}
        },
      )
      const http: ReviewHttp = { ...createHttp(), policyCommand: policyCommand as never }
      renderRoute('/policy?section=curation', http)
      const tags = await screen.findByRole('region', { name: 'Tags' })
      await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
      const readsBefore = vi.mocked(http.getPolicyState).mock.calls.length
      await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
      return { http, policyCommand, readsBefore }
    }

    it.each([
      ['a server failure', new ApiError(503, 'persistence')],
      ['a lost answer', new AmbiguousMutationError()],
    ])(
      'says a snapshot that may have been saved could not be confirmed after %s',
      async (_name, failure) => {
        const { http, readsBefore } = await run('drafts', failure)

        expect(
          await screen.findByText(
            'No answer came back while saving the draft. Choose Validate and preview to try again.',
          ),
        ).toBeVisible()
        expect(screen.queryByText(/the draft was not saved/u)).toBeNull()
        // The authoritative state is read again rather than assumed.
        await waitFor(() =>
          expect(vi.mocked(http.getPolicyState).mock.calls.length).toBeGreaterThan(readsBefore),
        )
      },
    )

    it('keeps the invalid-draft copy for a refused snapshot', async () => {
      await run('drafts', new ApiError(422, 'policy_validation'))

      expect(
        await screen.findByText('The draft was not accepted. Check each field, then try again.'),
      ).toBeVisible()
    })

    it('keeps the nothing-saved copy when validation itself is unavailable', async () => {
      const { policyCommand } = await run('validate', new ApiError(503, 'persistence'))

      expect(
        await screen.findByText('The draft could not be validated. Nothing was saved. Try again.'),
      ).toBeVisible()
      expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(['validate'])
    })
  })

  // Validate and preview write nothing, so an answer the client cannot read is
  // that phase's failure; only the snapshot save may have written (#1692).
  describe('an undecodable answer', () => {
    const run = async (
      failing: 'validate' | 'drafts' | 'preview',
      answer: 'json' | 'text' | 'lost' = 'json',
    ) => {
      const user = userEvent.setup()
      const status = failing === 'drafts' ? 201 : 200
      const transport =
        answer === 'lost'
          ? lostClient()
          : answer === 'text'
            ? textClient(status)
            : answeringClient({ invented: true }, status)
      const policyCommand = vi.fn(async (path: string, body?: unknown): Promise<unknown> => {
        // The page previews only through the typed method below.
        if (path === 'preview' || path === 'activate') throw new Error(`policyCommand ${path}`)
        if (path === failing) return sendThrough(transport, path, body)
        if (path === 'drafts') return { policy_id: 'policy-draft' }
        return {}
      })
      const previewPolicy = vi.fn((draft: PolicyDraft) => transport.previewPolicy(draft))
      const http: ReviewHttp = {
        ...createHttp(),
        policyCommand: <T,>(path: string, body?: unknown) =>
          policyCommand(path, body) as Promise<T>,
        previewPolicy,
      }
      renderRoute('/policy?section=curation', http)
      const tags = await screen.findByRole('region', { name: 'Tags' })
      await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
      const readsBefore = vi.mocked(http.getPolicyState).mock.calls.length
      await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
      return { http, policyCommand, previewPolicy, readsBefore }
    }

    it('to validation says nothing was saved', async () => {
      const { policyCommand } = await run('validate')
      expect(
        await screen.findByText('The draft could not be validated. Nothing was saved. Try again.'),
      ).toBeVisible()
      expect(screen.queryByText(/No answer came back/u)).toBeNull()
      expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(['validate'])
    })

    it('to the snapshot save could not be confirmed and reloads the policy state', async () => {
      const { http, policyCommand, readsBefore } = await run('drafts')
      expect(
        await screen.findByText(
          'No answer came back while saving the draft. Choose Validate and preview to try again.',
        ),
      ).toBeVisible()
      await waitFor(() =>
        expect(vi.mocked(http.getPolicyState).mock.calls.length).toBeGreaterThan(readsBefore),
      )
      expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(['validate', 'drafts'])
    })

    it('to the preview names the unavailable preview, not an uncertain write', async () => {
      const { policyCommand, previewPolicy } = await run('preview')
      expect(
        await screen.findByText(
          'The preview did not load. Nothing was changed. Choose Validate and preview to try again.',
        ),
      ).toBeVisible()
      expect(screen.queryByText(/No answer came back/u)).toBeNull()
      expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(['validate', 'drafts'])
      expect(previewPolicy).toHaveBeenCalledOnce()
    })

    // An answer that is not JSON at all is that phase's failure too, not an
    // uncertain write (#1731).
    it.each([
      ['validate', 'The draft could not be validated. Nothing was saved. Try again.'],
      [
        'preview',
        'The preview did not load. Nothing was changed. Choose Validate and preview to try again.',
      ],
    ] as const)("that is not JSON, to %s, shows that phase's copy", async (failing, copy) => {
      await run(failing, 'text')
      expect(await screen.findByText(copy)).toBeVisible()
      expect(screen.queryByText(/No answer came back/u)).toBeNull()
    })

    // A lost answer to a command that writes nothing is that phase's failure
    // too; only the snapshot save may have written (#1754).
    it.each([
      [
        'validate',
        'The draft could not be validated. Nothing was saved. Try again.',
        ['validate'],
        0,
      ],
      [
        'preview',
        'The preview did not load. Nothing was changed. Choose Validate and preview to try again.',
        ['validate', 'drafts'],
        1,
      ],
    ] as const)(
      "that the network lost, to %s, shows that phase's copy",
      async (failing, copy, commands, previews) => {
        const { policyCommand, previewPolicy } = await run(failing, 'lost')
        expect(await screen.findByText(copy)).toBeVisible()
        expect(screen.queryByText(/No answer came back/u)).toBeNull()
        expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(commands)
        expect(previewPolicy).toHaveBeenCalledTimes(previews)
        expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeEnabled()
      },
    )

    it('that the network lost, to the snapshot save, could not be confirmed', async () => {
      const { policyCommand } = await run('drafts', 'lost')
      expect(
        await screen.findByText(
          'No answer came back while saving the draft. Choose Validate and preview to try again.',
        ),
      ).toBeVisible()
      expect(policyCommand.mock.calls.map(([path]) => path)).toEqual(['validate', 'drafts'])
    })

    it('that is not JSON, to the snapshot save, could not be confirmed', async () => {
      await run('drafts', 'text')
      expect(
        await screen.findByText(
          'No answer came back while saving the draft. Choose Validate and preview to try again.',
        ),
      ).toBeVisible()
    })
  })

  // P-X4 (ADR-0091): the preview must be of the snapshot just saved. It
  // compares two answers, so the page makes the check, not the client.
  it('refuses a preview of another snapshot as an unavailable preview', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      // The page previews only through the typed method below.
      if (path === 'preview' || path === 'activate') throw new Error(`policyCommand ${path}`)
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      return {}
    })
    const previewPolicy = vi.fn(async (): Promise<PolicyPreviewView> => ({
      active_policy_id: 'policy-active',
      policy_id: 'policy-other',
      schema_version: 'metadata-policy-preview-v1',
      active_generation: 1,
      libraries: [],
      rich_qualification: [],
    }))
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
      previewPolicy,
    }
    renderRoute('/policy?section=curation', http)
    const tags = await screen.findByRole('region', { name: 'Tags' })
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))

    expect(
      await screen.findByText(
        'The preview did not load. Nothing was changed. Choose Validate and preview to try again.',
      ),
    ).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Review activation' })).toBeNull()
    expect(screen.queryByText('Impact preview ready. The active policy is unchanged.')).toBeNull()
    expect(previewPolicy).toHaveBeenCalledOnce()
  })

  it('opens Automatic for the ASIN only once an audiobook record qualifies it', async () => {
    // The inert summary the API states today leaves every audiobook tranche
    // unqualified, so the page reads exactly the ebook records and the ASIN
    // stays unsupported — which the notebook test below pins with the same
    // inert payload. A published record makes that category routable with no
    // further frontend change, which is the activation path unit C needs, and
    // it moves nothing else: the narrators tranche stays unqualified here and
    // Contributor names keeps the ebook answer (#967).
    renderRoute('/policy?section=curation', {
      ...createHttp(),
      getPreviewPosture: vi.fn(async (): Promise<PreviewPostureView> => ({
        schema_version: 'preview-posture-v1',
        posture: 'preview',
        authority: 'none',
        can_leave_preview: false,
      })),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: 'policy-1',
        profile: {
          name: 'Default',
          options: {},
          destinations: {},
        },
        rich_qualification: [],
        audiobook_qualification: [
          {
            automatic_available: true,
            destination: 'asin' as const,
            field: 'asin',
            identity: 'asin:preserve_exact:audiobook_asin_fill',
            operation: 'fill',
            option: 'preserve_exact',
            record_sha256: 'c'.repeat(64),
          },
          {
            automatic_available: false,
            destination: 'asin' as const,
            field: 'asin',
            identity: 'asin:preserve_exact:audiobook_asin_replace_recording',
            operation: 'replace_recording',
            option: 'preserve_exact',
            record_sha256: null,
          },
          ...inertAudiobookQualification.filter((entry) => entry.field !== 'asin'),
        ],
      })),
    })
    const user = userEvent.setup()
    const asin = await screen.findByRole('region', { name: 'ASIN' })
    // A confirmed recording ASIN is offered without asking, Ask me included (#2252).
    expect(
      within(asin).getByText(
        'Use the ASIN of the audiobook recording, or of a confirmed ebook edition. An audiobook ASIN that a source confirms is kept without asking, even when this field is set to Ask me.',
      ),
    ).toBeVisible()
    expect(within(asin).getByRole('button', { name: 'Automatic' })).toBeEnabled()
    expect(within(asin).queryByText('Automatic not offered')).toBeNull()
    // The card says what Automatic does on each kind of book; the setting
    // beside it says what is chosen.
    expect(asin.querySelector('.cm-policy-media-scope')).toHaveTextContent(
      'Automatic on ebooks: Not offered.',
    )
    expect(asin.querySelector('.cm-policy-media-scope')).toHaveTextContent(
      'Automatic on audiobooks: Fill ASIN if empty.',
    )
    expect(asin.querySelector('.cm-policy-media-scope')).not.toHaveTextContent(
      'No automatic effect. Needs you.',
    )
    await user.click(within(asin).getByText('Audiobook operations'))
    expect(within(asin).getByText(/Fill an empty field\. Automatic offered\./u)).toBeVisible()
    expect(within(asin).getByText(/Replace a valid ASIN\. Automatic not offered\./u)).toBeVisible()

    // The record qualified one option, so the other one this field offers is
    // still the owner's.
    await user.click(within(asin).getByRole('combobox', { name: 'ASIN option' }))
    await user.click(screen.getByRole('option', { name: 'Ebook edition ASIN' }))
    expect(within(asin).getByText('Automatic not offered')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Identity' }))
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    expect(within(title).getByRole('button', { name: 'Automatic' })).toBeDisabled()
    // Neither kind of book offers Automatic, so the setting's note says it
    // once and the card adds no "Not offered." lines.
    expect(within(title).getAllByText(/not offered/iu)).toHaveLength(1)
    expect(within(title).getByText('Automatic not offered')).toBeVisible()
    expect(title.querySelector('.cm-policy-media-scope')).toBeNull()
  })

  it('says Language fills and respells the same language on both media (#1496)', async () => {
    renderRoute('/policy?section=identity', {
      ...createHttp(),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: 'policy-1',
        profile: {
          name: 'Default',
          options: {},
          destinations: {},
        },
        rich_qualification: [
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            disposition: 'pass',
            field: 'language_rendering',
            option: 'display_name',
            operation_scope: 'fill_or_respell',
          },
        ],
        audiobook_qualification: [
          ...(['fill', 'preserve', 'normalize'] as const).map((operation) => ({
            automatic_available: true,
            destination: 'language' as const,
            field: 'language_rendering' as const,
            identity: `language_rendering:display_name:audiobook_language_${operation}`,
            operation,
            option: 'display_name' as const,
            record_sha256: 'c'.repeat(64),
          })),
          ...inertAudiobookQualification.filter((entry) => entry.field !== 'language_rendering'),
        ],
      })),
    })
    const language = await screen.findByRole('region', { name: 'Language' })
    const scope = language.querySelector('.cm-policy-media-scope')
    expect(scope).not.toBeNull()
    // A language two sources contradict is replaced too (#2992).
    const label = 'Fill empty, respell the same language or replace one that two sources contradict'
    expect(scope).toHaveTextContent(`Automatic on ebooks: ${label}.`)
    expect(scope).toHaveTextContent(`Automatic on audiobooks: ${label}.`)
    expect(scope?.textContent.split(label)).toHaveLength(3)
    expect(scope).not.toHaveTextContent('Fill empty only')
  })

  it.each([
    ['prefer_isbn13', 'Fills an empty ISBN, or writes an ISBN-10 as its ISBN-13.'],
    ['preserve_exact', 'Fill empty only.'],
  ])('says what Prefer ISBN-13 writes on ebooks (%s, #2992)', async (option, ebook) => {
    renderRoute('/policy?section=publication', {
      ...createHttp(),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: 'policy-1',
        profile: { name: 'Default', options: { isbn_form: option }, destinations: {} },
        rich_qualification: (['preserve_exact', 'prefer_isbn13'] as const).map((value) => ({
          automatic_available: true,
          candidate_sha256: 'a'.repeat(64),
          disposition: 'passing_automatic',
          field: 'isbn_form',
          option: value,
          operation_scope: 'fill',
        })),
        audiobook_qualification: inertAudiobookQualification,
      })),
    })
    const isbn = await screen.findByRole('region', { name: 'ISBN' })
    const scope = isbn.querySelector('.cm-policy-media-scope')
    expect(scope).toHaveTextContent(`Automatic on ebooks: ${ebook}`)
    expect(scope).not.toHaveTextContent('Automatic on audiobooks: Fills an empty ISBN')
  })

  // #1760: one sentence per set of operations, the fields as its object, one
  // comma list, British spelling.
  it('lists audiobook contributor operations as one plain sentence', async () => {
    renderRoute('/policy?section=identity', {
      ...createHttp(),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: 'policy-1',
        profile: {
          name: 'Default',
          options: { contributor_names: 'canonical' },
          destinations: {},
        },
        rich_qualification: [],
        audiobook_qualification: [
          ...(['authors', 'narrators'] as const).flatMap((destination) =>
            (['fill', 'preserve', 'normalize', 'add', 'replace'] as const).map((operation) => ({
              automatic_available: true,
              destination,
              field: 'contributor_names' as const,
              identity: `contributor_names:canonical:audiobook_${destination}_${operation}`,
              operation,
              option: 'canonical' as const,
              record_sha256: 'c'.repeat(64),
            })),
          ),
          ...inertAudiobookQualification.filter((entry) => entry.field !== 'contributor_names'),
        ],
      })),
    })
    const contributors = await screen.findByRole('region', { name: 'Authors and narrators' })
    const scope = contributors.querySelector('.cm-policy-media-scope')
    expect(scope).toHaveTextContent(
      'Fill empty, keep current, normalise, add or replace authors and narrators.',
    )
    expect(scope?.textContent).not.toMatch(/;| or keep| or normali[sz]e or/u)
  })

  it('reads a lone fill as right for a plural field', async () => {
    renderRoute('/policy?section=curation', {
      ...createHttp(),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: 'policy-1',
        profile: {
          name: 'Default',
          options: { tags: 'fill_empty' },
          destinations: {},
        },
        rich_qualification: [],
        audiobook_qualification: [
          {
            automatic_available: true,
            destination: 'tags',
            field: 'tags',
            identity: 'tags:fill_empty:audiobook_tags_fill',
            operation: 'fill',
            option: 'fill_empty',
            record_sha256: 'd'.repeat(64),
          },
          ...inertAudiobookQualification,
        ],
      })),
    })
    const tags = await screen.findByRole('region', { name: 'Tags' })
    const scope = tags.querySelector('.cm-policy-media-scope')
    expect(scope).toHaveTextContent('Fill tags if empty.')
    expect(scope?.textContent).not.toMatch(/an empty/u)
  })

  it('presents Policy as a semantic notebook and preserves guarded activation currentness', async () => {
    const user = userEvent.setup()
    const options = {
      title_layout: 'title_and_subtitle',
      date_precision: 'year',
      language_rendering: 'display_name',
      contributor_names: 'canonical',
      publisher_preference: 'publisher',
      subtitle: 'fill_empty',
      series: 'primary_narrative',
      genres: 'fill_empty',
      tags: 'off',
      description_fill: 'safe_plain_text',
      isbn_form: 'preserve_exact',
      cover_order: 'fixed_source_order',
      asin: 'preserve_exact',
      explicit: 'unsupported',
    }
    const destinations = {
      title_layout: 'ask',
      date_precision: 'ask',
      language_rendering: 'ask',
      contributor_names: 'ask',
      publisher_preference: 'ask',
      genres: 'automatic',
      tags: 'ignore',
      description_fill: 'automatic',
      isbn_form: 'ask',
      cover_order: 'ask',
      asin: 'ask',
      explicit: 'unsupported',
    }
    let validationCalls = 0
    let draftSaves = 0
    let activePolicyId = 'opaque-policy-identity'
    const staleResponse = vi.fn(async () =>
      Response.json(
        { schema_version: 'review-error-v1', error: { code: 'policy_activation_is_stale' } },
        { status: 409 },
      ),
    )
    const transport = new ReviewApiClient({
      buildIdentity: 'a'.repeat(64),
      csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
      fetch: staleResponse,
    })
    const policyCommand = vi.fn(async (path: string, body?: unknown): Promise<unknown> => {
      if (path === 'validate' && ++validationCalls === 1) throw new ApiError(422, 'invalid_policy')
      if (path === 'drafts' && ++draftSaves > 1) throw new AmbiguousMutationError()
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview') {
        activePolicyId = 'policy-preview-authority'
        return {
          active_policy_id: activePolicyId,
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [
            {
              library: 'Hostile <script> library',
              affected_categories: ['title_layout', 'tags'],
              cases: [],
              comparisons: [],
              cases_total: 0,
              cases_truncated: false,
              current_unapplied_count: 3,
              resolved_policy_id: 'resolved-policy',
            },
          ],
        }
      }
      if (path === 'activate') return transport.activatePolicy(body as PolicyActivationRequest)
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
        schema_version: 'metadata-policy-notebook-v2',
        policy_id: activePolicyId,
        profile: {
          name: 'Qualified default',
          options,
          destinations,
        },
        audiobook_qualification: inertAudiobookQualification,
        rich_qualification: [
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'subtitle',
            option: 'fill_empty',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'not_qualified',
            field: 'subtitle',
            option: 'corroborated_split',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'series',
            option: 'primary_narrative',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'series',
            option: 'source_order',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'series',
            option: 'all_qualified',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'genres',
            option: 'fill_empty',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'policy_only',
            field: 'tags',
            option: 'off',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'isbn_form',
            option: 'preserve_exact',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'isbn_form',
            option: 'prefer_isbn13',
          },
          {
            automatic_available: true,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'fill',
            disposition: 'passing_automatic',
            field: 'description_fill',
            option: 'safe_plain_text',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'not_qualified',
            field: 'description_fill',
            option: 'google_visible_text',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'insufficient_coverage',
            field: 'asin',
            option: 'preserve_exact',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'insufficient_coverage',
            field: 'asin',
            option: 'ebook_manifestation',
          },
          {
            automatic_available: false,
            candidate_sha256: 'a'.repeat(64),
            operation_scope: 'none',
            disposition: 'passing_human_only',
            field: 'explicit',
            option: 'unsupported',
          },
        ],
      })),
      policyCommand: <T,>(path: string, body?: unknown) => policyCommand(path, body) as Promise<T>,
    }
    const { queryClient } = renderRoute('/policy?section=publication', http)

    expect(await screen.findByRole('heading', { name: 'Library policy' })).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Publication' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Identity' })).toBeNull()
    expect(screen.queryByText('opaque-policy-identity')).toBeNull()
    expect(screen.queryByRole('textbox', { name: /Policy name/i })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Save draft' })).toBeNull()
    // #1760: the heading needs no intro line.
    expect(
      screen.queryByText('Choose how metadata is stored and when you want to review it.'),
    ).toBeNull()
    expect(
      screen.getByRole('button', {
        name: 'Identity',
      }),
    ).not.toHaveAccessibleDescription()
    expect(
      screen.getByRole('button', {
        name: 'Publication',
      }),
    ).not.toHaveAccessibleDescription()
    expect(
      screen.getByRole('button', {
        name: 'Curation',
      }),
    ).not.toHaveAccessibleDescription()
    expect(
      screen.getByRole('button', {
        name: 'Additional fields',
      }),
    ).not.toHaveAccessibleDescription()
    expect(screen.queryByText('Changed fields')).toBeNull()
    // #1765: the chapters carry no caption, in the sidebar or under the heading.
    for (const caption of [
      'How a work names itself and its contributors.',
      'How edition facts and memberships are represented.',
      'Fields that remain intentionally owner-directed.',
      'Fields with limited support that start off until you enable them.',
    ])
      expect(screen.queryByText(caption)).toBeNull()
    expect(screen.getByRole('button', { name: /^Additional fields/ })).toHaveTextContent(
      /^Additional fields$/u,
    )
    const isbn = screen.getByRole('region', { name: 'ISBN' })
    expect(within(isbn).getByRole('button', { name: 'Automatic' })).toBeDisabled()
    // Human review mode disables Automatic on every card, but ISBN's option is
    // offered, so the card does not say otherwise; the Mode disclosure says
    // the mode once (#1765 A1).
    expect(within(isbn).queryByText('Automatic not offered')).toBeNull()
    expect(isbn.querySelector('.cm-policy-control-heading small')).toBeNull()
    await user.click(within(isbn).getByRole('button', { name: 'Ignore' }))
    expect(screen.getByRole('button', { name: /^Publication/ })).toHaveAccessibleDescription(
      '1 changed field',
    )
    const publisher = screen.getByRole('region', { name: 'Publisher' })
    await user.click(within(publisher).getByRole('button', { name: 'Ignore' }))
    expect(screen.getByRole('button', { name: /^Publication/ })).toHaveAccessibleDescription(
      '2 changed fields',
    )
    await user.click(screen.getByRole('button', { name: /Curation/ }))
    const tags = screen.getByRole('region', { name: 'Tags' })
    expect(tags).toHaveTextContent(
      'Tags start Off and are never asked about while Off. The other options take them from sources.',
    )
    expect(within(tags).getByText('Automatic not offered')).toBeVisible()
    expect(within(tags).getByRole('button', { name: 'Ask me' })).toBeEnabled()
    expect(within(tags).getByRole('button', { name: 'Ignore' })).toBeEnabled()
    const asin = screen.getByRole('region', { name: 'ASIN' })
    expect(within(asin).getByText('Automatic not offered')).toBeVisible()
    expect(within(asin).getByRole('button', { name: 'Ask me' })).toBeEnabled()
    expect(within(asin).getByRole('button', { name: 'Ignore' })).toBeEnabled()
    const description = screen.getByRole('region', { name: 'Description' })
    // Field help is collapsed until asked for, and then names every
    // representation on its own line as Option: owner-readable consequence.
    const help = within(description).getByText('What this changes')
    expect(help.closest('details')).not.toHaveAttribute('open')
    await user.click(help)
    expect(help.closest('details')).toHaveAttribute('open')
    const helpLines = within(description).getAllByRole('listitem')
    expect(helpLines).toHaveLength(3)
    expect(helpLines[0]).toHaveTextContent(
      'Fill empty with plain text: Fills an empty Description or one that is only a placeholder, and keeps useful text. Makes no change when the source text is unsafe or incomplete, or the sources disagree about the work.',
    )
    expect(helpLines[1]).toHaveTextContent(
      'Google Books text: Fills an empty Description only. Makes no change without Google Books text, and never uses Hardcover instead.',
    )
    expect(helpLines[2]).toHaveTextContent(
      'Fill empty or replace a placeholder: For audiobooks, fills an empty Description or replaces a placeholder, such as a lone chapter number or "No synopsis". Other text is kept. For ebooks, fills or replaces it with source text. Makes no change when the text is unsafe or incomplete, or the sources disagree. The placeholder rule does not judge how well a description is written.',
    )
    await user.click(within(description).getByRole('combobox', { name: 'Description option' }))
    await user.click(screen.getByRole('option', { name: 'Google Books text' }))
    expect(
      await screen.findByText(
        'Description changed from Automatic to Ask me, because Automatic is not offered for this option.',
      ),
    ).toBeVisible()
    expect(within(description).getByRole('button', { name: 'Ask me' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(within(description).getByText(/never uses Hardcover instead/i)).toBeVisible()
    const changedGenres = screen.getByRole('region', { name: 'Genres' })
    await user.click(within(changedGenres).getByRole('button', { name: 'Ignore' }))
    expect(screen.getByRole('button', { name: /^Curation/ })).toHaveAccessibleDescription(
      '2 changed fields',
    )
    expect(screen.getByRole('button', { name: /^Publication/ })).toHaveAccessibleDescription(
      '2 changed fields',
    )
    await user.click(screen.getByRole('button', { name: /Publication/ }))
    const returnedPublisher = screen.getByRole('region', { name: 'Publisher' })
    await user.click(within(returnedPublisher).getByRole('button', { name: 'Ask me' }))
    expect(screen.getByRole('button', { name: /^Publication/ })).toHaveAccessibleDescription(
      '1 changed field',
    )
    const returnedIsbn = screen.getByRole('region', { name: 'ISBN' })
    await user.click(within(returnedIsbn).getByRole('button', { name: 'Ask me' }))
    expect(screen.getByRole('button', { name: /^Publication/ })).not.toHaveAccessibleDescription()
    await user.click(screen.getByRole('button', { name: /Curation/ }))
    await user.click(screen.getByRole('button', { name: /Additional fields/ }))
    // The chapter takes focus a frame later. Wait for it, so the presses below
    // start from a settled page.
    const unsupported = globalThis.document.getElementById('policy-unsupported')
    await waitFor(() => expect(unsupported).toHaveFocus())
    const explicit = screen.getByRole('region', { name: 'Explicit-content flag' })
    expect(explicit.querySelector('.cm-policy-control-heading small')).toHaveTextContent(
      /^Automatic not offered$/u,
    )
    expect(within(explicit).queryByText(/until you choose a setting/u)).toBeNull()
    expect(
      within(explicit).getByRole('combobox', { name: 'Explicit-content flag option' }),
    ).toBeEnabled()
    expect(within(explicit).getByRole('button', { name: 'Automatic' })).toBeDisabled()
    expect(screen.queryByRole('region', { name: 'Title and subtitle' })).toBeNull()
    expect(screen.getAllByText(/Draft has unreviewed changes/u).length).toBeGreaterThan(0)
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(
      await screen.findByText('The draft was not accepted. Check each field, then try again.'),
    ).toBeVisible()
    const failure = screen.getByRole('alert')
    // The alert renders before its focus effect runs; wait for focus rather than racing it.
    await waitFor(() => expect(failure).toHaveFocus())
    expect(failure.closest('.cm-finish-tray')).not.toBeNull()
    expect(screen.getAllByRole('alert')).toHaveLength(1)
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(
      await screen.findByText('Impact preview ready. The active policy is unchanged.'),
    ).toBeVisible()
    // No case was sampled, so neither changed rule was evaluated: each is
    // stated as not previewed rather than as unchanged.
    const outcomes = await screen.findByText('No undecided works to sample.')
    expect(outcomes).toBeVisible()
    // With no work listed, the library is one line naming its rules, and the
    // reason is said once.
    expect(
      [...document.querySelectorAll('#policy-preview-outcomes > div')].map(
        (line) => line.textContent,
      ),
    ).toEqual([
      'HOHostile <script> libraryTitle and subtitle, TagsNot previewed· No work from Hostile <script> library was in this sample.',
    ])
    expect(document.querySelector('#policy-preview-outcomes .policy-preview-library')).toBeNull()
    expect(screen.queryByText('No changes from the draft in this sample')).toBeNull()
    expect(screen.getByText('Impact preview ready')).toBeVisible()
    // #1765 A1: the panel title has no caption; the sample line says it.
    expect(screen.queryByText(/Undecided works only/u)).toBeNull()
    expect(document.querySelector('.cm-policy-preview > header small')).toBeNull()
    expect(screen.queryByLabelText(/sampled works? affected/u)).toBeNull()
    const stateCallsBeforeChange = vi.mocked(http.getPolicyState).mock.calls.length
    // Simulate A → B during preview, then B → A before activation. The
    // activation must stay bound to B, the server-issued preview authority.
    activePolicyId = 'opaque-policy-identity'
    await queryClient.invalidateQueries({ queryKey: ['policy', 'state'] })
    await waitFor(() =>
      expect(http.getPolicyState).toHaveBeenCalledTimes(stateCallsBeforeChange + 1),
    )
    const reviewActivation = screen.getByRole('button', { name: 'Review activation' })
    await user.click(reviewActivation)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByText('Activate this reviewed draft?')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Back to preview' }))
    expect(screen.getByRole('button', { name: 'Review activation' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))
    expect(
      await screen.findByText(
        'The active policy changed before activation. Check your changes against it, then validate again.',
      ),
    ).toBeVisible()
    expect(policyCommand).toHaveBeenCalledWith('activate', {
      policy_id: 'policy-draft',
      expected_active_policy_id: 'policy-preview-authority',
      expected_active_generation: 1,
    })
    expect(staleResponse).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: 'Review activation' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Activate policy' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(
      await screen.findByText(
        'No answer came back while saving the draft. Choose Validate and preview to try again.',
      ),
    ).toBeVisible()
    expect(policyCommand.mock.calls.map(([path]) => path)).toEqual([
      'validate',
      'validate',
      'drafts',
      'preview',
      'activate',
      'validate',
      'drafts',
    ])
  })

  it('reads an Ask me preview row as a proposal and the finish tray in plain words (#1286)', async () => {
    const user = userEvent.setup()
    const draft = {
      narrowed_for_target: false,
      outcome: 'projected',
      reason: null,
      target_state: 'missing',
      field: 'contributor_names',
      option: 'canonical',
      current_value: null,
      desired_value: 'Complete recording cast',
      qualified_value: 'Complete recording cast',
    }
    const policyCommand = vi.fn<(path: string, body: unknown) => Promise<unknown>>(async (path) => {
      if (path === 'drafts') return { policy_id: 'policy-reviewed' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-preview-authority',
          policy_id: 'policy-reviewed',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [
            {
              library: 'Fiction',
              affected_categories: ['contributor_names'],
              comparisons: [
                {
                  media_kind: 'audiobook',
                  fields: [
                    {
                      // Under Ask me nothing is written: the active policy
                      // would put this value to the owner.
                      active: { ...draft, desired_value: 'Proposed cast' },
                      draft,
                      active_destination: 'ask',
                      draft_destination: 'automatic',
                      changed: true,
                      destination: 'narrators',
                    },
                  ],
                },
              ],
              cases_total: 1,
              cases_truncated: false,
              current_unapplied_count: 1,
              resolved_policy_id: 'resolved-policy',
              cases: [
                {
                  fields: [draft],
                  proposal_set_id: 'proposal-1',
                  report_id: 'report-1',
                  resolved_policy_id: 'resolved-policy',
                  work_label: 'Recording book',
                },
              ],
            },
          ],
        }
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string, body: unknown) => policyCommand(path, body) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    // The row stands under its library and its own field, in the group that
    // says what happens under the draft: Automatic fills an empty field.
    const library = (await screen.findByRole('heading', { level: 3, name: 'Fiction' })).closest(
      'section',
    )
    if (!library) throw new Error('library not shown')
    expect(within(library).getByRole('heading', { level: 4, name: 'Narrators' })).toBeVisible()
    const group = within(library).getByRole('group')
    expect(group).toHaveAttribute('open')
    expect(within(group).getByText('Filled')).toBeVisible()
    expect(within(group).getByText('1 work')).toBeVisible()
    const row = within(group).getByRole('listitem')
    expect(within(row).getByText('Recording book').closest('strong')).not.toBeNull()
    expect(within(row).getByText('Audiobook')).toBeVisible()
    // Under Ask me nothing is written: the value is left to the owner.
    expect(rowValues(row)).toEqual({
      Current: ['Not set'],
      'Active policy': ['Proposed cast', 'Left to you'],
      Draft: ['Complete recording cast'],
    })
    expect(screen.queryByText(/\b(?:ask|automatic|ignore): /u)).toBeNull()
    expect(screen.queryByText(/not previewed here/u)).toBeNull()
    expect(
      screen.getByText(
        /^Validated · \d+ fields? affected in the sample · you changed Identity\. Activate to make it the active policy\. Reloading the page starts again from the active policy\.$/u,
      ),
    ).toBeVisible()
    expect(screen.queryByText(/snapshot saved automatically/u)).toBeNull()
  })

  it('excludes unchanged outcomes from the primary policy impact list', async () => {
    const user = userEvent.setup()
    const unchanged = Array.from({ length: 6 }, (_, index) => ({
      current_value: `Retained ${String(index)}`,
      desired_value: `Retained ${String(index)}`,
      field: `unchanged_${String(index)}`,
      narrowed_for_target: false,
      option: 'preserve',
      outcome: 'projected',
      qualified_value: `Retained ${String(index)}`,
      reason: null,
      target_state: 'available',
    }))
    const caseFields0 = [
      ...unchanged,
      {
        narrowed_for_target: false,
        outcome: 'projected',
        reason: null,
        target_state: 'available',
        field: 'contributor_names',
        option: 'canonical',
        current_value: 'Previous narrator',
        desired_value: 'Complete recording cast',
        qualified_value: 'Complete recording cast',
      },
    ]
    const policyCommand = vi.fn<(path: string, body: unknown) => Promise<unknown>>(async (path) => {
      if (path === 'drafts') return { policy_id: 'policy-reviewed' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-preview-authority',
          policy_id: 'policy-reviewed',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [
            {
              library: 'Fiction',
              affected_categories: ['contributor_names'],
              comparisons: [
                { media_kind: 'audiobook', fields: comparisons(caseFields0) },
                { media_kind: 'audiobook', fields: comparisons(unchanged.slice(0, 1)) },
                { media_kind: 'ebook', fields: comparisons(unchanged.slice(0, 1)) },
              ],
              cases_total: 3,
              cases_truncated: false,
              current_unapplied_count: 3,
              resolved_policy_id: 'resolved-policy',
              cases: [
                {
                  fields: caseFields0,
                  proposal_set_id: 'proposal-1',
                  report_id: 'report-1',
                  resolved_policy_id: 'resolved-policy',
                  work_label: 'Recording book',
                },
                ...['Unchanged recording', 'Unchanged ebook'].map((work_label, index) => ({
                  fields: unchanged.slice(0, 1),
                  proposal_set_id: `unchanged-proposal-${String(index)}`,
                  report_id: `unchanged-report-${String(index)}`,
                  resolved_policy_id: 'resolved-policy',
                  work_label,
                })),
              ],
            },
          ],
        }
      if (path === 'activate') throw new ApiError(409, 'policy_transition_is_processing')
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string, body: unknown) => policyCommand(path, body) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await screen.findByText('Impact preview ready. The active policy is unchanged.')
    expect(groupedRows()).toEqual(['Recording book: Changed'])
    expect(screen.getByText('Same under both policies (8)')).toBeVisible()
    expect(
      screen.getByText('Ebooks: 1 sampled work · Audiobooks: 2 sampled works · 1 field affected'),
    ).toBeVisible()
    await user.click(screen.getByText('Same under both policies (8)'))
    expect(
      screen.queryByText(/Complete recording cast/, { selector: '.cm-policy-projected-context p' }),
    ).toBeNull()
    // Each row names its work, media and field once, without repeating the
    // summary's "No policy change" (#1765).
    expect(
      screen.getAllByText(/^· (Ebook|Audiobook) · .+:/u, {
        selector: '.cm-policy-projected-context p',
      }),
    ).toHaveLength(8)
    expect(
      screen.queryByText(/No policy change/, { selector: '.cm-policy-projected-context p' }),
    ).toBeNull()
    // Only changed rows are listed, so with the unchanged outcomes open the
    // one changed row is still the only one, and nothing says "No policy
    // change" (#1765).
    expect(groupedRows()).toEqual(['Recording book: Changed'])
    expect(screen.queryByText(/No policy change/u)).toBeNull()
    const changedRow = () => {
      const row = document.querySelector('#policy-preview-outcomes .write-plan-row')
      if (!row) throw new Error('changed row not shown')
      return rowValues(row)
    }
    // The same facts as before: the current value, and each policy's result.
    expect(changedRow()).toEqual({
      Current: ['Previous narrator'],
      'Active policy': ['No change'],
      Draft: ['Complete recording cast'],
    })
    await user.click(screen.getByRole('button', { name: 'Review activation' }))
    expect(changedRow().Draft).toEqual(['Complete recording cast'])
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))
    await waitFor(() =>
      expect(policyCommand).toHaveBeenCalledWith('activate', {
        policy_id: 'policy-reviewed',
        expected_active_policy_id: 'policy-preview-authority',
        expected_active_generation: 1,
      }),
    )
    expect(policyCommand.mock.calls.filter(([path]) => path === 'activate')).toHaveLength(1)
    expect(policyCommand.mock.calls.filter(([path]) => path === 'preview')).toHaveLength(1)
  })

  it('identifies each affected work beside its exact policy outcome', async () => {
    const user = userEvent.setup()
    const field = (current_value: string, desired_value: string, name = 'title_layout') => ({
      current_value,
      desired_value,
      field: name,
      narrowed_for_target: false,
      option: 'title_only',
      outcome: 'projected',
      qualified_value: desired_value,
      reason: null,
      target_state: 'available',
    })
    const caseFields0 = [
      field('Old one', 'New one'),
      ...Array.from({ length: 7 }, (_, index) =>
        field(`Old extra ${String(index)}`, `New extra ${String(index)}`, `extra_${String(index)}`),
      ),
    ]
    const caseFields1 = [
      field('Old two', 'New two'),
      ...Array.from({ length: 7 }, (_, index) =>
        field(
          `Second old extra ${String(index)}`,
          `Second new extra ${String(index)}`,
          `second_extra_${String(index)}`,
        ),
      ),
    ]
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-active',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          rich_qualification: [],
          libraries: [
            {
              library: 'Fiction',
              affected_categories: ['title_layout'],
              comparisons: [
                { media_kind: 'audiobook', fields: comparisons(caseFields0) },
                { media_kind: 'audiobook', fields: comparisons(caseFields1) },
              ],
              cases_total: 2,
              cases_truncated: true,
              current_unapplied_count: 7,
              resolved_policy_id: 'resolved-policy',
              cases: [
                {
                  fields: caseFields0,
                  proposal_set_id: 'proposal-1',
                  report_id: 'report-1',
                  resolved_policy_id: 'resolved-policy',
                  work_label: 'First book',
                },
                {
                  fields: caseFields1,
                  proposal_set_id: 'proposal-2',
                  report_id: 'report-2',
                  resolved_policy_id: 'resolved-policy',
                  work_label: 'Second book',
                },
              ],
            },
          ],
        }
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)

    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))

    expect((await screen.findAllByText('First book'))[0]).toBeVisible()
    expect(screen.getAllByText('Second book')[0]).toBeVisible()
    // Every changed row is listed under its field; a group folds, so no row
    // is cut off after the sixth.
    expect(groupedRows()).toHaveLength(16)
    const titles = screen.getByRole('heading', { level: 4, name: 'Title' }).closest('div')
    if (!titles) throw new Error('title rows not shown')
    expect(within(titles).getByText('Changed')).toBeVisible()
    expect(within(titles).getByText('2 works')).toBeVisible()
    expect(within(titles).getAllByText('Audiobook')).toHaveLength(2)
    expect([...titles.querySelectorAll('.write-plan-row')].map((row) => rowValues(row))).toEqual([
      { Current: ['Old one'], 'Active policy': ['No change'], Draft: ['New one'] },
      { Current: ['Old two'], 'Active policy': ['No change'], Draft: ['New two'] },
    ])
    expect(screen.getByText('2 sampled works affected')).toBeVisible()
    expect(screen.getByText(/ · 16 fields affected in the sample · /u)).toBeVisible()
    // No design-document term reaches the owner on Policy (#1286 X5), and
    // the rows quote none of the server's own codes.
    expect(document.querySelector('#policy-preview-outcomes code')).toBeNull()
    expect(document.body.textContent).not.toMatch(
      /qualified|admitted|projected|bounded|manifestation|abstain/iu,
    )
    expect(screen.getByLabelText('2 sampled works affected')).toHaveTextContent('2')
  })

  it('tracks the protected whole-draft cadence and invalidates preview after an edit', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-active',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [
            {
              library: 'Empty library',
              affected_categories: [],
              cases: [],
              comparisons: [],
              cases_total: 0,
              cases_truncated: false,
              current_unapplied_count: 0,
              resolved_policy_id: 'resolved-policy',
            },
          ],
        }
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)

    const cadence = await screen.findByRole('list', { name: 'Policy activation steps' })
    const step = (name: string) => within(cadence).getByText(name).closest('li')
    expect(step('Validate')).toHaveAttribute('aria-current', 'step')
    expect(step('Validate')).not.toHaveClass('done')
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    const representation = within(title).getByRole('combobox', {
      name: 'Title and subtitle option',
    })
    await user.click(representation)
    await user.click(await screen.findByRole('option', { name: 'Separate title and subtitle' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(
      await screen.findByText('Impact preview ready. The active policy is unchanged.'),
    ).toBeVisible()
    expect(screen.getByText('No undecided works to sample.')).toBeVisible()
    expect(document.getElementById('policy-preview-outcomes')).toBeEmptyDOMElement()
    expect(step('Validate')).toHaveClass('done')
    expect(step('Preview')).toHaveAttribute('aria-current', 'step')
    await user.click(screen.getByRole('button', { name: 'Review activation' }))
    expect(step('Preview')).toHaveClass('done')
    expect(step('Activate')).toHaveAttribute('aria-current', 'step')
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    expect(step('Validate')).toHaveAttribute('aria-current', 'step')
    expect(step('Validate')).not.toHaveClass('done')
    expect(screen.queryByText('Validated and saved')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Review activation' })).toBeNull()
  })

  it('keeps every completed Policy cadence marker after successful activation', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-active',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [],
        }
      if (path === 'activate')
        return {
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-activation-v2',
          transition: null,
        }
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)

    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(
      await screen.findByText('Impact preview ready. The active policy is unchanged.'),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))

    expect(await screen.findByText('Policy activated.')).toBeVisible()
    const cadence = screen.getByRole('list', { name: 'Policy activation steps' })
    for (const name of ['Validate', 'Preview', 'Activate']) {
      expect(within(cadence).getByText(name).closest('li')).toHaveClass('done')
    }
    // One success message, and it holds the focus the Activate button gave up.
    const message = screen.getByText('Policy activated').parentElement
    await waitFor(() => expect(message).toHaveFocus())
    expect(message).toHaveAttribute('tabindex', '-1')
    expect(message).toHaveTextContent(/^Policy activatedNo undecided works needed checking\.$/u)
    expect(
      screen.getAllByText(/Policy activated|is now active|Active policy updated/u),
    ).toHaveLength(2)
    expect(policyCommand.mock.calls.map(([path]) => path)).toEqual([
      'validate',
      'drafts',
      'preview',
      'activate',
    ])
  })

  const previewField = (field: string, current: string, desired = current) => ({
    current_value: current,
    desired_value: desired,
    field,
    narrowed_for_target: false,
    option: 'fill_empty',
    outcome: 'projected',
    qualified_value: desired,
    reason: null,
    target_state: 'available',
  })
  const previewCase = (index: number, fields: ReturnType<typeof previewField>[]) => ({
    fields,
    proposal_set_id: `proposal-${String(index)}`,
    report_id: `report-${String(index)}`,
    resolved_policy_id: 'resolved-policy',
    work_label: `Work ${String(index)}`,
  })
  const tagChange = previewField('tags', 'Old tag', 'New tag')
  const isbnSame = previewField('isbn_form', '9780000000002')
  const outcomeRows = () => [
    ...groupedRows(),
    ...[...document.querySelectorAll('#policy-preview-outcomes > div')].map((row) =>
      [row.querySelector('strong'), row.querySelector('.cm-policy-impact > b')]
        .map((node) => node?.textContent)
        .join(': '),
    ),
  ]

  it.each([
    {
      name: 'a previewed rule only',
      affected: ['tags'],
      cases: [previewCase(1, [tagChange])],
      rows: ['Work 1: Changed'],
      title: '1 sampled work affected',
      media: 'Ebooks: 1 sampled work · 1 field affected',
    },
    {
      name: 'an unpreviewed rule only',
      affected: ['language_rendering'],
      cases: [previewCase(1, [previewField('tags', 'Kept')])],
      rows: ['Fiction: Not previewed'],
      lineReasons: ['· This rule takes effect on the next preparation.'],
      title: 'Impact preview ready',
      media: 'Ebooks: 1 sampled work',
    },
    {
      name: 'an unpreviewed rule beside an evaluated unchanged one',
      affected: ['language_rendering', 'isbn_form'],
      cases: [previewCase(1, [isbnSame])],
      // One row style: both are lines, in the library's order.
      rows: ['Fiction: No changes from the draft in this sample', 'Fiction: Not previewed'],
      lineReasons: ['· This rule takes effect on the next preparation.'],
      title: 'Impact preview ready',
      media: 'Ebooks: 1 sampled work',
    },
    {
      name: 'mixed previewed and unpreviewed rules across seven works',
      affected: ['language_rendering', 'tags', 'isbn_form'],
      cases: Array.from({ length: 7 }, (_, index) => previewCase(index + 1, [tagChange, isbnSame])),
      rows: [
        // Groups fold, so every changed row is listed, not the first six.
        ...Array.from({ length: 7 }, (_, index) => `Work ${String(index + 1)}: Changed`),
        'Language: Not previewed',
      ],
      unreached: [['Fiction', 'Language', 'This rule takes effect on the next preparation.']],
      title: '7 sampled works affected',
      media: 'Ebooks: 7 sampled works · 7 fields affected',
    },
    {
      name: 'a rule previewed in one library and not in another',
      affected: ['tags'],
      cases: [previewCase(1, [tagChange])],
      unsampled: 'Nonfiction',
      rows: ['Work 1: Changed', 'Nonfiction: Not previewed'],
      unreached: [['Nonfiction', null, 'Tags. No work from Nonfiction was in this sample.']],
      title: '1 sampled work affected',
      media: 'Ebooks: 1 sampled work · 1 field affected',
    },
    {
      // Libraries keep the preview's order, not the order rows come in.
      name: 'a rule not previewed in a library listed before a changed one',
      affected: ['tags'],
      cases: [previewCase(1, [tagChange])],
      unsampled: 'Comics',
      rows: ['Comics: Not previewed', 'Work 1: Changed'],
      unreached: [['Comics', null, 'Tags. No work from Comics was in this sample.']],
      title: '1 sampled work affected',
      media: 'Ebooks: 1 sampled work · 1 field affected',
    },
    {
      name: 'a rule not previewed beside a library the draft leaves alone',
      affected: ['isbn_form'],
      cases: [previewCase(1, [isbnSame])],
      unsampled: 'Comics',
      rows: ['Comics: Not previewed', 'Fiction: No changes from the draft in this sample'],
      lineReasons: ['· No work from Comics was in this sample.'],
      title: 'Impact preview ready',
      media: 'Ebooks: 1 sampled work',
    },
    {
      name: 'a library override pinning every edited field',
      affected: [],
      cases: [previewCase(1, [isbnSame])],
      rows: [],
      title: 'Impact preview ready',
      media: 'Ebooks: 1 sampled work',
    },
    {
      name: 'no sampled work',
      affected: ['tags'],
      cases: [],
      rows: ['Fiction: Not previewed'],
      lineReasons: ['· No work from Fiction was in this sample.'],
      title: 'Impact preview ready',
      media: null,
    },
    {
      name: 'no sampled work in a truncated sample',
      affected: ['tags'],
      cases: [],
      truncated: true,
      sample: 'No undecided works to sample · Additional works were not previewed',
      rows: ['Fiction: Not previewed'],
      lineReasons: ['· No work from Fiction was in this sample.'],
      title: 'Impact preview ready',
      media: null,
    },
  ])('never reports $name as unchanged when it was not previewed', async (example) => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'preview')
        return {
          active_policy_id: 'policy-active',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          // The server lists libraries by name.
          libraries: [
            {
              library: 'Fiction',
              affected_categories: example.affected,
              cases: example.cases,
              comparisons: example.cases.map((item) => ({
                media_kind: 'ebook',
                fields: comparisons(item.fields),
              })),
              cases_total: example.cases.length,
              cases_truncated: example.truncated ?? false,
              current_unapplied_count: example.cases.length,
              resolved_policy_id: 'resolved-policy',
            },
            ...(example.unsampled
              ? [
                  {
                    library: example.unsampled,
                    affected_categories: ['tags'],
                    cases: [],
                    comparisons: [],
                    cases_total: 0,
                    cases_truncated: false,
                    current_unapplied_count: 0,
                    resolved_policy_id: 'resolved-policy',
                  },
                ]
              : []),
          ].sort((a, b) => a.library.localeCompare(b.library)),
        }
      return { policy_id: 'policy-draft' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    renderRoute('/policy?section=curation', http)
    const tags = await screen.findByRole('region', { name: 'Tags' })
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await screen.findByText('Impact preview ready. The active policy is unchanged.')

    expect(outcomeRows()).toEqual(example.rows)
    // A rule no sampled work reached is in the Not previewed group: under its
    // field in a sampled library, and in a library with nothing sampled as one
    // row with no field that names the settings and says why once.
    const unreached = [...document.querySelectorAll('.write-plan-row')].filter(
      (row) => !row.querySelector('strong'),
    )
    expect(
      unreached.map((row) => [
        row.closest('.policy-preview-library')?.querySelector('h3')?.textContent,
        row.closest('.write-plan-field')?.querySelector('h4')?.textContent ?? null,
        row.textContent,
      ]),
    ).toEqual(example.unreached ?? [])
    for (const row of unreached) {
      const summary = row.closest('details')?.querySelector('summary')
      expect(summary).toHaveTextContent(/^Not previewed$/u)
      // With no count, the count's place is still there: it carries Show or Hide.
      expect(summary?.querySelector(':scope > .write-plan-count')).toHaveTextContent(/^$/u)
    }
    // With no work listed, a rule that was not previewed is a line like its
    // neighbours, giving the reason once.
    expect(
      [...document.querySelectorAll('#policy-preview-outcomes > div')]
        .filter(
          (line) => line.querySelector('.cm-policy-impact > b')?.textContent === 'Not previewed',
        )
        .map((line) => line.querySelector('.cm-policy-impact > small')?.textContent),
    ).toEqual(example.lineReasons ?? [])
    const unchangedEverywhere = screen.queryByText("No library's fields change under this draft.")
    if (example.affected.length) expect(unchangedEverywhere).toBeNull()
    else expect(unchangedEverywhere).toBeVisible()
    expect(screen.getByText(example.title)).toBeVisible()
    const material = screen.queryByText(/\d+ fields? affected in the sample/u)
    if (example.rows.some((row) => row.endsWith('Changed')))
      expect(material).toHaveTextContent(
        ` · ${String(example.cases.length)} ${example.cases.length === 1 ? 'field' : 'fields'} affected in the sample · `,
      )
    else expect(material).toBeNull()
    const preview = document.querySelector<HTMLElement>('.cm-policy-preview')
    if (!preview) throw new Error('preview not shown')
    if (example.media) expect(within(preview).getByText(example.media)).toBeVisible()
    else expect(within(preview).queryByText(/^(Ebooks|Audiobooks):/u)).toBeNull()
    expect(screen.queryByText('No changed fields')).toBeNull()
    if (example.sample) expect(within(preview).getByText(example.sample)).toBeVisible()
  })

  // One compared field as the preview answers it: both sides, the settings,
  // and the library field the row is about. A side carries the server's
  // sentence for its reason (#1819).
  const compared = (
    destination: string,
    field: string,
    current: unknown,
    active: readonly [string, unknown, (string | null)?],
    draft: readonly [string, unknown, (string | null)?],
    settings: readonly [string, string] = ['automatic', 'automatic'],
  ) => {
    const side = ([outcome, desired, reason]: readonly [string, unknown, (string | null)?]) => ({
      ...previewField(field, ''),
      current_value: current,
      desired_value: desired,
      qualified_value: null,
      outcome,
      reason: reason ?? null,
      refusal: reason === 'automatic_unqualified' ? NOT_OFFERED : null,
    })
    return {
      active: side(active),
      draft: side(draft),
      active_destination: settings[0],
      draft_destination: settings[1],
      changed: active[0] !== draft[0] || active[1] !== draft[1],
      destination,
    }
  }
  const previewOf = (
    cases: readonly { work: string; media: string; fields: ReturnType<typeof compared>[] }[],
  ) => ({
    active_policy_id: 'policy-active',
    policy_id: 'policy-draft',
    schema_version: 'metadata-policy-preview-v1',
    active_generation: 1,
    libraries: [
      {
        library: 'Fiction',
        affected_categories: [
          ...new Set(cases.flatMap((item) => item.fields.map((f) => f.draft.field))),
        ],
        cases: cases.map((item, index) => ({ ...previewCase(index, []), work_label: item.work })),
        comparisons: cases.map((item) => ({ media_kind: item.media, fields: item.fields })),
        cases_total: cases.length,
        cases_truncated: false,
        current_unapplied_count: cases.length,
        resolved_policy_id: 'resolved-policy',
      },
    ],
  })
  const showPreview = async (preview: ReturnType<typeof previewOf>) => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) =>
        Promise.resolve(path === 'preview' ? preview : { policy_id: 'policy-draft' }) as Promise<T>,
    }
    renderRoute('/policy?section=curation', http)
    const tags = await screen.findByRole('region', { name: 'Tags' })
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await screen.findByText('Impact preview ready. The active policy is unchanged.')
    return user
  }
  const fieldRows = (name: string) => {
    const field = screen.getByRole('heading', { level: 4, name }).closest('div')
    if (!field) throw new Error(`${name} not shown`)
    return field
  }
  const previewGroups = () => [
    ...document.querySelectorAll<HTMLElement>('#policy-preview-outcomes details'),
  ]
  const NOT_OFFERED = 'Automatic is not offered for this kind of change, so it is left to you.'

  it('groups each field of each affected work by what happens under the draft (#1524)', async () => {
    const user = await showPreview(
      previewOf([
        {
          work: 'The Glass Orchard',
          media: 'audiobook',
          fields: [
            // Left to you: Automatic was asked for and is not offered.
            compared(
              'narrators',
              'contributor_names',
              null,
              ['projected', ['Ivo North']],
              ['suggested', ['Ivo North'], 'automatic_unqualified'],
            ),
            // Changed: Automatic replaces the current value.
            compared(
              'genres',
              'genres',
              ['Mystery'],
              ['no_op', null],
              ['projected', ['Mystery', 'Historical']],
            ),
            // No change: the draft leaves the field alone where the active policy fills.
            compared(
              'language',
              'language_rendering',
              null,
              ['projected', 'English'],
              ['no_op', null, 'policy_ignored'],
              ['automatic', 'ignore'],
            ),
          ],
        },
        {
          work: 'A Field Guide to Borrowed Weather',
          media: 'audiobook',
          fields: [
            // Filled: Automatic writes a value where none is set.
            compared(
              'publishedDate',
              'date_precision',
              null,
              ['suggested', '2019-03-12', 'automatic_unqualified'],
              ['projected', '2019-03-12'],
            ),
            // The draft changes nothing for this work's narrators or language.
            compared(
              'narrators',
              'contributor_names',
              ['Ada Vale'],
              ['no_op', null],
              ['no_op', null],
            ),
            compared(
              'language',
              'language_rendering',
              'English',
              ['no_op', null],
              ['no_op', null, 'policy_ignored'],
              ['automatic', 'ignore'],
            ),
          ],
        },
        {
          work: 'Paper Moons over Larkspur Station',
          media: 'ebook',
          fields: [
            compared(
              'cover',
              'cover_order',
              null,
              ['suggested', 'Suggests a confirmed cover'],
              ['projected', 'Fills the empty cover'],
              ['ask', 'automatic'],
            ),
          ],
        },
        {
          work: 'Automatic-only edition',
          media: 'ebook',
          fields: [
            compared(
              'cover',
              'cover_order',
              'Has a cover',
              ['not_previewed', null, 'cover_not_compared'],
              ['not_previewed', null, 'cover_not_compared'],
              ['ask', 'automatic'],
            ),
          ],
        },
      ]),
    )

    // The panel's title is a heading above the libraries' own (h3).
    expect(screen.getByRole('heading', { level: 2, name: 'Impact preview' })).toBeVisible()
    // Only what the draft changes is listed, each under its own field, in the
    // order the works were sampled; a count sits above that many rows.
    expect(
      [...document.querySelectorAll('#policy-preview-outcomes h4')].map((node) => node.textContent),
    ).toEqual(['Narrators', 'Genres', 'Language', 'Publication date', 'Cover'])
    expect(groupedRows()).toEqual([
      'The Glass Orchard: Left to you',
      'The Glass Orchard: Changed',
      'The Glass Orchard: No change',
      'A Field Guide to Borrowed Weather: Filled',
      'Paper Moons over Larkspur Station: Filled',
      'Automatic-only edition: Not previewed',
    ])
    for (const group of previewGroups()) {
      expect(group).toHaveAttribute('open')
      expect(within(group).getByText('1 work')).toBeVisible()
      expect(within(group).getAllByRole('listitem')).toHaveLength(1)
    }
    const values = (name: string) => {
      const row = fieldRows(name).querySelector('.write-plan-row')
      if (!row) throw new Error(`${name} has no row`)
      return rowValues(row)
    }
    // The sentence that says "left to you" sits under the value it leaves.
    expect(values('Narrators')).toEqual({
      Current: ['Not set'],
      'Active policy': ['Ivo North'],
      Draft: ['Ivo North', NOT_OFFERED],
    })
    expect(values('Genres')).toEqual({
      Current: ['Mystery'],
      'Active policy': ['No change'],
      Draft: ['Mystery · Historical'],
    })
    expect(values('Language')).toEqual({
      Current: ['Not set'],
      'Active policy': ['English'],
      Draft: ['No change', 'Set to Ignore.'],
    })
    expect(values('Publication date')).toEqual({
      Current: ['Not set'],
      'Active policy': ['2019-03-12', NOT_OFFERED],
      Draft: ['2019-03-12'],
    })
    // A cover is words, with no rule sentence repeated on every fill.
    const cover = fieldRows('Cover')
    expect(values('Cover')).toEqual({
      Current: ['Not set'],
      'Active policy': ['Suggests a confirmed cover'],
      Draft: ['Fills the empty cover'],
    })
    expect(cover.querySelector('details')?.querySelector('.write-plan-why')).toBeNull()
    // A cover that could not be compared stands in the fifth group, after the
    // others: its work and the reason alone, with no values.
    const [, unpreviewed] = cover.querySelectorAll('details')
    expect(unpreviewed?.querySelector('summary')).toHaveTextContent(/^Not previewed1 work$/u)
    expect(unpreviewed?.querySelector('.write-plan-row')).toHaveTextContent(
      /^Automatic-only edition EbookNo scan has compared this work's covers yet\.$/u,
    )
    expect(unpreviewed?.querySelector('dl')).toBeNull()
    // The sampled work the draft does not change stands under no group; its
    // unchanged fields are in the disclosure beneath, in one line each.
    expect(screen.getByLabelText('3 sampled works affected')).toHaveTextContent('3')
    await user.click(screen.getByText('Same under both policies (2)'))
    expect(
      [...document.querySelectorAll('.cm-policy-projected-context p')].map(
        (node) => node.textContent,
      ),
    ).toEqual([
      'A Field Guide to Borrowed Weather · Audiobook · Narrators: No change',
      'A Field Guide to Borrowed Weather · Audiobook · Language: No change. Set to Ignore.',
    ])
    // A group folds and opens again from its own line.
    const [first] = previewGroups()
    if (!first) throw new Error('no group shown')
    await user.click(within(first).getByText('Left to you'))
    expect(first).not.toHaveAttribute('open')
    await user.click(within(first).getByText('Left to you'))
    expect(first).toHaveAttribute('open')
    expect(screen.queryByText(/not previewed here/u)).toBeNull()
  })

  it.each([
    ['cover_not_compared', "No scan has compared this work's covers yet."],
    ['provider_fetching', 'Sources are still being fetched.'],
    ['cover_compared_next_scan', 'The next scan compares the covers again.'],
  ])('says why a cover is not previewed: %s (#1524)', async (reason, sentence) => {
    await showPreview(
      previewOf([
        {
          work: 'Automatic-only edition',
          media: 'ebook',
          fields: [
            compared(
              'cover',
              'cover_order',
              null,
              ['not_previewed', null, reason],
              ['not_previewed', null, reason],
            ),
          ],
        },
      ]),
    )

    expect(document.querySelector('.write-plan-row .write-plan-why')).toHaveTextContent(
      new RegExp(`^${sentence.replace('.', '\\.')}$`, 'u'),
    )
    expect(groupedRows()).toEqual(['Automatic-only edition: Not previewed'])
    expect(screen.queryByLabelText(/sampled works? affected/u)).toBeNull()
  })

  it('starts every group folded when the draft changes more than 25 rows (#1524)', async () => {
    await showPreview(
      previewOf(
        Array.from({ length: 13 }, (_, index) => ({
          work: `Work ${String(index)}`,
          media: 'ebook',
          fields: [
            compared('genres', 'genres', ['Mystery'], ['no_op', null], ['projected', ['Epic']]),
            compared('tags', 'tags', null, ['no_op', null], ['projected', ['Epic']]),
          ],
        })),
      ),
    )

    const groups = previewGroups()
    expect(groups.map((group) => group.querySelector('summary')?.textContent)).toEqual([
      'Changed13 works',
      'Filled13 works',
    ])
    for (const group of groups) expect(group).not.toHaveAttribute('open')
    expect(groupedRows()).toHaveLength(26)
  })

  it('names an edited policy as custom and the matching draft by the active name', async () => {
    const user = userEvent.setup()
    let active = 'Built-in policy'
    let activated = false
    let acknowledged = false
    const policyCommand = vi.fn<(path: string, body?: unknown) => Promise<unknown>>(
      async (path) => {
        if (path === 'preview')
          return {
            active_policy_id: 'policy-active',
            policy_id: 'policy-draft',
            schema_version: 'metadata-policy-preview-v1',
            active_generation: 1,
            libraries: [],
          }
        if (path === 'activate') {
          active = 'Custom policy'
          activated = true
          return {
            policy_id: 'policy-draft',
            schema_version: 'metadata-policy-activation-v2',
            transition: transition({ origin: 'activation', generation: 2, transition_id: 'mine' }),
          }
        }
        if (path === 'transitions/mine/acknowledge') {
          acknowledged = true
          return transition({
            origin: 'activation',
            generation: 2,
            transition_id: 'mine',
            acknowledged,
          })
        }
        return { policy_id: 'policy-draft' }
      },
    )
    const base = createHttp()
    const http: ReviewHttp = {
      ...base,
      getPolicyState: vi.fn(async () => ({
        ...(await base.getPolicyState()),
        profile: {
          name: active,
          options: {},
          destinations: activated ? { tags: 'ignore' } : {},
        },
      })),
      getPolicyTransition: vi.fn(
        async () =>
          (activated
            ? transition({
                origin: 'activation',
                generation: 2,
                transition_id: 'mine',
                acknowledged,
              })
            : transition()) as never,
      ),
      policyCommand: <T,>(path: string, body?: unknown) => policyCommand(path, body) as Promise<T>,
    }
    renderRoute('/policy?section=curation', http)
    const tags = await screen.findByRole('region', { name: 'Tags' })
    expect(screen.getByText('Built-in policy', { selector: '.cm-policy-sidebar strong' }))
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(within(tags).getByRole('button', { name: 'Ask me' }))
    expect(screen.getByText('Draft matches the active policy')).toBeVisible()
    await user.click(within(tags).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))

    for (const path of ['validate', 'drafts', 'preview'])
      expect(policyCommand).toHaveBeenCalledWith(
        path,
        expect.objectContaining({ name: 'Custom policy' }),
      )
    expect(
      await screen.findByText('Custom policy', { selector: '.cm-policy-sidebar strong' }),
    ).toBeVisible()
    // While the cutover is shown it alone states reconciliation: the finish
    // message keeps only its title, and the zero total reads with no 0 of 0.
    expect(await screen.findByRole('heading', { name: 'Activation complete' })).toBeVisible()
    expect(document.querySelector('.cm-policy-finish-message')).toHaveTextContent(
      /^Policy activated$/u,
    )
    expect(screen.getByText('No undecided works needed checking.')).toBeVisible()
    expect(screen.queryByText(/0 of 0/u)).toBeNull()
    // Dismissing the read transition removes the cutover without bringing the
    // tray's own reconciliation sentence back, and the status stays truthful.
    await user.click(screen.getByRole('button', { name: 'Dismiss update' }))
    await waitFor(() =>
      expect(screen.queryByRole('heading', { name: 'Activation complete' })).toBeNull(),
    )
    expect(document.querySelector('.cm-policy-finish-message')).toHaveTextContent(
      /^Policy activated$/u,
    )
    // Focus goes to the success message, not to the body the button left.
    expect(document.querySelector('.cm-policy-finish-message')).toHaveFocus()
    expect(document.querySelector('.policy-status')).toHaveTextContent(/^Updated\.$/u)
    expect(screen.queryByText(/needed checking|checked against/u)).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Continue editing' }))
    expect(screen.getByText('Draft matches the active policy')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeDisabled()
  })

  it.each([
    ['a settings display name', view(), 'Ebooks & Audiobooks: Collected Editions'],
    [
      'the slug when the display name is unset',
      {
        ...view(),
        document: {
          ...view().document,
          libraries: view().document.libraries.map((library) => ({
            ...library,
            display_name: null,
          })),
        },
      },
      'a-very_long-library-name',
    ],
    ['the slug when Settings is unavailable', undefined, 'a-very_long-library-name'],
  ])('names preview libraries by %s', async (_name, settings, shown) => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> =>
      path === 'preview'
        ? {
            active_policy_id: 'policy-active',
            policy_id: 'policy-draft',
            schema_version: 'metadata-policy-preview-v1',
            active_generation: 1,
            libraries: [
              {
                library: 'a-very_long-library-name',
                affected_categories: ['language_rendering', 'tags'],
                cases: [previewCase(1, [tagChange])],
                comparisons: [{ media_kind: 'ebook', fields: comparisons([tagChange]) }],
                cases_total: 1,
                cases_truncated: false,
                current_unapplied_count: 1,
                resolved_policy_id: 'resolved-policy',
              },
            ],
          }
        : { policy_id: 'policy-draft' },
    )
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    if (settings) http.getSettings = vi.fn(async () => settings)
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    // No libraries need naming in the summary; the preview starts that read.
    expect(http.getSettings).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await screen.findByText('Impact preview ready. The active policy is unchanged.')
    await waitFor(() => expect(http.getSettings).toHaveBeenCalled())

    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 3, name: shown })).toBeVisible(),
    )
    expect(screen.getByRole('heading', { level: 4, name: 'Tags' })).toBeVisible()
    // The rule no sampled work reached stands under the same library heading.
    expect(groupedRows()).toEqual(['Work 1: Changed', 'Language: Not previewed'])
    expect(document.querySelectorAll('.policy-preview-library')).toHaveLength(1)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  const noAnswer =
    'No answer came back. Check whether the policy was activated before activating it again.'
  const notActivated = 'The policy was not activated. Try again.'

  it.each([
    // An answer the client could not decode (#1692, #1729).
    [
      'an undecodable success payload',
      new UncertainMutationError({
        operation: 'POST /api/v1/metadata-policy/activate',
        responseStatus: 200,
        at: '/transition',
        reason: 'required',
      }),
      noAnswer,
      notActivated,
    ],
    ['gateway timeout', new ApiError(504, 'gateway_timeout'), noAnswer, notActivated],
    ['post-response build mismatch', new BuildMismatchError(), noAnswer, notActivated],
    // The policy is gone, so nothing was changed (#2579).
    [
      'a policy that does not exist',
      new ApiError(404, 'policy_draft_is_not_found'),
      notActivated,
      noAnswer,
    ],
  ])(
    'says what a failed activation left, after %s',
    async (_name, activationError, shown, unsaid) => {
      const user = userEvent.setup()
      const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
        if (path === 'drafts') return { policy_id: 'policy-draft' }
        if (path === 'preview')
          return {
            active_policy_id: 'policy-active',
            policy_id: 'policy-draft',
            schema_version: 'metadata-policy-preview-v1',
            active_generation: 1,
            libraries: [],
          }
        if (path === 'activate') throw activationError
        return { policy_id: 'policy-valid' }
      })
      const http: ReviewHttp = {
        ...createHttp(),
        policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
      }
      renderRoute('/policy?section=identity', http)

      const title = await screen.findByRole('region', { name: 'Title and subtitle' })
      await user.click(within(title).getByRole('button', { name: 'Ignore' }))
      await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
      await user.click(await screen.findByRole('button', { name: 'Review activation' }))
      await user.click(screen.getByRole('button', { name: 'Activate policy' }))

      expect(await screen.findByText(shown)).toBeVisible()
      expect(screen.queryByText(unsaid)).toBeNull()
    },
  )

  // The real client reads the answer: one it cannot decode, or one for another
  // policy (ADR-0091 P-X3), may still have activated (#1692).
  it.each([
    ['an undecodable', {}],
    [
      'another policy’s',
      {
        policy_id: 'policy-other',
        schema_version: 'metadata-policy-activation-v2',
        transition: null,
      },
    ],
  ])('treats %s successful activation response as uncertain', async (_name, answer) => {
    const user = userEvent.setup()
    const transport = answeringClient(answer)
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      // The page previews and activates only through the typed methods below.
      if (path === 'preview' || path === 'activate') throw new Error(`policyCommand ${path}`)
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      return { policy_id: 'policy-valid' }
    })
    const activatePolicy = vi.fn((request: PolicyActivationRequest) =>
      transport.activatePolicy(request),
    )
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
      previewPolicy: async (): Promise<PolicyPreviewView> => ({
        active_policy_id: 'policy-active',
        policy_id: 'policy-draft',
        schema_version: 'metadata-policy-preview-v1',
        active_generation: 1,
        libraries: [],
        rich_qualification: [],
      }),
      activatePolicy,
    }
    renderRoute('/policy?section=identity', http)

    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))

    expect(
      await screen.findByText(
        'No answer came back. Check whether the policy was activated before activating it again.',
      ),
    ).toBeVisible()
    expect(screen.queryByText('Policy activated.')).toBeNull()
    expect(activatePolicy).toHaveBeenCalledWith({
      policy_id: 'policy-draft',
      expected_active_policy_id: 'policy-active',
      expected_active_generation: 1,
    })
  })

  it('retains the reviewed preview while an earlier policy transition is processing', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview')
        return {
          active_policy_id: 'policy-active',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [],
        }
      if (path === 'activate') throw new ApiError(409, 'policy_transition_is_processing')
      return { policy_id: 'policy-valid' }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    }
    renderRoute('/policy?section=identity', http)

    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))

    const warning = await screen.findByText(
      'The previous policy update is still running. Try again once it finishes.',
    )
    expect(warning).toBeVisible()
    expect(warning).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Review activation' })).toBeVisible()
  })
})

it('says a policy change is still running when Preview mode is refused for it', async () => {
  const user = userEvent.setup()
  const http: ReviewHttp = {
    ...createHttp(),
    policyCommand: vi.fn(async () => {
      throw new ApiError(409, 'policy_transition_is_processing')
    }),
  }
  renderRoute('/policy', http)

  await user.click(await screen.findByText('Automatic is off'))
  await user.click(screen.getByRole('button', { name: 'Enter Preview mode' }))

  const [status] = await screen.findAllByText(
    'The previous policy update is still running. Try again once it finishes.',
  )
  expect(status).toBeVisible()
  expect(screen.queryByText(/Nothing was changed|No answer came back/u)).toBeNull()
})

it('saves description preferences independently next to Cover guidance and keeps automatic off by default', async () => {
  const http = createHttp()
  const initial = view()
  http.getSettings = vi.fn(async () => initial)
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => ({
    ...initial,
    document: savedDocument(write.document),
  }))
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Description advice' })
  const choice = (name: string, value: 'Off' | 'On') =>
    within(within(region).getByRole('group', { name })).getByRole('button', { name: value })
  await within(region).findByRole('group', { name: 'Remove marketing material' })
  for (const name of [
    'Remove marketing material',
    'Remove sales figures and bestseller boasts',
    'Remove pull quotes and author praise',
  ])
    expect(choice(name, 'On')).toHaveAttribute('aria-pressed', 'true')
  expect(choice('Automatically apply ready description advice', 'Off')).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  // The switch writes whichever adviser the owner chose (ADR-0115), where
  // Description is set to Automatic (the #2354 amendment).
  expect(
    within(region).getByText(
      'With automatic application on and Description set to Automatic, the adviser’s text is written without asking. It can replace a description you have. If its descriptions are wrong or poor, turn it off before you choose another adviser.',
    ),
  ).toBeVisible()
  expect(within(region).queryByText(/written with your write permission/)).toBeNull()
  // Current covers sits between Cover and Description advice (#1363).
  expect(screen.getByRole('region', { name: 'Cover' }).nextElementSibling).toHaveAccessibleName(
    'Current covers',
  )
  expect(screen.getByRole('region', { name: 'Current covers' }).nextElementSibling).toBe(region)
  expect(region.nextElementSibling).toHaveAccessibleName('Book matching')
  expect(region.nextElementSibling?.nextElementSibling).toHaveAccessibleName('ASIN')
  await userEvent.setup().click(choice('Remove marketing material', 'Off'))
  expect(within(region).getByText('Changed')).toBeVisible()
  expect(within(region).getByRole('status')).toHaveTextContent(
    'Unsaved. Activating the policy does not save these.',
  )
  const save = within(region).getByRole('button', { name: 'Save description preferences' })
  await userEvent.setup().click(save)
  await waitFor(() =>
    expect(within(region).getByRole('status')).toHaveTextContent('Description preferences saved.'),
  )
  // The settled save keeps its button focused; nothing is left to save.
  expect(save).toHaveFocus()
  expect(save).not.toBeDisabled()
  expect(save).toHaveAttribute('aria-disabled', 'true')
  expect(http.writeSettings).toHaveBeenCalledWith({
    expected_revision: 3,
    secrets: [],
    document: {
      ...initial.document,
      revision: 4,
      description_advice: { ...initial.document.description_advice, remove_marketing: false },
    },
  })
  expect(within(region).getByRole('link')).toHaveAttribute('href', '/settings?group=reviewer')
})

it('saves current cover settings with their own button (#1363)', async () => {
  const http = createHttp()
  const initial = view()
  http.getSettings = vi.fn(async () => initial)
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => ({
    ...initial,
    document: savedDocument(write.document),
  }))
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  const protection = await within(region).findByRole('group', { name: 'Replace a current cover' })
  expect(
    within(protection)
      .getAllByRole('button')
      .map((button) => button.textContent),
  ).toEqual(['Only with a fault', 'When another is preferred', 'Never'])
  expect(within(protection).getByRole('button', { name: 'Only with a fault' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  expect(
    within(region).getByText('A cover with a fault is replaced. Other covers are kept.'),
  ).toBeVisible()
  expect(within(region).getByRole('status')).toBeEmptyDOMElement()
  const user = userEvent.setup()
  // Each line is true while no release can replace a cover automatically.
  await user.click(within(protection).getByRole('button', { name: 'When another is preferred' }))
  expect(
    within(region).getByText(
      'A cover is replaced when another is preferred, including a cover you set in Audiobookshelf.',
    ),
  ).toBeVisible()
  await user.click(within(protection).getByRole('button', { name: 'Never' }))
  expect(
    within(region).getByText(
      'Covers are never replaced automatically. A cover with a fault gets a suggested replacement.',
    ),
  ).toBeVisible()
  const edition = within(region).getByRole('group', { name: "Prefer the edition's cover" })
  await user.click(within(edition).getByRole('button', { name: 'On' }))
  expect(
    within(region).getByText(
      "A cover from this book's edition is suggested over a cover of the book in general.",
    ),
  ).toBeVisible()
  expect(within(region).getByRole('status')).toHaveTextContent(
    'Unsaved. Activating the policy does not save these.',
  )
  await user.click(within(region).getByRole('button', { name: 'Save cover settings' }))
  await waitFor(() =>
    expect(within(region).getByRole('status')).toHaveTextContent('Cover settings saved.'),
  )
  expect(http.writeSettings).toHaveBeenCalledWith({
    expected_revision: 3,
    secrets: [],
    document: {
      ...initial.document,
      revision: 4,
      cover_preferences: {
        ...initial.document.cover_preferences,
        current_protection: 'proposals_only',
        prefer_edition: true,
      },
    },
  })
})

it("says a failed cover settings read or save in the settings sections' words (#1363)", async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let reads = 0
  http.getSettings = vi.fn(async () => {
    reads += 1
    if (reads === 1) throw new ApiError(503, 'settings_unavailable')
    return initial
  })
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async () => {
    throw new ApiError(409, 'settings_revision_conflict')
  })
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  const alert = await within(region).findByRole('alert')
  expect(alert).toHaveTextContent(/^Cover settings could not be loaded\.Retry cover settings$/)
  await user.click(within(alert).getByRole('button', { name: 'Retry cover settings' }))
  const protection = await within(region).findByRole('group', { name: 'Replace a current cover' })
  await user.click(within(protection).getByRole('button', { name: 'Never' }))
  await user.click(within(region).getByRole('button', { name: 'Save cover settings' }))
  const refusal = await within(region).findByRole('alert')
  expect(refusal).toHaveTextContent(
    /^Cover settings were not saved\. Reload them, then try again\.Reload cover settings$/,
  )
})

it.each(['covers', 'advice'] as const)(
  "takes another section's save silently, and says only unsaved edits are stale (#1363, %s first)",
  async (first) => {
    const user = userEvent.setup()
    const http = createHttp()
    const initial = view()
    let current = initial
    http.getSettings = vi.fn(async () => current)
    http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
      current = { ...initial, document: savedDocument(write.document) }
      return current
    })
    renderRoute('/policy?section=curation', http)
    const covers = await screen.findByRole('region', { name: 'Current covers' })
    const advice = screen.getByRole('region', { name: 'Description advice' })
    const protection = await within(covers).findByRole('group', {
      name: 'Replace a current cover',
    })
    const marketing = await within(advice).findByRole('group', {
      name: 'Remove marketing material',
    })
    const saveCovers = async () => {
      await user.click(within(protection).getByRole('button', { name: 'Never' }))
      await user.click(within(covers).getByRole('button', { name: 'Save cover settings' }))
      await waitFor(() =>
        expect(within(covers).getByRole('status')).toHaveTextContent('Cover settings saved.'),
      )
    }
    const saveAdvice = async () => {
      await user.click(within(marketing).getByRole('button', { name: 'Off' }))
      await user.click(within(advice).getByRole('button', { name: 'Save description preferences' }))
      await waitFor(() =>
        expect(within(advice).getByRole('status')).toHaveTextContent(
          'Description preferences saved.',
        ),
      )
    }
    await (first === 'covers' ? saveCovers() : saveAdvice())
    // The other section had nothing unsaved, so it took the newer settings
    // without a message, and its own save follows on from them.
    expect(within(covers).queryByRole('alert')).toBeNull()
    expect(within(advice).queryByRole('alert')).toBeNull()
    await (first === 'covers' ? saveAdvice() : saveCovers())
    const last = vi.mocked(http.writeSettings).mock.lastCall?.[0]
    expect(last?.expected_revision).toBe(4)
    expect(last?.document.revision).toBe(5)
    expect(last?.document.cover_preferences.current_protection).toBe('proposals_only')
    expect(last?.document.description_advice.remove_marketing).toBe(false)
  },
)

it('says unsaved cover settings are stale after another section saves (#1363)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let current = initial
  http.getSettings = vi.fn(async () => current)
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
    current = { ...initial, document: savedDocument(write.document) }
    return current
  })
  renderRoute('/policy?section=curation', http)
  const covers = await screen.findByRole('region', { name: 'Current covers' })
  const advice = screen.getByRole('region', { name: 'Description advice' })
  const protection = await within(covers).findByRole('group', { name: 'Replace a current cover' })
  await user.click(within(protection).getByRole('button', { name: 'Never' }))
  const marketing = await within(advice).findByRole('group', {
    name: 'Remove marketing material',
  })
  await user.click(within(marketing).getByRole('button', { name: 'Off' }))
  await user.click(within(advice).getByRole('button', { name: 'Save description preferences' }))
  expect(await within(covers).findByRole('alert')).toHaveTextContent(
    /^Cover settings were not saved\. Reload them, then try again\.Reload cover settings$/,
  )
})

it('shows file-managed current cover settings read-only (#1363)', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view('file'))
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>()
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  // The section is drawn while its settings read is still loading.
  expect(
    await within(region).findByText('These settings are set in /data/config.json.'),
  ).toBeVisible()
  for (const button of within(region).getAllByRole('button', { pressed: false }))
    expect(button).toBeDisabled()
  expect(within(region).getByRole('button', { name: 'Save cover settings' })).toBeDisabled()
  expect(http.writeSettings).not.toHaveBeenCalled()
})

it.each([
  new ApiError(503, 'settings_unavailable'),
  // A 2xx the decoder refused (#1689).
  new UncertainMutationError({
    operation: 'PATCH /api/v1/settings',
    responseStatus: 200,
    at: '/fields',
    reason: 'required',
  }),
])(
  'reloads unconfirmed description preferences and says they may have been saved (%s)',
  async (failure) => {
    const http = createHttp()
    const initial = view()
    let current = initial
    http.getSettings = vi.fn(async () => current)
    http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
      // The save committed; only its response failed.
      current = { ...initial, document: savedDocument(write.document) }
      throw failure
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    const marketing = await within(region).findByRole('group', {
      name: 'Remove marketing material',
    })
    await userEvent.setup().click(within(marketing).getByRole('button', { name: 'Off' }))
    const reads = vi.mocked(http.getSettings).mock.calls.length
    await userEvent
      .setup()
      .click(within(region).getByRole('button', { name: 'Save description preferences' }))

    expect(await within(region).findByRole('alert')).toHaveTextContent(
      'No answer came back. Check whether the description preferences were saved before saving again.',
    )
    await waitFor(() => expect(within(region).getByRole('status')).toHaveTextContent(/^$/u))
    expect(within(region).queryByText(/Unsaved\./u)).toBeNull()
    expect(vi.mocked(http.getSettings).mock.calls.length).toBeGreaterThan(reads)
    expect(within(marketing).getByRole('button', { name: 'Off' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(
      within(region).getByRole('button', { name: 'Reload description preferences' }),
    ).toBeVisible()
  },
)

it('holds description edits while unconfirmed preferences reload', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let current = initial
  let releaseReload: (() => void) | null = null
  let held = false
  http.getSettings = vi.fn(async () => {
    if (held) await new Promise<void>((resolve) => (releaseReload = resolve))
    return current
  })
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
    current = { ...initial, document: savedDocument(write.document) }
    held = true
    throw new ApiError(503, 'settings_unavailable')
  })
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Description advice' })
  const marketing = await within(region).findByRole('group', { name: 'Remove marketing material' })
  await user.click(within(marketing).getByRole('button', { name: 'Off' }))
  await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))

  await waitFor(() => expect(releaseReload).not.toBeNull())
  const praise = within(region).getByRole('group', { name: 'Remove pull quotes and author praise' })
  for (const button of within(praise).getAllByRole('button')) expect(button).toBeDisabled()
  const save = within(region).getByRole('button', { name: 'Save description preferences' })
  expect(save).not.toBeDisabled()
  expect(save).toHaveAttribute('aria-disabled', 'true')
  expect(save).toHaveFocus()
  await user.click(save)
  expect(http.writeSettings).toHaveBeenCalledOnce()
  held = false
  await act(async () => releaseReload?.())
  await waitFor(() => expect(within(praise).getByRole('button', { name: 'Off' })).toBeEnabled())
  expect(within(region).getByRole('alert')).toHaveTextContent(
    'No answer came back. Check whether the description preferences were saved',
  )
  // The reloaded preferences match the draft, so Save stays held and focused.
  expect(save).toHaveAttribute('aria-disabled', 'true')
  expect(save).toHaveFocus()
})

it('keeps a pending description preferences save focused and sends it once', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let release!: () => void
  http.getSettings = vi.fn(async () => initial)
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(
    (write) =>
      new Promise((resolve) => {
        release = () => resolve({ ...initial, document: savedDocument(write.document) })
      }),
  )
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Description advice' })
  const marketing = await within(region).findByRole('group', { name: 'Remove marketing material' })
  await user.click(within(marketing).getByRole('button', { name: 'Off' }))
  await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))

  const pending = within(region).getByRole('button', { name: 'Saving description preferences…' })
  expect(pending).not.toBeDisabled()
  expect(pending).toHaveAttribute('aria-disabled', 'true')
  expect(pending).toHaveAttribute('aria-busy', 'true')
  expect(pending).toHaveFocus()
  await user.click(pending)
  expect(http.writeSettings).toHaveBeenCalledOnce()
  await act(async () => release())
  await waitFor(() =>
    expect(within(region).getByRole('status')).toHaveTextContent('Description preferences saved.'),
  )
  expect(pending).toHaveFocus()
})

it('leaves focus on a control pressed before the late frame that focuses the chapter', async () => {
  const user = userEvent.setup()
  // A slow machine runs the page's frame after the owner's first press.
  const held: FrameRequestCallback[] = []
  const frames = vi
    .spyOn(window, 'requestAnimationFrame')
    .mockImplementation((callback) => held.push(callback))
  const runFrames = () => act(() => held.splice(0).forEach((callback) => callback(0)))
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  try {
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    const marketing = await within(region).findByRole('group', {
      name: 'Remove marketing material',
    })
    const off = within(marketing).getByRole('button', { name: 'Off' })
    await user.click(off)
    expect(held).not.toHaveLength(0)
    runFrames()
    expect(off).toHaveFocus()

    // Choosing a chapter still moves focus to it, and a control reached before
    // that late frame keeps focus too.
    const chapters = screen.getByRole('navigation', { name: 'Policy chapters' })
    const choose = async (name: RegExp, id: string) => {
      await user.click(within(chapters).getByRole('button', { name }))
      await waitFor(() => expect(document.getElementById(id)).toBeVisible())
      // The page asks for one frame as the chapter opens and one after the press.
      await waitFor(() => expect(held.length).toBeGreaterThan(1))
    }
    await choose(/^Identity/u, 'policy-identity')
    runFrames()
    expect(document.getElementById('policy-identity')).toHaveFocus()

    await choose(/^Curation/u, 'policy-curation')
    const again = await screen.findByRole('group', { name: 'Remove marketing material' })
    const chosen = within(again).getByRole('button', { name: 'Off' })
    act(() => chosen.focus())
    runFrames()
    expect(chosen).toHaveFocus()
  } finally {
    frames.mockRestore()
  }
})

it('clears the unconfirmed description message once the owner reloads', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let current = initial
  http.getSettings = vi.fn(async () => current)
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
    current = { ...initial, document: savedDocument(write.document) }
    throw new ApiError(503, 'settings_unavailable')
  })
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Description advice' })
  const marketing = await within(region).findByRole('group', { name: 'Remove marketing material' })
  await user.click(within(marketing).getByRole('button', { name: 'Off' }))
  await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))
  const reload = await within(region).findByRole('button', {
    name: 'Reload description preferences',
  })
  // The automatic reload holds the button; a press then would be ignored.
  await waitFor(() => expect(reload).not.toHaveAttribute('aria-disabled'))

  await user.click(reload)

  await waitFor(() => expect(within(region).queryByRole('alert')).toBeNull())
  expect(within(region).getByRole('status')).toHaveTextContent(/^$/u)
  // Reload closed the message that held it, so focus moves to the section heading.
  expect(within(region).getByRole('heading', { name: 'Description advice' })).toHaveFocus()
})

it('keeps a pending description preferences reload focused and reads once', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  let current = initial
  let releaseReload: (() => void) | null = null
  let held = false
  http.getSettings = vi.fn(async () => {
    if (held) await new Promise<void>((resolve) => (releaseReload = resolve))
    return current
  })
  http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
    current = { ...initial, document: savedDocument(write.document) }
    throw new ApiError(503, 'settings_unavailable')
  })
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Description advice' })
  const marketing = await within(region).findByRole('group', { name: 'Remove marketing material' })
  await user.click(within(marketing).getByRole('button', { name: 'Off' }))
  await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))
  const reload = await within(region).findByRole('button', {
    name: 'Reload description preferences',
  })
  await waitFor(() => expect(reload).not.toHaveAttribute('aria-disabled'))
  held = true
  const reads = vi.mocked(http.getSettings).mock.calls.length
  await user.click(reload)

  const pending = within(region).getByRole('button', { name: 'Reloading preferences…' })
  expect(pending).not.toBeDisabled()
  expect(pending).toHaveAttribute('aria-disabled', 'true')
  expect(pending).toHaveFocus()
  await user.click(pending)
  expect(vi.mocked(http.getSettings).mock.calls.length).toBe(reads + 1)
  held = false
  await act(async () => releaseReload?.())
  await waitFor(() => expect(within(region).queryByRole('alert')).toBeNull())
  expect(within(region).getByRole('heading', { name: 'Description advice' })).toHaveFocus()
})

it('shows locked description cleanup preferences without enabling edits', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view('file'))
  renderRoute('/policy?section=curation', http)
  const marketing = await screen.findByRole('group', { name: 'Remove marketing material' })
  for (const button of within(marketing).getAllByRole('button')) expect(button).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Save description preferences' })).toBeDisabled()
  expect(screen.getByText('These preferences are set in /data/config.json.')).toBeVisible()
})

it('focuses the description preferences heading from its direct setup link', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  window.history.replaceState({}, '', '/policy?section=curation#description-advice')
  try {
    renderRoute('/policy?section=curation#description-advice', http)
    const heading = await screen.findByRole('heading', { name: 'Description advice' })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(heading.scrollIntoView).toHaveBeenCalledWith({ block: 'start' })
  } finally {
    window.history.replaceState({}, '', '/')
  }
})

it('keeps explicit off until the owner chooses its representation and review mode', async () => {
  const http = createHttp()
  const command = vi.spyOn(http, 'policyCommand')
  renderRoute('/policy?section=unsupported', {
    ...http,
    getPreviewPosture: vi.fn(async (): Promise<PreviewPostureView> => ({
      schema_version: 'preview-posture-v1',
      posture: 'preview',
      authority: 'none',
      can_leave_preview: false,
    })),
    getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
      schema_version: 'metadata-policy-notebook-v2',
      policy_id: 'policy-explicit',
      profile: {
        name: 'Default',
        options: {},
        destinations: {},
      },
      rich_qualification: [],
      audiobook_qualification: [
        {
          automatic_available: true,
          destination: 'explicit' as const,
          field: 'explicit',
          identity: 'explicit:adult_product:audiobook_explicit_fill',
          operation: 'fill',
          option: 'adult_product',
          record_sha256: 'c'.repeat(64),
        },
      ],
    })),
  })
  const user = userEvent.setup()
  const flag = await screen.findByRole('region', { name: 'Explicit-content flag' })
  // Not supported is said by the setting and the media lines; the note says
  // only that the option is not offered (#1765 A1).
  expect(flag.querySelector('.cm-policy-control-heading small')).toHaveTextContent(
    /^Automatic not offered$/u,
  )
  expect(within(flag).queryByText(/until you choose a setting/u)).toBeNull()
  expect(within(flag).getByRole('button', { name: 'Automatic' })).toBeDisabled()
  await user.click(within(flag).getByRole('combobox', { name: 'Explicit-content flag option' }))
  await user.click(screen.getByRole('option', { name: 'Set from an adult-product source' }))
  // The chosen option is offered, so no note remains.
  expect(flag.querySelector('.cm-policy-control-heading small')).toBeNull()
  expect(within(flag).queryByText('Automatic not offered')).toBeNull()
  const automatic = within(flag).getByRole('button', { name: 'Automatic' })
  expect(automatic).toBeEnabled()
  expect(automatic).toHaveAttribute('aria-pressed', 'false')
  await user.click(automatic)
  expect(automatic).toHaveAttribute('aria-pressed', 'true')
  expect(command).not.toHaveBeenCalled()
  expect(
    within(flag).getByText('An adult-product source can turn the flag on for an audiobook.'),
  ).toBeVisible()
  // The clean-content rule is said once, in the option's consequence (#1765).
  expect(within(flag).queryByText(/Missing or false evidence never clears it/)).toBeNull()
  expect(
    within(flag).getByText(/An unset flag does not mean the book is clean\.$/u, {
      selector: 'span',
    }),
  ).toBeInTheDocument()
})

it('says once that Automatic is not offered for an option the active policy holds on Automatic', async () => {
  renderRoute('/policy?section=publication', {
    ...createHttp(),
    getPreviewPosture: vi.fn(async (): Promise<PreviewPostureView> => ({
      schema_version: 'preview-posture-v1',
      posture: 'preview',
      authority: 'none',
      can_leave_preview: false,
    })),
    getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
      schema_version: 'metadata-policy-notebook-v2',
      policy_id: 'policy-imprint',
      profile: {
        name: 'Default',
        options: { publisher_preference: 'imprint' },
        destinations: { publisher_preference: 'automatic' },
      },
      rich_qualification: [],
      audiobook_qualification: [],
    })),
  })
  const publisher = await screen.findByRole('region', { name: 'Publisher' })
  expect(within(publisher).getByRole('button', { name: 'Automatic' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  // The note under the option says it and names the way out; the Setting
  // heading does not say it a second time (#1765 A1).
  expect(publisher.querySelector('.cm-policy-representation-consequence')).toHaveTextContent(
    /^Automatic is not offered for this option\. Choose Ask me, Ignore or another option\.$/u,
  )
  expect(publisher.querySelector('.cm-policy-control-heading small')).toBeNull()
  expect(within(publisher).queryByText('Automatic not offered')).toBeNull()
  expect(within(publisher).queryByText(/Choosing it changes Automatic/u)).toBeNull()
})

it.each([
  ['identity', ['Title and subtitle', 'Authors and narrators', 'Language', 'Subtitle']],
  ['publication', ['Publication date and year', 'Publisher', 'ISBN', 'Series']],
  ['curation', ['Genres', 'Tags', 'Description', 'Cover', 'ASIN']],
] as const)(
  'keeps existing empty-profile destinations on Ask me in %s',
  async (chapter, labels) => {
    const http = createHttp()
    http.getPolicyState = vi.fn(async (): Promise<PolicyStateView> => ({
      schema_version: 'metadata-policy-notebook-v2',
      policy_id: 'policy-empty-defaults',
      profile: {
        name: 'Default',
        options: {},
        destinations: {},
      },
      rich_qualification: [],
      audiobook_qualification: [],
    }))
    renderRoute(`/policy?section=${chapter}`, http)
    for (const label of labels) {
      const field = await screen.findByRole('region', { name: label })
      expect(within(field).getByRole('button', { name: 'Ask me' })).toHaveAttribute(
        'aria-pressed',
        'true',
      )
      expect(within(field).getByRole('button', { name: 'Automatic' })).toHaveAttribute(
        'aria-pressed',
        'false',
      )
    }
    if (chapter === 'curation') {
      const tags = screen.getByRole('region', { name: 'Tags' })
      expect(within(tags).getByRole('combobox', { name: 'Tags option' })).toHaveTextContent('Off')
      const cover = screen.getByRole('region', { name: 'Cover' })
      expect(within(cover).getByRole('combobox', { name: 'Cover option' })).toHaveTextContent(
        'Fill from confirmed covers',
      )
    }
  },
)

it('explains title re-evaluation, retains retry, and restores focus after recovery', async () => {
  const user = userEvent.setup()
  let recovered = false
  let fail = true
  const command = vi.fn(async () => {
    if (fail) throw new ApiError(503, 'persistence')
    recovered = true
    return {}
  })
  const http: ReviewHttp = {
    ...createHttp(),
    getAutomaticSafety: vi.fn(async () => ({
      paused: true,
      global_suspension: null,
      category_suspensions: recovered
        ? { publisher_preference: 'other_failure' }
        : { title_layout: 'automatic_admission_failed', publisher_preference: 'other_failure' },
    })),
    policyCommand: <T,>() => command() as Promise<T>,
  }
  renderRoute('/policy', http)
  await screen.findByRole('heading', { name: 'Library policy' })
  const summary = screen
    .getByText(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
    .closest('summary')
  if (!summary) throw new Error('Safety summary missing')
  // The summary names the active mode alone, with no separate "Mode" caption.
  expect(summary).toHaveTextContent(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
  await user.click(summary)
  expect(
    screen.getByText(
      /^Automatic decides Title and subtitle again once this hold, the pause and any hold on all of Automatic are released\. It uses what the sources already said, and releasing a hold writes nothing\.$/u,
    ),
  ).toBeVisible()
  await user.click(screen.getByRole('button', { name: /Release the hold on .*title/iu }))
  expect(
    await screen.findByText(
      'No answer came back. Check whether the policy changed before trying again.',
    ),
  ).toBeVisible()
  expect(screen.getByRole('button', { name: /Release the hold on .*title/iu })).toBeEnabled()
  fail = false
  await user.click(screen.getByRole('button', { name: /Release the hold on .*title/iu }))
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: /Release the hold on .*title/iu })).toBeNull(),
  )
  expect(summary).toHaveFocus()
  expect(screen.getByRole('button', { name: /Release the hold on .*publisher/iu })).toBeVisible()
  expect(screen.getByRole('button', { name: 'Resume Automatic' })).toBeVisible()
})

it.each(['a server failure', 'an undecodable answer (#1692)'])(
  'reports an unconfirmed automatic pause after %s from refreshed state without resending it',
  async (failure) => {
    const user = userEvent.setup()
    let paused = false
    const transport = answeringClient({ invented: true })
    const command = vi.fn(async (path: string, body?: unknown): Promise<unknown> => {
      // The pause committed; only its response failed.
      paused = true
      if (failure === 'a server failure') throw new ApiError(503, 'persistence')
      return sendThrough(transport, path, body)
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getAutomaticSafety: vi.fn(async () => ({
        paused,
        global_suspension: null,
        category_suspensions: {},
      })),
      policyCommand: <T,>(path: string, body?: unknown) => command(path, body) as Promise<T>,
    }
    renderRoute('/policy', http)
    await screen.findByRole('heading', { name: 'Library policy' })
    const summary = screen
      .getByText(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
      .closest('summary')
    if (!summary) throw new Error('Safety summary missing')
    await user.click(summary)
    await user.click(screen.getByRole('button', { name: 'Pause Automatic' }))

    expect(
      await screen.findByText(
        'No answer came back. Check whether the policy changed before trying again.',
      ),
    ).toBeVisible()
    expect(await screen.findByRole('button', { name: 'Resume Automatic' })).toBeVisible()
    expect(screen.queryByText(/Nothing was changed/u)).toBeNull()
    expect(command).toHaveBeenCalledOnce()
  },
)

it('keeps a refused Automatic confirmation as nothing changed', async () => {
  const user = userEvent.setup()
  const http: ReviewHttp = {
    ...createHttp(),
    getPreviewPosture: vi.fn(async (): Promise<PreviewPostureView> => ({
      schema_version: 'preview-posture-v1',
      posture: 'preview',
      authority: 'none',
      can_leave_preview: false,
    })),
    policyCommand: vi.fn(async () => {
      throw new ApiError(422, 'automatic_unavailable')
    }),
  }
  renderRoute('/policy', http)
  await screen.findByRole('heading', { name: 'Library policy' })
  const summary = screen
    .getByText(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
    .closest('summary')
  if (!summary) throw new Error('Safety summary missing')
  await user.click(summary)
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  await user.click(screen.getByRole('button', { name: 'Turn on Automatic' }))

  expect(await screen.findByText('Nothing was changed. Try again.')).toBeVisible()
  expect(http.policyCommand).toHaveBeenCalledWith('preview-mode/confirm-automatic', undefined)
})

it('names a provider-consensus title suspension by its destination (#1286)', async () => {
  const user = userEvent.setup()
  const http: ReviewHttp = {
    ...createHttp(),
    getAutomaticSafety: vi.fn(async () => ({
      paused: true,
      global_suspension: null,
      category_suspensions: { title: 'target_changed', not_a_category: 'other_failure' },
    })),
  }
  renderRoute('/policy', http)
  await screen.findByRole('heading', { name: 'Library policy' })
  const summary = screen
    .getByText(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
    .closest('summary')
  if (!summary) throw new Error('Safety summary missing')
  await user.click(summary)
  expect(screen.getByRole('button', { name: 'Release the hold on Title' })).toBeVisible()
  expect(
    screen.getByRole('button', { name: 'Release the hold on Another policy field' }),
  ).toBeVisible()
})

it.each([
  ['missing', 'title'],
  ['terminal', 'title'],
  ['missing', 'pause'],
  ['terminal', 'pause'],
  ['missing', 'global'],
  ['terminal', 'global'],
] as const)(
  'refreshes cached %s preparation after %s release before same-session Library navigation',
  async (prior, release) => {
    const user = userEvent.setup()
    let recovered = false
    const presentation = {
      run_id: `preparation_run_${'a'.repeat(64)}`,
      state: 'completed_clean' as const,
      triggers: [
        {
          trigger: 'manual_scan' as const,
          accepted_count: 1,
          first_accepted_at: 100,
          last_accepted_at: 100,
        },
      ],
      passage: { read: 1, searches_finished: 1, compared: 1, checked: 1, ready: 1, failed: 0 },
      active_books: [],
      active_overflow: 0,
      recent_completions: [],
      throughput_per_minute: 0,
      started_at: 100,
      updated_at: 101,
      completed_at: 101,
      total: 1,
      dismissible: true,
      now: null,
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: recovered,
        actionable: false,
        paused: false,
        libraries: [],
        connections: [],
        presentation: recovered
          ? {
              ...presentation,
              state: 'running',
              completed_at: null,
              updated_at: 102,
              dismissible: false,
              triggers: [
                {
                  trigger: 'title_recovery',
                  accepted_count: 1,
                  first_accepted_at: 102,
                  last_accepted_at: 102,
                },
              ],
            }
          : prior === 'missing'
            ? null
            : presentation,
      })),
      getAutomaticSafety: vi.fn(async () => ({
        paused: !recovered && release === 'pause',
        global_suspension: !recovered && release === 'global' ? 'retained_global' : null,
        category_suspensions:
          !recovered && release === 'title' ? { title_layout: 'automatic_admission_failed' } : {},
      })),
      policyCommand: async <T,>() => {
        recovered = true
        return {} as T
      },
    }
    // With live updates connected, nothing polls preparation, so the reads
    // counted below are the release's refresh and nothing else; a slow runner
    // would otherwise add the degraded mode's 1.5-second poll of a running run.
    const { queryClient } = renderRoute('/policy', http, createLiveStream())
    await screen.findByRole('heading', { name: 'Library policy' })
    await waitFor(() =>
      expect(queryClient.getQueryData(['review-preparation'])).toMatchObject({
        presentation: prior === 'missing' ? null : { state: 'completed_clean' },
      }),
    )
    const summary = screen
      .getByText(/^(?:Preview mode is on|Automatic is (?:on|off))$/u)
      .closest('summary')
    if (!summary) throw new Error('Safety summary missing')
    await user.click(summary)
    await user.click(
      screen.getByRole('button', {
        name:
          release === 'pause'
            ? 'Resume Automatic'
            : release === 'global'
              ? /Release the hold on Automatic/iu
              : /Release the hold on .*title/iu,
      }),
    )
    await screen.findByText(release === 'pause' ? /^Updated\.$/u : /Hold released/u)
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await user.click(
      await screen.findByRole('button', {
        name: /^Preparing libraries\s*(This run|Reconnecting)/u,
      }),
    )
    expect(
      await screen.findByText('Started when the hold on Title and subtitle was released'),
    ).toBeVisible()
    expect(queryClient.getQueryData(['review-preparation'])).toMatchObject({
      presentation: { state: 'running', total: 1, passage: { ready: 1 } },
    })
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
  },
)

it.each([
  ['ignore', 'Ignored. This field is left alone.'],
  ['ask', 'Ask me. Your choice.'],
  ['automatic', 'Automatic.'],
])(
  "states Automatic's effect in cards and selected %s behavior before eligibility in activation",
  async (mode, label) => {
    const user = userEvent.setup()
    const http = createHttp()
    const baseline = await http.getPolicyState()
    http.getPolicyState = vi.fn(async (): Promise<PolicyStateView> => ({
      ...baseline,
      rich_qualification: (['fill_empty', 'add'] as const).map((option) => ({
        automatic_available: true,
        candidate_sha256: 'a'.repeat(64),
        disposition: 'passing_automatic',
        field: 'tags',
        operation_scope: option === 'add' ? 'add' : 'fill',
        option,
      })),
      profile: {
        ...baseline.profile,
        options: { tags: 'fill_empty' },
        destinations: { tags: mode },
      },
    }))
    http.policyCommand = async <T,>(path: string) =>
      (path === 'preview'
        ? {
            schema_version: 'metadata-policy-preview-v1',
            policy_id: 'draft',
            active_policy_id: 'policy-1',
            active_generation: 7,
            libraries: [],
          }
        : { policy_id: 'draft' }) as T
    renderRoute('/policy?section=curation', http)
    const tags = await screen.findByRole('region', { name: 'Tags' })
    // The card names what Automatic does whatever is selected; the setting
    // beside it says what is chosen. One label, then a plain sentence (#1760).
    const scope = tags.querySelector('.cm-policy-media-scope')
    expect(scope).toHaveTextContent('Automatic on ebooks: Fill empty only.')
    expect(scope).toHaveTextContent('Automatic on audiobooks:')
    expect(scope).not.toHaveTextContent('If set to Automatic')
    if (mode !== 'automatic') expect(scope).not.toHaveTextContent(label)
    await user.click(within(tags).getByRole('combobox', { name: 'Tags option' }))
    await user.click(screen.getByRole('option', { name: 'Add missing values' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    const activation = screen.getByLabelText('Review policy activation')
    expect(activation).toHaveTextContent(`Ebooks: ${label}`)
    expect(activation).toHaveTextContent(`Audiobooks: ${label}`)
    expect(activation).not.toHaveTextContent('—')
    if (mode === 'automatic') expect(activation).toHaveTextContent('Ebooks: Automatic. Add only.')
  },
)

it('keeps the draft after a real stale envelope and binds explicit repreview to the new generation', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  let generation = 1
  const transport = new ReviewApiClient({
    buildIdentity: 'a'.repeat(64),
    csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
    fetch: vi.fn(async () =>
      Response.json(
        { schema_version: 'review-error-v1', error: { code: 'policy_activation_is_stale' } },
        { status: 409 },
      ),
    ),
  })
  const commands = vi.fn(async (path: string, body?: unknown): Promise<unknown> => {
    if (path === 'preview')
      return {
        schema_version: 'metadata-policy-preview-v1',
        policy_id: 'draft',
        active_policy_id: 'policy-1',
        active_generation: generation,
        libraries: [],
      }
    if (path === 'activate' && generation === 1) {
      generation = 3
      return transport.activatePolicy(body as PolicyActivationRequest)
    }
    if (path === 'activate')
      return {
        schema_version: 'metadata-policy-activation-v2',
        policy_id: 'draft',
        transition: null,
      }
    return { policy_id: 'draft' }
  })
  http.policyCommand = async <T,>(path: string, body?: unknown) => (await commands(path, body)) as T
  renderRoute('/policy?section=identity', http)
  const title = await screen.findByRole('region', { name: 'Title and subtitle' })
  await user.click(within(title).getByRole('button', { name: 'Ignore' }))
  await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
  await user.click(await screen.findByRole('button', { name: 'Review activation' }))
  await user.click(screen.getByRole('button', { name: 'Activate policy' }))
  expect(
    await screen.findByText(
      'The active policy changed before activation. Check your changes against it, then validate again.',
    ),
  ).toBeVisible()
  expect(within(title).getByRole('button', { name: 'Ignore' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  expect(commands).toHaveBeenCalledWith('activate', {
    policy_id: 'draft',
    expected_active_policy_id: 'policy-1',
    expected_active_generation: 1,
  })
  await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
  await user.click(await screen.findByRole('button', { name: 'Review activation' }))
  await user.click(screen.getByRole('button', { name: 'Activate policy' }))
  expect(await screen.findByText('Policy activated.')).toBeVisible()
  expect(commands).toHaveBeenLastCalledWith('activate', {
    policy_id: 'draft',
    expected_active_policy_id: 'policy-1',
    expected_active_generation: 3,
  })
})

it.each([
  [true, 'Write permission stays on for Ebooks & Audiobooks: Collected Editions.'],
  [false, 'No library has write permission, and activating gives none.'],
])(
  'names the libraries that keep write permission at the Activate step (consented: %s, #1370)',
  async (consented, copy) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getActivityConsent = vi.fn(async () => ({
      backup_ready: null,
      capabilities: [
        {
          connection: 'home',
          library: 'a-very_long-library-name',
          state: 'allowed' as const,
          destinations: [
            { consented, destination: 'title' as const, prepared: 0, state: 'allowed' as const },
          ],
        },
      ],
      configured_libraries: [
        { connection: 'home', library: 'a-very_long-library-name', prepared: null },
      ],
      lapsed_consents: [],
      paused: false,
      waiting: {
        applying: 0,
        awaiting_permission: 0,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    }))
    http.policyCommand = async <T,>(path: string) =>
      (path === 'preview'
        ? {
            schema_version: 'metadata-policy-preview-v1',
            policy_id: 'draft',
            active_policy_id: 'policy-1',
            active_generation: 1,
            libraries: [],
          }
        : path === 'activate'
          ? {
              schema_version: 'metadata-policy-activation-v2',
              policy_id: 'draft',
              transition: null,
            }
          : { policy_id: 'draft' }) as T
    const { queryClient } = renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))

    const step = screen.getByLabelText('Review policy activation')
    await waitFor(() => expect(step).toHaveTextContent(copy))
    expect(step).not.toHaveTextContent('No write permission is granted.')
    // Library's notice reads the carried permission at once, not on its cadence.
    queryClient.setQueryData(['activity', 'library-handoff'], { stale: true })
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))
    expect(await screen.findByText('Policy activated.')).toBeVisible()
    await waitFor(() =>
      expect(queryClient.getQueryState(['activity', 'library-handoff'])?.isInvalidated).toBe(true),
    )
  },
)

it.each([
  ['validate', 'Impact preview ready. The active policy is unchanged.', 2],
  ['drafts', 'Your session was refreshed. Press again.', 1],
])(
  'renews a rotated token on the first %s press and resends only a pure command (#1018)',
  async (refused, copy, sends) => {
    const user = userEvent.setup()
    const http = createHttp()
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ error: { code: 'csrf' } }, { status: 403 }))
      .mockResolvedValueOnce(Response.json(policyProfile({ policy_id: 'draft' })))
    const transport = new ReviewApiClient({
      buildIdentity: 'a'.repeat(64),
      csrf: { current: () => 'b'.repeat(32), renew: async () => 'c'.repeat(32) },
      fetch: fetchMock,
    })
    http.policyCommand = async <T,>(path: string, body?: unknown) =>
      (path === refused
        ? sendThrough(transport, path, body)
        : path === 'preview'
          ? {
              schema_version: 'metadata-policy-preview-v1',
              policy_id: 'draft',
              active_policy_id: 'policy-1',
              active_generation: 1,
              libraries: [],
            }
          : { policy_id: 'draft' }) as T
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    expect(await screen.findByText(copy)).toBeVisible()
    expect(fetchMock).toHaveBeenCalledTimes(sends)
  },
)

it('counts a manual availability change without an elected value', async () => {
  const user = userEvent.setup()
  const field = {
    field: 'description_fill',
    option: 'safe_plain_text',
    target_state: 'missing',
    current_value: null,
    desired_value: null,
    qualified_value: null,
    outcome: 'abstain',
    reason: 'policy_ignored',
    narrowed_for_target: false,
  }
  const policyCommand = vi.fn(async (path: string) =>
    path === 'preview'
      ? {
          active_policy_id: 'policy-active',
          policy_id: 'policy-reviewed',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [
            {
              library: 'Audio',
              affected_categories: ['description_fill'],
              comparisons: [
                {
                  media_kind: 'audiobook',
                  fields: [
                    {
                      active: { ...field, reason: 'manual_review_required' },
                      draft: field,
                      active_destination: 'automatic',
                      draft_destination: 'ignore',
                      changed: true,
                      destination: 'description',
                    },
                  ],
                },
              ],
              cases_total: 1,
              cases_truncated: false,
              current_unapplied_count: 1,
              resolved_policy_id: 'resolved-policy',
              cases: [
                {
                  fields: [field],
                  proposal_set_id: 'proposal-work',
                  report_id: 'report-work',
                  resolved_policy_id: 'resolved-policy',
                  work_label: 'Synthetic Journey',
                },
              ],
            },
          ],
        }
      : { policy_id: 'policy-reviewed' },
  )
  const http: ReviewHttp = {
    ...createHttp(),
    policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
  }
  renderRoute('/policy?section=curation', http)
  const description = await screen.findByRole('region', { name: 'Description' })
  await user.click(within(description).getByRole('button', { name: 'Ignore' }))
  await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
  await screen.findByText('Impact preview ready. The active policy is unchanged.')
  // The draft leaves the field alone where the active policy would not.
  expect(groupedRows()).toEqual(['Synthetic Journey: No change'])
  const row = document.querySelector('#policy-preview-outcomes .write-plan-row')
  if (!row) throw new Error('changed row not shown')
  expect(rowValues(row)).toEqual({
    Current: ['Not set'],
    'Active policy': [
      'No change',
      'No value would be chosen for you, and no more specific reason is known.',
    ],
    Draft: ['No change', 'Set to Ignore.'],
  })
  expect(screen.getByText('Audiobooks: 1 sampled work · 1 field affected')).toBeVisible()
  expect(screen.queryByText('No changes from the draft in this sample')).toBeNull()
})

describe('Policy keyboard focus (#1288)', () => {
  const emptyPreview = {
    active_policy_id: 'policy-active',
    policy_id: 'policy-draft',
    schema_version: 'metadata-policy-preview-v1',
    active_generation: 1,
    libraries: [
      {
        library: 'Empty library',
        affected_categories: [],
        cases: [],
        comparisons: [],
        cases_total: 0,
        cases_truncated: false,
        current_unapplied_count: 0,
        resolved_policy_id: 'resolved-policy',
      },
    ],
  }

  // The page focuses its heading one frame after it mounts, so each test lets
  // the page settle first (#1552).
  const renderIdentity = async (http = createHttp()) => {
    renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await waitFor(() => expect(document.getElementById('policy-heading')).toHaveFocus())
    return title
  }

  it('closes a representation menu onto its trigger when Tab leaves it', async () => {
    const user = userEvent.setup()
    const title = await renderIdentity()
    const trigger = within(title).getByRole('combobox', {
      name: 'Title and subtitle option',
    })
    for (const tab of ['{Tab}', '{Shift>}{Tab}{/Shift}']) {
      await user.click(trigger)
      expect(await screen.findByRole('listbox')).toBeVisible()
      expect(document.activeElement).toHaveAttribute('role', 'option')
      await user.keyboard(tab)
      expect(screen.queryByRole('listbox')).toBeNull()
      expect(trigger).toHaveFocus()
    }
  })

  it('keeps focus on Validate and preview while it runs, then moves it to the preview', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'validate') await new Promise<void>((resolve) => (release = resolve))
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview') return emptyPreview
      return { policy_id: 'policy-valid' }
    })
    const title = await renderIdentity({
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    const validate = screen.getByRole('button', { name: 'Validate and preview' })
    validate.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(validate).toHaveTextContent('Validating…'))
    // The same button, still focused and still in the page, refuses a second press.
    expect(validate).toHaveFocus()
    expect(validate).toBeEnabled()
    expect(validate).toHaveAttribute('aria-disabled', 'true')
    await user.keyboard('{Enter}')
    expect(policyCommand).toHaveBeenCalledTimes(1)
    release()
    expect(
      await screen.findByText('Impact preview ready. The active policy is unchanged.'),
    ).toBeVisible()
    await waitFor(() => expect(document.querySelector('.cm-policy-result')).toHaveFocus())
  })

  it('says a refused validation where focus lands', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (): Promise<unknown> => {
      throw new ApiError(422, 'policy_profile_invalid')
    })
    const title = await renderIdentity({
      ...createHttp(),
      policyCommand: <T,>() => policyCommand() as Promise<T>,
    })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    const validate = screen.getByRole('button', { name: 'Validate and preview' })
    validate.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(document.querySelector('.policy-status')).toHaveFocus())
    expect(validate).toHaveTextContent('Validate and preview')
  })

  // The API gives a transition id no pattern, so the page encodes it as every
  // other path hole is encoded; a raw `/` or `?` would name another route.
  it('encodes the transition id in its retry and dismiss paths', async () => {
    const user = userEvent.setup()
    const transition = {
      schema_version: 'metadata-policy-transition-v2' as const,
      transition_id: 'policy/transition?2',
      from_policy_id: 'policy-a',
      to_policy_id: 'policy-b',
      generation: 2,
      state: 'completed_with_failures',
      completed: 9,
      total: 11,
      failed: 2,
      acknowledged: false,
      origin: 'activation',
      items_present: true,
    }
    const fetchMock = vi.fn<typeof fetch>(async () => Response.json(transition))
    const transport = new ReviewApiClient({
      buildIdentity: 'a'.repeat(64),
      csrf: { current: () => 'b'.repeat(32), renew: async () => 'b'.repeat(32) },
      fetch: fetchMock,
    })
    const policyCommand = vi.fn(async (path: string) => sendThrough(transport, path))
    renderRoute('/policy', {
      ...createHttp(),
      getPolicyTransition: vi.fn(async () => transition as never),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    })
    await user.click(await screen.findByRole('button', { name: 'Retry failed works' }))
    await waitFor(() => expect(policyCommand).toHaveBeenCalledOnce())
    await user.click(await screen.findByRole('button', { name: 'Dismiss update' }))
    await waitFor(() => expect(policyCommand).toHaveBeenCalledTimes(2))
    expect(policyCommand.mock.calls.map(([path]) => path)).toEqual([
      'transitions/policy%2Ftransition%3F2/retry',
      'transitions/policy%2Ftransition%3F2/acknowledge',
    ])
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/metadata-policy/transitions/policy%2Ftransition%3F2/retry',
      '/api/v1/metadata-policy/transitions/policy%2Ftransition%3F2/acknowledge',
    ])
    // Both answers decode as the transition, so neither write is uncertain.
    expect(await screen.findByText('Updated.')).toBeVisible()
    expect(screen.queryByText(/No answer came back/u)).toBeNull()
  })

  it('keeps focus through a reconciliation retry, then moves it to the transition notice', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    let retried = false
    const transition = {
      schema_version: 'metadata-policy-transition-v2' as const,
      transition_id: 'policy_transition_2',
      from_policy_id: 'policy-a',
      to_policy_id: 'policy-b',
      generation: 2,
      state: 'completed_with_failures',
      completed: 9,
      total: 11,
      failed: 2,
      acknowledged: false,
      origin: 'activation',
      items_present: true,
    }
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      await new Promise<void>((resolve) => (release = resolve))
      retried = true
      return { ...transition, state: 'processing', failed: 0, path }
    })
    renderRoute('/policy', {
      ...createHttp(),
      getPolicyTransition: vi.fn(
        async () =>
          (retried ? { ...transition, state: 'processing', failed: 0 } : transition) as never,
      ),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    })
    const retry = await screen.findByRole('button', { name: 'Retry failed works' })
    await focusSettled()
    retry.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(retry).toHaveAttribute('aria-disabled', 'true'))
    expect(retry).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(policyCommand).toHaveBeenCalledTimes(1)
    release()
    const notice = await screen.findByRole('region', { name: 'Policy activation progress' })
    await waitFor(() => expect(notice).toHaveFocus())
    expect(
      await within(notice).findByRole('heading', { name: 'Applying updated policy' }),
    ).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry failed works' })).toBeNull()
  })

  it('moves focus to the finish message when a retry reconciles the notice away', async () => {
    const user = userEvent.setup()
    let retried = false
    const transition = {
      schema_version: 'metadata-policy-transition-v2' as const,
      transition_id: 'policy_transition_2',
      from_policy_id: 'policy-a',
      to_policy_id: 'policy-b',
      generation: 2,
      state: 'completed_with_failures',
      completed: 9,
      total: 11,
      failed: 2,
      acknowledged: false,
      origin: 'activation',
      items_present: true,
    }
    const reconciled = { ...transition, state: 'completed', completed: 11, failed: 0 }
    const policyCommand = vi.fn(async (): Promise<unknown> => {
      retried = true
      return reconciled
    })
    renderRoute('/policy', {
      ...createHttp(),
      getPolicyTransition: vi.fn(async () => (retried ? reconciled : transition) as never),
      policyCommand: <T,>() => policyCommand() as Promise<T>,
    })
    const retry = await screen.findByRole('button', { name: 'Retry failed works' })
    await focusSettled()
    retry.focus()
    await user.keyboard('{Enter}')
    await waitFor(() =>
      expect(screen.queryByRole('region', { name: 'Policy activation progress' })).toBeNull(),
    )
    await waitFor(() => expect(document.querySelector('.cm-policy-finish-message')).toHaveFocus())
    // The emptied status region can no longer take focus at all.
    expect(document.querySelector('section:not([class]):not([aria-label])')).not.toHaveAttribute(
      'tabindex',
    )
  })

  it('moves focus to the finish message when a retried transition finishes later', async () => {
    const user = userEvent.setup()
    let reads = 0
    let retried = false
    const transition = {
      schema_version: 'metadata-policy-transition-v2' as const,
      transition_id: 'policy_transition_2',
      from_policy_id: 'policy-a',
      to_policy_id: 'policy-b',
      generation: 2,
      state: 'completed_with_failures',
      completed: 9,
      total: 11,
      failed: 2,
      acknowledged: false,
      origin: 'activation',
      items_present: true,
    }
    const processing = { ...transition, state: 'processing', failed: 0 }
    const reconciled = { ...transition, state: 'completed', completed: 11, failed: 0 }
    const policyCommand = vi.fn(async (): Promise<unknown> => {
      retried = true
      return processing
    })
    renderRoute('/policy', {
      ...createHttp(),
      // The first read after the retry is still processing; the poll after it
      // finds the transition finished, which no longer shows a notice.
      getPolicyTransition: vi.fn(
        async () => (!retried ? transition : reads++ === 0 ? processing : reconciled) as never,
      ),
      policyCommand: <T,>() => policyCommand() as Promise<T>,
    })
    const retry = await screen.findByRole('button', { name: 'Retry failed works' })
    await focusSettled()
    retry.focus()
    await user.keyboard('{Enter}')
    const notice = await screen.findByRole('region', { name: 'Policy activation progress' })
    await waitFor(() => expect(notice).toHaveFocus())
    await waitFor(
      () => expect(screen.queryByRole('region', { name: 'Policy activation progress' })).toBeNull(),
      { timeout: 4_000 },
    )
    await waitFor(() => expect(document.querySelector('.cm-policy-finish-message')).toHaveFocus())
  })

  it('describes the activation review by its write-permission line', async () => {
    const user = userEvent.setup()
    const policyCommand = vi.fn(async (path: string): Promise<unknown> => {
      if (path === 'drafts') return { policy_id: 'policy-draft' }
      if (path === 'preview') return emptyPreview
      return { policy_id: 'policy-valid' }
    })
    const title = await renderIdentity({
      ...createHttp(),
      policyCommand: <T,>(path: string) => policyCommand(path) as Promise<T>,
    })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    const review = await screen.findByRole('group', { name: 'Review policy activation' })
    await waitFor(() => expect(review).toHaveFocus())
    expect(review).toHaveAccessibleDescription(/write permission/iu)
  })
})

// A tab left on the previous build: a read or save that meets the newer build
// offers the reload instead of a retry that cannot succeed, and a retry hands
// focus to what replaced its control (#1742).
describe('Description preferences on an earlier build (#1742)', () => {
  const reloadName = 'Reload'
  const staleLead = (region: HTMLElement, lead: string) => {
    const element = within(region).getByText(lead, { exact: false })
    expect(element).not.toHaveAttribute('role')
    expect(element.closest('[role="alert"]')).toBeNull()
    return element
  }

  it('offers the reload when the first read meets a newer build', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => {
      throw new BuildMismatchError()
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    await within(region).findByRole('button', { name: reloadName })
    expect(staleLead(region, 'Description preferences were not loaded.')).toBeVisible()
    expect(within(region).queryByRole('button', { name: 'Retry preferences' })).toBeNull()
    expect(within(region).queryByText('Description preferences could not be loaded.')).toBeNull()
  })

  it.each(['mismatch', 'success'] as const)(
    'moves focus to what replaces Retry preferences after a %s',
    async (outcome) => {
      const user = userEvent.setup()
      const http = createHttp()
      let reads = 0
      http.getSettings = vi.fn(async () => {
        reads += 1
        if (reads === 1) throw new ApiError(503, 'settings_unavailable')
        if (outcome === 'mismatch') throw new BuildMismatchError()
        return view()
      })
      renderRoute('/policy?section=curation', http)
      const region = await screen.findByRole('region', { name: 'Description advice' })
      // An ordinary failure keeps its alert and retry.
      const alert = await within(region).findByRole('alert')
      expect(alert).toHaveTextContent('Description preferences could not be loaded.')
      await focusSettled()
      await user.click(within(alert).getByRole('button', { name: 'Retry preferences' }))
      if (outcome === 'mismatch') {
        const reload = await within(region).findByRole('button', { name: reloadName })
        await waitFor(() => expect(reload).toHaveFocus())
        staleLead(region, 'Description preferences were not loaded.')
      } else {
        await within(region).findByRole('group', { name: 'Remove marketing material' })
        await waitFor(() =>
          expect(within(region).getByRole('heading', { name: 'Description advice' })).toHaveFocus(),
        )
      }
      expect(document.body).not.toHaveFocus()
    },
  )

  it('keeps focus off the page while Retry preferences reads', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let release: () => void = () => undefined
    let reads = 0
    http.getSettings = vi.fn(async () => {
      reads += 1
      if (reads === 1) throw new ApiError(503, 'settings_unavailable')
      await new Promise<void>((resolve) => {
        release = resolve
      })
      return view()
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    const alert = await within(region).findByRole('alert')
    await focusSettled()
    await user.click(within(alert).getByRole('button', { name: 'Retry preferences' }))
    // A first-read retry renders the loading line in place of the button.
    await within(region).findByText('Loading description preferences…')
    const heading = within(region).getByRole('heading', { name: 'Description advice' })
    expect(heading).toHaveFocus()
    expect(document.body).not.toHaveFocus()
    release()
    await within(region).findByRole('group', { name: 'Remove marketing material' })
    await waitFor(() => expect(heading).toHaveFocus())
  })

  const editMarketing = async (region: HTMLElement) => {
    const marketing = await within(region).findByRole('group', {
      name: 'Remove marketing material',
    })
    await userEvent.setup().click(within(marketing).getByRole('button', { name: 'Off' }))
  }

  it('holds Save and offers the reload when a save meets a newer build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async () => {
      throw new BuildMismatchError()
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    await editMarketing(region)
    const save = within(region).getByRole('button', { name: 'Save description preferences' })
    await user.click(save)
    await within(region).findByRole('button', { name: reloadName })
    staleLead(region, 'Description preferences were not saved.')
    expect(
      within(region).queryByRole('button', { name: 'Reload description preferences' }),
    ).toBeNull()
    expect(within(region).queryByRole('alert')).toBeNull()
    expect(save).toHaveAttribute('aria-disabled', 'true')
    await user.click(save)
    expect(http.writeSettings).toHaveBeenCalledOnce()
    // An edit after the mismatch does not offer a save that cannot succeed.
    const praise = within(region).getByRole('group', {
      name: 'Remove pull quotes and author praise',
    })
    await user.click(within(praise).getByRole('button', { name: 'Off' }))
    expect(save).toHaveAttribute('aria-disabled', 'true')
    expect(within(region).getByRole('button', { name: reloadName })).toBeVisible()
    await user.click(save)
    expect(http.writeSettings).toHaveBeenCalledOnce()
  })

  it('says no answer came back for the save when the reload after an uncertain save meets a newer build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let saved = false
    http.getSettings = vi.fn(async () => {
      if (saved) throw new BuildMismatchError()
      return view()
    })
    http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async () => {
      saved = true
      throw new ApiError(503, 'settings_unavailable')
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    await editMarketing(region)
    await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))
    await within(region).findByRole('button', { name: reloadName })
    staleLead(region, 'No answer came back for the description preferences save.')
    expect(within(region).queryByText(/were reloaded/u)).toBeNull()
    expect(
      within(region).queryByText('Saved preferences could not be loaded.', { exact: false }),
    ).toBeNull()
    expect(within(region).queryByRole('alert')).toBeNull()
  })

  it('moves focus to the reload when the owner reloads refused preferences on an earlier build', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let refused = false
    http.getSettings = vi.fn(async () => {
      if (refused) throw new BuildMismatchError()
      return view()
    })
    http.writeSettings = vi.fn<ReviewHttp['writeSettings']>(async () => {
      refused = true
      throw new ApiError(409, 'stale')
    })
    renderRoute('/policy?section=curation', http)
    const region = await screen.findByRole('region', { name: 'Description advice' })
    await editMarketing(region)
    await user.click(within(region).getByRole('button', { name: 'Save description preferences' }))
    await user.click(
      await within(region).findByRole('button', { name: 'Reload description preferences' }),
    )
    const reload = await within(region).findByRole('button', { name: reloadName })
    staleLead(region, 'Saved preferences were not loaded.')
    await waitFor(() => expect(reload).toHaveFocus())
    expect(document.body).not.toHaveFocus()
  })
})

// Current covers names Taste profile's Switching, which it changes, and links
// to it; the link lands on Switching (#1372 PR 5, G1).
it.each([
  ['suggest_only', 'Suggest only'],
  ['automatic', 'Automatic'],
] as const)('names Switching by taste as %s and links to it', async (value, label) => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  http.getSettings = vi.fn(async () => ({
    ...initial,
    document: {
      ...initial.document,
      cover_preferences: { ...initial.document.cover_preferences, taste_switching: value },
    },
  }))
  const { router } = renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  // The value is the link, in the control column; the row's name is plain
  // text like the other rows' names, and names the link with it (#2015).
  const link = await within(region).findByRole('link', { name: `Switching by taste ${label}` })
  expect(link).toHaveAttribute('href', '/library?lens=all&view=covers&tab=taste#taste-switching')
  expect(link).toHaveTextContent(label)
  expect(link.closest('.settings-field-control')).not.toBeNull()
  const row = link.closest('.settings-field-row')
  expect(row).toHaveTextContent(`Switching by taste${label}`)
  expect(within(region).getAllByRole('link')).toEqual([link])
  // The row follows the three choices, before the edition's cover.
  const protection = within(region).getByRole('group', { name: 'Replace a current cover' })
  expect(protection.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  await user.click(link)
  await waitFor(() => expect(router.state.location.hash).toBe('taste-switching'))
  expect(router.state.location.search).toEqual({ lens: 'all', view: 'covers', tab: 'taste' })
})

// Never puts Switching by taste back to Suggest only in the same save, and
// while Never is stored Policy names Suggest only, the setting in force
// (#1372 PR 5, Q10).
it('saves Never with Switching by taste back to Suggest only', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const initial = view()
  const automatic = {
    ...initial,
    document: {
      ...initial.document,
      cover_preferences: {
        ...initial.document.cover_preferences,
        taste_switching: 'automatic' as const,
      },
    },
  }
  http.getSettings = vi.fn(async () => automatic)
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  const protection = await within(region).findByRole('group', { name: 'Replace a current cover' })
  await user.click(within(protection).getByRole('button', { name: 'Never' }))
  await user.click(within(region).getByRole('button', { name: 'Save cover settings' }))
  await waitFor(() => expect(http.writeSettings).toHaveBeenCalledTimes(1))
  expect(vi.mocked(http.writeSettings).mock.calls[0]?.[0].document.cover_preferences).toEqual({
    ...automatic.document.cover_preferences,
    current_protection: 'proposals_only',
    taste_switching: 'suggest_only',
  })
})

it('names Suggest only for Switching by taste while Never is stored with Automatic', async () => {
  const http = createHttp()
  const initial = view()
  http.getSettings = vi.fn(async () => ({
    ...initial,
    authority: 'file' as const,
    document: {
      ...initial.document,
      cover_preferences: {
        ...initial.document.cover_preferences,
        current_protection: 'proposals_only' as const,
        taste_switching: 'automatic' as const,
      },
    },
  }))
  renderRoute('/policy?section=curation', http)
  const region = await screen.findByRole('region', { name: 'Current covers' })
  const link = await within(region).findByRole('link', { name: 'Switching by taste Suggest only' })
  expect(link.closest('.settings-field-row')).toHaveTextContent('Switching by tasteSuggest only')
})

// Taste profile's Never line links to #current-covers: focus lands on the
// section's heading (#1372 PR 5).
it('focuses Current covers when the address names it', async () => {
  window.history.replaceState({}, '', '/policy?section=curation#current-covers')
  try {
    renderRoute('/policy?section=curation#current-covers', createHttp())
    const heading = await screen.findByRole('heading', { name: 'Current covers' })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(heading.scrollIntoView).toHaveBeenCalledWith({ block: 'start' })
  } finally {
    window.history.replaceState({}, '', '/')
  }
})

// Status-truth check (25 Dec 2026): the Policy sidebar's safety
// lines read against the posture and safety state they claim.
describe('Policy safety lines say what is true', () => {
  const automaticPosture = vi.fn(async (): Promise<PreviewPostureView> => ({
    schema_version: 'preview-posture-v1',
    posture: 'automatic',
    authority: 'decision_only',
    can_leave_preview: false,
  }))
  const openSummary = async () => {
    await screen.findByRole('heading', { name: 'Library policy' })
    const summary = screen
      .getByText(/^(?:Preview mode is on|Automatic is on|Automatic is off)$/u)
      .closest('summary')
    if (!summary) throw new Error('Safety summary missing')
    await userEvent.setup().click(summary)
    return summary
  }

  // In Automatic, each Preview outcome is the input of the automatic
  // decisions recorded with it in the same transaction
  // (metadata_reports.persist_shadow_outcome), so a result listed then may
  // have been decided and written.
  it('does not say recent Preview results were not decided while Automatic decides from them', async () => {
    renderRoute('/policy', {
      ...createHttp(),
      getPreviewPosture: automaticPosture,
      getPreviewSample: vi.fn(async () => ({
        schema_version: 'preview-outcome-sample-v2',
        authority: 'none',
        items: [{} as never],
        next_cursor: null,
        none_decided: false,
      })),
    } as ReviewHttp)
    await openSummary()
    expect(await screen.findByText(/recent Preview result/u)).toBeInTheDocument()
    expect(screen.queryByText(/None was decided or written\./u)).toBeNull()
  })

  // Back in Preview after Automatic, the listed results may include ones
  // Automatic decided before the switch; the server says so (#2612).
  const previewPosture = vi.fn(async (): Promise<PreviewPostureView> => ({
    schema_version: 'preview-posture-v1',
    posture: 'preview',
    authority: 'none',
    can_leave_preview: false,
  }))
  const previewSample = (noneDecided: boolean) =>
    vi.fn(async () => ({
      schema_version: 'preview-outcome-sample-v2',
      authority: 'none',
      items: [{} as never, {} as never],
      next_cursor: null,
      none_decided: noneDecided,
    }))

  it('does not say none was decided in Preview when Automatic decided a listed result', async () => {
    renderRoute('/policy', {
      ...createHttp(),
      getPreviewPosture: previewPosture,
      getPreviewSample: previewSample(false),
    } as ReviewHttp)
    await openSummary()
    expect(await screen.findByText('2 recent Preview results.')).toBeInTheDocument()
    expect(screen.queryByText(/None was decided or written\./u)).toBeNull()
  })

  it('says none was decided in Preview when Automatic decided no listed result', async () => {
    renderRoute('/policy', {
      ...createHttp(),
      getPreviewPosture: previewPosture,
      getPreviewSample: previewSample(true),
    } as ReviewHttp)
    await openSummary()
    expect(
      await screen.findByText('2 recent Preview results. None was decided or written.'),
    ).toBeInTheDocument()
  })

  // While paused or held, recording leaves the work for you
  // (decisions._record_automatic_outcomes): Automatic records nothing (#2614).
  it.each([
    [
      'paused',
      { paused: true, global_suspension: null, category_suspensions: {} },
      'Automatic is paused',
      'Automatic records no choices while it is paused. The fields it would decide need your choice.',
    ],
    [
      'paused and held',
      {
        paused: true,
        global_suspension: 'automatic_authority_failed',
        category_suspensions: {},
      },
      'Automatic is paused',
      'Automatic records no choices while it is paused. The fields it would decide need your choice.',
    ],
    [
      'held',
      {
        paused: false,
        global_suspension: 'automatic_authority_failed',
        category_suspensions: {},
      },
      'Automatic is held',
      'Automatic records no choices while it is held. The fields it would decide need your choice.',
    ],
    [
      'neither paused nor held',
      { paused: false, global_suspension: null, category_suspensions: {} },
      'Automatic is on',
      'Automatic records choices. Writing them needs your write permission.',
    ],
  ] as const)(
    'says what Automatic records while %s (#2614)',
    async (_state, safety, title, line) => {
      renderRoute('/policy', {
        ...createHttp(),
        getPreviewPosture: automaticPosture,
        getAutomaticSafety: vi.fn(async () => safety),
      })
      await screen.findByRole('heading', { name: 'Library policy' })
      const summary = (await screen.findByText(title, { selector: 'strong' })).closest('summary')
      if (!summary) throw new Error('Safety summary missing')
      await userEvent.setup().click(summary)
      expect(summary).toHaveTextContent(new RegExp(`^${title}$`, 'u'))
      expect(await screen.findByText(line)).toBeVisible()
    },
  )
})

it.each(['success', 'returned', 'newer', 'refused', 'uncertain'] as const)(
  'reconciles the Policy draft after an off-route %s activation',
  async (outcome) => {
    const user = userEvent.setup()
    const http = createHttp()
    let active = await http.getPolicyState()
    let reviewed: PolicyDraft | undefined
    http.getPolicyState = vi.fn(async () => active)
    http.policyCommand = async <T,>(path: string) =>
      ({ policy_id: path === 'drafts' ? 'policy-draft' : 'policy-valid' }) as T
    http.previewPolicy = vi.fn<ReviewHttp['previewPolicy']>(
      async (draft): Promise<PolicyPreviewView> => {
        reviewed = draft
        return {
          active_policy_id: 'policy-1',
          policy_id: 'policy-draft',
          schema_version: 'metadata-policy-preview-v1',
          active_generation: 1,
          libraries: [],
          rich_qualification: [],
        }
      },
    )
    let finish!: () => void
    http.activatePolicy = vi.fn<ReviewHttp['activatePolicy']>(async () => {
      await new Promise<void>((resolve) => {
        finish = resolve
      })
      if (outcome === 'refused') throw new ApiError(422, 'policy_validation')
      if (outcome === 'uncertain') throw new AmbiguousMutationError()
      if (!reviewed) throw new Error('No reviewed policy')
      active = { ...active, policy_id: 'policy-draft', profile: reviewed }
      return {
        schema_version: 'metadata-policy-activation-v2',
        policy_id: 'policy-draft',
        transition: null,
      }
    })
    const { queryClient } = renderRoute('/policy?section=identity', http)
    const title = await screen.findByRole('region', { name: 'Title and subtitle' })
    await user.click(within(title).getByRole('button', { name: 'Ignore' }))
    await user.click(screen.getByRole('button', { name: 'Validate and preview' }))
    await user.click(await screen.findByRole('button', { name: 'Review activation' }))
    await user.click(screen.getByRole('button', { name: 'Activate policy' }))
    await waitFor(() => expect(http.activatePolicy).toHaveBeenCalledOnce())
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await screen.findByRole('heading', { name: 'Library', level: 1 })
    if (outcome === 'newer') {
      await user.click(screen.getByRole('link', { name: 'Policy' }))
      const newerTitle = await screen.findByRole('region', { name: 'Title and subtitle' })
      await user.click(within(newerTitle).getByRole('button', { name: 'Ask me' }))
      const authors = screen.getByRole('region', { name: 'Authors and narrators' })
      await user.click(within(authors).getByRole('button', { name: 'Ignore' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
    }
    if (outcome === 'returned') {
      await user.click(screen.getByRole('link', { name: 'Policy' }))
      await screen.findByRole('region', { name: 'Title and subtitle' })
    }
    await act(async () => finish())
    await waitFor(() => expect(queryClient.isMutating()).toBe(0))
    const link = screen.getByRole('link', { name: 'Policy' })
    if (outcome === 'success' || outcome === 'returned')
      await waitFor(() => expect(link).not.toHaveAccessibleDescription())
    else expect(link).toHaveAccessibleDescription('Unsaved draft in this tab')
    if (outcome === 'returned') {
      expect(screen.getByRole('button', { name: 'Validate and preview' })).toBeDisabled()
      expect(screen.queryByRole('button', { name: 'Discard changes' })).toBeNull()
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      await user.click(screen.getByRole('link', { name: 'Policy' }))
      const restored = await screen.findByRole('region', { name: 'Title and subtitle' })
      expect(within(restored).getByRole('button', { name: 'Ignore' })).toHaveAttribute(
        'aria-pressed',
        'true',
      )
      expect(screen.getByRole('link', { name: 'Policy' })).not.toHaveAccessibleDescription()
    }
    if (outcome === 'newer') {
      await user.click(link)
      const authors = await screen.findByRole('region', { name: 'Authors and narrators' })
      expect(within(authors).getByRole('button', { name: 'Ignore' })).toHaveAttribute(
        'aria-pressed',
        'true',
      )
      expect(screen.getByRole('link', { name: 'Policy' })).toHaveAccessibleDescription(
        'Unsaved draft in this tab',
      )
    }
  },
)

it('shows active rules and automatic prepared work separately from human choices and draft edits (#3057)', async () => {
  const user = userEvent.setup()
  const data = activity({
    configured_libraries: [
      {
        connection: 'abs',
        library: 'books',
        prepared: { automatic: 4, human: 2, total: 6, stale_manifest: 1 },
      },
    ],
  })
  const http = createHttp()
  vi.spyOn(http, 'policyCommand')
  vi.mocked(http.getPolicyState).mockResolvedValue(
    await answeringClient(policyProfile()).getPolicyState(),
  )
  vi.mocked(http.getActivityConsent).mockResolvedValue(consentOf(data))
  vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue({
    ...permissionReadiness(data),
    plan: {
      total: 5,
      groups: [
        {
          library: 'books',
          destination: 'title',
          kind: 'automatic',
          count: 3,
          rows: [
            {
              work: 'River Songs',
              authors: 'A. Vale',
              current: 'River Songs: A History',
              new: 'River Songs',
              reason: 'Separate title and subtitle',
              sources: [],
            },
          ],
        },
        {
          library: 'books',
          destination: 'title',
          kind: 'human',
          count: 2,
          rows: [
            {
              work: 'Human choice',
              authors: 'B. Vale',
              current: 'Before',
              new: 'After',
              reason: 'Your choice',
              sources: [],
            },
          ],
        },
      ],
    },
  })
  const { queryClient } = renderRoute('/policy', http)
  expect(await screen.findByText('3 automatic changes prepared.')).toBeVisible()
  expect(screen.getByText('2 prepared changes were chosen by you.')).toBeVisible()
  expect(screen.getByText('Writes are off.')).toBeVisible()
  expect(screen.getByText('12 of 14 field rules use Automatic in the active policy.')).toBeVisible()
  const activeCount = screen.getByText(
    /of 14 field rules use Automatic in the active policy/u,
  ).textContent
  const title = await screen.findByRole('region', { name: 'Title and subtitle' })
  await user.click(within(title).getByRole('button', { name: 'Ignore' }))
  expect(screen.getByText(activeCount)).toBeVisible()
  expect(http.getActivityPermissionReadiness).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: 'See changes' }))
  const plan = await screen.findByRole('region', { name: 'Prepared automatic changes' })
  expect(
    within(plan).getByRole('heading', { level: 2, name: 'Prepared automatic changes' }),
  ).toBeInTheDocument()
  expect(within(plan).getByRole('heading', { level: 3, name: 'books · Title' })).toBeVisible()
  expect(await within(plan).findByText('River Songs: A History')).toBeVisible()
  expect(within(plan).getByText('Current')).toBeVisible()
  expect(within(plan).getByText('New')).toBeVisible()
  expect(within(plan).queryByText('Human choice')).toBeNull()
  expect(within(plan).getByText(/2 more changes are not shown/u)).toBeVisible()
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['activity'] })
  })
  expect(http.getActivityPermissionReadiness).toHaveBeenCalledOnce()
  expect(http.policyCommand).not.toHaveBeenCalled()
  expect(http.activityCommand).not.toHaveBeenCalled()
  expect(
    screen.getByRole('link', { name: 'Review write permissions in Activity' }),
  ).toHaveAttribute('href', expect.stringContaining('#activity-consent'))
})

it('reviews the return from Preview before sending its existing command (#3057)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.spyOn(http, 'policyCommand')
  vi.mocked(http.getPreviewPosture).mockResolvedValue({
    schema_version: 'preview-posture-v1',
    posture: 'preview',
    authority: 'none',
    can_leave_preview: false,
  })
  renderRoute('/policy', http)
  const summary = (await screen.findByText('Preview mode is on')).closest('summary')
  if (!summary) throw new Error('Safety summary missing')
  await user.click(summary)
  expect(screen.queryByRole('button', { name: 'Turn on Automatic' })).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  const review = screen.getByRole('region', { name: 'Review return to Automatic' })
  expect(within(review).getByText(/Existing results will be reconsidered/u)).toBeVisible()
  expect(
    within(review).getByText(/Writes are off.*Turning on Automatic grants no write permission/u),
  ).toBeVisible()
  expect(http.policyCommand).not.toHaveBeenCalled()
  await user.click(within(review).getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('region', { name: 'Review return to Automatic' })).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  await user.click(screen.getByRole('button', { name: 'Turn on Automatic' }))
  expect(http.policyCommand).toHaveBeenCalledWith('preview-mode/confirm-automatic', undefined)
  expect(http.activityCommand).not.toHaveBeenCalled()
})

it('holds the return to Automatic while the read of write permission is paused offline', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.mocked(http.getPreviewPosture).mockResolvedValue({
    schema_version: 'preview-posture-v1',
    posture: 'preview',
    authority: 'none',
    can_leave_preview: false,
  })
  const { queryClient } = renderRoute('/policy', http)
  const summary = (await screen.findByText('Preview mode is on')).closest('summary')
  if (!summary) throw new Error('Safety summary missing')
  await user.click(summary)
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  const turnOn = screen.getByRole('button', { name: 'Turn on Automatic' })
  await waitFor(() => expect(turnOn).toBeEnabled())
  onlineManager.setOnline(false)
  try {
    act(() => {
      void queryClient.invalidateQueries({ queryKey: ['activity', 'policy-summary'] })
    })
    await waitFor(() => expect(turnOn).toBeDisabled())
  } finally {
    act(() => onlineManager.setOnline(true))
  }
  await waitFor(() => expect(turnOn).toBeEnabled())
})

it('keeps the mode panel open, and focus on its line, through each change of mode', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const posture = (posture: 'automatic' | 'preview') => ({
    schema_version: 'preview-posture-v1' as const,
    posture,
    authority: 'none' as const,
    can_leave_preview: false as const,
  })
  const answer = vi.mocked(http.getPreviewPosture)
  answer.mockResolvedValue(posture('automatic'))
  const send = http.policyCommand
  http.policyCommand = vi.fn<ReviewHttp['policyCommand']>(async (action, body) => {
    answer.mockResolvedValue(posture(action === 'preview-mode/enter' ? 'preview' : 'automatic'))
    return send(action, body)
  })
  renderRoute('/policy', http)
  await user.click(await screen.findByText('Automatic is on'))
  const panel = screen.getByRole('button', { name: 'Enter Preview mode' }).closest('details')
  const line = panel?.querySelector('summary')
  await user.click(screen.getByRole('button', { name: 'Enter Preview mode' }))
  expect(await screen.findByText('Preview mode is on')).toBeVisible()
  await waitFor(() => expect(line).toHaveFocus())
  expect(panel).toHaveAttribute('open')
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  await user.click(screen.getByRole('button', { name: 'Turn on Automatic' }))
  expect(await screen.findByText('Automatic is on')).toBeVisible()
  await waitFor(() => expect(line).toHaveFocus())
  expect(panel).toHaveAttribute('open')
  await user.click(screen.getByRole('button', { name: 'Enter Preview mode' }))
  await screen.findByText('Preview mode is on')
  expect(screen.queryByRole('region', { name: 'Review return to Automatic' })).toBeNull()
})

it('keeps unavailable counts distinct from empty and retries the read (#3057)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.spyOn(http, 'policyCommand')
  vi.mocked(http.getActivityConsent).mockRejectedValueOnce(new ApiError(503, 'persistence'))
  vi.mocked(http.getActivityPermissionReadiness).mockRejectedValueOnce(
    new ApiError(503, 'persistence'),
  )
  renderRoute('/policy', http)
  expect(await screen.findByText('Write status is unavailable.')).toBeVisible()
  expect(screen.getByText('Prepared automatic changes are unavailable.')).toBeVisible()
  expect(screen.queryByText('No automatic changes are prepared.')).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Retry write status and counts' }))
  expect(await screen.findByText('No automatic changes are prepared.')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'See changes' }))
  expect(await screen.findByText('Prepared changes could not be loaded.')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Retry prepared changes' }))
  expect(await screen.findByText(/These use the active policy/u)).toBeVisible()
  expect(http.activityCommand).not.toHaveBeenCalled()
})

it('offers reload instead of stale prepared values when the build changes (#3057)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.spyOn(http, 'policyCommand')
  vi.mocked(http.getActivityPermissionReadiness).mockRejectedValue(new BuildMismatchError())
  renderRoute('/policy', http)
  await user.click(await screen.findByRole('button', { name: 'See changes' }))
  expect(
    await screen.findByText(/Current prepared changes and write status could not be loaded/u),
  ).toBeVisible()
  expect(screen.getByRole('button', { name: /Reload/u })).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Retry prepared changes' })).toBeNull()
})

it.each([false, true])(
  'keeps mixed write permission independent of Automatic pause (writes paused: %s) (#3057)',
  async (paused) => {
    const http = createHttp()
    vi.mocked(http.getPreviewPosture).mockResolvedValue({
      schema_version: 'preview-posture-v1',
      posture: 'automatic',
      authority: 'decision_only',
      can_leave_preview: false,
    })
    vi.mocked(http.getAutomaticSafety).mockResolvedValue({
      paused: true,
      global_suspension: null,
      category_suspensions: {},
    })
    vi.mocked(http.getActivityConsent).mockResolvedValue(
      consentOf(
        activity({
          paused,
          configured_libraries: ['fiction', 'history', 'held'].map((library) => ({
            connection: 'abs',
            library,
            prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
          })),
          capabilities: ['fiction', 'history', 'held'].map((library) => ({
            connection: 'abs',
            library,
            state: 'partially_allowed',
            destinations: [
              {
                destination: 'title',
                state: library === 'held' ? 'field_unavailable' : 'allowed',
                consented: library !== 'history',
                prepared: 0,
              },
            ],
          })),
        }),
      ),
    )
    renderRoute('/policy', http)
    expect(await screen.findByText('Automatic is paused')).toBeVisible()
    expect(
      await screen.findByText(
        `Writes are ${paused ? 'paused' : 'on'} for fiction. history needs permission. Writes to held are held.`,
      ),
    ).toBeVisible()
  },
)

it('does not confirm Automatic while its permission review is unavailable (#3057)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  vi.spyOn(http, 'policyCommand')
  vi.mocked(http.getPreviewPosture).mockResolvedValue({
    schema_version: 'preview-posture-v1',
    posture: 'preview',
    authority: 'none',
    can_leave_preview: false,
  })
  vi.mocked(http.getActivityConsent).mockRejectedValue(new ApiError(503, 'persistence'))
  renderRoute('/policy', http)
  const summary = (await screen.findByText('Preview mode is on')).closest('summary')
  if (!summary) throw new Error('Missing safety summary')
  await user.click(summary)
  await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
  const review = screen.getByRole('region', { name: 'Review return to Automatic' })
  expect(within(review).getByRole('button', { name: 'Turn on Automatic' })).toBeDisabled()
  expect(review).toHaveFocus()
  expect(http.policyCommand).not.toHaveBeenCalled()
  await user.click(within(review).getByRole('button', { name: 'Cancel' }))
  expect(screen.getByRole('button', { name: 'Review return to Automatic' })).toHaveFocus()
})

it('starts Policy at its heading and keeps chapter navigation explicit (#3057)', async () => {
  const user = userEvent.setup()
  renderRoute('/policy')
  const heading = await screen.findByRole('heading', { name: 'Library policy' })
  await waitFor(() => expect(heading).toHaveFocus())
  expect(window.scrollTo).toHaveBeenCalledWith({ top: 0 })
  await user.click(
    within(screen.getByRole('navigation', { name: 'Policy chapters' })).getByRole('button', {
      name: 'Publication',
    }),
  )
  await waitFor(() => expect(document.getElementById('policy-publication')).toHaveFocus())
})

it.each(['allowed', 'field_unavailable'] as const)(
  'names partial field permission in summary and Automatic review: %s (#3057)',
  async (state) => {
    const user = userEvent.setup()
    const http = createHttp()
    vi.mocked(http.getPreviewPosture).mockResolvedValue({
      schema_version: 'preview-posture-v1',
      posture: 'preview',
      authority: 'none',
      can_leave_preview: false,
    })
    vi.mocked(http.getActivityConsent).mockResolvedValue(
      consentOf(
        activity({
          paused: true,
          configured_libraries: [
            {
              connection: 'abs',
              library: 'books',
              prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
            },
          ],
          capabilities: [
            {
              connection: 'abs',
              library: 'books',
              state: 'partially_allowed',
              destinations: [
                { destination: 'title', state: 'allowed', consented: true, prepared: 1 },
                { destination: 'cover', state, consented: false, prepared: 1 },
              ],
            },
          ],
        }),
      ),
    )
    renderRoute('/policy', http)
    const copy =
      state === 'allowed'
        ? 'Writes are paused for books. books: Cover needs write permission.'
        : 'Writes are paused for books. books: writes to Cover are held.'
    expect(await screen.findByText(copy)).toBeVisible()
    const summary = screen.getByText('Preview mode is on').closest('summary')
    if (!summary) throw new Error('Missing summary')
    await user.click(summary)
    await user.click(screen.getByRole('button', { name: 'Review return to Automatic' }))
    expect(
      within(screen.getByRole('region', { name: 'Review return to Automatic' })).getByText((text) =>
        text.startsWith(copy),
      ),
    ).toBeVisible()
  },
)
