import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AmbiguousMutationError,
  CsrfRenewedError,
  ApiError,
  BuildMismatchError,
  settingsAudibleMarketplaceOrder,
  settingsEndpointNamesHost,
  settingsEndpointValid,
  settingsIntegerValid,
  settingsOpenLibraryEmailValid,
  settingsLocalLibraryNameValid,
  settingsProviderKeyRequired,
  settingsProviderKeyless,
  settingsSecretValid,
  settingsTextValid,
  UncertainMutationError,
} from '../src/api/http'
import type {
  PreparationView,
  ReviewHttp,
  ReviewerAccessView,
  ReviewerLabAccessView,
  ReviewerSpendingView,
  SettingsView,
  SettingsWrite,
} from '../src/api/http'
import { coverReviewerLabel } from '../src/labels'
import { formatDate, formatWhen } from '../src/dates'
import {
  createHttp as createBaseHttp,
  idlePreparation,
  noLimitSpending,
  renderRoute,
  loadRouteModules,
} from './fixtures'
import labsWire from './wire/get-reviewer-access-labs.200.json'
import { document, savedDocument, view } from './settingsFixtures'

beforeAll(loadRouteModules)

const reviewerView: ReviewerAccessView = {
  schema_version: 'reviewer-access-view-v8',
  taste_mapping: null,
  taste_metadata: null,
  taste_daily_requests: 8,
  taste_recommendations: ['anthropic/claude-sonnet-5.5'],
  judge_mapping: null,
  judge_metadata: null,
  judge_daily_requests: 5_000,
  cover_daily_requests: 4_000,
  description_daily_requests: 3_000,
  judge_recommendations: ['openai/gpt-6-luna'],
  cover_metadata: null,
  cost_evidence: { models: [] },
  revision: 3,
  mapping: null,
  description_mapping: null,
  description_metadata: null,
  description: null,
  openrouter_key_configured: false,
  openrouter: {
    engine: 'openrouter',
    state: 'unconfigured',
    reason: null,
    model: null,
    tier: null,
  },
  recommendations: ['openai/gpt-6-luna'],
  candidates: [
    {
      model: 'dots-studio/dots-3-note-preview:free',
      tier: 'free',
      qualified: false,
      evidence: 'catalogue_capability_only',
      requests_per_minute: 20,
      requests_per_day: '50 before $10 lifetime purchases; 1000 after',
    },
  ],
  free_tier_caveat: '20 requests/minute; 50 or 1000 requests/day by account tier.',
  data_use_caveat: 'Cover previews are sent to OpenRouter and its selected provider.',
}

// The direct labs view: no lab key and no task on a lab, at `revision`.
const labsAt = (
  revision: number,
  overrides: Partial<ReviewerLabAccessView> = {},
): ReviewerLabAccessView => ({
  ...(labsWire.body as ReviewerLabAccessView),
  revision,
  ...overrides,
})
const viewCommands = [
  'configureOpenRouter',
  'clearOpenRouter',
  'selectReviewer',
  'refreshOpenRouter',
] as const
// A test that mocks only the OpenRouter view reads a labs view at the newest
// revision any OpenRouter answer carried, so the panel's two views agree as
// they do on a server. A test about the labs view replaces this.
const mirrorLabs = (http: ReviewHttp) => {
  http.getReviewerLabAccess = vi.fn(async () => {
    const reads = () => vi.mocked(http.getReviewerAccess).mock.results
    for (let tries = 0; reads().length === 0 && tries < 20; tries += 1) await Promise.resolve()
    const settled = await Promise.allSettled(reads().map((result) => result.value as unknown))
    const values = [
      ...settled.flatMap((answer) => (answer.status === 'fulfilled' ? [answer.value] : [])),
      ...viewCommands.flatMap((name) =>
        vi
          .mocked(http[name])
          .mock.settledResults.flatMap((answer) =>
            answer.type === 'fulfilled' ? [answer.value as unknown] : [],
          ),
      ),
    ]
    const answers = values.flatMap((value) =>
      typeof (value as { revision?: unknown } | null)?.revision === 'number'
        ? [(value as { revision: number }).revision]
        : [],
    )
    if (answers.length === 0) throw new Error('not configured')
    return labsAt(Math.max(...answers))
  })
}
const createHttp = () => {
  const http = createBaseHttp()
  mirrorLabs(http)
  return http
}

// A Services or Tasks row of Settings > Reviewer, by its heading.
const reviewerRow = (name: string) => {
  const row = screen
    .getByRole('heading', { level: 4, name })
    .closest<HTMLElement>('.settings-field-row')
  if (!row) throw new Error(`the ${name} row is required`)
  return row
}
const findReviewerRow = async (name: string) => {
  await screen.findByRole('heading', { level: 4, name })
  return reviewerRow(name)
}
// A task's model select, named for its row.
const taskSelect = (task: string) => {
  const select = screen.getByRole('combobox', { name: `Model for ${task}` })
  if (!(select instanceof HTMLSelectElement)) throw new Error(`the ${task} select is required`)
  return select
}
const openRouterKeyed: ReviewerAccessView = { ...reviewerView, openrouter_key_configured: true }

// Chooses a model, or the custom entry, from a reviewer model picker.
const pickModel = async (
  user: ReturnType<typeof userEvent.setup>,
  picker: string,
  name: string,
) => {
  await user.click(screen.getByRole('combobox', { name: picker }))
  await user.click(screen.getByRole('option', { name }))
}

// The pressed-button choice inside a named segmented control.
const segment = (group: string, choice: string) =>
  within(screen.getByRole('group', { name: group })).getByRole('button', { name: choice })

const ebooksTitle = 'Ebooks & Audiobooks: Collected Editions'
// The library tick list in a source's record: each library and its tick.
const sourceLibraries = (source: string): Record<string, boolean> =>
  Object.fromEntries(
    within(screen.getByRole('group', { name: `Libraries for ${source}` }))
      .getAllByRole<HTMLInputElement>('checkbox')
      .map((box): [string, boolean] => [box.closest('label')?.textContent ?? '', box.checked]),
  )

describe('settings API field validation vocabulary', () => {
  it('matches the generated boundary at exact and unusual values', () => {
    expect(settingsEndpointValid('not a URL but API-valid')).toBe(true)
    expect(settingsEndpointValid('x'.repeat(2048))).toBe(true)
    expect(settingsEndpointValid('😀'.repeat(2048))).toBe(true)
    expect(settingsEndpointValid('')).toBe(false)
    expect(settingsEndpointValid('x'.repeat(2049))).toBe(false)
    expect(settingsEndpointValid('😀'.repeat(2049))).toBe(false)
    expect(settingsEndpointNamesHost('http://library.invalid:0')).toBe(false)
    expect(settingsEndpointNamesHost('http://library.invalid:65535')).toBe(true)
    expect(settingsEndpointNamesHost('http://library.invalid:65536')).toBe(false)
    expect(settingsIntegerValid(60, 1, 60)).toBe(true)
    expect(settingsIntegerValid(61, 1, 60)).toBe(false)
    expect(settingsTextValid('x', 1, 128)).toBe(true)
    expect(settingsTextValid('', 1, 128)).toBe(false)
    expect(settingsSecretValid('printable-secret')).toBe(true)
    expect(settingsSecretValid('Bearer secret')).toBe(false)
    expect(settingsOpenLibraryEmailValid('owner@example.invalid')).toBe(true)
    expect(settingsOpenLibraryEmailValid('not-an-email')).toBe(false)
    expect(settingsLocalLibraryNameValid('books_1')).toBe(true)
    expect(settingsLocalLibraryNameValid('Not valid')).toBe(false)
    expect(settingsProviderKeyRequired('hardcover')).toBe(true)
    expect(settingsProviderKeyRequired('google_books')).toBe(true)
    for (const adapter of ['audible_catalog', 'audiosilo', 'audnexus', 'itunes_search']) {
      expect(settingsProviderKeyless(adapter)).toBe(true)
      expect(settingsProviderKeyRequired(adapter)).toBe(false)
    }
    for (const adapter of ['hardcover', 'google_books', 'open_library'])
      expect(settingsProviderKeyless(adapter)).toBe(false)
    expect(settingsAudibleMarketplaceOrder[0]).toBe('us')
    expect(settingsAudibleMarketplaceOrder).toHaveLength(10)
  })
})

describe('owner settings route', () => {
  it('returns to a Browser address draft after visiting Library, without saving it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings', http)
    const address = await screen.findByRole('textbox', { name: 'Browser address' })
    await user.type(address, 'https://books.invalid')
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await waitFor(() => expect(address).not.toBeInTheDocument())
    const link = screen.getByRole('link', { name: 'Settings' })
    expect(link).toHaveAccessibleDescription('Unsaved draft in this tab')
    await user.click(link)
    expect(await screen.findByRole('textbox', { name: 'Browser address' })).toHaveValue(
      'https://books.invalid',
    )
    await user.click(screen.getByRole('button', { name: 'Discard all' }))
    expect(link).not.toHaveAccessibleDescription()
    expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue('')
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('moves focus through key replacement and clear, including cancellation', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings', http)
    const button = (verb: string) =>
      screen.getByRole('button', { name: verb + ' Audiobookshelf access key' })
    await screen.findByRole('button', { name: 'Replace Audiobookshelf access key' })
    await user.click(button('Replace'))
    expect(screen.getByLabelText('Replacement Audiobookshelf access key')).toHaveFocus()
    await user.click(button('Cancel replacement'))
    expect(button('Replace')).toHaveFocus()
    await user.click(button('Clear'))
    expect(button('Confirm clear')).toHaveFocus()
    await user.click(button('Keep'))
    expect(button('Clear')).toHaveFocus()
    await user.click(button('Clear'))
    await user.click(button('Confirm clear'))
    expect(button('Keep configured')).toHaveFocus()
    await user.click(button('Keep configured'))
    expect(button('Clear')).toHaveFocus()
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('explains that a draft survives a failed read, then restores it on retry', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const { queryClient } = renderRoute('/settings', http)
    const address = await screen.findByRole('textbox', { name: 'Browser address' })
    await user.type(address, 'https://books.invalid')
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await waitFor(() => expect(address).not.toBeInTheDocument())
    queryClient.removeQueries({ queryKey: ['settings'] })
    vi.mocked(http.getSettings).mockRejectedValue(new ApiError(503, 'settings_unavailable'))
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByText('Your changes are still in this tab.')).toBeVisible()
    vi.mocked(http.getSettings).mockResolvedValue(view())
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('textbox', { name: 'Browser address' })).toHaveValue(
      'https://books.invalid',
    )
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it.each([false, true])(
    'keeps edits made after Save, including the submitted field (return before acknowledgement: %s)',
    async (returnFirst) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      let finish: (() => void) | undefined
      const requests: SettingsWrite[] = []
      http.writeSettings = vi.fn(async (write: SettingsWrite) => {
        requests.push(write)
        if (requests.length === 1)
          await new Promise<void>((resolve) => {
            finish = resolve
          })
        return { ...view(), document: savedDocument(write.document) }
      })
      renderRoute('/settings', http)
      const first = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
      await user.clear(first)
      await user.type(first, 'https://first.example.invalid')
      const save = screen.getByRole('button', { name: 'Save settings' })
      act(() => {
        save.click()
        save.click()
      })
      await screen.findByText('Saving settings…')
      expect(requests).toHaveLength(1)
      expect(requests[0]?.document.connections[0]?.endpoint).toBe('https://first.example.invalid')
      if (returnFirst) {
        await user.click(screen.getByRole('link', { name: 'Library' }))
        await waitFor(() => expect(first).not.toBeInTheDocument())
        await user.click(screen.getByRole('link', { name: 'Settings' }))
      }
      const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
      expect(screen.getByRole('button', { name: 'Saving…' })).toBeDisabled()
      expect(
        screen.getByRole('button', { name: 'Replace Audiobookshelf access key' }),
      ).toBeDisabled()
      await user.type(
        screen.getByRole('textbox', { name: 'Browser address' }),
        'https://books.invalid',
      )
      await user.clear(endpoint)
      await user.type(endpoint, 'https://later.example.invalid')
      expect(endpoint).toHaveValue('https://later.example.invalid')
      finish?.()
      await screen.findByText('Earlier changes saved. Your later edits are still in this tab.')
      expect(screen.queryByText('Settings saved and in use.')).toBeNull()
      expect(endpoint).toHaveFocus()
      expect(endpoint).toHaveValue('https://later.example.invalid')
      expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
        'https://books.invalid',
      )
      expect(
        screen.getByRole('button', { name: 'Replace Audiobookshelf access key' }),
      ).toBeEnabled()
      expect(screen.getByText('2 unsaved changes')).toBeVisible()
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await screen.findByText('Settings saved and in use.')
      expect(requests).toHaveLength(2)
      expect(requests[1]?.expected_revision).toBe(4)
      expect(requests[1]?.document.connections[0]?.endpoint).toBe('https://later.example.invalid')
      expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
    },
  )

  it('clears a draft when its save completes after leaving Settings', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    let resolveSave: ((value: SettingsView) => void) | undefined
    http.writeSettings = vi.fn(
      () =>
        new Promise<SettingsView>((resolve) => {
          resolveSave = resolve
        }),
    )
    renderRoute('/settings', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.type(endpoint, '/edited')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await screen.findByText('Saving settings…')
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await waitFor(() => expect(endpoint).not.toBeInTheDocument())
    const link = screen.getByRole('link', { name: 'Settings' })
    expect(link).toHaveAccessibleDescription('Unsaved draft in this tab')
    const saved = {
      ...document,
      revision: 4,
      connections: document.connections.map((connection) => ({
        ...connection,
        endpoint: 'https://library.invalid/edited',
      })),
    }
    resolveSave?.({ ...view(), document: saved })
    await waitFor(() => expect(link).not.toHaveAccessibleDescription())
    await user.click(link)
    expect(await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
      'https://library.invalid/edited',
    )
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
    expect(http.writeSettings).toHaveBeenCalledOnce()
  })

  it('asks before leaving with a pending replacement, never restoring the key', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const leave = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    try {
      renderRoute('/settings', http)
      await user.click(
        await screen.findByRole('button', { name: 'Replace Audiobookshelf access key' }),
      )
      const replacement = screen.getByLabelText('Replacement Audiobookshelf access key')
      await user.type(replacement, 'example-key')
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
      expect(replacement).toHaveValue('example-key')
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await waitFor(() => expect(replacement).not.toBeInTheDocument())
      await user.click(screen.getByRole('link', { name: 'Settings' }))
      await user.click(
        await screen.findByRole('button', { name: 'Replace Audiobookshelf access key' }),
      )
      expect(screen.getByLabelText('Replacement Audiobookshelf access key')).toHaveValue('')
      expect(http.writeSettings).not.toHaveBeenCalled()
    } finally {
      leave.mockRestore()
    }
  })

  it('keeps an unreadable response out of the message and returns focus after retry', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(502, 'invalid_settings'))
      .mockResolvedValueOnce(view())
    renderRoute('/settings', http)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The server sent an answer this page could not read. Try again.',
    )
    expect(screen.queryByText('Your changes are still in this tab.')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    const heading = await screen.findByRole('heading', { name: 'Settings', level: 1 })
    await waitFor(() => expect(heading.closest('.settings-route')).toHaveFocus())
    expect(http.getSettings).toHaveBeenCalledTimes(2)
  })

  it('keeps absent supported providers configurable from an empty document', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => ({
      ...view(),
      document: { ...document, providers: [] },
      provider_capabilities: [
        {
          adapter: 'open_library' as const,
          credential: 'contact_email' as const,
          label: 'Open Library',
          name: 'open_library',
        },
      ],
    }))
    renderRoute('/settings?group=providers', http)

    const add = await screen.findByRole('button', { name: 'Add Open Library' })
    act(() => {
      add.click()
      add.click()
    })
    // It starts on, its covers on, for the library it serves (#1495).
    expect(segment('Use Open Library', 'On')).toHaveAttribute('aria-pressed', 'true')
    expect(segment('Open Library cover evidence', 'On')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getAllByRole('group', { name: 'Use Open Library' })).toHaveLength(1)
    expect(sourceLibraries('Open Library')).toEqual({ [ebooksTitle]: true })
    expect(screen.getByRole('textbox', { name: 'Contact email' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Add Open Library' })).not.toBeInTheDocument()
  })

  it('offers to add a source only when the settings are not file-managed', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => ({ ...view(), document: { ...document, providers: [] } }))
    renderRoute('/settings?group=providers', http)
    expect(await screen.findByText('No metadata sources yet. Add one below.')).toBeVisible()
    cleanup()
    http.getSettings = vi.fn(async () => ({
      ...view('file'),
      document: { ...document, providers: [] },
    }))
    renderRoute('/settings?group=providers', http)
    expect(await screen.findByText('No metadata sources.')).toBeVisible()
    expect(screen.queryByText(/Add one below/u)).toBeNull()
  })

  it('adds the keyless audiobook providers with no credential and saves them', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => ({
      ...view(),
      document: { ...document, providers: [], libraries: [] },
      provider_capabilities: [
        {
          adapter: 'audible_catalog' as const,
          credential: 'none' as const,
          label: 'Audible',
          name: 'audible_catalog',
        },
        {
          adapter: 'itunes_search' as const,
          credential: 'none' as const,
          label: 'iTunes',
          name: 'itunes_search',
        },
      ],
    }))
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: savedDocument(request.document) }
    })
    renderRoute('/settings?group=providers', http)

    await user.click(await screen.findByRole('button', { name: 'Add Audible' }))
    await user.click(screen.getByRole('button', { name: 'Add iTunes' }))
    // Each starts on with its cover evidence on (#2014, #1495).
    for (const name of ['Audible', 'iTunes']) {
      expect(segment(`Use ${name}`, 'On')).toHaveAttribute('aria-pressed', 'true')
      expect(segment(`${name} cover evidence`, 'On')).toHaveAttribute('aria-pressed', 'true')
    }
    await user.click(segment('Use iTunes', 'Off'))

    // Keyless: no key, no email, and nothing to configure but enablement.
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /API key/u })).not.toBeInTheDocument()
    expect(screen.getByText('Marketplace order')).toBeVisible()
    expect(screen.getByText('us, uk, de, fr, au, in, ca, jp, it, es')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Save settings' })).toHaveClass('button-primary')
    expect(screen.getByRole('button', { name: 'Discard all' })).not.toHaveClass('button-primary')

    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.secrets).toEqual([])
    expect(savedRequest?.document.providers).toEqual([
      {
        adapter: 'audible_catalog',
        cover_enabled: true,
        enabled: true,
        marketplaces: ['us', 'uk', 'de', 'fr', 'au', 'in', 'ca', 'jp', 'it', 'es'],
        name: 'audible_catalog',
      },
      {
        adapter: 'itunes_search',
        cover_enabled: false,
        enabled: false,
        name: 'itunes_search',
      },
    ])
  })

  it('adds and re-enables credential-free Inventaire covers through save readback', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => ({
      ...view(),
      document: { ...document, providers: [], libraries: [] },
      provider_capabilities: [
        {
          adapter: 'inventaire' as const,
          credential: 'none' as const,
          label: 'Inventaire',
          name: 'inventaire',
        },
      ],
    }))
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: savedDocument(request.document), provider_capabilities: [] }
    })
    renderRoute('/settings?group=providers', http)

    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    expect(segment('Use Inventaire', 'On')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /API key/u })).not.toBeInTheDocument()

    await user.click(segment('Use Inventaire', 'Off'))
    expect(segment('Use Inventaire', 'Off')).toHaveAttribute('aria-pressed', 'true')
    await user.click(segment('Use Inventaire', 'On'))
    expect(segment('Use Inventaire', 'On')).toHaveAttribute('aria-pressed', 'true')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.secrets).toEqual([])
    expect(savedRequest?.document.providers).toEqual([
      {
        adapter: 'inventaire',
        cover_enabled: true,
        enabled: true,
        name: 'inventaire',
      },
    ])
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(segment('Use Inventaire', 'On')).toHaveAttribute('aria-pressed', 'true')
  })

  // Every source a settings document can hold, switched off with its covers
  // off, as an install set up before #2014 may have stored them.
  const offProviders: SettingsView['document']['providers'] = [
    { adapter: 'hardcover', cover_enabled: false, enabled: false, name: 'hardcover' },
    {
      adapter: 'open_library',
      contact_email: 'owner@example.invalid',
      cover_enabled: false,
      enabled: false,
      name: 'open-library',
    },
    { adapter: 'inventaire', cover_enabled: false, enabled: false, name: 'inventaire' },
    {
      adapter: 'audible_catalog',
      cover_enabled: false,
      enabled: false,
      marketplaces: ['us', 'uk', 'de', 'fr', 'au', 'in', 'ca', 'jp', 'it', 'es'],
      name: 'audible',
    },
    { adapter: 'itunes_search', cover_enabled: false, enabled: false, name: 'itunes' },
    { adapter: 'google_books', cover_enabled: false, enabled: false, name: 'google' },
    { adapter: 'audnexus', cover_enabled: false, enabled: false, name: 'audnexus' },
    { adapter: 'audiosilo', cover_enabled: false, enabled: false, name: 'audiosilo' },
  ]
  const offView = (providers = offProviders): SettingsView => ({
    ...view(),
    document: { ...document, providers, libraries: [] },
    secrets: [
      ...view().secrets,
      { configured: true, field_id: 'provider.google.key', indicator: 'Configured · ····gook' },
    ],
  })

  it.each([
    ['Hardcover', 'hardcover'],
    ['Open Library', 'open-library'],
    ['Inventaire', 'inventaire'],
    ['Audible', 'audible'],
    ['iTunes', 'itunes'],
  ])(
    'turns %s cover evidence on when the source is switched on, and lets the owner turn it off',
    async (label, name) => {
      const user = userEvent.setup()
      const http = createHttp()
      const saved: SettingsWrite[] = []
      http.getSettings = vi.fn(async () => offView())
      http.writeSettings = vi.fn(async (request: SettingsWrite) => {
        saved.push(request)
        return { ...offView(), document: savedDocument(request.document) }
      })
      renderRoute('/settings?group=providers', http)

      await screen.findByRole('group', { name: `Use ${label}` })
      expect(segment(`${label} cover evidence`, 'Off')).toBeDisabled()
      await user.click(segment(`Use ${label}`, 'On'))
      expect(segment(`${label} cover evidence`, 'On')).toHaveAttribute('aria-pressed', 'true')
      await user.click(screen.getByRole('button', { name: 'Review changes' }))
      expect(screen.getByRole('list')).toHaveTextContent(`${label} cover evidence`)
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await waitFor(() => expect(saved).toHaveLength(1))
      expect(saved[0]?.document.providers.find((item) => item.name === name)).toMatchObject({
        cover_enabled: true,
        enabled: true,
      })
      expect(await screen.findByText('Settings saved and in use.')).toBeVisible()

      await user.click(segment(`${label} cover evidence`, 'Off'))
      expect(segment(`${label} cover evidence`, 'Off')).toHaveAttribute('aria-pressed', 'true')
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await waitFor(() => expect(saved).toHaveLength(2))
      expect(saved[1]?.document.providers.find((item) => item.name === name)).toMatchObject({
        cover_enabled: false,
        enabled: true,
      })
    },
  )

  it('offers no cover evidence for a source that cannot supply a cover', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => offView())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...offView(), document: savedDocument(request.document) }
    })
    renderRoute('/settings?group=providers', http)

    await screen.findByRole('group', { name: 'Use Google Books' })
    for (const label of ['Google Books', 'Audnexus', 'AudioSilo']) {
      await user.click(segment(`Use ${label}`, 'On'))
      expect(screen.queryByRole('group', { name: `${label} cover evidence` })).toBeNull()
    }
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(
      savedRequest?.document.providers
        .filter((item) => ['google', 'audnexus', 'audiosilo'].includes(item.name))
        .map(({ cover_enabled, enabled, name }) => ({ cover_enabled, enabled, name })),
    ).toEqual([
      { cover_enabled: false, enabled: true, name: 'google' },
      { cover_enabled: false, enabled: true, name: 'audnexus' },
      { cover_enabled: false, enabled: true, name: 'audiosilo' },
    ])
  })

  it('shows covers saved off as Off and saves them untouched', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    // An install set up before #2014: its cover sources are on, covers off.
    const stored = offProviders.map((item) =>
      ['hardcover', 'open-library', 'audible', 'itunes'].includes(item.name)
        ? { ...item, enabled: true }
        : item,
    )
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => offView(stored))
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...offView(stored), document: savedDocument(request.document) }
    })
    renderRoute('/settings', http)

    // An unrelated edit, so there is something to save.
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.type(endpoint, '/edited')
    await user.click(screen.getByRole('button', { name: /Metadata sources/ }))
    for (const label of ['Hardcover', 'Open Library', 'Audible', 'iTunes']) {
      expect(segment(`Use ${label}`, 'On')).toHaveAttribute('aria-pressed', 'true')
      expect(segment(`${label} cover evidence`, 'Off')).toHaveAttribute('aria-pressed', 'true')
      expect(segment(`${label} cover evidence`, 'Off')).toBeEnabled()
    }
    expect(screen.getByText('1 unsaved change')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.document.providers).toEqual(stored)
  })

  it('keeps the primary shell intact and saves a redacted replacement with revision CAS', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async () => ({ ...view(), document: { ...document, revision: 4 } }))
    renderRoute('/settings', http)

    expect(await screen.findByRole('heading', { level: 1, name: 'Settings' })).toBeVisible()
    for (const name of ['Library', 'Policy', 'Activity'])
      expect(screen.getByRole('link', { name })).toBeVisible()
    expect(screen.queryByText('Restart required for saved changes')).not.toBeInTheDocument()
    expect(screen.queryByText('Applies on restart')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /Metadata sources/ }))
    expect(screen.getByRole('group', { name: 'Use Hardcover' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Get a Hardcover key' })).toBeVisible()
    expect(screen.getByText('Configured · ····abcd')).toBeVisible()
    expect(screen.getByRole('textbox', { name: 'Contact email' })).toHaveAccessibleDescription(
      /Sent to Open Library with each lookup, as it asks/,
    )
    // Every source that can supply a cover shows its saved cover evidence.
    for (const label of ['Hardcover', 'Open Library'])
      expect(segment(`${label} cover evidence`, 'On')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getAllByText('Cover evidence')).toHaveLength(2)
    await user.click(screen.getByRole('button', { name: 'Replace Hardcover API key' }))
    await user.type(screen.getByLabelText('Replacement Hardcover API key'), 'new-secret-abcd')
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    const review = screen.getByRole('list')
    expect(review).toHaveTextContent('Hardcover API key')
    expect(review).toHaveTextContent('Will be replaced')
    expect(review).not.toHaveTextContent('new-secret-abcd')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(http.writeSettings).toHaveBeenCalledWith(
      expect.objectContaining({
        expected_revision: 3,
        secrets: [
          { field_id: 'provider.hardcover.key', operation: 'replace', value: 'new-secret-abcd' },
        ],
      }),
    )
    expect(screen.queryByDisplayValue('new-secret-abcd')).not.toBeInTheDocument()
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
  })

  it('disables providers without clearing credentials, and ticks each library served when on again', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: savedDocument(request.document) }
    })
    renderRoute('/settings?group=providers', http)

    await screen.findByRole('group', { name: 'Use Hardcover' })
    await user.click(segment('Use Hardcover', 'Off'))
    expect(screen.getByText('Configured · ····abcd')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Replace Hardcover API key' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Clear Hardcover API key' })).toBeVisible()

    await user.click(segment('Use Open Library', 'Off'))
    expect(screen.getByRole('textbox', { name: 'Contact email' })).toHaveValue(
      'owner@example.invalid',
    )

    // Turning a source off removed it from the library: an indirect change
    // that the Libraries count and the change review both carry.
    expect(screen.getByRole('button', { name: /Libraries/ })).toHaveAccessibleDescription(
      '1 changed field',
    )
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    expect(screen.getByRole('list')).toHaveTextContent(
      'Ebooks & Audiobooks: Collected Editions: sources (a source was turned off)',
    )
    await user.click(segment('Use Hardcover', 'On'))
    await user.click(
      within(screen.getByRole('navigation', { name: 'Settings sections' })).getByRole('button', {
        name: /Libraries/,
      }),
    )
    expect(screen.getByRole('checkbox', { name: 'Hardcover' })).toBeChecked()
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.secrets).toEqual([])
    expect(savedRequest?.document.libraries[0]?.provider_connections).toEqual(['hardcover'])
    expect(savedRequest?.document.providers).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          contact_email: 'owner@example.invalid',
          enabled: false,
          name: 'open-library',
        }),
        expect.objectContaining({ enabled: true, name: 'hardcover' }),
      ]),
    )
  })

  it('renders file authority without covered edit affordances in the DOM', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view('file'))
    renderRoute('/settings', http)
    expect(await screen.findByText('Set in /data/config.json')).toBeVisible()
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save settings' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Replace|Clear/ })).not.toBeInTheDocument()
    for (const name of [
      /Libraries/,
      /Metadata sources/,
      /Reviewer/,
      /Background work/,
      /Access and diagnostics/,
      /Appearance/,
    ]) {
      await user.click(screen.getByRole('button', { name }))
      expect(window.document.querySelector('.settings-sheet input')).toBeNull()
      // Theme is this browser's own choice, so it is the one control left (#1341).
      expect(
        [...window.document.querySelectorAll('.settings-sheet .cm-segmented')].map((node) =>
          node.getAttribute('aria-label'),
        ),
      ).toEqual(name.source === 'Appearance' ? ['Theme'] : [])
      expect(screen.queryByRole('button', { name: 'Save settings' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Discard all' })).not.toBeInTheDocument()
    }
    // File mode keeps its hash file: Access has no Owner password row, and
    // Other browsers comes first.
    await user.click(screen.getByRole('button', { name: /Access and diagnostics/ }))
    expect(screen.getByText('Diagnostic timings')).toBeVisible()
    expect(screen.queryByText('Owner password')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Change password' })).not.toBeInTheDocument()
    expect(screen.getByText('Other browsers')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Sign out other browsers' })).toBeEnabled()
    expect(
      [...window.document.querySelectorAll('.settings-sheet .settings-field-title')][0]
        ?.textContent,
    ).toBe('Other browsers')
    // The locked view reads a size as the editable field does (#1286 X13).
    await user.click(screen.getByRole('button', { name: /Background work/ }))
    await user.click(screen.getByText('Response and file size limits'))
    expect(screen.getByText('0.0625 MB (64 KB)')).toBeVisible()
    expect(screen.getByText('8,192 MB (8 GB)')).toBeVisible()
  })

  it('puts Owner password first in Access, outside Save settings, in store mode', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Change password' }))
    const rows = [...window.document.querySelectorAll('.settings-sheet .settings-field-title')]
    expect(rows.map((row) => row.textContent)).toEqual([
      'Owner password',
      'Other browsers',
      'Sign-in length',
      'Diagnostic timings',
    ])
    await user.type(
      screen.getByLabelText('Current password', { selector: 'input' }),
      'old horse battery',
    )
    await user.type(
      screen.getByLabelText('New password', { selector: 'input' }),
      'correct horse battery staple',
    )
    // Typing a password is not a settings change.
    expect(screen.queryByRole('region', { name: 'Unsaved settings' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save settings' })).not.toBeInTheDocument()
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('shows Restore point after Other browsers in Access only while one is kept', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getRestorePoint = vi.fn(async () => ({
      revision: 'a'.repeat(64),
      deletes_at: 1_900_000_000,
    }))
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Delete restore point' }))
    const rows = [...window.document.querySelectorAll('.settings-sheet .settings-field-title')]
    expect(rows.map((row) => row.textContent)).toEqual([
      'Owner password',
      'Other browsers',
      'Restore point',
      'Sign-in length',
      'Diagnostic timings',
    ])
    // Its question is not a settings change.
    expect(screen.getByText('Delete the restore point? It cannot be undone.')).toBeVisible()
    expect(screen.queryByRole('region', { name: 'Unsaved settings' })).not.toBeInTheDocument()
    expect(http.deleteRestorePoint).not.toHaveBeenCalled()
  })

  it('shows no Restore point row while none is kept', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=access', http)
    expect(await screen.findByRole('button', { name: 'Sign out other browsers' })).toBeVisible()
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalled())
    expect(screen.queryByText('Restore point')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete restore point' })).not.toBeInTheDocument()
  })

  it('keeps an open Owner password form through a Settings save', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => ({
      ...view(),
      document: savedDocument(request.document),
    }))
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Change password' }))
    const current = () => screen.getByLabelText('Current password', { selector: 'input' })
    await user.type(current(), 'old horse battery')
    await user.click(segment('Diagnostic timings', 'On'))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    // The editor remounts on a save. A form that closed beside this notice
    // would read as a saved password.
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(current()).toHaveValue('old horse battery')
    expect(http.changePassword).not.toHaveBeenCalled()
  })

  it('keeps the Other browsers line through a Settings save and a section visit, and clears it when Settings is left', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => ({
      ...view(),
      document: savedDocument(request.document),
    }))
    const { router } = renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Sign out other browsers' }))
    const done = 'Every other browser was signed out.'
    const line = await screen.findByText(done)
    expect(line).toHaveAttribute('role', 'status')
    await waitFor(() => expect(line).toHaveFocus())
    // Signing out other browsers is not a settings change.
    expect(screen.queryByRole('region', { name: 'Unsaved settings' })).not.toBeInTheDocument()
    expect(http.writeSettings).not.toHaveBeenCalled()

    // The editor remounts on a save; the line stays.
    await user.click(segment('Diagnostic timings', 'On'))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(screen.getByText(done)).toBeVisible()

    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Appearance' })).toBeVisible()
    expect(screen.queryByText(done)).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /Access and diagnostics/ }))
    expect(await screen.findByText(done)).toBeVisible()

    await act(() => router.navigate({ to: '/library', search: { lens: 'all' } }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/library'))
    await act(() => router.navigate({ to: '/settings', search: { group: 'access' } }))
    expect(await screen.findByRole('button', { name: 'Sign out other browsers' })).toBeEnabled()
    expect(screen.queryByText(done)).not.toBeInTheDocument()
    expect(http.logoutOthers).toHaveBeenCalledOnce()
  })

  it('owns group navigation in the URL and restores it with browser history', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const { router } = renderRoute('/settings?group=connection', http)
    await screen.findByRole('heading', { level: 2, name: 'Audiobookshelf' })
    await user.click(screen.getByRole('button', { name: /Libraries/ }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Libraries' })).toBeVisible()
    expect(router.state.location.search).toEqual({ group: 'libraries' })
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Appearance' })).toBeVisible()
    act(() => router.history.back())
    expect(await screen.findByRole('heading', { level: 2, name: 'Libraries' })).toBeVisible()
  })

  it('uses a human library heading while keeping exact identifiers secondary', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=libraries', http)

    expect(
      await screen.findByRole('heading', {
        level: 3,
        name: 'Ebooks & Audiobooks: Collected Editions',
      }),
    ).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'a-very_long-library-name' })).toBeNull()
    const metadata = screen.getByText('a-very_long-library-name').closest('.settings-record-meta')
    expect(metadata).not.toBeNull()
    expect(metadata).toHaveTextContent('Local identifier: a-very_long-library-name')
    expect(metadata).not.toHaveTextContent('Audiobookshelf identifier')
    expect(
      screen.getByRole('group', {
        name: 'Sources for Ebooks & Audiobooks: Collected Editions',
      }),
    ).toBeVisible()
  })

  it('falls back to the exact stable library name without reconstructing punctuation', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => ({
      ...view(),
      document: {
        ...document,
        libraries: document.libraries.map((library) => {
          const { display_name: omittedDisplayName, ...legacyLibrary } = library
          expect(omittedDisplayName).toBeTruthy()
          return legacyLibrary
        }),
      },
    }))
    renderRoute('/settings?group=libraries', http)

    expect(
      await screen.findByRole('heading', { level: 3, name: 'a-very_long-library-name' }),
    ).toBeVisible()
    expect(screen.queryByText('A Very Long Library Name')).not.toBeInTheDocument()
  })

  it.each([
    [
      'unrelated',
      'https://library.invalid',
      'https://other.invalid',
      /Your changes were kept/,
      'alert',
    ],
    // The only edit took the newer value, so the notice leaves the empty tray.
    [
      'conflicting',
      'https://elsewhere.invalid',
      'https://elsewhere.invalid',
      /Nothing is left to save/,
      'status',
    ],
  ])(
    'keeps the draft over %s newer settings and says what a stale save changed',
    async (_case, newerEndpoint, shownEndpoint, message, role) => {
      const user = userEvent.setup()
      const http = createHttp()
      const newer: SettingsView = {
        ...view(),
        document: {
          ...document,
          revision: 4,
          reduced_motion: 'always_reduced',
          connections: [{ adapter: 'audiobookshelf', endpoint: newerEndpoint, name: 'home' }],
        },
      }
      http.getSettings = vi
        .fn()
        .mockRejectedValueOnce(new ApiError(503, 'settings_unavailable'))
        .mockResolvedValueOnce(view())
        .mockResolvedValue(newer)
      http.writeSettings = vi.fn(async () => {
        throw new ApiError(409, 'settings_revision_stale')
      })
      renderRoute('/settings', http)
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'The server could not answer. Try again in a moment.',
      )
      await user.click(screen.getByRole('button', { name: 'Try again' }))
      expect(await screen.findByRole('heading', { level: 1, name: 'Settings' })).toBeVisible()
      await user.clear(screen.getByDisplayValue('https://library.invalid'))
      await user.type(
        screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' }),
        'https://other.invalid',
      )
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      const staleAlert = await screen.findByText(message)
      await waitFor(() => expect(staleAlert).toHaveFocus())
      expect(staleAlert).toHaveAttribute('role', role)
      if (role === 'status')
        expect(screen.queryByRole('region', { name: 'Unsaved settings' })).toBeNull()
      expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
        shownEndpoint,
      )
      // The newer saved motion preference is kept, not reverted by the draft.
      await user.click(screen.getByRole('button', { name: /Appearance/ }))
      expect(segment('Motion', 'Always reduced')).toHaveAttribute('aria-pressed', 'true')
    },
  )

  it.each([
    new AmbiguousMutationError(),
    // A 2xx the decoder refused (#1689).
    new UncertainMutationError({
      operation: 'PATCH /api/v1/settings',
      responseStatus: 200,
      at: '/fields',
      reason: 'required',
    }),
  ])('reconciles an uncertain save before confirming authoritative state', async (failure) => {
    const user = userEvent.setup()
    const http = createHttp()
    const reconciled: SettingsView = {
      ...view(),
      document: {
        ...document,
        revision: 4,
        connections: [
          { adapter: 'audiobookshelf', endpoint: 'https://authoritative.invalid', name: 'home' },
        ],
      },
    }
    http.getSettings = vi.fn().mockResolvedValueOnce(view()).mockResolvedValueOnce(reconciled)
    http.writeSettings = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings?group=connection', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await waitFor(() =>
      expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    await user.click(endpoint)
    await user.clear(endpoint)
    await user.type(endpoint, 'https://submitted.invalid')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    const recovered = await screen.findByText(
      'Saved settings loaded. Check whether your changes are there before saving again.',
    )
    expect(recovered.closest('[role="alert"]')).toHaveFocus()
    expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
      'https://authoritative.invalid',
    )
    // The reloaded values are the saved state, so no draft or tray remains.
    expect(screen.queryByRole('button', { name: 'Save settings' })).not.toBeInTheDocument()
    expect(screen.queryByText(/Nothing changed/)).not.toBeInTheDocument()
    expect(http.getSettings).toHaveBeenCalledTimes(2)
    expect(http.writeSettings).toHaveBeenCalledOnce()
  })

  it('blocks repeat mutation when uncertain reconciliation cannot reload', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi
      .fn()
      .mockResolvedValueOnce(view())
      .mockRejectedValue(new ApiError(503, 'settings_unavailable'))
    http.writeSettings = vi.fn(async () => {
      throw new ApiError(503, 'settings_unavailable')
    })
    renderRoute('/settings?group=connection', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await waitFor(() =>
      expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    await user.clear(endpoint)
    await user.type(endpoint, 'https://submitted.invalid')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    const uncertain = await screen.findByText(
      /No answer came back, and the saved settings could not be loaded/,
    )
    expect(uncertain.closest('[role="alert"]')).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Load saved settings' })).toBeVisible()
    expect(screen.queryByText(/Nothing changed/)).not.toBeInTheDocument()
    // Nothing is still coming, so the tray does not say it is waiting (#1742).
    expect(screen.queryByText(/Checking what was saved/u)).toBeNull()
    expect(http.writeSettings).toHaveBeenCalledOnce()
  })

  describe('an uncertain save on an earlier build (#1742)', () => {
    const reloadName = 'Reload'
    const lead = 'No answer came back for the Settings save.'
    const saveUncertain = async (http: ReturnType<typeof createHttp>) => {
      const user = userEvent.setup()
      http.writeSettings = vi.fn(async () => {
        throw new ApiError(503, 'settings_unavailable')
      })
      renderRoute('/settings?group=connection', http)
      const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
      await waitFor(() =>
        expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
          'data-restored-path',
          '/settings',
        ),
      )
      await user.clear(endpoint)
      await user.type(endpoint, 'https://submitted.invalid')
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      return user
    }
    const expectStale = async () => {
      const reload = await screen.findByRole('button', { name: reloadName })
      const element = screen.getByText(lead, { exact: false })
      expect(element).not.toHaveAttribute('role')
      expect(element.closest('[role="alert"]')).toBeNull()
      await waitFor(() => expect(reload).toHaveFocus())
      expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
      expect(screen.queryByRole('button', { name: 'Load saved settings' })).toBeNull()
      expect(screen.queryByText(/could not be reloaded/u)).toBeNull()
      expect(screen.queryByText(/Checking what was saved/u)).toBeNull()
    }

    it('offers the reload when the reconciling read meets a newer build', async () => {
      const http = createHttp()
      http.getSettings = vi
        .fn()
        .mockResolvedValueOnce(view())
        .mockRejectedValue(new BuildMismatchError())
      await saveUncertain(http)
      await expectStale()
      expect(http.writeSettings).toHaveBeenCalledOnce()
    })

    it('moves focus to the reload when Load saved settings meets a newer build', async () => {
      const http = createHttp()
      http.getSettings = vi
        .fn()
        .mockResolvedValueOnce(view())
        .mockRejectedValueOnce(new ApiError(503, 'settings_unavailable'))
        .mockRejectedValue(new BuildMismatchError())
      const user = await saveUncertain(http)
      await user.click(await screen.findByRole('button', { name: 'Load saved settings' }))
      await expectStale()
    })
  })

  it('offers the reload, not a rebase, when a save meets a newer build (#1742)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async () => {
      throw new BuildMismatchError()
    })
    renderRoute('/settings?group=connection', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await waitFor(() =>
      expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    await user.clear(endpoint)
    await user.type(endpoint, 'https://submitted.invalid')
    const reads = vi.mocked(http.getSettings).mock.calls.length
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    const reload = await screen.findByRole('button', { name: 'Reload' })
    const element = screen.getByText(
      'Settings were not saved. Reloading discards your unsaved changes.',
      { exact: false },
    )
    expect(element).not.toHaveAttribute('role')
    expect(element.closest('[role="alert"]')).toBeNull()
    await waitFor(() => expect(reload).toHaveFocus())
    expect(screen.queryByText(/Settings changed elsewhere/u)).toBeNull()
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
    expect(vi.mocked(http.getSettings).mock.calls.length).toBe(reads)
    expect(http.writeSettings).toHaveBeenCalledOnce()
    // An edit after the mismatch does not offer a save that cannot succeed.
    await user.type(endpoint, '/edited')
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(http.writeSettings).toHaveBeenCalledOnce()
  })

  it('associates every editable validation family with its named field', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=connection', http)

    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await waitFor(() =>
      expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    await user.click(endpoint)
    await user.clear(endpoint)
    expect(endpoint).toHaveFocus()
    expect(endpoint).toHaveAttribute('aria-invalid', 'true')
    expect(endpoint).toHaveAccessibleDescription(
      /Enter an Audiobookshelf endpoint of up to 2,048 characters/,
    )
    expect(screen.getByRole('alert')).toHaveTextContent('Enter an Audiobookshelf endpoint')

    await user.click(screen.getByRole('button', { name: 'Replace Audiobookshelf access key' }))
    const targetSecret = screen.getByLabelText('Replacement Audiobookshelf access key')
    await user.type(targetSecret, 'Bearer secret')
    expect(targetSecret).toHaveAttribute('aria-invalid', 'true')
    expect(targetSecret).toHaveAccessibleDescription(
      /Enter the key without spaces or a Bearer prefix/,
    )

    await user.click(screen.getByRole('button', { name: /Metadata sources/ }))
    const email = screen.getByRole('textbox', { name: 'Contact email' })
    await user.clear(email)
    expect(email).toHaveAttribute('aria-invalid', 'true')
    expect(email).toHaveAccessibleDescription(
      /Enter a contact email for Open Library, or turn it off/,
    )
    await user.click(segment('Use Open Library', 'Off'))
    expect(email).not.toHaveAttribute('aria-invalid')
    await user.click(segment('Use Open Library', 'On'))
    expect(email).toHaveAttribute('aria-invalid', 'true')
    await user.type(email, 'owner@example')
    expect(email).toHaveAttribute('aria-invalid', 'true')
    expect(email).toHaveAccessibleDescription(
      /Enter a full email address for Open Library, such as name@example\.com/,
    )

    await user.click(screen.getByRole('button', { name: 'Clear Hardcover API key' }))
    await user.click(screen.getByRole('button', { name: 'Confirm clear Hardcover API key' }))
    const requiredKey = screen.getByRole('button', {
      name: 'Keep configured Hardcover API key',
    })
    expect(requiredKey).toHaveAttribute('aria-invalid', 'true')
    expect(requiredKey).toHaveAccessibleDescription(/This source needs an API key while it is on/)

    await user.click(screen.getByRole('button', { name: /Libraries/ }))
    const libraryId = screen.getByRole('textbox', { name: 'Audiobookshelf library ID' })
    await user.clear(libraryId)
    expect(libraryId).toHaveAttribute('aria-invalid', 'true')
    expect(libraryId).toHaveAccessibleDescription(
      /Enter an Audiobookshelf library ID of up to 128 characters/,
    )

    await user.click(screen.getByRole('button', { name: /Background work/ }))
    const timeout = screen.getByRole('spinbutton', { name: 'Request timeout' })
    await user.clear(timeout)
    await user.type(timeout, '0')
    expect(timeout).toHaveAttribute('aria-invalid', 'true')
    expect(timeout).toHaveAccessibleDescription(/Request timeout must be from 1 to 60/)

    // Save validates the whole draft, including sections not on screen, and
    // takes the owner to the first invalid field instead of sending it.
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveFocus(),
    )
    expect(screen.getByRole('heading', { level: 2, name: 'Audiobookshelf' })).toBeVisible()
    expect(screen.getByText(/values need fixing before saving/)).toBeVisible()
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('takes an optional browser address, refuses one that cannot carry a link, and clears it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=connection', http)

    const address = await screen.findByRole('textbox', { name: 'Browser address' })
    expect(address).toHaveValue('')
    expect(address).not.toHaveAttribute('aria-invalid', 'true')
    await user.type(address, 'https://books.example.net?a=b')
    expect(address).toHaveAttribute('aria-invalid', 'true')
    expect(address).toHaveAccessibleDescription(
      /Enter the address you open Audiobookshelf at, such as https:\/\/books\.example\.net\. Leave out any user name, password, \? or #\./,
    )
    await user.clear(address)
    await user.type(address, 'https://books.example.net/shelf')
    expect(address).not.toHaveAttribute('aria-invalid', 'true')
    await user.clear(address)
    // Empty again is what was saved, so nothing is left to save.
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
  })

  it('says what is wrong with an Audiobookshelf address that names no server (#2576)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=connection', http)

    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.clear(endpoint)
    await user.type(endpoint, '192.168.1.10:13378')
    expect(endpoint).toHaveAttribute('aria-invalid', 'true')
    expect(endpoint).toHaveAccessibleDescription(
      /Enter an Audiobookshelf endpoint that starts with http:\/\/ or https:\/\/ and names the server, such as http:\/\/192\.168\.1\.10:13378\./,
    )
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(endpoint).toHaveFocus())
    expect(http.writeSettings).not.toHaveBeenCalled()

    await user.clear(endpoint)
    await user.type(endpoint, 'http://192.168.1.10:13378/audiobookshelf')
    expect(endpoint).not.toHaveAttribute('aria-invalid')
  })

  it('does not hold other settings back for an address saved before that check (#2576)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const saved = view()
    http.getSettings = vi.fn(async () => ({
      ...saved,
      document: {
        ...saved.document,
        connections: [{ adapter: 'audiobookshelf' as const, endpoint: 'http://', name: 'home' }],
      },
    }))
    renderRoute('/settings?group=appearance', http)

    await screen.findByRole('group', { name: 'Motion' })
    await user.click(segment('Motion', 'Always reduced'))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(http.writeSettings).toHaveBeenCalled())
  })

  it('asks for a Google Books key while Google Books is on (#1516)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => ({
      ...view(),
      document: {
        ...document,
        providers: [
          ...document.providers,
          {
            adapter: 'google_books' as const,
            cover_enabled: false as const,
            enabled: true,
            name: 'google',
          },
        ],
      },
    }))
    renderRoute('/settings?group=providers', http)

    const key = await screen.findByLabelText('New Google Books API key')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(key).toHaveAttribute('aria-invalid', 'true'))
    expect(key).toHaveAccessibleDescription(/This source needs an API key while it is on/)
    expect(http.writeSettings).not.toHaveBeenCalled()

    // Turned off, Google Books needs no key.
    await user.click(segment('Use Google Books', 'Off'))
    await waitFor(() => expect(key).not.toHaveAttribute('aria-invalid'))
  })

  it.each([
    ['mistralai/ministral-3b-2512', 'Ministral 3B'],
    ['openai/gpt-5.6-luna', 'GPT-5.6 Luna'],
    ['mistralai/mistral-small-2603', 'Mistral Small 4'],
    ['xiaomi/mimo-v2.6-flash', 'MiMo 2.6 Flash'],
    ['qwen/qwen3.8-flash', 'Qwen 3.8 Flash'],
  ])('retains the readable historical or custom label for %s', (model, label) => {
    expect(coverReviewerLabel(model)).toBe(`${label} (${model})`)
  })

  it('lists Services above Tasks, with each key state and each task offered on every service', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    renderRoute('/settings?group=reviewer', http)

    const services = await screen.findByRole('heading', { level: 3, name: 'Services' })
    const tasks = screen.getByRole('heading', { level: 3, name: 'Tasks' })
    expect(services.compareDocumentPosition(tasks) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    for (const [service, families] of [
      ['Anthropic', 'Claude Haiku, Sonnet and Opus'],
      ['OpenAI', 'GPT Luna, Terra and Sol'],
      ['OpenRouter', null],
    ] as const) {
      const row = within(reviewerRow(service))
      expect(row.getByText('No key')).toBeVisible()
      if (families) expect(row.getByText(families)).toBeVisible()
      expect(row.getByLabelText(`${service} API key`)).toHaveAttribute('type', 'password')
      expect(row.getByRole('button', { name: 'Check and save' })).toBeDisabled()
    }
    // Codex and its shared sign-in are gone (#2056).
    expect(screen.queryByText(/Codex|sign-in/u)).toBeNull()
    for (const [task, recommended] of [
      ['Cover reviewer', 'GPT Luna · Recommended'],
      ['Description adviser', 'GPT Luna · Recommended'],
      ['Taste profile', 'Claude Sonnet · Recommended'],
      ['Suggestions', 'GPT Luna · Recommended'],
    ] as const) {
      const select = taskSelect(task)
      expect(within(reviewerRow(task)).getByText('Model')).toBeVisible()
      expect(select).toHaveValue('off')
      expect(
        [...select.querySelectorAll('optgroup')].map((group) => group.getAttribute('label')),
      ).toEqual([
        'Anthropic (add a key first)',
        'OpenAI (add a key first)',
        'OpenRouter (add a key first)',
      ])
      // With no key, a service's choices are offered but cannot be picked.
      const options = [...select.querySelectorAll('option')]
      expect(options.map((option) => option.textContent)).toEqual(
        [
          'Off',
          'Claude Haiku',
          'Claude Sonnet',
          'Claude Opus',
          'GPT Luna',
          'GPT Terra',
          'GPT Sol',
          'OpenRouter model',
        ].map((name) => (recommended.startsWith(name + ' ') ? recommended : name)),
      )
      expect(options.filter((option) => option.disabled)).toHaveLength(7)
      // Off shows no model or price line.
      expect(within(reviewerRow(task)).queryByText(/per million tokens/u)).toBeNull()
    }
    expect(
      within(reviewerRow('Cover reviewer')).getByText(
        'Looks at each work’s covers and tells you what it sees.',
      ),
    ).toBeVisible()
    expect(
      within(reviewerRow('Taste profile')).getByText(
        'Mechanical Librarian asks for at most 8 taste profiles a day.',
      ),
    ).toBeVisible()
    expect(
      within(reviewerRow('Suggestions')).getByText(
        'Mechanical Librarian asks for at most 5,000 suggestions a day.',
      ),
    ).toBeVisible()
    // Each paid task says its own daily limit (#2773).
    expect(
      within(reviewerRow('Cover reviewer')).getByText(
        'Mechanical Librarian asks for at most 4,000 cover comparisons a day.',
      ),
    ).toBeVisible()
    expect(
      within(reviewerRow('Description adviser')).getByText(
        'Mechanical Librarian asks for at most 3,000 description suggestions a day.',
      ),
    ).toBeVisible()
    expect(screen.queryByText(/reached its daily limit of/u)).toBeNull()
    expect(screen.getByRole('link', { name: /Set description advice in Policy/u })).toHaveAttribute(
      'href',
      '/policy?section=curation#description-advice',
    )
  })

  it('checks and saves a lab key, then offers that lab’s models to every task', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const keyed = labsAt(4, {
      keys_configured: { anthropic: true, openai: false, openrouter: false },
    })
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn<ReviewHttp['getReviewerAccess']>()
      .mockResolvedValueOnce(reviewerView)
      .mockResolvedValue({ ...reviewerView, revision: 4 })
    http.getReviewerLabAccess = vi.fn(async () => labsAt(3))
    let finish!: (value: ReviewerLabAccessView) => void
    http.configureLab = vi.fn(
      async () => await new Promise<ReviewerLabAccessView>((resolve) => (finish = resolve)),
    )
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    await user.type(row.getByLabelText('Anthropic API key'), 'sk-ant-synthetic')
    await user.click(row.getByRole('button', { name: 'Check and save' }))
    expect(row.getByRole('button', { name: 'Checking key…' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(http.configureLab).toHaveBeenCalledWith('anthropic', {
      expected_revision: 3,
      api_key: 'sk-ant-synthetic',
    })
    finish(keyed)
    expect(await row.findByText('Key saved')).toBeVisible()
    expect(row.queryByLabelText('Anthropic API key')).toBeNull()
    expect(row.getByRole('button', { name: 'Replace key' })).toBeVisible()
    // A saved key takes focus to its row's Replace key.
    await waitFor(() => expect(row.getByRole('button', { name: 'Replace key' })).toHaveFocus())
    expect(row.getByRole('button', { name: 'Remove' })).toBeVisible()
    const select = taskSelect('Cover reviewer')
    await waitFor(() => expect(select).not.toHaveAttribute('aria-disabled'))
    expect(
      [...select.querySelectorAll('optgroup')].map((group) => group.getAttribute('label')),
    ).toEqual(['Anthropic', 'OpenAI (add a key first)', 'OpenRouter (add a key first)'])
    expect([...select.querySelectorAll('option')].filter((option) => option.disabled)).toHaveLength(
      4,
    )
  })

  it('saves an OpenRouter key alone, keeping every model choice', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.configureOpenRouter = vi.fn(async () => ({
      ...reviewerView,
      revision: 4,
      openrouter_key_configured: true,
    }))
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('OpenRouter'))
    await user.type(row.getByLabelText('OpenRouter API key'), 'sk-or-synthetic')
    await user.click(row.getByRole('button', { name: 'Check and save' }))
    await waitFor(() =>
      expect(http.configureOpenRouter).toHaveBeenCalledWith({
        expected_revision: 3,
        api_key: 'sk-or-synthetic',
      }),
    )
    expect(await row.findByText('Key saved')).toBeVisible()
  })

  it.each([
    [
      'Anthropic',
      new ApiError(400, 'invalid_key'),
      'Anthropic rejected this key. Paste another key, then check it again.',
    ],
    [
      'OpenAI',
      new ApiError(429, 'quota_exhausted'),
      'OpenAI is out of credit. Add credit, then check the key again.',
    ],
    [
      'Anthropic',
      new ApiError(422, 'spend_limit_reached'),
      'Anthropic reached the spending limit set on your account. Raise the limit, or wait for it to reset, then check the key again.',
    ],
    ['OpenAI', new ApiError(422, 'request_refused'), 'OpenAI refused the request. Retry later.'],
    [
      'OpenAI',
      new ApiError(503, 'unreachable'),
      'OpenAI could not be reached. Check network access, then retry.',
    ],
  ] as const)('says why %s refused a key under its row (%s)', async (service, failure, copy) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.configureLab = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow(service))
    const key = row.getByLabelText(`${service} API key`)
    await user.type(key, 'sk-synthetic')
    await user.click(row.getByRole('button', { name: 'Check and save' }))
    expect(await row.findByRole('alert')).toHaveTextContent(copy)
    // What was typed stays for the next press.
    expect(key).toHaveValue('sk-synthetic')
  })

  // A service paused for credit says so under Key saved, and Check again
  // checks the saved key without asking for it (#2279).
  it.each([
    [
      'Anthropic',
      { service: 'anthropic', reason: 'quota_exhausted', later: true },
      'Out of credit. Add credit to your Anthropic account, then press Check again. Next automatic retry {when}.',
    ],
    [
      'OpenRouter',
      { service: 'openrouter', reason: 'spend_limit_reached', later: false },
      'Spending limit reached. Raise it on your OpenRouter account, or wait for it to reset, then press Check again. Retry due now.',
    ],
  ] as const)('says %s is paused and checks its saved key again', async (name, paused, copy) => {
    const user = userEvent.setup()
    const http = createHttp()
    const later = Math.floor(Date.now() / 1000) + 7_200
    const pause = {
      service: paused.service,
      reason: paused.reason,
      next_check_at: paused.later ? later : Math.floor(Date.now() / 1000) - 60,
    }
    let held = true
    http.getPreparation = vi.fn(async (): Promise<PreparationView> => ({
      ...idlePreparation,
      reviewer_pauses: held ? [pause] : [],
    }))
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => ({
      ...reviewerView,
      openrouter_key_configured: true,
    }))
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: true } }),
    )
    // A kept restore point is offered for deletion only after a key changes.
    http.getRestorePoint = vi.fn(async () => ({
      revision: 'a'.repeat(64),
      deletes_at: 1_900_000_000,
    }))
    // The check answers only when the test says, so its pending words show.
    let answer!: () => void
    const checked = new Promise<void>((resolve) => (answer = resolve))
    http.configureLab = vi.fn(async () => {
      await checked
      held = false
      return labsAt(4, { keys_configured: { anthropic: true, openai: false, openrouter: true } })
    })
    http.configureOpenRouter = vi.fn(async () => {
      await checked
      held = false
      return { ...reviewerView, revision: 4, openrouter_key_configured: true }
    })
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow(name))
    expect(
      await row.findByText(copy.replace('{when}', formatWhen(later, new Date()))),
    ).toBeVisible()
    await user.click(row.getByRole('button', { name: 'Check again' }))
    expect(await row.findByRole('button', { name: 'Checking key…' })).toBeVisible()
    if (paused.service === 'openrouter')
      expect(http.configureOpenRouter).toHaveBeenCalledWith({ expected_revision: 3, api_key: '' })
    else
      expect(http.configureLab).toHaveBeenCalledWith('anthropic', {
        expected_revision: 3,
        api_key: '',
      })
    answer()
    // The check answered, so the pause and its control are gone.
    await waitFor(() => expect(row.queryByRole('button', { name: 'Check again' })).toBeNull())
    await waitFor(() => expect(row.queryByText(/press Check again/u)).toBeNull())
    expect(row.getByText('Key saved')).toBeVisible()
    // Checking the saved key replaced nothing, so nothing is offered (#2770).
    expect(http.getRestorePoint).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: 'Restore point notice' })).toBeNull()
  })

  // A task at its daily limit says, in its own row, when the limit was
  // reached and when questions resume; the other task says nothing (#2773).
  it('says a task reached its daily limit in its row', async () => {
    const http = createHttp()
    const now = Math.floor(Date.now() / 1000)
    const reached = now - 7_200
    const resume = now + 18_000
    http.getPreparation = vi.fn(async (): Promise<PreparationView> => ({
      ...idlePreparation,
      reviewer_limits: [
        { task: 'description_rewrite', limit: 3_000, reached_at: reached, resumes_at: resume },
        // Its questions have resumed since the view was read, so it is over.
        { task: 'cover_observation', limit: 4_000, reached_at: reached, resumes_at: now - 60 },
      ],
    }))
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Description adviser'))
    expect(
      await row.findByText(
        `Mechanical Librarian reached its daily limit of 3,000 description suggestions at ${formatWhen(reached, new Date())}. Books are prepared without them until ${formatWhen(resume, new Date())}. Each suggestion left out is then asked for again.`,
      ),
    ).toBeVisible()
    expect(
      within(reviewerRow('Cover reviewer')).queryByText(/reached its daily limit of/u),
    ).toBeNull()
  })

  // A saved key's check refused for the reason the row's pause line gives adds
  // no second sentence: the line already says it. Any other refusal, a spending
  // limit included, is said with its own remedy, and so is every refusal of a
  // replacement key, which the line is not about (#2279).
  it.each([
    ['quota_exhausted', 'Check again', null],
    [
      'quota_exhausted',
      'Check and save',
      'Anthropic is out of credit. Add credit, then check the key again.',
    ],
    [
      'spend_limit_reached',
      'Check again',
      'Anthropic reached the spending limit set on your account. Raise the limit, or wait for it to reset, then check the key again.',
    ],
    [
      'spend_limit_reached',
      'Check and save',
      'Anthropic reached the spending limit set on your account. Raise the limit, or wait for it to reset, then check the key again.',
    ],
    ['request_refused', 'Check again', 'Anthropic refused the request. Retry later.'],
    [
      'invalid_key',
      'Check and save',
      'Anthropic rejected this key. Paste another key, then check it again.',
    ],
  ] as const)('says a paused row’s failed check (%s, %s) once', async (code, press, alert) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getPreparation = vi.fn(async (): Promise<PreparationView> => ({
      ...idlePreparation,
      reviewer_pauses: [{ service: 'anthropic', reason: 'quota_exhausted', next_check_at: null }],
    }))
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    http.configureLab = vi.fn(async () => {
      throw new ApiError(422, code)
    })
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    const line = 'Out of credit. Add credit to your Anthropic account, then press Check again.'
    expect(await row.findByText(line)).toBeVisible()
    if (press === 'Check and save') {
      await user.click(row.getByRole('button', { name: 'Replace key' }))
      await user.type(row.getByLabelText('Anthropic API key'), 'sk-ant-synthetic')
    }
    await user.click(row.getByRole('button', { name: press }))
    await waitFor(() => expect(http.configureLab).toHaveBeenCalledOnce())
    // The check has settled: its control reads as before.
    expect(await row.findByRole('button', { name: press })).toBeVisible()
    expect(row.getByText(line)).toBeVisible()
    if (alert === null) {
      expect(row.queryByRole('alert')).toBeNull()
      expect(row.queryByText(/out of credit|spending limit/u)).toBeNull()
    } else expect(row.getByRole('alert')).toHaveTextContent(alert)
  })

  // An answer elsewhere, such as a cover's, can end the pause while the owner
  // is on Check again: focus goes to Replace key, never to the page. Focus the
  // owner put elsewhere stays there (#2279).
  it.each([
    ['Check again', 'Replace key'],
    ['Remove', 'Remove'],
  ] as const)('keeps focus when the pause ends by itself on %s', async (held, next) => {
    const http = createHttp()
    let paused = true
    http.getPreparation = vi.fn(async (): Promise<PreparationView> => ({
      ...idlePreparation,
      reviewer_pauses: paused
        ? [{ service: 'anthropic', reason: 'quota_exhausted', next_check_at: null }]
        : [],
    }))
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    const { queryClient } = renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    await row.findByRole('button', { name: 'Check again' })
    act(() => row.getByRole('button', { name: held }).focus())
    paused = false
    await act(() => queryClient.invalidateQueries())
    await waitFor(() => expect(row.queryByRole('button', { name: 'Check again' })).toBeNull())
    expect(row.getByRole('button', { name: next })).toHaveFocus()
  })

  it('replaces a key behind Replace key and returns focus when kept', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    http.configureLab = vi.fn(async () =>
      labsAt(4, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    await user.click(row.getByRole('button', { name: 'Replace key' }))
    expect(row.getByLabelText('Anthropic API key')).toHaveValue('')
    // Replace key takes focus to the new key's field.
    await waitFor(() => expect(row.getByLabelText('Anthropic API key')).toHaveFocus())
    await user.click(row.getByRole('button', { name: 'Keep current key' }))
    await waitFor(() => expect(row.getByRole('button', { name: 'Replace key' })).toHaveFocus())
    expect(http.configureLab).not.toHaveBeenCalled()

    await user.click(row.getByRole('button', { name: 'Replace key' }))
    await user.type(row.getByLabelText('Anthropic API key'), 'sk-ant-replacement')
    await user.click(row.getByRole('button', { name: 'Check and save' }))
    await waitFor(() =>
      expect(http.configureLab).toHaveBeenCalledWith('anthropic', {
        expected_revision: 3,
        api_key: 'sk-ant-replacement',
      }),
    )
    // The replaced key takes focus back to Replace key.
    await waitFor(() => expect(row.getByRole('button', { name: 'Replace key' })).toHaveFocus())
  })

  it('removes a key only after a confirm that names the tasks it turns off', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const sonnet = { engine: 'anthropic' as const, family: 'claude_sonnet' as const }
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, {
        keys_configured: { anthropic: true, openai: false, openrouter: false },
        mappings: {
          cover_observation: sonnet,
          description_rewrite: null,
          cover_taste_build: sonnet,
          cover_taste_judge: null,
        },
      }),
    )
    http.clearLab = vi.fn(async () => labsAt(4))
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    await user.click(row.getByRole('button', { name: 'Remove' }))
    expect(http.clearLab).not.toHaveBeenCalled()
    const confirm = row.getByRole('group', { name: 'Confirm remove Anthropic key' })
    expect(
      within(confirm).getByText('Removing it turns off Cover reviewer and Taste profile.'),
    ).toBeVisible()
    expect(
      within(confirm).getByRole('button', { name: 'Confirm remove Anthropic key' }),
    ).toHaveFocus()
    await user.click(within(confirm).getByRole('button', { name: 'Keep Anthropic key' }))
    await waitFor(() => expect(row.getByRole('button', { name: 'Remove' })).toHaveFocus())

    await user.click(row.getByRole('button', { name: 'Remove' }))
    await user.click(row.getByRole('button', { name: 'Confirm remove Anthropic key' }))
    await waitFor(() => expect(http.clearLab).toHaveBeenCalledWith('anthropic', 3))
    expect(await row.findByText('No key')).toBeVisible()
    // A removed key takes focus to the row's key field.
    await waitFor(() => expect(row.getByLabelText('Anthropic API key')).toHaveFocus())
  })

  it('names the service in the description of each repeated key button', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: false, openai: true, openrouter: true } }),
    )
    renderRoute('/settings?group=reviewer', http)

    const anthropic = within(await findReviewerRow('Anthropic'))
    expect(anthropic.getByRole('button', { name: 'Check and save' })).toHaveAccessibleDescription(
      'Anthropic',
    )
    for (const service of ['OpenAI', 'OpenRouter']) {
      const row = within(reviewerRow(service))
      expect(row.getByRole('button', { name: 'Replace key' })).toHaveAccessibleDescription(service)
      expect(row.getByRole('button', { name: 'Remove' })).toHaveAccessibleDescription(service)
    }
    await user.click(within(reviewerRow('OpenAI')).getByRole('button', { name: 'Replace key' }))
    expect(
      within(reviewerRow('OpenAI')).getByRole('button', { name: 'Check and save' }),
    ).toHaveAccessibleDescription('OpenAI')
  })

  it('gives every field in the panel its own name with every task on OpenRouter model', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    renderRoute('/settings?group=reviewer', http)

    await findReviewerRow('Suggestions')
    for (const task of ['Cover reviewer', 'Description adviser', 'Taste profile', 'Suggestions']) {
      const select = taskSelect(task)
      await waitFor(() => expect(select).not.toHaveAttribute('aria-disabled'))
      fireEvent.change(select, { target: { value: 'openrouter' } })
      expect(select).toHaveValue('openrouter')
    }
    const panel = screen
      .getByRole('heading', { level: 3, name: 'Services' })
      .closest<HTMLElement>('.settings-reviewer')
    if (!panel) throw new Error('the Reviewer panel is required')
    const named: string[] = []
    for (const role of ['textbox', 'combobox', 'listbox', 'checkbox', 'radio', 'spinbutton']) {
      within(panel).queryAllByRole(role, {
        name: (name) => {
          named.push(name)
          return true
        },
      })
    }
    expect(named).toEqual(
      expect.arrayContaining([
        'Model for Cover reviewer',
        'Model for Description adviser',
        'Model for Taste profile',
        'Model for Suggestions',
        'Cover model',
        'Taste profile model',
      ]),
    )
    expect(named.filter((name, index) => named.indexOf(name) !== index)).toEqual([])
  })

  it('writes a model choice at once with the saved key and shows its pinned model and prices', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const keys = { anthropic: false, openai: true, openrouter: false }
    const luna = { engine: 'openai' as const, family: 'gpt_luna' as const }
    const chosen = (family: 'gpt_luna' | 'gpt_terra', revision: number) =>
      labsAt(revision, {
        keys_configured: keys,
        mappings: {
          cover_observation: { engine: 'openai', family },
          description_rewrite: null,
          cover_taste_build: null,
          cover_taste_judge: null,
        },
      })
    http.getSettings = vi.fn(async () => view())
    // The server's document: both views read it.
    let saved = chosen(luna.family, 3)
    http.getReviewerAccess = vi.fn(async () => ({ ...reviewerView, revision: saved.revision }))
    http.getReviewerLabAccess = vi.fn(async () => saved)
    let finish!: () => void
    http.configureLab = vi.fn(
      async () =>
        await new Promise<ReviewerLabAccessView>(
          (resolve) =>
            (finish = () => {
              saved = chosen('gpt_terra', 4)
              resolve(saved)
            }),
        ),
    )
    const { queryClient } = renderRoute('/settings?group=reviewer', http)
    queryClient.setQueryData(['covers', 'taste'], { stale: true })

    const cover = within(await findReviewerRow('Cover reviewer'))
    // The recommended model has no measurement note.
    expect(cover.getByText('gpt-6-luna · $0.10 in, $0.50 out per million tokens')).toBeVisible()
    expect(cover.queryByText('Not measured yet.')).toBeNull()
    await user.selectOptions(taskSelect('Cover reviewer'), 'gpt_terra')
    expect(http.configureLab).toHaveBeenCalledWith('openai', {
      expected_revision: 3,
      api_key: '',
      family: 'gpt_terra',
      task: 'cover_observation',
    })
    expect(cover.getByRole('status')).toHaveTextContent('Checking key…')
    // The choice stays shown while its key is checked.
    expect(taskSelect('Cover reviewer')).toHaveValue('gpt_terra')
    expect(cover.getByText('gpt-6.1-terra · $1.00 in, $5.00 out per million tokens')).toBeVisible()
    expect(taskSelect('Description adviser')).toHaveAttribute('aria-disabled', 'true')
    finish()
    expect(
      await cover.findByText('gpt-6.1-terra · $1.00 in, $5.00 out per million tokens'),
    ).toBeVisible()
    await waitFor(() => expect(cover.queryByRole('status')).toBeNull())
    expect(cover.getByText('Not measured yet.')).toBeVisible()
    expect(cover.getByText('gpt-6.1-terra · $1.00 in, $5.00 out per million tokens')).toBeVisible()
    expect(taskSelect('Cover reviewer')).toHaveValue('gpt_terra')
    // A model change makes Covers → Taste profile read it again.
    expect(queryClient.getQueryState(['covers', 'taste'])?.isInvalidated).toBe(true)
  })

  it('turns a task off through the selection route', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const labsView = labsAt(3, {
      keys_configured: { anthropic: false, openai: true, openrouter: false },
      mappings: {
        cover_observation: null,
        description_rewrite: null,
        cover_taste_build: null,
        cover_taste_judge: { engine: 'openai', family: 'gpt_luna' },
      },
    })
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi
      .fn<ReviewHttp['getReviewerLabAccess']>()
      .mockResolvedValueOnce(labsView)
      .mockResolvedValue({
        ...labsView,
        revision: 4,
        mappings: { ...labsView.mappings, cover_taste_judge: null },
      })
    http.selectReviewer = vi.fn(async () => ({ ...reviewerView, revision: 4 }))
    renderRoute('/settings?group=reviewer', http)

    await findReviewerRow('Suggestions')
    expect(taskSelect('Suggestions')).toHaveValue('gpt_luna')
    await user.selectOptions(taskSelect('Suggestions'), 'off')
    await waitFor(() =>
      expect(http.selectReviewer).toHaveBeenCalledWith(null, 3, undefined, 'cover_taste_judge'),
    )
    await waitFor(() => expect(taskSelect('Suggestions')).toHaveValue('off'))
    expect(taskSelect('Taste profile')).toHaveValue('off')
  })

  it('holds every write while the two views disagree, and reads only the older one again', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let release!: (value: ReviewerAccessView) => void
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn<ReviewHttp['getReviewerAccess']>()
      .mockResolvedValueOnce(reviewerView)
      .mockImplementationOnce(async () => await new Promise((resolve) => (release = resolve)))
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(5, { keys_configured: { anthropic: false, openai: true, openrouter: false } }),
    )
    renderRoute('/settings?group=reviewer', http)

    await findReviewerRow('Cover reviewer')
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    const select = taskSelect('Cover reviewer')
    expect(select).toHaveAttribute('aria-disabled', 'true')
    expect(
      within(reviewerRow('OpenAI')).getByRole('button', { name: 'Replace key' }),
    ).toHaveAttribute('aria-disabled', 'true')
    await user.selectOptions(select, 'gpt_luna')
    expect(http.configureLab).not.toHaveBeenCalled()
    release({ ...reviewerView, revision: 5 })
    await waitFor(() => expect(select).not.toHaveAttribute('aria-disabled'))
    // Once they agree nothing is read again.
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(http.getReviewerAccess).toHaveBeenCalledTimes(2)
    expect(http.getReviewerLabAccess).toHaveBeenCalledTimes(1)
  })

  it('reads a view that stays behind only once, so writes stay held without a loop', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () => labsAt(5))
    renderRoute('/settings?group=reviewer', http)

    await findReviewerRow('Cover reviewer')
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(http.getReviewerAccess).toHaveBeenCalledTimes(2)
    expect(http.getReviewerLabAccess).toHaveBeenCalledTimes(1)
    expect(taskSelect('Cover reviewer')).toHaveAttribute('aria-disabled', 'true')
  })

  it('says a stale refusal, puts the saved choice back and reads both views again', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const labsView = labsAt(3, {
      keys_configured: { anthropic: true, openai: false, openrouter: false },
    })
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () => labsView)
    http.configureLab = vi.fn(async () => {
      throw new ApiError(409, 'reviewer_access_stale')
    })
    renderRoute('/settings?group=reviewer', http)

    const cover = within(await findReviewerRow('Cover reviewer'))
    await user.selectOptions(taskSelect('Cover reviewer'), 'claude_opus')
    expect(await cover.findByRole('alert')).toHaveTextContent(
      'Reviewer settings changed elsewhere. Check the choices shown, then try again.',
    )
    expect(taskSelect('Cover reviewer')).toHaveValue('off')
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(http.getReviewerLabAccess).toHaveBeenCalledTimes(2))
  })

  it.each([
    [
      new ApiError(422, 'model_unavailable'),
      'Anthropic does not offer Claude Opus to this key. Choose another model.',
    ],
    [
      new UncertainMutationError({
        operation: 'PUT /api/v1/reviewer-access/anthropic',
        responseStatus: 200,
        at: '/revision',
        reason: 'required',
      }),
      'No answer came back. Check whether the reviewer change was saved before trying again.',
    ],
  ])('says why a model choice was not saved (%s)', async (failure, copy) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    http.configureLab = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings?group=reviewer', http)

    const cover = within(await findReviewerRow('Cover reviewer'))
    await user.selectOptions(taskSelect('Cover reviewer'), 'claude_opus')
    expect(await cover.findByRole('alert')).toHaveTextContent(copy)
  })

  it('opens the cover OpenRouter controls with no key field and saves with the saved key', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let finish!: (value: ReviewerAccessView) => void
    http.getSettings = vi.fn(async () => view('file'))
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    http.configureOpenRouter = vi.fn(
      async () => await new Promise<ReviewerAccessView>((resolve) => (finish = resolve)),
    )
    renderRoute('/settings?group=reviewer', http)

    const row = await findReviewerRow('Cover reviewer')
    const cover = within(row)
    expect(cover.queryByRole('combobox', { name: 'Cover model' })).toBeNull()
    await user.selectOptions(taskSelect('Cover reviewer'), 'openrouter')
    // Choosing OpenRouter model writes nothing by itself.
    expect(http.configureOpenRouter).not.toHaveBeenCalled()
    expect(cover.queryByLabelText(/API key/u)).toBeNull()
    expect(
      cover.getByText('Cover previews are sent to OpenRouter and its selected provider.'),
    ).toBeVisible()
    await user.click(cover.getByRole('combobox', { name: 'Cover model' }))
    expect(
      within(screen.getByRole('listbox'))
        .getAllByRole('option')
        .map((option) => option.textContent),
    ).toEqual([
      'Choose a model',
      'GPT-6 Luna (openai/gpt-6-luna)',
      'dots-studio/dots-3-note-preview:free',
      'Custom model ID',
    ])
    await user.click(screen.getByRole('option', { name: 'GPT-6 Luna (openai/gpt-6-luna)' }))
    expect(screen.getByText('Recommended. Paid.')).toBeVisible()
    await pickModel(user, 'Cover model', 'dots-studio/dots-3-note-preview:free')
    expect(
      screen.getByText(/Not yet tested by Mechanical Librarian\. 20 requests\/minute/u),
    ).toBeVisible()
    await pickModel(user, 'Cover model', 'Custom model ID')
    await user.type(
      cover.getByRole('textbox', { name: 'Cover model ID' }),
      'xiaomi/mimo-v2.6-flash',
    )
    await user.click(cover.getByRole('button', { name: 'Use for cover reviews' }))
    expect(http.configureOpenRouter).toHaveBeenCalledWith({
      expected_revision: 3,
      api_key: '',
      model: 'xiaomi/mimo-v2.6-flash',
    })
    expect(cover.getByText('Status: checking')).toBeVisible()
    finish({
      ...openRouterKeyed,
      revision: 4,
      mapping: { engine: 'openrouter', model: 'xiaomi/mimo-v2.6-flash' },
      openrouter: {
        ...reviewerView.openrouter,
        state: 'usable',
        model: 'xiaomi/mimo-v2.6-flash',
        tier: 'paid',
      },
    })
    expect(await cover.findByText('Status: ready to use')).toBeVisible()
    expect(taskSelect('Cover reviewer')).toHaveValue('openrouter')
  })

  it.each([
    [
      new ApiError(503, 'reviewer_access_unavailable'),
      'No answer came back. Check whether the reviewer change was saved before trying again.',
    ],
    // An answer the decoder refuses may follow a committed write (#1690).
    [
      new UncertainMutationError({
        operation: 'PUT /api/v1/reviewer-access/openrouter',
        responseStatus: 200,
        at: '/openrouter',
        reason: 'required',
      }),
      'No answer came back. Check whether the reviewer change was saved before trying again.',
    ],
    [
      new ApiError(503, 'unreachable'),
      'OpenRouter could not be reached. Check network access, then retry.',
    ],
  ])(
    'reports a cover OpenRouter choice failing with %s and reads access again',
    async (failure, copy) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view('file'))
      http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
      http.configureOpenRouter = vi.fn(async () => {
        throw failure
      })
      renderRoute('/settings?group=reviewer', http)
      await findReviewerRow('Cover reviewer')
      await user.selectOptions(taskSelect('Cover reviewer'), 'openrouter')
      await pickModel(user, 'Cover model', 'GPT-6 Luna (openai/gpt-6-luna)')
      await user.click(screen.getByRole('button', { name: 'Use for cover reviews' }))

      expect(await screen.findByText(copy)).toBeVisible()
      const failedAt = () =>
        vi.mocked(http.configureOpenRouter).mock.invocationCallOrder[0] ?? Infinity
      await waitFor(() =>
        expect(
          vi
            .mocked(http.getReviewerAccess)
            .mock.invocationCallOrder.some((order) => order > failedAt()),
        ).toBe(true),
      )
      expect(http.configureOpenRouter).toHaveBeenCalledOnce()
    },
  )

  it('discloses the cover request basis without a price, a date or a cheapest claim', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => ({
      ...openRouterKeyed,
      mapping: { engine: 'openrouter' as const, model: 'openai/gpt-4o-mini' },
      openrouter: {
        ...reviewerView.openrouter,
        state: 'usable' as const,
        model: 'openai/gpt-4o-mini',
        tier: 'paid' as const,
      },
    }))
    renderRoute('/settings?group=reviewer', http)

    const row = await findReviewerRow('Cover reviewer')
    const cover = within(row)
    expect(taskSelect('Cover reviewer')).toHaveValue('openrouter')
    const facts = row.querySelector('.settings-reviewer-facts')
    expect(facts).not.toBeNull()
    expect(cover.getAllByRole('term').map((term) => term.textContent)).toEqual([
      'Model',
      'Capabilities',
      'Prices in USD',
      'Example cost per 1,000 works',
    ])
    expect(cover.getByText('openai/gpt-4o-mini', { selector: 'dd' })).toBeVisible()
    expect(cover.getByText(/Image input, text output and structured output/u)).toBeVisible()
    expect(cover.getByText('Test this model to see its prices.')).toBeVisible()
    // With no monthly limit the packaged example cost shows and no estimate
    // does (ADR-0120, C9).
    expect(cover.getByText('Cover review: not measured for this model.')).toBeVisible()
    expect(cover.queryByText(/Estimate for your|No estimate for this model/u)).toBeNull()
    expect(cover.getByText('One request per work, with every cover it compares.')).toBeVisible()
    expect(cover.getByText('A new model or service compares your covers again.')).toBeVisible()
    expect(cover.queryByText(/Metadata observed|Maximum-size|sample|methodology/u)).toBeNull()
    // The Model row tracks a controlled input, so the list must not be a live
    // region; the status paragraph owns the announcements.
    expect(facts).not.toHaveAttribute('aria-live')
    expect(row.querySelector('p[aria-live]')).not.toBeNull()
    const action = cover.getByRole('button', { name: 'Use for cover reviews' })
    expect(
      action.compareDocumentPosition(facts as Node) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })

  it('tracks the typed cover model in the disclosure before anything is saved', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    renderRoute('/settings?group=reviewer', http)

    await findReviewerRow('Cover reviewer')
    await user.selectOptions(taskSelect('Cover reviewer'), 'openrouter')
    const cover = within(reviewerRow('Cover reviewer'))
    expect(cover.getByText('None yet. Choose a model above.', { selector: 'dd' })).toBeVisible()
    expect(cover.getByText('Cover review: not measured for this model.')).toBeVisible()
    await pickModel(user, 'Cover model', 'Custom model ID')
    const model = cover.getByRole('textbox', { name: 'Cover model ID' })
    await user.type(model, 'openai/gpt-4o')
    expect(cover.getByText('openai/gpt-4o', { selector: 'dd' })).toBeVisible()
    expect(cover.queryByText(/None yet\. Choose a model above/u)).toBeNull()
    // Clearing the field returns the row to the instruction rather than to a
    // model the page no longer offers.
    await user.clear(model)
    expect(cover.getByText(/None yet\. Choose a model above/u)).toBeVisible()
  })

  it.each([
    ['response_too_large', /answer too large to read\. Retry later, or choose another model\./u],
    ['timed_out', /did not answer in time\. Check network access, then retry\./u],
    [
      'data_policy_refused',
      /Change your privacy settings on OpenRouter, or choose another model\./u,
    ],
    ['image_limit_exceeded', /fewer images than a cover review sends\. Choose another vision/u],
  ] as const)('says what to change for an OpenRouter %s status', async (state, copy) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => ({
      ...reviewerView,
      mapping: { engine: 'openrouter' as const, model: 'provider/model' },
      openrouter_key_configured: true,
      openrouter: {
        ...reviewerView.openrouter,
        state,
        reason: state,
        model: 'provider/model',
        tier: null,
      },
    }))
    renderRoute('/settings?group=reviewer', http)
    expect(await screen.findByText(copy)).toHaveAttribute('role', 'alert')
  })

  it('keeps one draft across sections with true per-section counts that clear on revert', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings', http)
    const nav = within(await screen.findByRole('navigation', { name: 'Settings sections' }))
    const endpoint = screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()

    await user.clear(endpoint)
    await user.type(endpoint, 'https://other.invalid')
    expect(nav.getByRole('button', { name: /Audiobookshelf/ })).toHaveAccessibleDescription(
      '1 changed field',
    )
    const row = endpoint.closest('.settings-field-row')
    expect(row).toHaveClass('is-changed')
    // The same compact pill as every other state chip (#1289).
    expect(row?.querySelector('.status-pill.is-notice')).toHaveTextContent('Changed')
    await user.click(nav.getByRole('button', { name: /Appearance/ }))
    await user.click(segment('Motion', 'Always reduced'))
    expect(screen.getByText('2 unsaved changes')).toBeVisible()
    expect(nav.getByRole('button', { name: /Appearance/ })).toHaveAccessibleDescription(
      '1 changed field',
    )

    await user.click(nav.getByRole('button', { name: /Audiobookshelf/ }))
    const kept = screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })
    expect(kept).toHaveValue('https://other.invalid')
    await user.clear(kept)
    await user.type(kept, 'https://library.invalid')
    const connection = nav.getByRole('button', { name: /Audiobookshelf/ })
    expect(connection).not.toHaveAccessibleDescription()
    expect(connection.querySelector('.cm-change-count')).toBeNull()
    expect(kept.closest('.settings-field-row')).not.toHaveClass('is-changed')
    expect(screen.getByText('1 unsaved change')).toBeVisible()
    await user.click(nav.getByRole('button', { name: /Appearance/ }))
    await user.click(segment('Motion', 'Follow system'))
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('saves edits from several sections in one revision-checked write', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: { ...savedDocument(request.document), revision: 4 } }
    })
    renderRoute('/settings?group=providers', http)
    await screen.findByRole('group', { name: 'Use Hardcover' })
    await user.click(segment('Use Hardcover', 'Off'))
    await user.click(screen.getByRole('button', { name: 'Clear Hardcover API key' }))
    await user.click(screen.getByRole('button', { name: 'Confirm clear Hardcover API key' }))
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    await user.click(segment('Motion', 'Always reduced'))
    // Turning Hardcover off also turns its saved cover evidence off.
    expect(screen.getByText('5 unsaved changes')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    const review = screen.getByRole('list')
    expect(review).toHaveTextContent('Hardcover cover evidence')
    expect(review).toHaveTextContent('Hardcover API key')
    expect(review).toHaveTextContent('Will be cleared')
    expect(review).not.toHaveTextContent('abcd')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.expected_revision).toBe(3)
    expect(savedRequest?.document.reduced_motion).toBe('always_reduced')
    expect(savedRequest?.secrets).toEqual([
      { field_id: 'provider.hardcover.key', operation: 'clear' },
    ])
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
  })

  it('validates sections that are not on screen and takes the owner to the first problem', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings', http)
    await user.click(await screen.findByRole('button', { name: 'Clear Audiobookshelf access key' }))
    await user.click(
      screen.getByRole('button', { name: 'Confirm clear Audiobookshelf access key' }),
    )
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    await user.click(segment('Motion', 'Always reduced'))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    expect(await screen.findByRole('heading', { level: 2, name: 'Audiobookshelf' })).toBeVisible()
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: 'Keep configured Audiobookshelf access key' }),
      ).toHaveFocus(),
    )
    expect(screen.getByRole('alert')).toHaveTextContent('Audiobookshelf needs an access key.')
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('reopens a pending key replacement when the review list links back to it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=providers', http)
    await user.click(await screen.findByRole('button', { name: 'Replace Hardcover API key' }))
    await user.type(screen.getByLabelText('Replacement Hardcover API key'), 'new-secret')
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    await user.click(
      within(screen.getByRole('list')).getByRole('button', { name: /Hardcover API key/ }),
    )

    const replacement = await screen.findByLabelText('Replacement Hardcover API key')
    expect(replacement).toHaveValue('new-secret')
    await waitFor(() => expect(replacement).toHaveFocus())
  })

  it('turns a pending replacement into a set when newer settings cleared the key', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const cleared: SettingsView = {
      ...view(),
      document: { ...document, revision: 4 },
      secrets: view().secrets.filter((item) => item.field_id !== 'provider.hardcover.key'),
    }
    http.getSettings = vi.fn().mockResolvedValueOnce(view()).mockResolvedValue(cleared)
    http.writeSettings = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(409, 'settings_revision_stale'))
      .mockResolvedValue({ ...cleared, document: { ...document, revision: 5 } })
    renderRoute('/settings?group=providers', http)
    await user.click(await screen.findByRole('button', { name: 'Replace Hardcover API key' }))
    await user.type(screen.getByLabelText('Replacement Hardcover API key'), 'new-secret')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(await screen.findByText(/Your changes were kept/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledTimes(2))
    expect(http.writeSettings).toHaveBeenLastCalledWith(
      expect.objectContaining({
        expected_revision: 4,
        secrets: [{ field_id: 'provider.hardcover.key', operation: 'set', value: 'new-secret' }],
      }),
    )
  })

  it('discards every section at once and announces it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.type(endpoint, '/edited')
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    await user.click(segment('Motion', 'Always reduced'))
    await user.click(screen.getByRole('button', { name: 'Discard all' }))

    expect(segment('Motion', 'Follow system')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('All unsaved settings changes were discarded.')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Appearance' })).toHaveFocus())
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
    await user.click(screen.getByRole('button', { name: /Audiobookshelf/ }))
    expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
      'https://library.invalid',
    )
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('links a change in the review list back to a control in a closed advanced section', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=background', http)
    await user.click(await screen.findByText('Response and file size limits'))
    const archive = screen.getByRole('spinbutton', { name: 'Ebook file limit' })
    await user.clear(archive)
    await user.type(archive, '1048576')
    await user.click(screen.getByText('Response and file size limits'))
    await user.click(screen.getByRole('button', { name: /Appearance/ }))
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    await user.click(
      within(screen.getByRole('list')).getByRole('button', { name: /Ebook file limit/ }),
    )

    expect(await screen.findByRole('heading', { level: 2, name: 'Background work' })).toBeVisible()
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Ebook file limit' })).toHaveFocus(),
    )
  })

  it.each([
    [
      new ApiError(422, 'invalid_settings'),
      /^Nothing was saved\. Check the values and save again\.$/,
    ],
    [new CsrfRenewedError(), /^Your session was refreshed\. Press again\.$/],
  ])('keeps every edit when the server rejects a save with %s', async (failure, copy) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.type(endpoint, '/edited')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    expect(await screen.findByText(copy)).toBeVisible()
    expect(endpoint).toHaveValue('https://library.invalid/edited')
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeEnabled()
  })

  it('offers a compact section selector that carries change counts', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const { router } = renderRoute('/settings?group=appearance', http)
    await user.click(await screen.findByRole('button', { name: 'Always reduced' }))
    await user.click(screen.getByRole('combobox', { name: 'Settings section' }))
    expect(screen.getByRole('option', { name: 'Appearance · 1 changed' })).toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'Libraries' }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Libraries' })).toBeVisible()
    expect(router.state.location.search).toEqual({ group: 'libraries' })
    expect(screen.getByText('1 unsaved change')).toBeVisible()
  })

  // Sizes read in MB (1,048,576 bytes) and polling and sign-in length in
  // minutes; the document still keeps whole bytes and seconds (#1286, A5).
  it('shows sizes in MB and polling in minutes', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const { router } = renderRoute('/settings?group=background', http)

    const polling = await screen.findByRole('spinbutton', { name: 'Library polling interval' })
    expect(polling).toHaveValue(15)
    expect(polling).toHaveAttribute('min', '1')
    expect(polling).toHaveAttribute('max', '1440')
    expect(polling.parentElement).toHaveTextContent('minutes')
    expect(screen.getByRole('spinbutton', { name: 'Request timeout' })).toHaveValue(30)
    await user.click(screen.getByText('Response and file size limits'))
    expect(screen.getByRole('spinbutton', { name: 'Audiobookshelf response limit' })).toHaveValue(1)
    // 64 KiB is exactly 0.0625 MB, and the hint says 64 KB beside it.
    const source = screen.getByRole('spinbutton', { name: 'Source response limit' })
    expect(source).toHaveValue(0.0625)
    expect(source.parentElement).toHaveTextContent('MB (64 KB)')
    // The unit beside each number is announced with it, not only seen.
    const spinbuttons = screen.getAllByRole('spinbutton')
    expect(spinbuttons.length).toBeGreaterThan(3)
    for (const input of spinbuttons) {
      const unit = input.parentElement?.querySelector('small')
      expect(unit?.textContent).toMatch(/^(MB|seconds|minutes)/u)
      expect(input.getAttribute('aria-describedby')?.split(' ')).toContain(unit?.id)
      expect(input).toHaveAccessibleDescription(
        new RegExp(`^${(unit?.textContent ?? '').replace(/[\\^$.*+?()[\]{}|]/gu, '\\$&')} `, 'u'),
      )
    }
    expect(screen.getByRole('spinbutton', { name: 'Ebook file limit' })).toHaveValue(256)
    expect(
      screen.getByRole('spinbutton', { name: 'Ebook file limit' }).parentElement,
    ).toHaveTextContent('MB')
    expect(window.document.body).not.toHaveTextContent(/\bbytes\b|KiB|MiB/u)

    await act(async () => router.navigate({ to: '/settings', search: { group: 'access' } }))
    expect(await screen.findByRole('spinbutton', { name: 'Sign-in length' })).toHaveValue(43_200)
  })

  it('saves an untouched document byte-identically', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    // Values no display unit divides evenly survive a save they were not part of.
    const awkward = {
      ...document,
      limits: { ...document.limits, provider_response_bytes: 65_537, target_response_bytes: 1_025 },
      server: { ...document.server, library_polling_interval_seconds: 901 },
    }
    let saved: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => ({ ...view(), document: awkward }))
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      saved = request
      return { ...view(), document: savedDocument(request.document) }
    })
    renderRoute('/settings', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.type(endpoint, '/edited')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(saved?.document.limits).toEqual(awkward.limits)
    expect(saved?.document.server).toEqual(awkward.server)
  })

  it('writes an edited MB or minute value as exact whole bytes or seconds', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let saved: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      saved = request
      return { ...view(), document: savedDocument(request.document) }
    })
    renderRoute('/settings?group=background', http)

    const polling = await screen.findByRole('spinbutton', { name: 'Library polling interval' })
    await user.clear(polling)
    await user.type(polling, '2.5')
    await user.click(screen.getByText('Response and file size limits'))
    const provider = screen.getByRole('spinbutton', { name: 'Source response limit' })
    await user.clear(provider)
    await user.type(provider, '0.2')
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    expect(screen.getByRole('list')).toHaveTextContent('15 minutes')
    expect(screen.getByRole('list')).toHaveTextContent('2.5 minutes')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(saved?.document.server.library_polling_interval_seconds).toBe(150)
    expect(saved?.document.limits.provider_response_bytes).toBe(209_715)
    expect(Number.isInteger(saved?.document.limits.provider_response_bytes)).toBe(true)
    expect(saved?.document.limits.target_response_bytes).toBe(document.limits.target_response_bytes)
  })

  it('reads a size below one MB exactly, with its KB beside it, and keeps its bytes', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let saved: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      saved = request
      return { ...view(), document: savedDocument(request.document) }
    })
    renderRoute('/settings?group=background', http)

    await user.click(await screen.findByText('Response and file size limits'))
    const source = screen.getByRole('spinbutton', { name: 'Source response limit' })
    expect(source).toHaveValue(0.0625)
    expect(source.parentElement).toHaveTextContent('MB (64 KB)')
    expect(source.parentElement).not.toHaveTextContent('0.063')
    // A whole MB needs no KB beside it.
    expect(
      screen.getByRole('spinbutton', { name: 'Audiobookshelf response limit' }).parentElement,
    ).not.toHaveTextContent('KB')
    // An edit to 0.125 MB writes exactly 128 KB, and the hint follows the edit.
    await user.clear(source)
    await user.type(source, '0.125')
    expect(source.parentElement).toHaveTextContent('MB (128 KB)')
    // The range error reads in the field's own unit, its exact MB reading back
    // to 1,024 bytes, with the KB beside it.
    await user.clear(source)
    await user.type(source, '0.0001')
    expect(source).toHaveAccessibleDescription(
      /Source response limit must be from 0\.000977 MB \(1 KB\) to 0\.25 MB \(256 KB\)\./u,
    )
    // What the field shows is what it saves: 0.123 MB stays 0.123, never 0.12.
    await user.clear(source)
    await user.type(source, '0.123')
    expect(source).toHaveValue(0.123)
    expect(source.parentElement).toHaveTextContent('MB (125.952 KB)')
    await user.clear(source)
    await user.type(source, '0.125')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(saved?.document.limits.provider_response_bytes).toBe(131_072)
  })

  it('states range errors in display units', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=background', http)

    const polling = await screen.findByRole('spinbutton', { name: 'Library polling interval' })
    await user.clear(polling)
    await user.type(polling, '0.5')
    expect(polling).toHaveAttribute('aria-invalid', 'true')
    expect(polling).toHaveAccessibleDescription(
      /Library polling interval must be from 1 to 1,440 minutes\./u,
    )
    await user.clear(polling)
    await user.type(polling, '1')
    expect(polling).not.toHaveAttribute('aria-invalid', 'true')
    const timeout = screen.getByRole('spinbutton', { name: 'Request timeout' })
    expect(timeout).toHaveAccessibleDescription(/1 to 60 seconds/u)
    await user.clear(timeout)
    await user.type(timeout, '61')
    expect(timeout).toHaveAccessibleDescription(/Request timeout must be from 1 to 60 seconds\./u)
  })

  it('renders and range-validates the audiobook source limit beside the archive one', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    renderRoute('/settings?group=background', http)

    await user.click(await screen.findByText('Response and file size limits'))
    const audio = screen.getByRole('spinbutton', { name: 'Audiobook file limit' })
    // Sizes read in MB (1,048,576 bytes), never as raw bytes (#1286).
    expect(audio).toHaveValue(8192)
    // Its own ceiling, not the EPUB archive's: an audiobook is read by header
    // and is routinely larger than any archive this build admits.
    expect(audio).toHaveAttribute('max', '16384')
    expect(screen.getByRole('spinbutton', { name: 'Ebook file limit' })).toHaveAttribute(
      'max',
      '256',
    )

    await user.clear(audio)
    await user.type(audio, '0.0009')
    expect(audio).toHaveAttribute('aria-invalid', 'true')
    expect(audio).toHaveAccessibleDescription(
      /Audiobook file limit must be from 0\.000977 MB \(1 KB\) to 16,384 MB \(16 GB\)\./u,
    )
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(audio).toHaveFocus())
    expect(http.writeSettings).not.toHaveBeenCalled()

    // A GB aside stops at two decimals; the MB value beside it stays exact.
    await user.clear(audio)
    await user.type(audio, '1025.3115')
    expect(audio).toHaveValue(1025.3115)
    expect(audio.parentElement).toHaveTextContent('MB (1 GB)')
    await user.clear(audio)
    await user.type(audio, '1536.5')
    expect(audio.parentElement).toHaveTextContent('MB (1.5 GB)')
    expect(audio).toHaveAccessibleDescription(/^MB \(1\.5 GB\) /u)
    await user.clear(audio)
    await user.type(audio, '2047.99')
    expect(audio.parentElement).toHaveTextContent(/MB \(2 GB\)$/u)
    await user.clear(audio)
    await user.type(audio, '1100.123')
    expect(audio.parentElement).toHaveTextContent(/MB \(1\.07 GB\)$/u)

    await user.clear(audio)
    await user.type(audio, '16385')
    expect(audio).toHaveAttribute('aria-invalid', 'true')

    await user.clear(audio)
    await user.type(audio, '16384')
    expect(audio).not.toHaveAttribute('aria-invalid', 'true')
    expect(screen.queryByText(/need fixing before saving/u)).toBeNull()
  })
})

// Chooses OpenRouter model for the description adviser, which opens its
// OpenRouter controls, and returns their Use button.
const openDescription = async (user: ReturnType<typeof userEvent.setup>) => {
  await findReviewerRow('Description adviser')
  await waitFor(() =>
    expect(taskSelect('Description adviser')).not.toHaveAttribute('aria-disabled'),
  )
  await user.selectOptions(taskSelect('Description adviser'), 'openrouter')
  return screen.getByRole('button', { name: 'Use this OpenRouter model for descriptions' })
}

it('discloses description prices before activation and preserves the cover task and automatic preference', async () => {
  const http = createHttp()
  const initial: ReviewerAccessView = {
    ...reviewerView,
    mapping: { engine: 'openrouter', model: 'example/cover-a' },
    openrouter_key_configured: true,
  }
  const metadata = {
    model: 'example/text-b',
    observed_at: 100,
    prompt_price: '0.000001',
    completion_price: '0.000002',
    request_price: '0',
    text_input: true as const,
    text_output: true as const,
    structured_outputs: true as const,
  }
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => initial)
  http.testDescriptionModel = vi.fn(async () => ({ ...metadata, estimate: null }))
  http.configureOpenRouter = vi.fn(async () => ({
    ...initial,
    revision: 4,
    description_mapping: { engine: 'openrouter' as const, model: metadata.model },
    description_metadata: metadata,
  }))
  renderRoute('/settings?group=reviewer', http)
  const user = userEvent.setup()
  const enable = await openDescription(user)
  expect(enable).toBeDisabled()
  expect(screen.getByRole('link', { name: /Set description advice in Policy/ })).toHaveAttribute(
    'href',
    '/policy?section=curation#description-advice',
  )
  await user.click(screen.getByRole('combobox', { name: 'Description model' }))
  await user.click(screen.getByRole('option', { name: 'Custom model ID' }))
  await user.type(screen.getByRole('textbox', { name: 'Description model ID' }), metadata.model)
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
  expect(
    await screen.findAllByText(
      /^(Cover review|Description advice): not measured for this model\.$/u,
    ),
  ).toHaveLength(4)
  expect(screen.getByText(metadata.model, { selector: 'dd' })).toBeVisible()
  expect(screen.queryByText('Metadata observed', { selector: 'dt' })).toBeNull()
  expect(screen.getByText(/0.000001 per input token/)).toBeVisible()
  expect(http.configureOpenRouter).not.toHaveBeenCalled()
  await user.click(enable)
  await waitFor(() =>
    expect(http.configureOpenRouter).toHaveBeenCalledWith({
      expected_revision: 3,
      api_key: '',
      model: metadata.model,
      task: 'description_rewrite',
    }),
  )
  expect(http.writeSettings).not.toHaveBeenCalled()
  expect(document.description_advice.automatic_application).toBe(false)
})

// Another session changed reviewer access: the refusal reads it again, so
// Try again sends the current revision and succeeds.
it('saves the description model on Try again after a stale refusal', async () => {
  const http = createHttp()
  const initial: ReviewerAccessView = {
    ...reviewerView,
    mapping: { engine: 'openrouter', model: 'example/cover-a' },
    openrouter_key_configured: true,
  }
  const metadata = {
    model: 'example/text-b',
    observed_at: 100,
    prompt_price: '0.000001',
    completion_price: '0.000002',
    request_price: '0',
    text_input: true as const,
    text_output: true as const,
    structured_outputs: true as const,
  }
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi
    .fn()
    .mockResolvedValueOnce(initial)
    .mockResolvedValue({ ...initial, revision: 7 })
  http.testDescriptionModel = vi.fn(async () => ({ ...metadata, estimate: null }))
  http.configureOpenRouter = vi
    .fn()
    .mockRejectedValueOnce(new ApiError(409, 'access_changed'))
    .mockResolvedValue({
      ...initial,
      revision: 8,
      description_mapping: { engine: 'openrouter' as const, model: metadata.model },
      description_metadata: metadata,
    })
  renderRoute('/settings?group=reviewer', http)
  const user = userEvent.setup()
  const enable = await openDescription(user)
  await user.click(screen.getByRole('combobox', { name: 'Description model' }))
  await user.click(screen.getByRole('option', { name: 'Custom model ID' }))
  await user.type(screen.getByRole('textbox', { name: 'Description model ID' }), metadata.model)
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
  await screen.findByText(metadata.model, { selector: 'dd' })
  await user.click(enable)
  expect(
    await screen.findByText(
      'Description adviser setup did not complete. Check the model and key, then try again.',
    ),
  ).toBeVisible()
  await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
  await user.click(enable)
  await waitFor(() =>
    expect(http.configureOpenRouter).toHaveBeenLastCalledWith({
      expected_revision: 7,
      api_key: '',
      model: metadata.model,
      task: 'description_rewrite',
    }),
  )
})

it('discloses an unavailable description request price and still saves the model', async () => {
  const http = createHttp()
  const initial: ReviewerAccessView = {
    ...reviewerView,
    mapping: { engine: 'openrouter', model: 'example/cover-a' },
    openrouter_key_configured: true,
  }
  const metadata = {
    model: 'example/text-b',
    observed_at: 100,
    prompt_price: '0.000001',
    completion_price: '0.000002',
    request_price: null,
    text_input: true as const,
    text_output: true as const,
    structured_outputs: true as const,
  }
  const prices = '0.000001 per input token, 0.000002 per output token, Unavailable per request.'
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => initial)
  http.testDescriptionModel = vi.fn(async () => ({ ...metadata, estimate: null }))
  http.configureOpenRouter = vi.fn(async () => ({
    ...initial,
    revision: 4,
    description_mapping: { engine: 'openrouter' as const, model: metadata.model },
    description_metadata: metadata,
    description: {
      engine: 'openrouter' as const,
      state: 'usable' as const,
      reason: null,
      model: metadata.model,
      tier: 'paid' as const,
    },
  }))
  renderRoute('/settings?group=reviewer', http)
  const user = userEvent.setup()
  const enable = await openDescription(user)
  await user.click(screen.getByRole('combobox', { name: 'Description model' }))
  await user.click(screen.getByRole('option', { name: 'Custom model ID' }))
  await user.type(screen.getByRole('textbox', { name: 'Description model ID' }), metadata.model)
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
  expect(await screen.findByText(prices, { selector: 'dd' })).toBeVisible()
  await user.click(enable)
  expect(
    await within(reviewerRow('Description adviser')).findByText('Status: ready to use'),
  ).toBeVisible()
  expect(http.configureOpenRouter).toHaveBeenCalledWith({
    expected_revision: 3,
    api_key: '',
    model: metadata.model,
    task: 'description_rewrite',
  })
  expect(screen.getByText(prices, { selector: 'dd' })).toBeVisible()
})

it('reloads reviewer access and says no answer came back when turning a task off', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    description_mapping: { engine: 'openrouter' as const, model: 'example/text' },
  }))
  http.selectReviewer = vi.fn(async () => {
    throw new ApiError(503, 'reviewer_access_unavailable')
  })
  renderRoute('/settings?group=reviewer', http)
  const user = userEvent.setup()
  await findReviewerRow('Description adviser')
  expect(taskSelect('Description adviser')).toHaveValue('openrouter')
  const readsBefore = vi.mocked(http.getReviewerAccess).mock.calls.length
  await user.selectOptions(taskSelect('Description adviser'), 'off')

  const alert = await within(reviewerRow('Description adviser')).findByRole('alert')
  expect(alert).toHaveTextContent(
    'No answer came back. Check whether the reviewer change was saved before trying again.',
  )
  expect(http.selectReviewer).toHaveBeenCalledWith(null, 3, undefined, 'description_rewrite')
  await waitFor(() =>
    expect(vi.mocked(http.getReviewerAccess).mock.calls.length).toBeGreaterThan(readsBefore),
  )
  // The saved choice is shown again until the read says otherwise.
  expect(taskSelect('Description adviser')).toHaveValue('openrouter')
})

it('offers a reload, not another try, when settings meet a newer build', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => {
    throw new BuildMismatchError()
  })
  renderRoute('/settings', http)

  expect(await screen.findByRole('heading', { name: 'Settings were not loaded' })).toBeVisible()
  // The shell notice states the build mismatch; the page does not repeat it.
  expect(screen.queryByText(/Mechanical Librarian was updated/u)).toBeNull()
  expect(screen.getByRole('button', { name: 'Reload' })).toBeVisible()
  expect(screen.queryByText('Settings could not be loaded')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
})

it('offers a reload, not another try, when reviewer access meets a newer build', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => {
    throw new BuildMismatchError()
  })
  renderRoute('/settings?group=reviewer', http)

  expect(
    await screen.findByText('Reviewer settings were not loaded.', { exact: false }),
  ).toBeVisible()
  expect(screen.getByRole('button', { name: 'Reload' })).toBeVisible()
  expect(screen.queryByText('Reviewer settings could not be loaded.')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
})

it.each(['mismatch', 'success'] as const)(
  'moves focus to what replaces the reviewer access Try again after a %s (#1742)',
  async (outcome) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    let reads = 0
    http.getReviewerAccess = vi.fn(async () => {
      reads += 1
      if (reads === 1) throw new ApiError(503, 'unavailable')
      if (outcome === 'mismatch') throw new BuildMismatchError()
      return reviewerView
    })
    renderRoute('/settings?group=reviewer', http)
    const alert = (
      await screen.findByText('Reviewer settings could not be loaded.')
    ).closest<HTMLElement>('[role="alert"]')
    if (!alert) throw new Error('the reviewer access alert is required')
    // Settings takes route focus as it mounts, but the shell's own move is
    // deferred a frame. Under load that frame can land while the retry's
    // region has just unmounted and focus is on the page, and take it to the
    // route. Wait for the frame, which marks the restored path, not for focus.
    const route = globalThis.document.querySelector('main [data-route-focus]')
    await waitFor(() =>
      expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    expect(route).toHaveFocus()
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    const target =
      outcome === 'mismatch'
        ? await screen.findByRole('button', { name: 'Reload' })
        : await screen.findByRole('heading', { level: 3, name: 'Services' })
    await waitFor(() => expect(target).toHaveFocus())
    expect(globalThis.document.body).not.toHaveFocus()
  },
)

it('keeps focus off the page while the reviewer access Try again reads (#1742)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  let release: () => void = () => undefined
  let reads = 0
  http.getReviewerAccess = vi.fn(async () => {
    reads += 1
    if (reads === 1) throw new ApiError(503, 'unavailable')
    await new Promise<void>((resolve) => {
      release = resolve
    })
    return reviewerView
  })
  renderRoute('/settings?group=reviewer', http)
  const alert = (
    await screen.findByText('Reviewer settings could not be loaded.')
  ).closest<HTMLElement>('[role="alert"]')
  if (!alert) throw new Error('the reviewer access alert is required')
  // The shell's deferred route focus lands first, as above.
  await waitFor(() =>
    expect(globalThis.document.getElementById('main-content')).toHaveAttribute(
      'data-restored-path',
      '/settings',
    ),
  )
  await user.click(within(alert).getByRole('button', { name: 'Try again' }))
  // A first-read retry renders the loading line in place of the alert.
  const reading = await screen.findByText('Loading reviewer settings…')
  expect(globalThis.document.body).not.toHaveFocus()
  expect(globalThis.document.activeElement).toContainElement(reading)
  release()
  // Focus lands on the first section's heading, Services (#2056).
  const heading = await screen.findByRole('heading', { level: 3, name: 'Services' })
  await waitFor(() => expect(heading).toHaveFocus())
})

// The model test writes nothing either: an unreadable answer keeps the setup
// copy and reloads nothing (#1690).
it.each([
  new ApiError(503, 'unreachable'),
  new UncertainMutationError({
    operation: 'POST /api/v1/reviewer-access/description-model/test',
    responseStatus: 200,
    at: 'invalid_description_metadata',
    reason: 'invariant',
  }),
])('keeps the setup copy when a description model test fails (%s)', async (testFailure) => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'example/cover-a' },
  }))
  http.testDescriptionModel = vi.fn(async () => {
    throw testFailure
  })
  renderRoute('/settings?group=reviewer', http)
  const user = userEvent.setup()
  await openDescription(user)
  await user.click(screen.getByRole('combobox', { name: 'Description model' }))
  await user.click(screen.getByRole('option', { name: 'Custom model ID' }))
  await user.type(screen.getByRole('textbox', { name: 'Description model ID' }), 'example/text-b')
  const readsBefore = vi.mocked(http.getReviewerAccess).mock.calls.length
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))

  const description = reviewerRow('Description adviser')
  const alert = await within(description).findByRole('alert')
  expect(alert).toHaveTextContent('Description adviser setup did not complete.')
  expect(alert.previousElementSibling).toBe(
    screen.getByRole('button', { name: 'Test description model and prices' }),
  )
  expect(vi.mocked(http.getReviewerAccess).mock.calls.length).toBe(readsBefore)
})

// Description adviser fixtures for #1663: a tested model and a saved
// OpenRouter description mapping (which offers Refresh).
const descriptionModel = {
  model: 'example/text-b',
  observed_at: 100,
  prompt_price: '0.000001',
  completion_price: '0.000002',
  request_price: '0',
  text_input: true as const,
  text_output: true as const,
  structured_outputs: true as const,
}
const describedOpenRouter: ReviewerAccessView = {
  ...reviewerView,
  openrouter_key_configured: true,
  description_mapping: { engine: 'openrouter', model: descriptionModel.model },
}
const typeDescriptionModel = async (user: ReturnType<typeof userEvent.setup>) => {
  await openDescription(user)
  await pickModel(user, 'Description model', 'Custom model ID')
  await user.type(
    screen.getByRole('textbox', { name: 'Description model ID' }),
    descriptionModel.model,
  )
}

it('shows a failed OpenRouter description selection under its button, above Refresh (#1663)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => describedOpenRouter)
  http.testDescriptionModel = vi.fn(async () => ({ ...descriptionModel, estimate: null }))
  http.configureOpenRouter = vi.fn(async () => {
    throw new ApiError(400, 'invalid_key')
  })
  renderRoute('/settings?group=reviewer', http)
  const use = await screen.findByRole('button', {
    name: 'Use this OpenRouter model for descriptions',
  })
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
  await waitFor(() => expect(use).toBeEnabled())
  await user.click(use)

  const description = reviewerRow('Description adviser')
  const alert = await within(description).findByRole('alert')
  expect(within(description).getAllByRole('alert')).toHaveLength(1)
  expect(alert.previousElementSibling).toBe(use)
  expect(alert.nextElementSibling).toBe(
    screen.getByRole('button', { name: 'Refresh description model status and prices' }),
  )
})

it('shows a failed description refresh under Refresh (#1663)', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => describedOpenRouter)
  http.refreshOpenRouter = vi.fn(async () => {
    throw new ApiError(503, 'unreachable')
  })
  renderRoute('/settings?group=reviewer', http)
  const refresh = await screen.findByRole('button', {
    name: 'Refresh description model status and prices',
  })
  await user.click(refresh)

  const description = reviewerRow('Description adviser')
  const alert = await within(description).findByRole('alert')
  expect(within(description).getAllByRole('alert')).toHaveLength(1)
  expect(alert.previousElementSibling).toBe(refresh)
})

it('separates measured cover cost from observed rates and never lends prices to typed models', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'openai/gpt-6-luna' },
    cover_metadata: {
      model: 'openai/gpt-6-luna',
      observed_at: 1700000000,
      prompt_price: '0.000001',
      completion_price: null,
      image_price: '0',
      request_price: null,
    },
    cost_evidence: {
      models: [
        {
          model: 'openai/gpt-6-luna',
          task: 'cover' as const,
          requests_selected: 100,
          requests_attempted: 100,
          requests_completed: 100,
          requests_failed: 0,
          works: 100,
          distinct_images: 270,
          total_cost_usd: '0.063641500',
          per_1000_usd: '0.636415000',
          measured_run: {
            source_head: 'a'.repeat(40),
            cohort_sha256: 'b'.repeat(64),
            observed_at: 1700000000,
          },
        },
      ],
    },
  }))
  renderRoute('/settings?group=reviewer', http)
  const cover = within(await findReviewerRow('Cover reviewer'))
  expect(
    cover.getByText('Cover review: about $0.64, including about 2.7 cover images per work.'),
  ).toBeVisible()
  expect(cover.getByText('Description advice: not measured for this model.')).toBeVisible()
  // Covers are counted per work, as the cost is (#1863).
  expect(screen.getByText('Looks at each work’s covers and tells you what it sees.')).toBeVisible()
  expect(screen.queryByText(/each book’s covers/u)).toBeNull()
  expect(
    cover.getByText(/0.000001 per input token, Unavailable per output token, 0 per image/u),
  ).toBeVisible()
  expect(cover.queryByText(/2023|1700000000|sample|Maximum-size/u)).toBeNull()
  const user = userEvent.setup()
  await pickModel(user, 'Cover model', 'Custom model ID')
  await user.type(cover.getByRole('textbox', { name: 'Cover model ID' }), 'example/unsaved')
  expect(cover.getByText('Test this model to see its prices.')).toBeVisible()
  expect(cover.getByText('Cover review: not measured for this model.')).toBeVisible()
  expect(cover.queryByText(/0.000001 per input token/u)).toBeNull()
})

it('rounds a measured cover cost under a cent to under $0.01 (#1863)', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'openai/gpt-6-luna' },
    cost_evidence: {
      models: [
        {
          model: 'openai/gpt-6-luna',
          task: 'cover' as const,
          requests_selected: 100,
          requests_attempted: 100,
          requests_completed: 100,
          requests_failed: 0,
          works: 100,
          distinct_images: 270,
          total_cost_usd: '0.000400000',
          per_1000_usd: '0.004000000',
          measured_run: {
            source_head: 'a'.repeat(40),
            cohort_sha256: 'b'.repeat(64),
            observed_at: 1700000000,
          },
        },
      ],
    },
  }))
  renderRoute('/settings?group=reviewer', http)
  const cover = within(await findReviewerRow('Cover reviewer'))
  expect(
    cover.getByText('Cover review: under $0.01, including about 2.7 cover images per work.'),
  ).toBeVisible()
  expect(cover.queryByText(/about \$0\.00/u)).toBeNull()
})

// With a monthly limit each cover and description model says its estimate for
// every work in place of the packaged example cost (ADR-0120 decision 15, C9).
const limitedSpending = (estimate: number | null): ReviewerSpendingView => ({
  ...noLimitSpending,
  limit: 30,
  left: 11_600_000_000,
  estimates:
    estimate === null
      ? []
      : [
          {
            task: 'cover_observation',
            engine: 'openrouter',
            model: 'openai/gpt-6-luna',
            works: 1722,
            per_question: 15_680_000,
            estimate,
          },
        ],
})

it('says the estimate for every work beside a model and never lends it to typed models', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerSpending = vi.fn(async () => limitedSpending(27_000_000_000))
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'openai/gpt-6-luna' },
    cover_metadata: {
      model: 'openai/gpt-6-luna',
      observed_at: 1700000000,
      prompt_price: '0.000001',
      completion_price: null,
      image_price: '0',
      request_price: null,
    },
  }))
  renderRoute('/settings?group=reviewer', http)
  const cover = within(await findReviewerRow('Cover reviewer'))
  expect(await cover.findByText('Estimate for your 1,722 works: about $27')).toBeVisible()
  expect(screen.queryByText(/Example cost per 1,000 works|measured run/u)).toBeNull()
  // Covers are counted per work, as the cost is (#1863).
  expect(screen.getByText('Looks at each work’s covers and tells you what it sees.')).toBeVisible()
  expect(screen.queryByText(/each book’s covers/u)).toBeNull()
  expect(
    cover.getByText(/0.000001 per input token, Unavailable per output token, 0 per image/u),
  ).toBeVisible()
  expect(cover.queryByText(/2023|1700000000|sample|Maximum-size/u)).toBeNull()
  const user = userEvent.setup()
  await pickModel(user, 'Cover model', 'Custom model ID')
  await user.type(cover.getByRole('textbox', { name: 'Cover model ID' }), 'example/unsaved')
  expect(cover.getByText('Test this model to see its prices.')).toBeVisible()
  expect(cover.getByText('No estimate for this model.')).toBeVisible()
  expect(cover.queryByText(/0.000001 per input token/u)).toBeNull()
})

it('says only the no-price sentence beside a saved model that lists no price', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerSpending = vi.fn(async () => ({
    ...limitedSpending(null),
    unpriced_tasks: ['cover_observation' as const],
    estimates: [
      {
        task: 'cover_observation' as const,
        engine: 'openrouter' as const,
        model: 'openai/gpt-6-luna',
        works: 1722,
        per_question: null,
        estimate: null,
      },
    ],
  }))
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'openai/gpt-6-luna' },
  }))
  renderRoute('/settings?group=reviewer', http)
  const cover = within(await findReviewerRow('Cover reviewer'))
  expect(
    await cover.findByText(
      'This model lists no price, so it is not asked while you have a monthly limit.',
    ),
  ).toBeVisible()
  expect(cover.queryByText('No estimate for this model.')).toBeNull()
})

it.each([
  ['off', null, null, false],
  [
    'a Claude family',
    { engine: 'anthropic' as const, family: 'claude_sonnet' as const },
    null,
    true,
  ],
  [
    'an OpenRouter model',
    null,
    { engine: 'openrouter' as const, model: 'anthropic/claude-sonnet-5.5' },
    true,
  ],
] as const)(
  'says the taste profile estimate only while its task has a model: %s',
  async (_name, mapping, openRouter, shown) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerSpending = vi.fn(async () => ({
      ...limitedSpending(null),
      taste: { build: 400_000_000, suggestions_held: false },
    }))
    http.getReviewerAccess = vi.fn(async () => ({
      ...reviewerView,
      openrouter_key_configured: openRouter !== null,
      taste_mapping: openRouter,
    }))
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(reviewerView.revision, {
        keys_configured: { anthropic: true, openai: false, openrouter: false },
        mappings: {
          cover_observation: null,
          description_rewrite: null,
          cover_taste_build: mapping,
          cover_taste_judge: null,
        },
      }),
    )
    renderRoute('/settings?group=reviewer', http)
    const taste = within(await findReviewerRow('Taste profile'))
    await waitFor(() => expect(http.getReviewerSpending).toHaveBeenCalled())
    if (shown)
      expect(await taste.findByText('Estimate for one taste profile: about $0.40')).toBeVisible()
    else {
      await waitFor(() => expect(taskSelect('Taste profile')).toHaveValue('off'))
      expect(taste.queryByText(/Estimate for one taste profile/u)).toBeNull()
    }
    expect(screen.queryByText(/suggestions due/u)).toBeNull()
  },
)

it('says an estimate under a dollar in cents, rounded up', async () => {
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerSpending = vi.fn(async () => limitedSpending(395_000_001))
  http.getReviewerAccess = vi.fn(async () => ({
    ...openRouterKeyed,
    mapping: { engine: 'openrouter' as const, model: 'openai/gpt-6-luna' },
  }))
  renderRoute('/settings?group=reviewer', http)
  const cover = within(await findReviewerRow('Cover reviewer'))
  expect(await cover.findByText('Estimate for your 1,722 works: about $0.40')).toBeVisible()
})

// A cover model change while a monthly limit is set (ADR-0120 decision 16):
// a fitting estimate saves with "ask" and no dialog; one that does not fit
// asks first, and Escape is Cancel; one with no estimate saves as before.
describe('the model change dialog', () => {
  const change = async (estimate: number | null) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const spending = limitedSpending(null)
    http.getReviewerSpending = vi.fn(async () => ({
      ...spending,
      estimates:
        estimate === null
          ? []
          : [
              {
                task: 'cover_observation' as const,
                engine: 'openrouter' as const,
                model: 'example/new',
                works: 1722,
                per_question: 15_680_000,
                estimate,
              },
            ],
    }))
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    http.configureOpenRouter = vi.fn(async () => ({ ...openRouterKeyed, revision: 1 }))
    renderRoute('/settings?group=reviewer', http)
    const cover = within(await findReviewerRow('Cover reviewer'))
    const user = userEvent.setup()
    await user.selectOptions(taskSelect('Cover reviewer'), 'openrouter')
    await pickModel(user, 'Cover model', 'Custom model ID')
    await user.type(cover.getByRole('textbox', { name: 'Cover model ID' }), 'example/new')
    if (estimate !== null) await cover.findByText(/^Estimate for your 1,722 works: about /u)
    const use = cover.getByRole('button', { name: 'Use for cover reviews' })
    await user.click(use)
    return { http, user, use }
  }

  it('saves a change whose estimate fits with ask, and no dialog', async () => {
    const { http } = await change(3_000_000_000)
    await waitFor(() => expect(http.configureOpenRouter).toHaveBeenCalled())
    expect(vi.mocked(http.configureOpenRouter).mock.calls[0]?.[0]).toMatchObject({
      model: 'example/new',
      spending: 'ask',
    })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('saves a change with no estimate without a dialog or an answer', async () => {
    const { http } = await change(null)
    await waitFor(() => expect(http.configureOpenRouter).toHaveBeenCalled())
    expect(vi.mocked(http.configureOpenRouter).mock.calls[0]?.[0]).not.toHaveProperty('spending')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('asks first when the estimate does not fit; Escape is Cancel and returns focus', async () => {
    const { http, user, use } = await change(27_000_000_000)
    const dialog = await screen.findByRole('dialog', {
      name: 'Estimate is more than is left this month',
    })
    expect(
      within(dialog).getByText(
        'example/new compares the covers of your 1,722 works again, an estimated $27. $11.60 of your $30 monthly limit is left. At the limit, books are prepared without the remaining comparisons.',
      ),
    ).toBeVisible()
    expect(
      within(dialog)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual(['Ask until the limit', 'Change model without new questions', 'Cancel'])
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(use).toHaveFocus()
    expect(http.configureOpenRouter).not.toHaveBeenCalled()
    await user.click(use)
    await user.click(
      await screen.findByRole('button', { name: 'Change model without new questions' }),
    )
    await waitFor(() => expect(http.configureOpenRouter).toHaveBeenCalledTimes(1))
    expect(vi.mocked(http.configureOpenRouter).mock.calls[0]?.[0]).toMatchObject({
      spending: 'without',
    })
  })

  it('sends ask when the owner chooses to ask until the limit', async () => {
    const { http, user } = await change(27_000_000_000)
    await user.click(await screen.findByRole('button', { name: 'Ask until the limit' }))
    await waitFor(() => expect(http.configureOpenRouter).toHaveBeenCalledTimes(1))
    expect(vi.mocked(http.configureOpenRouter).mock.calls[0]?.[0]).toMatchObject({
      spending: 'ask',
    })
  })
})

// R5: a description model tested on OpenRouter brings its own estimate, so
// choosing one that does not fit asks first like any listed model.
it('asks first for a tested OpenRouter description model whose estimate does not fit', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getSettings = vi.fn(async () => view())
  http.getReviewerSpending = vi.fn(async () => limitedSpending(null))
  http.getReviewerAccess = vi.fn(async () => describedOpenRouter)
  http.testDescriptionModel = vi.fn(async () => ({
    ...descriptionModel,
    estimate: {
      task: 'description_rewrite' as const,
      engine: 'openrouter' as const,
      model: descriptionModel.model,
      works: 1722,
      per_question: 17_421_000,
      estimate: 30_000_000_000,
    },
  }))
  http.configureOpenRouter = vi.fn(async () => describedOpenRouter)
  renderRoute('/settings?group=reviewer', http)
  const use = await screen.findByRole('button', {
    name: 'Use this OpenRouter model for descriptions',
  })
  await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
  const description = within(reviewerRow('Description adviser'))
  expect(await description.findByText('Estimate for your 1,722 works: about $30')).toBeVisible()
  await user.click(use)
  const dialog = await screen.findByRole('dialog', {
    name: 'Estimate is more than is left this month',
  })
  await user.click(within(dialog).getByRole('button', { name: 'Ask until the limit' }))
  await waitFor(() => expect(http.configureOpenRouter).toHaveBeenCalledTimes(1))
  expect(vi.mocked(http.configureOpenRouter).mock.calls[0]?.[0]).toMatchObject({
    spending: 'ask',
  })
})

// #1584: a pending reviewer command keeps its button focused. The button is
// aria-disabled, not natively disabled, and a second press sends nothing.
const configuredOpenRouter: ReviewerAccessView = {
  ...reviewerView,
  mapping: { engine: 'openrouter', model: 'openai/gpt-6-luna' },
  openrouter_key_configured: true,
  openrouter: { ...reviewerView.openrouter, state: 'configured', model: 'openai/gpt-6-luna' },
}
type HeldCommand = 'configureOpenRouter' | 'clearOpenRouter' | 'configureLab'
it.each<[string, HeldCommand, (user: ReturnType<typeof userEvent.setup>) => Promise<void>]>([
  ['Use for cover reviews', 'configureOpenRouter', async () => undefined],
  [
    'Confirm remove OpenRouter key',
    'clearOpenRouter',
    async (user) => {
      await user.click(within(reviewerRow('OpenRouter')).getByRole('button', { name: 'Remove' }))
    },
  ],
  [
    'Check and save',
    'configureLab',
    async (user) => {
      await user.type(
        within(reviewerRow('Anthropic')).getByLabelText('Anthropic API key'),
        'sk-ant-synthetic',
      )
    },
  ],
])(
  'keeps %s focused while its reviewer command is pending (#1584)',
  async (name, command, prepare) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => configuredOpenRouter)
    const held = vi.fn(() => new Promise<never>(() => undefined))
    Object.assign(http, { [command]: held })
    renderRoute('/settings?group=reviewer', http)
    await findReviewerRow('Cover reviewer')
    await waitFor(() => expect(taskSelect('Cover reviewer')).not.toHaveAttribute('aria-disabled'))
    await prepare(user)

    const button = screen.getAllByRole('button', { name })[0]
    if (!button) throw new Error(`the ${name} button is required`)
    await user.click(button)
    await waitFor(() => expect(held).toHaveBeenCalledOnce())
    expect(button).not.toBeDisabled()
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveFocus()
    await user.click(button)
    fireEvent.click(button)
    expect(held).toHaveBeenCalledOnce()
  },
)

// #1663: the description adviser's commands follow the cover panel (#1584).
// jsdom has no focus fixup, so not.toBeDisabled() is the proof here that a
// browser keeps focus; the experience review proves real focus.
const nothingToPrepare = () => Promise.resolve()
type HeldDescriptionCommand = 'testDescriptionModel' | 'configureOpenRouter' | 'refreshOpenRouter'
it.each<
  [
    string,
    ReviewerAccessView,
    HeldDescriptionCommand,
    (user: ReturnType<typeof userEvent.setup>) => Promise<void>,
  ]
>([
  [
    'Test description model and prices',
    openRouterKeyed,
    'testDescriptionModel',
    typeDescriptionModel,
  ],
  [
    'Use this OpenRouter model for descriptions',
    openRouterKeyed,
    'configureOpenRouter',
    async (user) => {
      await typeDescriptionModel(user)
      await user.click(screen.getByRole('button', { name: 'Test description model and prices' }))
      await waitFor(() =>
        expect(
          screen.getByRole('button', { name: 'Use this OpenRouter model for descriptions' }),
        ).toBeEnabled(),
      )
    },
  ],
  [
    'Refresh description model status and prices',
    describedOpenRouter,
    'refreshOpenRouter',
    nothingToPrepare,
  ],
])(
  'keeps %s focused while its description adviser command is pending (#1663)',
  async (name, access, command, prepare) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => access)
    http.testDescriptionModel = vi.fn(async () => ({ ...descriptionModel, estimate: null }))
    const held = vi.fn(() => new Promise<never>(() => undefined))
    Object.assign(http, { [command]: held })
    renderRoute('/settings?group=reviewer', http)
    await findReviewerRow('Description adviser')
    await waitFor(() =>
      expect(taskSelect('Description adviser')).not.toHaveAttribute('aria-disabled'),
    )
    await prepare(user)

    const button = screen.getByRole('button', { name })
    button.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(held).toHaveBeenCalledOnce())
    expect(button).not.toBeDisabled()
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveFocus()
    await user.click(button)
    fireEvent.click(button)
    expect(held).toHaveBeenCalledOnce()
  },
)

describe('library languages in Settings (#1466)', () => {
  const title = 'Ebooks & Audiobooks: Collected Editions'
  const withLanguages = (languages: string[], authority: 'file' | 'store' = 'store') => ({
    ...view(authority),
    document: {
      ...document,
      libraries: document.libraries.map((library) => ({ ...library, languages })),
    },
  })

  it('adds by typed name, reorders and removes with focus kept, and saves the order', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let saved: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      saved = request
      return { ...view(), document: { ...savedDocument(request.document), revision: 4 } }
    })
    renderRoute('/settings?group=libraries', http)

    expect(await screen.findByText('No languages yet.')).toBeVisible()
    expect(
      screen.getByText('First is preferred. Changing this prepares the library again.'),
    ).toBeVisible()
    const picker = screen.getByRole('combobox', { name: `Add a language to ${title}` })
    await user.click(picker)
    await user.keyboard('ger')
    expect(screen.getByRole('option', { name: 'German (de)' })).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(picker).toHaveFocus()
    await user.click(picker)
    expect(screen.queryByRole('option', { name: 'German (de)' })).toBeNull()
    await user.keyboard('fre')
    await user.keyboard('{Enter}')

    const list = screen.getByRole('list', { name: `Languages for ${title}` })
    const entries = () => within(list).getAllByRole('listitem')
    expect(entries().map((item) => item.firstChild?.textContent)).toEqual([
      'German (de)',
      'French (fr)',
    ])
    expect(entries()[0]).toHaveTextContent('Preferred')
    expect(entries()[1]).not.toHaveTextContent('Preferred')
    await user.click(screen.getByRole('button', { name: 'Move French (fr) up' }))
    expect(entries()[0]).toHaveTextContent('French (fr)Preferred')
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Move French (fr) down' })).toHaveFocus(),
    )
    await user.click(screen.getByRole('button', { name: 'Remove German (de)' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Remove French (fr)' })).toHaveFocus(),
    )

    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    const change = screen.getByText(`${title}: languages`).closest('li')
    expect(change).toHaveTextContent('No languages')
    expect(change).toHaveTextContent('becomes French (fr)')
    // The review link goes back to the row, onto a control that can be used.
    await user.click(within(change as HTMLElement).getByRole('button'))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Remove French (fr)' })).toHaveFocus(),
    )
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(saved?.document.libraries[0]?.languages).toEqual(['fr'])
  })

  it('moves focus to the picker when the last language is removed, and Discard restores', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => withLanguages(['de']))
    renderRoute('/settings?group=libraries', http)

    await user.click(await screen.findByRole('button', { name: 'Remove German (de)' }))
    expect(screen.getByText('No languages yet.')).toBeVisible()
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: `Add a language to ${title}` })).toHaveFocus(),
    )
    await user.click(screen.getByRole('button', { name: 'Discard all' }))
    expect(screen.getByRole('list', { name: `Languages for ${title}` })).toHaveTextContent(
      'German (de)Preferred',
    )
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('stops adding at the limit and says why', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () =>
      withLanguages(['de', 'en', 'fr', 'es', 'it', 'nl', 'pt', 'sv']),
    )
    renderRoute('/settings?group=libraries', http)

    const picker = await screen.findByRole('combobox', { name: `Add a language to ${title}` })
    expect(picker).toBeDisabled()
    expect(picker).toHaveAccessibleDescription(
      'A library can have up to 8 languages. Remove one to add another.',
    )
    expect(
      screen.getByText('A library can have up to 8 languages. Remove one to add another.'),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Remove Swedish (sv)' }))
    expect(picker).toBeEnabled()
    expect(screen.queryByText(/can have up to 8 languages/)).toBeNull()
  })

  it('withholds a language the list already names under another tag', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => withLanguages(['deu', 'zh-Hant']))
    renderRoute('/settings?group=libraries', http)

    await user.click(await screen.findByRole('combobox', { name: `Add a language to ${title}` }))
    expect(screen.queryByRole('option', { name: 'German (de)' })).toBeNull()
    expect(screen.getByRole('option', { name: 'Chinese (zh)' })).toBeInTheDocument()
    cleanup()
    // An offered code withholds only itself: the browser's alias of `tl` to
    // `fil` does not hide one the server accepts beside the other.
    http.getSettings = vi.fn(async () => withLanguages(['fil']))
    renderRoute('/settings?group=libraries', http)
    await user.click(await screen.findByRole('combobox', { name: `Add a language to ${title}` }))
    expect(screen.getByRole('option', { name: 'Filipino (tl)' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Filipino (fil)' })).toBeNull()
    expect(screen.getByRole('option', { name: 'Bhojpuri (bih)' })).toBeInTheDocument()
    // A listed alias or regional tag withholds the code the server groups it
    // with: `tgl` is `tl`, and `bih-IN` is `bih`.
    for (const [listed, withheld] of [
      ['tgl', 'tl'],
      ['bih-IN', 'bih'],
    ] as const) {
      cleanup()
      http.getSettings = vi.fn(async () => withLanguages([listed]))
      renderRoute('/settings?group=libraries', http)
      await user.click(await screen.findByRole('combobox', { name: `Add a language to ${title}` }))
      expect(screen.queryByRole('option', { name: new RegExp(`\\(${withheld}\\)$`) })).toBeNull()
    }
    expect(screen.queryByRole('option', { name: /\((und|mul|mis|zxx)\)$/ })).toBeNull()
  })

  it('shows a file-managed list read-only, or that none is declared', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => withLanguages(['de', 'en'], 'file'))
    renderRoute('/settings?group=libraries', http)

    const list = await screen.findByRole('list', { name: `Languages for ${title}` })
    expect(list).toHaveTextContent('German (de)Preferred')
    expect(list).toHaveTextContent('English (en)')
    expect(within(list).queryByRole('button')).toBeNull()
    expect(screen.queryByRole('combobox', { name: /Add a language/ })).toBeNull()
    cleanup()
    http.getSettings = vi.fn(async () => view('file'))
    renderRoute('/settings?group=libraries', http)
    expect(await screen.findByText('No languages.')).toBeVisible()
  })
})

describe('settings provider throttling (#1282)', () => {
  const throttled = (retry: 'available' | 'managed_by_file' = 'available'): PreparationView => ({
    ...idlePreparation,
    schema_version: 'review-preparation-v3',
    recovery_required: false,
    active: false,
    actionable: false,
    paused: false,
    libraries: [],
    provider_throttling: {
      generation: 1,
      retry,
      entries: [
        {
          library: 'Synthetic ebooks',
          adapter: 'google_books',
          state: 'waiting',
          reasons: ['quota_exhausted'],
          deferred: 5,
          next_retry_at: null,
          remedy: 'add_api_key',
          notice_at: null,
          untried: false,
        },
      ],
      answered: [],
    },
  })

  it('keeps route focus in Settings when the loading state that held it unmounts (#1282 R3 F7)', async () => {
    let release: (value: ReturnType<typeof view>) => void = () => undefined
    const http = createHttp()
    http.getSettings = vi.fn(
      () =>
        new Promise<ReturnType<typeof view>>((resolve) => {
          release = resolve
        }),
    )
    http.getPreparation = vi.fn(async () => throttled())
    renderRoute('/settings?group=background', http)
    const loading = (await screen.findByRole('heading', { name: 'Loading settings…' })).closest(
      'section',
    )
    // The shell has restored the route, and its route focus is spent on the
    // loading state, before the settings read answers.
    await waitFor(() =>
      expect(window.document.getElementById('main-content')).toHaveAttribute(
        'data-restored-path',
        '/settings',
      ),
    )
    loading?.focus()
    expect(window.document.activeElement).toBe(loading)
    await act(async () => release(view()))
    await screen.findByRole('spinbutton', { name: 'Request timeout' })
    expect(window.document.activeElement).not.toBe(window.document.body)
    expect(window.document.activeElement).toBe(
      window.document.querySelector('section.settings-route'),
    )
  })

  it('distinguishes routine retries from owner waits in a compact status (#3058)', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    const routine = throttled()
    const [missingKey] = routine.provider_throttling?.entries ?? []
    if (!missingKey) throw new Error('the fixture has its entry')
    http.getPreparation = vi.fn(async () => ({
      ...routine,
      provider_throttling: {
        generation: 1,
        retry: 'available' as const,
        entries: [{ ...missingKey, remedy: null, reasons: ['burst_throttled' as const] }],
        answered: [],
      },
    }))
    renderRoute('/settings?group=connection', http)
    await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalled())
    expect(screen.getByText('0 need you · 1 retrying')).toBeVisible()
    cleanup()
    http.getPreparation = vi.fn(async () => routine)
    renderRoute('/settings?group=connection', http)
    const notice = await screen.findByRole('region', { name: 'Source lookups waiting to retry' })
    expect(
      within(notice).getByRole('link', { name: 'Metadata sources 1 needs you · 0 retrying' }),
    ).toBeVisible()
  })

  it.each([
    [1, false],
    [1, true],
    [2, false],
    [0, false],
  ] as const)(
    'attributes recovery only to one saved account (%s candidates, dirty %s)',
    async (count, dirty) => {
      const user = userEvent.setup()
      const http = createHttp()
      const saved = view()
      const library = saved.document.libraries[0]
      if (!library) throw new Error('fixture needs a library')
      const current: SettingsView = {
        ...saved,
        document: {
          ...saved.document,
          providers: Array.from({ length: count }, (_, index) => ({
            adapter: 'google_books' as const,
            cover_enabled: false as const,
            enabled: true,
            name: `google-${String(index)}`,
          })),
          libraries: [
            {
              ...library,
              provider_connections: Array.from(
                { length: count },
                (_, index) => `google-${String(index)}`,
              ),
            },
          ],
        },
      }
      const original = throttled()
      if (!original.provider_throttling) throw new Error('fixture needs throttling')
      const preparation = {
        ...original,
        provider_throttling: {
          ...original.provider_throttling,
          entries: original.provider_throttling.entries.map((entry) => ({
            ...entry,
            library: library.name,
          })),
        },
      }
      http.getSettings = vi.fn(async () => current)
      http.getPreparation = vi.fn(async () => preparation)
      renderRoute('/settings?group=connection', http)
      const address = await screen.findByRole('textbox', { name: 'Browser address' })
      if (dirty) await user.type(address, 'https://changed.invalid')
      const link = await screen.findByRole('link', {
        name: 'Metadata sources 1 needs you · 0 retrying',
      })
      expect(link.getAttribute('href')).toBe(
        count === 1
          ? '/settings?group=providers#settings-source-google-0'
          : '/settings?group=providers',
      )
      await user.click(link)
      expect(await screen.findByText(/Request quota used up/u)).toBeVisible()
      if (count === 1) {
        await waitFor(() =>
          expect(window.document.getElementById('settings-source-google-0')).toHaveFocus(),
        )
        expect(screen.getByLabelText('Google Books recovery')).toHaveTextContent(
          library.display_name ?? library.name,
        )
        expect(
          screen.getByText(
            'Saving a key does not retry waiting lookups. Use Retry now after saving.',
          ),
        ).toBeVisible()
      } else {
        expect(
          screen.getByText(count === 2 ? /More than one account/u : /cannot be matched/u),
        ).toBeVisible()
        expect(screen.queryByLabelText('Google Books recovery')).toBeNull()
      }
      if (dirty) {
        await user.click(
          within(screen.getByRole('navigation', { name: 'Settings sections' })).getByRole(
            'button',
            { name: /Audiobookshelf/u },
          ),
        )
        expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
          'https://changed.invalid',
        )
      }
      expect(http.writeSettings).not.toHaveBeenCalled()
      expect(http.retryProviderRecovery).not.toHaveBeenCalled()
    },
  )

  it('updates inline retry and owner status at the due threshold', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-01-01T12:00:00Z'))
    try {
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      const original = throttled()
      if (!original.provider_throttling) throw new Error('fixture needs throttling')
      const library = document.libraries[0]
      const throttling = original.provider_throttling
      if (!library) throw new Error('fixture needs library')
      http.getPreparation = vi.fn(async () => ({
        ...original,
        provider_throttling: {
          ...throttling,
          entries: [
            {
              library: library.name,
              adapter: 'hardcover' as const,
              state: 'waiting' as const,
              reasons: ['rate_limited' as const],
              deferred: 3,
              remedy: null,
              untried: false,
              notice_at: Date.parse('2026-01-01T12:00:01Z') / 1000,
              next_retry_at: Date.parse('2026-01-01T12:00:01Z') / 1000,
            },
          ],
        },
      }))
      renderRoute('/settings?group=providers', http)
      await vi.waitFor(
        () =>
          expect(screen.getByLabelText('Hardcover recovery')).toHaveTextContent('Automatic retry'),
        { interval: 0 },
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(999)
      })
      expect(screen.getByLabelText('Hardcover recovery')).not.toHaveTextContent('Retry due now.')
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1)
      })
      expect(screen.getByLabelText('Hardcover recovery')).toHaveTextContent('Needs you')
      expect(screen.getByLabelText('Hardcover recovery')).toHaveTextContent('Retry due now.')
    } finally {
      cleanup()
      vi.useRealTimers()
    }
  })

  it.each([false, true])(
    'distinguishes an empty source snapshot from a failed read (%s)',
    async (failed) => {
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      http.getPreparation = vi.fn(async () => {
        if (failed) throw new Error('synthetic read failure')
        return {
          ...idlePreparation,
          provider_throttling: {
            generation: 1,
            retry: 'available' as const,
            entries: [],
            answered: [],
          },
        }
      })
      renderRoute('/settings?group=providers', http)
      await screen.findByText('Get a Hardcover key')
      await waitFor(() => expect(http.getPreparation).toHaveBeenCalled())
      if (failed)
        expect(await screen.findByText('Source recovery status is unavailable.')).toBeVisible()
      else
        await waitFor(() =>
          expect(screen.queryByText('Source recovery status is unavailable.')).toBeNull(),
        )
      expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull()
    },
  )

  it.each(['managed_by_file', 'available'] as const)(
    'does not direct an owner to an absent retry (%s)',
    async (retry) => {
      const http = createHttp()
      http.getSettings = vi.fn(async () => view(retry === 'managed_by_file' ? 'file' : 'store'))
      const original = throttled(retry)
      const throttling = original.provider_throttling
      const library = document.libraries[0]
      if (!throttling || !library) throw new Error('fixture requires source and library')
      http.getPreparation = vi.fn(async () => ({
        ...original,
        provider_throttling: {
          ...throttling,
          entries: throttling.entries.map((entry) => ({
            ...entry,
            library: library.name,
            adapter: 'hardcover' as const,
            reasons: ['authentication' as const],
            state: 'dormant' as const,
            deferred: retry === 'available' ? 0 : 5,
          })),
        },
      }))
      renderRoute('/settings?group=providers', http)
      const recovery = await screen.findByRole('group', { name: 'Hardcover recovery' })
      expect(recovery).toHaveTextContent('Refused the API key.')
      expect(recovery).toHaveTextContent('Saving a key does not retry waiting lookups.')
      expect(recovery).not.toHaveTextContent('Use Retry now')
      expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull()
    },
  )

  it('replaces the generation number with Retry now and leaves the other number rows', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getPreparation = vi.fn(async () => throttled())
    renderRoute('/settings?group=background', http)
    for (const name of ['Request timeout', 'Library polling interval', 'Shutdown grace period'])
      expect(await screen.findByRole('spinbutton', { name })).toBeVisible()
    expect(screen.queryByText('Provider recovery generation')).toBeNull()
    expect(screen.queryByRole('spinbutton', { name: /recovery/i })).toBeNull()
    expect(await screen.findByRole('button', { name: 'Retry now' })).toBeVisible()
  })

  it('rebases an open draft over Retry now, keeps the edit and saves at the new revision', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    const retried: SettingsView = {
      ...view(),
      document: { ...document, revision: 4, provider_recovery_generation: 2 },
    }
    http.getSettings = vi.fn(async () => view())
    http.getPreparation = vi.fn(async () => throttled())
    http.retryProviderRecovery = vi.fn(async () => retried)
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: { ...savedDocument(request.document), revision: 5 } }
    })
    renderRoute('/settings', http)
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    await user.clear(endpoint)
    await user.type(endpoint, 'https://other.invalid')
    await user.click(await screen.findByRole('button', { name: 'Retry now' }))

    expect(http.retryProviderRecovery).toHaveBeenCalledWith(1)
    expect(
      await screen.findByText(
        'Settings changed elsewhere. Your changes were kept on top of the newer saved values.',
      ),
    ).toBeVisible()
    expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
      'https://other.invalid',
    )
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.expected_revision).toBe(4)
    expect(savedRequest?.document.provider_recovery_generation).toBe(2)
  })

  it('rebases an edited language list over newer saved values (#1466)', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let savedRequest: SettingsWrite | undefined
    http.getSettings = vi.fn(async () => view())
    http.getPreparation = vi.fn(async () => throttled())
    http.retryProviderRecovery = vi.fn(async () => ({
      ...view(),
      document: { ...document, revision: 4, provider_recovery_generation: 2 },
    }))
    http.writeSettings = vi.fn(async (request: SettingsWrite) => {
      savedRequest = request
      return { ...view(), document: { ...savedDocument(request.document), revision: 5 } }
    })
    renderRoute('/settings?group=libraries', http)
    await user.click(await screen.findByRole('combobox', { name: /Add a language/ }))
    await user.keyboard('ital{Enter}')
    await user.click(await screen.findByRole('button', { name: 'Retry now' }))

    expect(
      await screen.findByText(
        'Settings changed elsewhere. Your changes were kept on top of the newer saved values.',
      ),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    expect(savedRequest?.expected_revision).toBe(4)
    expect(savedRequest?.document.libraries[0]?.languages).toEqual(['it'])
  })

  it('shows the file instruction under file authority and no command when settings are unavailable', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view('file'))
    http.getPreparation = vi.fn(async () => throttled('managed_by_file'))
    renderRoute('/settings', http)
    expect(
      await screen.findByText(
        'To retry, raise provider_recovery_generation by one in /data/config.json and restart Mechanical Librarian.',
      ),
    ).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull()
    cleanup()

    const failing = createHttp()
    failing.getPreparation = vi.fn(async () => throttled())
    renderRoute('/settings', failing)
    expect(await screen.findByText('Settings could not be loaded')).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull()
    expect(failing.retryProviderRecovery).not.toHaveBeenCalled()
  })
})

// Settings → Reviewer › Taste profile (#1372): its own OpenRouter model.
describe('taste profile model (#1372)', () => {
  const metadata = {
    model: 'anthropic/claude-sonnet-5.5',
    observed_at: 100,
    prompt_price: '0.000003',
    completion_price: '0.000015',
    image_price: '0.0048',
    request_price: null,
  }
  const initial = openRouterKeyed
  const selected: ReviewerAccessView = {
    ...initial,
    taste_mapping: { engine: 'openrouter' as const, model: metadata.model },
    taste_metadata: metadata,
  }
  // The taste profile's row with its OpenRouter controls open.
  const section = async () => {
    const row = await findReviewerRow('Taste profile')
    await waitFor(() => expect(taskSelect('Taste profile')).not.toHaveAttribute('aria-disabled'))
    if (taskSelect('Taste profile').value !== 'openrouter')
      fireEvent.change(taskSelect('Taste profile'), { target: { value: 'openrouter' } })
    return row
  }
  // The taste profile's OpenRouter picker.
  const picker = (row: HTMLElement) =>
    within(row).getByRole('combobox', { name: 'Taste profile model' })

  it('discloses what the model receives, the limit and no selection', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    renderRoute('/settings?group=reviewer', http)
    const taste = within(await section())
    expect(taste.getByText('Writes your taste profile from the covers you chose.')).toBeVisible()
    expect(
      taste.getByText(
        'The model receives those covers with their sizes and the work’s format, never its title or files.',
      ),
    ).toBeVisible()
    expect(
      taste.getByText('Mechanical Librarian asks for at most 8 taste profiles a day.'),
    ).toBeVisible()
    // No key field: the saved OpenRouter key is reused (#2056).
    expect(taste.queryByLabelText(/API key/u)).toBeNull()
    expect(taste.getByText('Test this model to see its prices before you use it.')).toBeVisible()
    expect(taste.getByRole('button', { name: 'Use for taste profile' })).toBeDisabled()
  })

  it('tests the recommended model, shows its prices and saves it for taste profiles', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    http.testTasteModel = vi.fn(async () => metadata)
    http.configureOpenRouter = vi.fn(async () => ({ ...selected, revision: 4 }))
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    const taste = within(row)
    await user.click(picker(row))
    await user.click(screen.getByRole('option', { name: /anthropic\/claude-sonnet-5\.5/u }))
    expect(screen.getByText('Recommended. Measured for taste profiles.')).toBeVisible()
    await user.click(taste.getByRole('button', { name: 'Test taste profile model and prices' }))
    expect(
      await taste.findByText('Image input, text output and structured output supported.'),
    ).toBeVisible()
    expect(
      taste.getByText(
        '0.000003 per input token, 0.000015 per output token, 0.0048 per image, Unavailable per request.',
      ),
    ).toBeVisible()
    expect(http.testTasteModel).toHaveBeenCalledWith(
      { expected_revision: 3, api_key: '', model: metadata.model },
      undefined,
      'cover_taste_build',
    )
    await user.click(taste.getByRole('button', { name: 'Use for taste profile' }))
    await waitFor(() =>
      expect(http.configureOpenRouter).toHaveBeenCalledWith({
        expected_revision: 3,
        api_key: '',
        model: metadata.model,
        task: 'cover_taste_build',
      }),
    )
    const saved = await taste.findByText('Taste profile model saved.')
    expect(saved).toBeVisible()
    // Focus stays on the saved line rather than dropping to the page.
    await waitFor(() => expect(saved).toHaveFocus())
    expect(taskSelect('Taste profile')).toHaveValue('openrouter')
  })

  it('names the recommended taste model in the picker', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    await user.click(picker(await section()))
    expect(
      screen.getByRole('option', { name: 'Claude Sonnet 5.5 (anthropic/claude-sonnet-5.5)' }),
    ).toBeVisible()
  })

  it('turns the taste profile off, clearing only that task (S11)', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn<ReviewHttp['getReviewerAccess']>()
      .mockResolvedValueOnce(selected)
      .mockResolvedValue({ ...initial, revision: 4 })
    http.selectReviewer = vi.fn(async () => ({ ...initial, revision: 4 }))
    const { queryClient } = renderRoute('/settings?group=reviewer', http)
    queryClient.setQueryData(['covers', 'taste'], { stale: true })
    const user = userEvent.setup()
    const row = await section()
    expect(within(row).getByText(metadata.model, { selector: 'dd' })).toBeVisible()
    await user.selectOptions(taskSelect('Taste profile'), 'off')
    await waitFor(() =>
      expect(http.selectReviewer).toHaveBeenCalledWith(null, 3, undefined, 'cover_taste_build'),
    )
    await waitFor(() => expect(taskSelect('Taste profile')).toHaveValue('off'))
    expect(within(row).queryByRole('button', { name: 'Use for taste profile' })).toBeNull()
    expect(queryClient.getQueryState(['covers', 'taste'])?.isInvalidated).toBe(true)
  })

  it.each([
    [
      new ApiError(409, 'access_changed'),
      'Taste profile setup did not complete. Check the model and key, then try again.',
    ],
    [
      new UncertainMutationError({
        operation: 'PUT /api/v1/reviewer-access/openrouter',
        responseStatus: 200,
        at: 'invalid_reviewer_access_response',
        reason: 'invariant',
      }),
      'No answer came back. Check whether the taste profile model was saved before trying again.',
    ],
  ])('says when saving the taste profile model fails (%s)', async (failure, copy) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    http.testTasteModel = vi.fn(async () => metadata)
    http.configureOpenRouter = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    const taste = within(row)
    await user.click(picker(row))
    await user.click(screen.getByRole('option', { name: /anthropic\/claude-sonnet-5\.5/u }))
    await user.click(taste.getByRole('button', { name: 'Test taste profile model and prices' }))
    await user.click(await taste.findByRole('button', { name: 'Use for taste profile' }))
    expect(await taste.findByRole('alert')).toHaveTextContent(copy)
  })

  it.each([
    [
      new UncertainMutationError({
        operation: 'PUT /api/v1/reviewer-access/selection',
        responseStatus: 200,
        at: 'invalid_reviewer_access_response',
        reason: 'invariant',
      }),
      'No answer came back. Check whether the reviewer change was saved before trying again.',
    ],
    [
      new ApiError(409, 'reviewer_access_stale'),
      'Reviewer settings changed elsewhere. Check the choices shown, then try again.',
    ],
  ])('says when turning the taste profile off fails (%s)', async (failure, copy) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => selected)
    http.selectReviewer = vi.fn(async () => {
      throw failure
    })
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    await user.selectOptions(taskSelect('Taste profile'), 'off')
    expect(await within(row).findByRole('alert')).toHaveTextContent(copy)
    expect(within(row).queryByText(/Taste profile setup did not complete/u)).toBeNull()
    expect(taskSelect('Taste profile')).toHaveValue('openrouter')
  })

  // Another session changed reviewer access: the refusal reads both views
  // again, so the next choice sends the current revision and succeeds.
  it('turns the taste profile off after a stale refusal, at the revision read again', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn()
      .mockResolvedValueOnce(selected)
      .mockResolvedValue({ ...selected, revision: 7 })
    http.selectReviewer = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(409, 'reviewer_access_stale'))
      .mockResolvedValue({ ...initial, revision: 8 })
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    await user.selectOptions(taskSelect('Taste profile'), 'off')
    expect(await within(row).findByRole('alert')).toHaveTextContent(
      'Reviewer settings changed elsewhere. Check the choices shown, then try again.',
    )
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(taskSelect('Taste profile')).not.toHaveAttribute('aria-disabled'))
    await user.selectOptions(taskSelect('Taste profile'), 'off')
    await waitFor(() =>
      expect(http.selectReviewer).toHaveBeenLastCalledWith(null, 7, undefined, 'cover_taste_build'),
    )
    await waitFor(() => expect(within(row).queryByRole('alert')).toBeNull())
  })

  it('saves the taste profile model on Try again after a stale refusal', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn()
      .mockResolvedValueOnce(initial)
      .mockResolvedValue({ ...initial, revision: 7 })
    http.testTasteModel = vi.fn(async () => metadata)
    http.configureOpenRouter = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(409, 'access_changed'))
      .mockResolvedValue({ ...selected, revision: 8 })
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    const taste = within(row)
    await user.click(picker(row))
    await user.click(screen.getByRole('option', { name: /anthropic\/claude-sonnet-5\.5/u }))
    await user.click(taste.getByRole('button', { name: 'Test taste profile model and prices' }))
    const use = await taste.findByRole('button', { name: 'Use for taste profile' })
    await user.click(use)
    expect(await taste.findByRole('alert')).toHaveTextContent(
      'Taste profile setup did not complete. Check the model and key, then try again.',
    )
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(use).not.toHaveAttribute('aria-disabled'))
    await user.click(use)
    await waitFor(() =>
      expect(http.configureOpenRouter).toHaveBeenLastCalledWith({
        expected_revision: 7,
        api_key: '',
        model: metadata.model,
        task: 'cover_taste_build',
      }),
    )
    expect(await taste.findByText('Taste profile model saved.')).toBeVisible()
  })
})

describe('Theme in Settings (#1341)', () => {
  afterEach(() => {
    window.document.cookie = 'ml_theme=; Path=/; Max-Age=0'
    delete window.document.documentElement.dataset.theme
    vi.unstubAllGlobals()
  })
  const openAppearance = async (authority: 'file' | 'store' = 'store') => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view(authority))
    renderRoute('/settings?group=appearance', http)
    await screen.findByRole('group', { name: 'Theme' })
    return http
  }
  const pressed = () =>
    within(screen.getByRole('group', { name: 'Theme' }))
      .getAllByRole('button')
      .map((button) => [button.textContent, button.getAttribute('aria-pressed')].join(' '))

  it('offers Follow system, Light and Dark, and presses the saved choice', async () => {
    await openAppearance()
    expect(pressed()).toEqual(['Follow system true', 'Light false', 'Dark false'])
    expect(screen.getByRole('group', { name: 'Theme' })).toHaveAccessibleDescription(
      'Saved in this browser.',
    )
    expect(screen.queryByText('Browser only')).toBeNull()
    expect(screen.queryByText(/theme button/u)).toBeNull()
    // The section list names both rows.
    expect(screen.getByRole('button', { name: /Appearance/ })).toHaveTextContent(
      'AppearanceMotion and theme',
    )
    cleanup()
    window.document.cookie = 'ml_theme=dark; Path=/'
    await openAppearance()
    expect(pressed()).toEqual(['Follow system false', 'Light false', 'Dark true'])
  })

  it('saves Light or Dark at once, and Follow system forgets the choice and follows the system live', async () => {
    type Listener = (event: { matches: boolean }) => void
    const listeners = new Set<Listener>()
    const dark = {
      matches: false,
      media: '(prefers-color-scheme: dark)',
      addEventListener: (_type: string, listener: Listener) => listeners.add(listener),
      removeEventListener: (_type: string, listener: Listener) => listeners.delete(listener),
    }
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => (query === dark.media ? dark : { matches: false, media: query })),
    )
    const systemTurns = (matches: boolean) => {
      act(() => {
        dark.matches = matches
        listeners.forEach((listener) => {
          listener({ matches })
        })
      })
    }
    const user = userEvent.setup()
    const http = await openAppearance()
    const root = window.document.documentElement
    const written = vi.spyOn(window.document, 'cookie', 'set')

    await user.click(segment('Theme', 'Dark'))
    expect(written).toHaveBeenLastCalledWith(
      'ml_theme=dark; Path=/; Max-Age=31536000; SameSite=Strict',
    )
    expect(window.document.cookie).toContain('ml_theme=dark')
    expect([root.dataset.theme, root.style.colorScheme]).toEqual(['dark', 'dark'])
    expect(pressed()).toEqual(['Follow system false', 'Light false', 'Dark true'])

    await user.click(segment('Theme', 'Light'))
    expect(written).toHaveBeenLastCalledWith(
      'ml_theme=light; Path=/; Max-Age=31536000; SameSite=Strict',
    )
    expect([root.dataset.theme, root.style.colorScheme]).toEqual(['light', 'light'])
    systemTurns(true)
    expect(root.dataset.theme).toBe('light')

    await user.click(segment('Theme', 'Follow system'))
    expect(written).toHaveBeenLastCalledWith('ml_theme=; Path=/; Max-Age=0; SameSite=Strict')
    expect(window.document.cookie).not.toContain('ml_theme')
    expect([root.dataset.theme, root.style.colorScheme]).toEqual(['dark', 'dark'])
    expect(pressed()).toEqual(['Follow system true', 'Light false', 'Dark false'])
    systemTurns(false)
    expect([root.dataset.theme, root.style.colorScheme]).toEqual(['light', 'light'])
    expect(written).toHaveBeenCalledTimes(3)

    // Theme is never a change to save.
    expect(
      screen.getByRole('group', { name: 'Theme' }).closest('.settings-field-row'),
    ).not.toHaveClass('is-changed')
    expect(screen.queryByText('Changed')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
    expect(http.writeSettings).not.toHaveBeenCalled()
  })

  it('stays usable beside a locked Motion when a file manages the settings', async () => {
    const user = userEvent.setup()
    await openAppearance('file')
    expect(screen.queryByRole('group', { name: 'Motion' })).toBeNull()
    expect(screen.getByText('Motion').closest('.settings-field-row')).toHaveTextContent(
      'MotionLockedFollow system',
    )
    await user.click(segment('Theme', 'Dark'))
    expect(window.document.documentElement.dataset.theme).toBe('dark')
    expect(pressed()).toEqual(['Follow system false', 'Light false', 'Dark true'])
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
  })

  it('leaves the tray to Motion, and Discard leaves the theme alone', async () => {
    const user = userEvent.setup()
    const http = await openAppearance()
    await user.click(segment('Motion', 'Always reduced'))
    await user.click(segment('Theme', 'Dark'))
    expect(screen.getByText('1 unsaved change')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    const review = screen.getByRole('list')
    expect(within(review).getAllByRole('listitem')).toHaveLength(1)
    expect(review).toHaveTextContent('Motion')
    expect(review).not.toHaveTextContent('Theme')
    await user.click(screen.getByRole('button', { name: 'Discard all' }))
    expect(segment('Motion', 'Follow system')).toHaveAttribute('aria-pressed', 'true')
    expect(segment('Theme', 'Dark')).toHaveAttribute('aria-pressed', 'true')
    expect(window.document.documentElement.dataset.theme).toBe('dark')
    expect(window.document.cookie).toContain('ml_theme=dark')
    expect(http.writeSettings).not.toHaveBeenCalled()
  })
})

describe('suggestion model (#1372 PR 4b)', () => {
  const metadata = {
    model: 'openai/gpt-6-luna',
    observed_at: 100,
    prompt_price: '0.000002',
    completion_price: '0.000008',
    image_price: '0.001',
    request_price: null,
  }
  const initial = openRouterKeyed
  // The suggestions row with its OpenRouter controls open.
  const section = async () => {
    const row = await findReviewerRow('Suggestions')
    await waitFor(() => expect(taskSelect('Suggestions')).not.toHaveAttribute('aria-disabled'))
    if (taskSelect('Suggestions').value !== 'openrouter')
      fireEvent.change(taskSelect('Suggestions'), { target: { value: 'openrouter' } })
    return row
  }

  it('sits under Taste profile and says what the model receives, the limit and no selection', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    renderRoute('/settings?group=reviewer', http)
    const row = await section()
    const suggestions = within(row)
    expect(
      reviewerRow('Taste profile').compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(suggestions.getByText('Compares covers with your taste profile.')).toBeVisible()
    expect(
      suggestions.getByText(
        'The model receives those covers with their sizes, the work’s format and your taste profile’s rules. It never receives the work’s title or files.',
      ),
    ).toBeVisible()
    expect(
      suggestions.getByText('Mechanical Librarian asks for at most 5,000 suggestions a day.'),
    ).toBeVisible()
    expect(suggestions.queryByLabelText(/API key/u)).toBeNull()
    expect(suggestions.getByRole('button', { name: 'Use for suggestions' })).toBeDisabled()
  })

  it('tests the recommended model through the suggestion route and saves it for suggestions', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi.fn(async () => initial)
    http.testTasteModel = vi.fn(async () => metadata)
    http.configureOpenRouter = vi.fn(async () => ({
      ...initial,
      revision: 4,
      judge_mapping: { engine: 'openrouter' as const, model: metadata.model },
      judge_metadata: metadata,
    }))
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const suggestions = within(await section())
    await user.click(suggestions.getByRole('combobox', { name: 'Suggestion model' }))
    await user.click(screen.getByRole('option', { name: /openai\/gpt-6-luna/u }))
    expect(screen.getByText('Recommended. Measured for suggestions.')).toBeVisible()
    await user.click(suggestions.getByRole('button', { name: 'Test suggestion model and prices' }))
    expect(
      await suggestions.findByText(
        '0.000002 per input token, 0.000008 per output token, 0.001 per image, Unavailable per request.',
      ),
    ).toBeVisible()
    expect(http.testTasteModel).toHaveBeenCalledWith(
      { expected_revision: 3, api_key: '', model: metadata.model },
      undefined,
      'cover_taste_judge',
    )
    await user.click(suggestions.getByRole('button', { name: 'Use for suggestions' }))
    await waitFor(() =>
      expect(http.configureOpenRouter).toHaveBeenCalledWith({
        expected_revision: 3,
        api_key: '',
        model: metadata.model,
        task: 'cover_taste_judge',
      }),
    )
    const saved = await suggestions.findByText('Suggestion model saved.')
    await waitFor(() => expect(saved).toHaveFocus())
    expect(taskSelect('Suggestions')).toHaveValue('openrouter')
    // The taste profile's task is untouched.
    expect(taskSelect('Taste profile')).toHaveValue('off')
  })

  it('turns suggestions off, clearing only that task, and says a lost answer', async () => {
    const http = createHttp()
    const selected = {
      ...initial,
      judge_mapping: { engine: 'openrouter' as const, model: metadata.model },
      judge_metadata: metadata,
    }
    http.getSettings = vi.fn(async () => view())
    http.getReviewerAccess = vi
      .fn<ReviewHttp['getReviewerAccess']>()
      .mockResolvedValueOnce(selected)
      .mockResolvedValueOnce(selected)
      .mockResolvedValue({ ...initial, revision: 4 })
    http.selectReviewer = vi
      .fn<ReviewHttp['selectReviewer']>()
      .mockRejectedValueOnce(
        new UncertainMutationError({
          operation: 'PUT /api/v1/reviewer-access',
          responseStatus: 200,
          at: '/revision',
          reason: 'required',
        }),
      )
      .mockResolvedValue({ ...initial, revision: 4 })
    renderRoute('/settings?group=reviewer', http)
    const user = userEvent.setup()
    const row = await section()
    await user.selectOptions(taskSelect('Suggestions'), 'off')
    expect(
      await within(row).findByText(
        'No answer came back. Check whether the reviewer change was saved before trying again.',
      ),
    ).toBeVisible()
    await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(taskSelect('Suggestions')).not.toHaveAttribute('aria-disabled'))
    await user.selectOptions(taskSelect('Suggestions'), 'off')
    await waitFor(() =>
      expect(http.selectReviewer).toHaveBeenLastCalledWith(null, 3, undefined, 'cover_taste_judge'),
    )
    await waitFor(() => expect(taskSelect('Suggestions')).toHaveValue('off'))
  })
})

// After a key or the password is replaced while a restore point is kept,
// Settings offers its delete, since the copy keeps the earlier value (#2770).
describe('restore point offer after a replaced key or password', () => {
  const deletesAt = 1_900_000_000
  const day = formatDate(deletesAt, new Date())
  const cost = 'Without it you cannot put back the database from before that upgrade.'
  const keyLine = `The restore point holds your keys as they were before the upgrade, until ${day}. ${cost}`
  const passwordLine = `Until ${day}, a database put back from the restore point uses the password from before the upgrade. ${cost}`
  const offer = () => screen.queryByRole('region', { name: 'Restore point notice' })
  const kept = (http: ReviewHttp) => {
    http.getRestorePoint = vi.fn(async () => ({ revision: 'a'.repeat(64), deletes_at: deletesAt }))
  }
  const savingHttp = () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    http.writeSettings = vi.fn(async (request: SettingsWrite) => ({
      ...view(),
      document: savedDocument(request.document),
    }))
    return http
  }
  const replaceHardcoverKey = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(await screen.findByRole('button', { name: 'Replace Hardcover API key' }))
    await user.type(screen.getByLabelText('Replacement Hardcover API key'), 'new-secret-abcd')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
  }

  it('offers the delete after a saved key replacement and opens the question in Access', async () => {
    const user = userEvent.setup()
    const http = savingHttp()
    kept(http)
    const { router } = renderRoute('/settings?group=providers', http)
    await replaceHardcoverKey(user)

    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    expect(within(region).getByRole('status')).toHaveTextContent(keyLine)
    await user.click(within(region).getByRole('button', { name: 'Delete restore point' }))

    // Nothing is deleted from the offer: it opens the row's own question.
    await waitFor(() => expect(router.state.location.search).toMatchObject({ group: 'access' }))
    const question = await screen.findByText('Delete the restore point? It cannot be undone.')
    await waitFor(() => expect(question).toHaveFocus())
    expect(offer()).not.toBeInTheDocument()
    expect(http.deleteRestorePoint).not.toHaveBeenCalled()
    // Keeping it there does not bring the offer back.
    await user.click(screen.getByRole('button', { name: 'Keep restore point' }))
    expect(offer()).not.toBeInTheDocument()
  })

  it('offers nothing for a new key, or when no restore point is kept', async () => {
    const user = userEvent.setup()
    const http = savingHttp()
    renderRoute('/settings?group=providers', http)
    await replaceHardcoverKey(user)
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalled())
    expect(offer()).not.toBeInTheDocument()

    cleanup()
    const fresh = savingHttp()
    kept(fresh)
    fresh.getSettings = vi.fn(async () => ({
      ...view(),
      secrets: view().secrets.filter((item) => item.field_id !== 'provider.hardcover.key'),
    }))
    renderRoute('/settings?group=providers', fresh)
    await user.type(await screen.findByLabelText('New Hardcover API key'), 'first-secret-abcd')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(offer()).not.toBeInTheDocument()
  })

  it('offers the delete after a password change, and Keep closes it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    kept(http)
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Change password' }))
    await user.type(
      screen.getByLabelText('Current password', { selector: 'input' }),
      'old horse battery',
    )
    await user.type(
      screen.getByLabelText('New password', { selector: 'input' }),
      'correct horse battery staple',
    )
    await user.type(
      screen.getByLabelText('Confirm new password', { selector: 'input' }),
      'correct horse battery staple',
    )
    await user.click(screen.getByRole('button', { name: 'Change password' }))

    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    expect(within(region).getByRole('status')).toHaveTextContent(passwordLine)
    await user.click(within(region).getByRole('button', { name: 'Keep restore point' }))
    expect(offer()).not.toBeInTheDocument()
    // Focus goes to the section, never to the page.
    expect(window.document.querySelector('.settings-route')).toHaveFocus()
    expect(http.deleteRestorePoint).not.toHaveBeenCalled()
  })

  it('offers nothing while the restore point question is already open', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    kept(http)
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Delete restore point' }))
    expect(screen.getByText('Delete the restore point? It cannot be undone.')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Change password' }))
    await user.type(
      screen.getByLabelText('Current password', { selector: 'input' }),
      'old horse battery',
    )
    for (const label of ['New password', 'Confirm new password'])
      await user.type(
        screen.getByLabelText(label, { selector: 'input' }),
        'correct horse battery staple',
      )
    await user.click(screen.getByRole('button', { name: 'Change password' }))
    expect(
      await screen.findByText('Password changed. Every other browser was signed out.'),
    ).toBeVisible()
    expect(offer()).not.toBeInTheDocument()
  })

  it.each([
    ['was refused', new ApiError(409, 'restore_point_unsafe'), /so nothing was deleted/],
    ['got no answer', new AmbiguousMutationError(), 'No answer came back. Try again.'],
  ])(
    'offers the delete for a key replaced after a delete that %s',
    async (_case, failure, line) => {
      const user = userEvent.setup()
      const http = savingHttp()
      kept(http)
      http.deleteRestorePoint = vi.fn(async () => {
        throw failure
      })
      renderRoute('/settings?group=access', http)
      await user.click(await screen.findByRole('button', { name: 'Delete restore point' }))
      await user.click(screen.getByRole('button', { name: 'Delete restore point' }))
      expect(await screen.findByText(line)).toBeVisible()

      await user.click(screen.getByRole('button', { name: /^Metadata sources/ }))
      await replaceHardcoverKey(user)
      const region = await screen.findByRole('region', { name: 'Restore point notice' })
      await user.click(within(region).getByRole('button', { name: 'Delete restore point' }))
      // The question replaces the earlier failure.
      const question = await screen.findByText('Delete the restore point? It cannot be undone.')
      await waitFor(() => expect(question).toHaveFocus())
      expect(screen.queryByText(line)).not.toBeInTheDocument()
      expect(http.deleteRestorePoint).toHaveBeenCalledOnce()
    },
  )

  it('waits while a delete is sending, then offers it if the delete fails', async () => {
    const user = userEvent.setup()
    const http = savingHttp()
    kept(http)
    let refuse: (error: Error) => void = () => undefined
    http.deleteRestorePoint = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          refuse = reject
        }),
    )
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Delete restore point' }))
    await user.click(screen.getByRole('button', { name: 'Delete restore point' }))
    await user.click(screen.getByRole('button', { name: /^Metadata sources/ }))
    await replaceHardcoverKey(user)
    expect(offer()).not.toBeInTheDocument()
    act(() => refuse(new ApiError(409, 'restore_point_unsafe')))
    expect(await screen.findByRole('region', { name: 'Restore point notice' })).toBeVisible()
    expect(http.deleteRestorePoint).toHaveBeenCalledOnce()
  })

  it('offers the delete when its question was left open in another section', async () => {
    const user = userEvent.setup()
    const http = savingHttp()
    kept(http)
    renderRoute('/settings?group=access', http)
    await user.click(await screen.findByRole('button', { name: 'Delete restore point' }))
    await user.click(screen.getByRole('button', { name: /^Metadata sources/ }))
    await replaceHardcoverKey(user)
    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    await user.click(within(region).getByRole('button', { name: 'Delete restore point' }))
    const question = await screen.findByText('Delete the restore point? It cannot be undone.')
    await waitFor(() => expect(question).toHaveFocus())
  })

  it('offers the delete when an OpenRouter key removal has no answer', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    kept(http)
    http.getReviewerAccess = vi.fn(async () => openRouterKeyed)
    http.clearOpenRouter = vi.fn(async () => {
      throw new AmbiguousMutationError()
    })
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('OpenRouter'))
    await user.click(row.getByRole('button', { name: 'Remove' }))
    await user.click(row.getByRole('button', { name: 'Confirm remove OpenRouter key' }))
    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    expect(within(region).getByRole('status')).toHaveTextContent(keyLine)
  })

  it('offers the delete when a key save has no answer', async () => {
    const user = userEvent.setup()
    const http = savingHttp()
    kept(http)
    http.writeSettings = vi.fn(async () => {
      throw new AmbiguousMutationError()
    })
    renderRoute('/settings?group=providers', http)
    await user.click(await screen.findByRole('button', { name: 'Replace Hardcover API key' }))
    await user.type(screen.getByLabelText('Replacement Hardcover API key'), 'new-secret-abcd')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    expect(within(region).getByRole('status')).toHaveTextContent(keyLine)
  })

  it.each([
    ['a replaced key', 'Anthropic', true],
    ['a first key', 'OpenAI', false],
  ])('offers the delete after a reviewer key only for %s', async (_case, service, offers) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    kept(http)
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    const anthropicOnly = { anthropic: true, openai: false, openrouter: false }
    http.getReviewerLabAccess = vi.fn(async () => labsAt(3, { keys_configured: anthropicOnly }))
    http.configureLab = vi.fn(async () =>
      labsAt(4, { keys_configured: { anthropic: true, openai: true, openrouter: false } }),
    )
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow(service))
    if (offers) await user.click(row.getByRole('button', { name: 'Replace key' }))
    await user.type(row.getByLabelText(`${service} API key`), 'sk-synthetic')
    await user.click(row.getByRole('button', { name: 'Check and save' }))
    await waitFor(() => expect(http.configureLab).toHaveBeenCalledOnce())
    if (offers) {
      const region = await screen.findByRole('region', { name: 'Restore point notice' })
      expect(within(region).getByRole('status')).toHaveTextContent(keyLine)
    } else {
      expect(await row.findByText('Key saved')).toBeVisible()
      expect(offer()).not.toBeInTheDocument()
    }
  })

  it('offers the delete after a reviewer key is removed', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    kept(http)
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () =>
      labsAt(3, { keys_configured: { anthropic: true, openai: false, openrouter: false } }),
    )
    http.clearLab = vi.fn(async () => labsAt(4))
    renderRoute('/settings?group=reviewer', http)

    const row = within(await findReviewerRow('Anthropic'))
    await user.click(row.getByRole('button', { name: 'Remove' }))
    await user.click(row.getByRole('button', { name: 'Confirm remove Anthropic key' }))
    const region = await screen.findByRole('region', { name: 'Restore point notice' })
    expect(within(region).getByRole('status')).toHaveTextContent(keyLine)
    // The removed key's row keeps focus.
    await waitFor(() => expect(row.getByLabelText('Anthropic API key')).toHaveFocus())
  })
})

describe('the libraries a metadata source is used for (#1495)', () => {
  const inventaire = {
    adapter: 'inventaire' as const,
    credential: 'none' as const,
    label: 'Inventaire',
    name: 'inventaire',
  }
  const google = {
    adapter: 'google_books' as const,
    credential: 'api_key' as const,
    label: 'Google Books',
    name: 'google_books',
  }
  const audible = {
    adapter: 'audible_catalog' as const,
    credential: 'none' as const,
    label: 'Audible',
    name: 'audible_catalog',
  }
  const openLibrary = {
    adapter: 'open_library' as const,
    credential: 'contact_email' as const,
    label: 'Open Library',
    name: 'open_library',
  }
  // The saved ebook library beside an audiobook one, both without sources.
  const twoLibraries = (authority: 'file' | 'store' = 'store'): SettingsView => ({
    ...view(authority),
    document: {
      ...document,
      providers: [],
      libraries: document.libraries.flatMap((library) => [
        {
          ...library,
          name: 'audio',
          display_name: 'Audiobooks',
          media_kind: 'audiobook' as const,
          provider_connections: [],
        },
        { ...library, provider_connections: [] },
      ]),
    },
    provider_capabilities: [inventaire, google, audible, openLibrary],
  })
  const scanLine = 'Saving scans 1 newly covered library once. Large libraries take hours or days.'
  const pausedLine =
    'Resuming preparation scans 1 newly covered library once. Large libraries take hours or days.'
  const costLine = 'Each ebook gaining a cover uses one reviewer question. Total unknown.'
  const coverReviewer = labsAt(3, {
    keys_configured: { anthropic: true, openai: false, openrouter: false },
    mappings: {
      ...(labsWire.body as ReviewerLabAccessView).mappings,
      cover_observation: { engine: 'anthropic', family: 'claude_sonnet' },
    },
  })
  const openSources = (change: (http: ReviewHttp) => void = () => undefined) => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => twoLibraries())
    http.getReviewerAccess = vi.fn(async () => reviewerView)
    http.getReviewerLabAccess = vi.fn(async () => labsAt(3))
    change(http)
    renderRoute('/settings?group=providers', http)
    return http
  }
  const openSection = async (user: ReturnType<typeof userEvent.setup>, name: RegExp) =>
    user.click(
      within(screen.getByRole('navigation', { name: 'Settings sections' })).getByRole('button', {
        name,
      }),
    )

  it('adds a source on, ticked for each library it serves, and saves them in one write', async () => {
    const user = userEvent.setup()
    const http = openSources()
    http.writeSettings = vi.fn(async (request: SettingsWrite) => ({
      ...twoLibraries(),
      document: savedDocument(request.document),
    }))
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))

    // The audiobook library is never asked of Inventaire, so it is not listed.
    expect(sourceLibraries('Inventaire')).toEqual({ [ebooksTitle]: true })
    expect(await screen.findByText(scanLine)).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Save settings' }))

    await waitFor(() => expect(http.writeSettings).toHaveBeenCalledOnce())
    const sent = vi.mocked(http.writeSettings).mock.calls[0]?.[0]
    expect(sent?.document.providers).toEqual([
      { adapter: 'inventaire', cover_enabled: true, enabled: true, name: 'inventaire' },
    ])
    expect(sent?.document.libraries.map((library) => library.provider_connections)).toEqual([
      [],
      ['inventaire'],
    ])
    // Saved, so nothing is newly ticked and no scan is still to come.
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(sourceLibraries('Inventaire')).toEqual({ [ebooksTitle]: true })
    expect(screen.queryByText(scanLine)).toBeNull()
    await user.click(screen.getByRole('checkbox', { name: ebooksTitle }))
    expect(screen.queryByLabelText('Source assignment changes')).toBeNull()
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeEnabled()
  })

  it('edits one value from both sections', async () => {
    const user = userEvent.setup()
    openSources()
    await user.click(await screen.findByRole('button', { name: 'Add Open Library' }))
    expect(sourceLibraries('Open Library')).toEqual({ Audiobooks: true, [ebooksTitle]: true })

    await user.click(screen.getByRole('checkbox', { name: 'Audiobooks' }))
    await openSection(user, /Libraries/u)
    const sources = (title: string) =>
      within(screen.getByRole('group', { name: `Sources for ${title}` })).getByRole('checkbox', {
        name: 'Open Library',
      })
    expect(sources('Audiobooks')).not.toBeChecked()
    expect(sources(ebooksTitle)).toBeChecked()

    await user.click(sources('Audiobooks'))
    await user.click(sources(ebooksTitle))
    await openSection(user, /Metadata sources/u)
    expect(sourceLibraries('Open Library')).toEqual({ Audiobooks: true, [ebooksTitle]: false })
  })

  it('lists a library the source cannot serve only while it is ticked', async () => {
    const user = userEvent.setup()
    openSources((http) => {
      const held = twoLibraries()
      http.getSettings = vi.fn(async () => ({
        ...held,
        document: {
          ...held.document,
          providers: [
            {
              adapter: 'inventaire' as const,
              cover_enabled: true,
              enabled: true,
              name: 'inventaire',
            },
          ],
          libraries: held.document.libraries.map((library) => ({
            ...library,
            provider_connections: ['inventaire'],
          })),
        },
      }))
    })
    await screen.findByRole('group', { name: 'Libraries for Inventaire' })
    expect(sourceLibraries('Inventaire')).toEqual({ Audiobooks: true, [ebooksTitle]: true })
    await user.click(screen.getByRole('checkbox', { name: 'Audiobooks' }))
    expect(sourceLibraries('Inventaire')).toEqual({ [ebooksTitle]: true })
  })

  it.each([
    ['Google Books', () => screen.getByLabelText('New Google Books API key')],
    ['Open Library', () => screen.getByRole('textbox', { name: 'Contact email' })],
    ['Audible', () => segment('Use Audible', 'On')],
  ])('moves focus to what %s still needs once it is added', async (label, target) => {
    const user = userEvent.setup()
    openSources()
    await user.click(await screen.findByRole('button', { name: `Add ${label}` }))
    await waitFor(() => expect(target()).toHaveFocus())
  })

  it('shows the list only while the source is on', async () => {
    const user = userEvent.setup()
    openSources()
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    await user.click(segment('Use Inventaire', 'Off'))
    expect(screen.queryByRole('group', { name: 'Libraries for Inventaire' })).toBeNull()
    expect(screen.queryByText(scanLine)).toBeNull()
  })

  it('asks for a library while none is ticked, and promises no scan', async () => {
    const user = userEvent.setup()
    openSources()
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    expect(screen.queryByText('Tick a library to use this source.')).toBeNull()
    await user.click(screen.getByRole('checkbox', { name: ebooksTitle }))
    expect(screen.getByText('Tick a library to use this source.')).toBeVisible()
    expect(screen.queryByText(scanLine)).toBeNull()
  })

  it('says so when no library can use the source', async () => {
    const user = userEvent.setup()
    openSources((http) => {
      const held = twoLibraries()
      http.getSettings = vi.fn(async () => ({
        ...held,
        document: {
          ...held.document,
          libraries: held.document.libraries.filter((library) => library.name !== 'audio'),
        },
      }))
    })
    await user.click(await screen.findByRole('button', { name: 'Add Audible' }))
    expect(screen.getByText('None of your libraries can use this source.')).toBeVisible()
    expect(screen.queryByText('Tick a library to use this source.')).toBeNull()
  })

  it('says a paused library is scanned on resume', async () => {
    const user = userEvent.setup()
    openSources((http) => {
      http.getPreparation = vi.fn(async () => ({ ...idlePreparation, paused: true }))
    })
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    expect(await screen.findByText(pausedLine)).toBeVisible()
    expect(screen.queryByText(scanLine)).toBeNull()
  })

  it('gives no scan line until it knows whether preparation is paused', async () => {
    const user = userEvent.setup()
    openSources((http) => {
      http.getPreparation = vi.fn(() => new Promise<PreparationView>(() => undefined))
    })
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    expect(sourceLibraries('Inventaire')).toEqual({ [ebooksTitle]: true })
    expect(
      screen.getByText(/Preparation status is unavailable; scan timing is unknown/u),
    ).toBeVisible()
    expect(screen.queryByText(scanLine)).toBeNull()
  })

  it('summarizes libraries once across sources and both editors, with conditional reviewer use', async () => {
    const user = userEvent.setup()
    const http = openSources((value) => {
      value.getReviewerLabAccess = vi.fn(async () => coverReviewer)
    })
    await screen.findByRole('button', { name: 'Add Inventaire' })
    expect(http.getReviewerLabAccess).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Add Inventaire' }))
    await user.click(screen.getByRole('button', { name: 'Add Google Books' }))
    expect(await screen.findByText(costLine)).toBeVisible()
    expect(screen.getAllByText(scanLine)).toHaveLength(1)
    expect(screen.queryByRole('list', { name: 'Newly covered libraries' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Review changes' }))
    const summary = screen.getByLabelText('Source assignment changes')
    expect(within(summary).getByText(ebooksTitle)).toBeVisible()
    await user.click(segment('Inventaire cover evidence', 'Off'))
    expect(screen.queryByText(costLine)).toBeNull()
    await openSection(user, /Libraries/u)
    expect(screen.getByText(scanLine)).toBeVisible()
    expect(
      within(screen.getByLabelText('Source assignment changes')).getByText(ebooksTitle),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Discard all' }))
    expect(screen.queryByLabelText('Source assignment changes')).toBeNull()
  })

  it('names no cost while no cover reviewer is on', async () => {
    const user = userEvent.setup()
    const http = openSources()
    await user.click(await screen.findByRole('button', { name: 'Add Inventaire' }))
    expect(await screen.findByText(scanLine)).toBeVisible()
    await waitFor(() => expect(http.getReviewerLabAccess).toHaveBeenCalled())
    expect(screen.queryByText(costLine)).toBeNull()
  })

  it('shows no list in a file-managed deployment', async () => {
    const http = createHttp()
    http.getSettings = vi.fn(async () => view('file'))
    renderRoute('/settings?group=providers', http)
    expect(await screen.findByText('Get a Hardcover key')).toBeVisible()
    expect(screen.queryByRole('group', { name: /^Libraries for/u })).toBeNull()
    expect(window.document.querySelector('.settings-sheet input')).toBeNull()
  })
})

function submittedSettings(http: ReviewHttp, index = 0) {
  const write = vi.mocked(http.writeSettings).mock.calls[index]?.[0]
  if (!write) throw new Error('Expected a Settings write')
  return write
}

describe('Settings save recovery across routes', () => {
  it.each([
    ['422 away', () => new ApiError(422, 'invalid_settings'), /Nothing was saved/u, false],
    ['CSRF away', () => new CsrfRenewedError(), /Your session was refreshed/u, false],
    ['422 returned', () => new ApiError(422, 'invalid_settings'), /Nothing was saved/u, true],
    ['CSRF returned', () => new CsrfRenewedError(), /Your session was refreshed/u, true],
  ] as const)(
    'keeps a sanitized %s refusal after leaving and returning',
    async (_name, error, copy, returned) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      let refuse!: (reason: unknown) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((_resolve, reject) => {
            refuse = reject
          }),
      )
      const prompt = vi.spyOn(window, 'confirm')
      const { queryClient } = renderRoute('/settings', http)
      await user.type(
        await screen.findByRole('textbox', { name: 'Browser address' }),
        'https://example.invalid',
      )
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      if (returned) {
        await user.click(screen.getByRole('link', { name: 'Settings' }))
        await screen.findByRole('heading', { name: 'Settings', level: 1 })
      }
      await act(async () => refuse(error()))
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      if (!returned) await user.click(screen.getByRole('link', { name: 'Settings' }))
      expect(await screen.findByRole('textbox', { name: 'Browser address' })).toHaveValue(
        'https://example.invalid',
      )
      const notice = await screen.findByText(copy)
      expect(notice).toHaveAttribute('role', 'alert')
      await waitFor(() => expect(notice).toHaveFocus())
      expect(screen.getByRole('button', { name: 'Save settings' })).toBeEnabled()
      expect(screen.queryByText('Settings saved and in use.')).toBeNull()
      expect(http.writeSettings).toHaveBeenCalledOnce()
      expect(prompt).not.toHaveBeenCalled()
      prompt.mockRestore()
    },
  )

  it.each([
    ['connection', 'refusal'],
    ['provider', 'refusal'],
    ['connection', 'success'],
    ['provider', 'success'],
  ] as const)(
    'guards a pending %s key save on cancel and confirm with %s',
    async (kind, outcome) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      let refuse!: (reason: unknown) => void
      let resolve!: (value: SettingsView) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((done, reject) => {
            resolve = done
            refuse = reject
          }),
      )
      const prompt = vi
        .spyOn(window, 'confirm')
        .mockReturnValueOnce(false)
        .mockReturnValueOnce(true)
      const { queryClient } = renderRoute(
        kind === 'provider' ? '/settings?group=providers' : '/settings',
        http,
      )
      const label = kind === 'provider' ? 'Hardcover API key' : 'Audiobookshelf access key'
      await user.click(await screen.findByRole('button', { name: `Replace ${label}` }))
      await user.type(screen.getByLabelText(`Replacement ${label}`), 'synthetic-key')
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      expect(prompt).toHaveBeenLastCalledWith(
        'Leave Settings while the key change is still saving? The save continues, and this tab forgets the key.',
      )
      expect(screen.getByRole('heading', { name: 'Settings', level: 1 })).toBeVisible()
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      expect(queryClient.isMutating()).toBe(1)
      await act(async () =>
        outcome === 'refusal'
          ? refuse(new ApiError(422, 'invalid_settings'))
          : resolve({
              ...view(),
              document: savedDocument(submittedSettings(http).document),
            }),
      )
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      await user.click(screen.getByRole('link', { name: 'Settings' }))
      expect(
        await screen.findByText(
          outcome === 'refusal' ? /Nothing was saved/u : 'Settings saved and in use.',
        ),
      ).toBeVisible()
      expect(screen.queryByDisplayValue('synthetic-key')).toBeNull()
      expect(http.writeSettings).toHaveBeenCalledOnce()
      prompt.mockRestore()
    },
  )

  it.each(['away', 'returned'] as const)(
    'retains failed uncertain recovery when %s at settlement',
    async (where) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      let refuse!: (reason: unknown) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((_resolve, reject) => {
            refuse = reject
          }),
      )
      const { queryClient } = renderRoute('/settings', http)
      await user.type(
        await screen.findByRole('textbox', { name: 'Browser address' }),
        'https://submitted.invalid',
      )
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      if (where === 'returned') {
        await user.click(screen.getByRole('link', { name: 'Settings' }))
        await screen.findByRole('heading', { name: 'Settings', level: 1 })
      }
      http.getSettings = vi.fn().mockRejectedValue(new ApiError(503, 'settings_unavailable'))
      await act(async () => refuse(new AmbiguousMutationError()))
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      if (where === 'away') await user.click(screen.getByRole('link', { name: 'Settings' }))
      const failure = await screen.findByText(
        /No answer came back, and the saved settings could not be loaded/u,
      )
      await waitFor(() => expect(failure.closest('[role="alert"]')).toHaveFocus())
      expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
        'https://submitted.invalid',
      )
      expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Load saved settings' })).toBeVisible()
      http.getSettings = vi.fn(async () => view())
      await user.click(screen.getByRole('button', { name: 'Load saved settings' }))
      expect(await screen.findByText(/Saved settings loaded/u)).toBeVisible()
      expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue('')
      expect(http.writeSettings).toHaveBeenCalledOnce()
    },
  )

  it('cancels the exact older Library read before installing an acknowledgement', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let done!: (value: SettingsView) => void
    let earlier!: (value: SettingsView) => void
    let signal: AbortSignal | undefined
    http.getSettings = vi
      .fn()
      .mockResolvedValueOnce(view())
      .mockImplementationOnce((s: AbortSignal) => {
        signal = s
        return new Promise<SettingsView>((resolve) => {
          earlier = resolve
        })
      })
      .mockResolvedValue(view())
    http.writeSettings = vi.fn(
      () =>
        new Promise<SettingsView>((resolve) => {
          done = resolve
        }),
    )
    const { queryClient } = renderRoute('/settings', http)
    await user.type(
      await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' }),
      '/edited',
    )
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    await user.click(screen.getByRole('link', { name: 'Library' }))
    await waitFor(() => expect(http.getSettings).toHaveBeenCalledTimes(2))
    const sent = submittedSettings(http)
    await act(async () => done({ ...view(), document: savedDocument(sent.document) }))
    await waitFor(() => expect(queryClient.isMutating()).toBe(0))
    expect(signal?.aborted).toBe(true)
    await act(async () => earlier(view()))
    expect(queryClient.getQueryData<SettingsView>(['settings'])?.document.revision).toBe(4)
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
    expect(endpoint).toHaveValue('https://library.invalid/edited')
    await user.type(endpoint, '/later')
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(submittedSettings(http, 1).expected_revision).toBe(4)
    await act(async () =>
      done({
        ...view(),
        document: savedDocument(submittedSettings(http, 1).document),
      }),
    )
  })
})

describe('Settings settlement ordering', () => {
  it.each([
    ['conflict', false],
    ['conflict', true],
    ['uncertain', false],
    ['uncertain', true],
    ['build', false],
    ['build', true],
    ['read-build', false],
    ['read-build', true],
  ] as const)(
    'keeps the %s outcome across remount (returned first: %s)',
    async (outcome, returned) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getSettings = vi.fn(async () => view())
      let reject!: (reason: unknown) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((_resolve, fail) => {
            reject = fail
          }),
      )
      const { queryClient } = renderRoute('/settings', http)
      const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
      await user.type(endpoint, '/submitted')
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      if (returned) {
        await user.click(screen.getByRole('link', { name: 'Settings' }))
        await user.type(
          await screen.findByRole('textbox', { name: 'Browser address' }),
          'https://later.invalid',
        )
      }
      const newer: SettingsView = {
        ...view(),
        document: { ...document, revision: 4, reduced_motion: 'always_reduced' },
      }
      http.getSettings =
        outcome === 'read-build'
          ? vi.fn().mockRejectedValue(new BuildMismatchError())
          : vi.fn(async () => newer)
      const error =
        outcome === 'build'
          ? new BuildMismatchError()
          : outcome === 'conflict'
            ? new ApiError(409, 'settings_revision_stale')
            : new ApiError(0, 'unavailable')
      await act(async () => reject(error))
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      if (!returned) await user.click(screen.getByRole('link', { name: 'Settings' }))
      if (outcome === 'build' || outcome === 'read-build') {
        const reload = await screen.findByRole('button', { name: 'Reload' })
        await waitFor(() => expect(reload).toHaveFocus())
        expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
        expect(screen.queryByRole('button', { name: 'Load saved settings' })).toBeNull()
        expect(screen.queryByText(/Settings changed elsewhere/u)).toBeNull()
      } else if (outcome === 'conflict') {
        const notice = await screen.findByText(
          /Settings changed elsewhere. Your changes were kept/u,
        )
        await waitFor(() => expect(notice).toHaveFocus())
        expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
          'https://library.invalid/submitted',
        )
        expect(screen.getByRole('button', { name: 'Save settings' })).toBeEnabled()
        expect(queryClient.getQueryData<SettingsView>(['settings'])?.document.revision).toBe(4)
      } else {
        expect(await screen.findByText(/Saved settings loaded/u)).toBeVisible()
        expect(screen.getByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
          'https://library.invalid',
        )
      }
      if (returned)
        expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
          'https://later.invalid',
        )
      expect(screen.queryByText('Settings saved and in use.')).toBeNull()
      expect(http.writeSettings).toHaveBeenCalledOnce()
    },
  )

  it.each(['store', 'file'] as const)(
    'orders acknowledgements only within %s authority',
    async (authority) => {
      const user = userEvent.setup()
      const http = createHttp()
      let earlier!: (value: SettingsView) => void
      http.getSettings = vi
        .fn()
        .mockResolvedValueOnce(view())
        .mockImplementationOnce(
          () =>
            new Promise<SettingsView>((done) => {
              earlier = done
            }),
        )
        .mockResolvedValue(view())
      let resolve!: (value: SettingsView) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((done) => {
            resolve = done
          }),
      )
      const { queryClient } = renderRoute('/settings', http)
      await user.type(
        await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' }),
        '/submitted',
      )
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      await waitFor(() => expect(http.getSettings).toHaveBeenCalledTimes(2))
      const newer: SettingsView = {
        ...view(),
        document: { ...document, revision: 5, reduced_motion: 'always_reduced' },
      }
      act(() => {
        queryClient.setQueryData(['settings'], newer)
      })
      const sent = submittedSettings(http)
      const reply: SettingsView =
        authority === 'store'
          ? { ...view(), document: savedDocument(sent.document) }
          : { ...view('file'), document: { ...document, revision: 1 } }
      await act(async () => resolve(reply))
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      await act(async () => earlier(view()))
      expect(queryClient.getQueryData<SettingsView>(['settings'])).toEqual(
        authority === 'store' ? newer : reply,
      )
      expect(queryClient.getQueryData(['appearance'])).toEqual({
        reduced_motion: authority === 'store' ? 'always_reduced' : 'follow_system',
      })
      await user.click(screen.getByRole('link', { name: 'Settings' }))
      if (authority === 'file') {
        expect(await screen.findByText('Set in /data/config.json')).toBeVisible()
        expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
        expect(screen.getByRole('link', { name: 'Settings' })).not.toHaveAccessibleDescription()
      } else {
        await user.type(
          await screen.findByRole('textbox', { name: 'Browser address' }),
          'https://later.invalid',
        )
        await user.click(screen.getByRole('button', { name: 'Save settings' }))
        expect(submittedSettings(http, 1).expected_revision).toBe(5)
        await act(async () =>
          resolve({
            ...newer,
            document: savedDocument(submittedSettings(http, 1).document),
          }),
        )
      }
    },
  )
})

describe.each([false, true])('refused key saves with ordinary edits: %s', (mixed) => {
  it.each([
    'away-422',
    'away-csrf',
    'returned-422',
    'returned-csrf',
    'stayed-422',
    'stayed-csrf',
  ] as const)('offers the truthful next step for %s', async (scenario) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getSettings = vi.fn(async () => view())
    let reject!: (error: unknown) => void
    http.writeSettings = vi
      .fn<ReviewHttp['writeSettings']>()
      .mockImplementationOnce(
        () =>
          new Promise<SettingsView>((_resolve, fail) => {
            reject = fail
          }),
      )
      .mockImplementation(async (write) => ({ ...view(), document: savedDocument(write.document) }))
    const prompt = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const { queryClient } = renderRoute('/settings', http)
    const label = 'Audiobookshelf access key'
    await user.click(await screen.findByRole('button', { name: `Replace ${label}` }))
    await user.type(screen.getByLabelText(`Replacement ${label}`), 'synthetic-first-key')
    if (mixed)
      await user.type(
        screen.getByRole('textbox', { name: 'Browser address' }),
        'https://edited.invalid',
      )
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    const left = !scenario.startsWith('stayed')
    const returned = scenario.startsWith('returned')
    const csrf = scenario.endsWith('csrf')
    if (left) {
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
    }
    if (returned) {
      await user.click(screen.getByRole('link', { name: 'Settings' }))
      await screen.findByRole('heading', { name: 'Settings', level: 1 })
    }
    await act(async () =>
      reject(csrf ? new CsrfRenewedError() : new ApiError(422, 'invalid_settings')),
    )
    await waitFor(() => expect(queryClient.isMutating()).toBe(0))
    if (left && !returned) await user.click(screen.getByRole('link', { name: 'Settings' }))
    const copy = left
      ? csrf
        ? 'Your session was refreshed. Make your key changes again before saving.'
        : 'Nothing was saved. Make your key changes again before saving.'
      : csrf
        ? 'Your session was refreshed. Press again.'
        : 'Nothing was saved. Check the values and save again.'
    const notice = await screen.findByText(copy)
    expect(notice).toHaveAttribute('role', 'alert')
    await waitFor(() => expect(notice).toHaveFocus())
    expect(screen.queryByText('Settings saved and in use.')).toBeNull()
    expect(http.writeSettings).toHaveBeenCalledOnce()
    expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
      mixed ? 'https://edited.invalid' : '',
    )
    if (left) {
      expect(screen.queryByDisplayValue('synthetic-first-key')).toBeNull()
      if (!mixed) expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled()
      await user.click(screen.getByRole('button', { name: `Replace ${label}` }))
      await user.type(screen.getByLabelText(`Replacement ${label}`), 'synthetic-new-key')
    } else {
      expect(screen.getByLabelText(`Replacement ${label}`)).toHaveValue('synthetic-first-key')
      expect(screen.queryByText(/Make your key changes again/u)).toBeNull()
    }
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(await screen.findByText('Settings saved and in use.')).toBeVisible()
    expect(http.writeSettings).toHaveBeenCalledTimes(2)
    expect(submittedSettings(http, 1).secrets[0]?.value).toBe(
      left ? 'synthetic-new-key' : 'synthetic-first-key',
    )
    prompt.mockRestore()
  })
})

describe('Settings acknowledgement and committed reads', () => {
  it.each([
    [4, true],
    [5, true],
    [5, false],
  ] as const)(
    'preserves later edits under committed revision %s (returned before reply: %s)',
    async (revision, returned) => {
      const user = userEvent.setup()
      const http = createHttp()
      let latest = view()
      http.getSettings = vi.fn(async () => latest)
      let done!: (value: SettingsView) => void
      http.writeSettings = vi.fn(
        () =>
          new Promise<SettingsView>((resolve) => {
            done = resolve
          }),
      )
      const { queryClient } = renderRoute('/settings', http)
      const endpoint = await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })
      await user.clear(endpoint)
      await user.type(endpoint, 'https://submitted.invalid')
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      const acknowledged = { ...view(), document: savedDocument(submittedSettings(http).document) }
      await user.clear(endpoint)
      await user.type(endpoint, 'https://later.invalid')
      await user.type(
        screen.getByRole('textbox', { name: 'Browser address' }),
        'https://independent.invalid',
      )
      latest =
        revision === 4
          ? acknowledged
          : {
              ...acknowledged,
              document: {
                ...acknowledged.document,
                revision,
                connections: [
                  {
                    ...document.connections[0],
                    adapter: 'audiobookshelf',
                    name: 'home',
                    endpoint: 'https://elsewhere.invalid',
                  },
                ],
              },
            }
      await user.click(screen.getByRole('link', { name: 'Library' }))
      await screen.findByRole('heading', { name: 'Library', level: 1 })
      await waitFor(() =>
        expect(queryClient.getQueryData<SettingsView>(['settings'])?.document.revision).toBe(
          revision,
        ),
      )
      if (returned) {
        await user.click(screen.getByRole('link', { name: 'Settings' }))
        expect(await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
          'https://later.invalid',
        )
        expect(screen.queryByText(/Settings changed elsewhere/u)).toBeNull()
      }
      await act(async () => done(acknowledged))
      await waitFor(() => expect(queryClient.isMutating()).toBe(0))
      if (!returned) await user.click(screen.getByRole('link', { name: 'Settings' }))
      expect(await screen.findByRole('textbox', { name: 'Audiobookshelf endpoint' })).toHaveValue(
        revision === 4 ? 'https://later.invalid' : 'https://elsewhere.invalid',
      )
      expect(screen.getByRole('textbox', { name: 'Browser address' })).toHaveValue(
        'https://independent.invalid',
      )
      expect(
        await screen.findByText(
          revision === 4
            ? /Earlier changes saved/u
            : /1 of your edits now shows the newer saved value/u,
        ),
      ).toBeVisible()
      await user.click(screen.getByRole('button', { name: 'Save settings' }))
      expect(submittedSettings(http, 1).expected_revision).toBe(revision)
      expect(submittedSettings(http, 1).document.connections[0]?.endpoint).toBe(
        revision === 4 ? 'https://later.invalid' : 'https://elsewhere.invalid',
      )
      await act(async () =>
        done({ ...latest, document: savedDocument(submittedSettings(http, 1).document) }),
      )
    },
  )
})
