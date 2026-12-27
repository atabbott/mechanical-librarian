import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, ReviewApiClient } from '../src/api/http'
import type { FileCensusView, ReviewHttp } from '../src/api/http'
import { FilesOnDisk } from '../src/components/FilesOnDisk'
import capture from './wire/get-library-file-census.200.json'

// The book files on each media mount beside those Audiobookshelf has added,
// and what to do about each one it has not (#1344).

type Mount = FileCensusView['mounts'][number]
type CensusFile = FileCensusView['files'][number]
const mount = (over: Partial<Mount> = {}): Mount => ({
  key: 'm1',
  libraries: ['Ebooks'],
  service_path: '/books',
  state: 'ready',
  files: 12,
  added: 12,
  works: 10,
  recent: 0,
  unknown: 0,
  links: 0,
  hidden_folders: 0,
  unreadable_folders: 0,
  checked_at: 1_798_380_000,
  ...over,
})
const file = (n: number, over: Partial<CensusFile> = {}): CensusFile => ({
  key: `m1-${String(n)}`,
  mount: 'm1',
  folder: 'Ada Example',
  name: `Book ${String(n)}.epub`,
  size: 9,
  reason: 'not_added',
  item_title: null,
  ...over,
})
const view = (mounts: Mount[], files: CensusFile[] = []): FileCensusView => ({
  schema_version: 'review-file-census-v1',
  page: 1,
  total: files.length,
  listed: files.length,
  mounts,
  files,
})

const show = (read: ReviewHttp['getFileCensus']) => {
  const getFileCensus = vi.fn<ReviewHttp['getFileCensus']>(read)
  // A router with only the two routes the section needs.
  const root = createRootRoute({ component: () => <Outlet /> })
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({
        getParentRoute: () => root,
        path: '/library',
        component: () => <FilesOnDisk http={{ getFileCensus }} />,
      }),
      createRoute({ getParentRoute: () => root, path: '/settings' }),
    ]),
    history: createMemoryHistory({ initialEntries: ['/library'] }),
  })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { getFileCensus, queryClient }
}
const section = () => screen.findByRole('region', { name: 'Files on disk' })
const figures = (of: HTMLElement) =>
  [...of.querySelectorAll('dl')].map((list) => [...list.children].map((part) => part.textContent))

describe('Files on disk (#1344)', () => {
  it('shows the captured figures, and each file to check with what to do', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(capture.body))
    const client = new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      fetch,
    })
    const answer = await client.getFileCensus(3)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual(['/api/v1/library/file-census?page=3'])

    show(async () => answer)
    const region = await section()
    await within(region).findByText('Files to check')
    expect(figures(region)).toEqual([
      [
        'Book files found',
        '42',
        'Added by Audiobookshelf',
        '38',
        'Works in Mechanical Librarian',
        '20',
      ],
    ])
    expect(within(region).getByText('2 links were not followed.')).toBeInTheDocument()
    expect(within(region).getByText('1 folder is hidden by an .ignore file.')).toBeInTheDocument()
    expect(within(region).queryByText(/could not be/u)).toBeNull()

    const list = within(region).getByRole('region', { name: 'Files to check' })
    expect(within(list).getByText('12 files')).toBeInTheDocument()
    // One heading for the four extra files of one folder.
    expect(
      within(list)
        .getAllByRole('heading', { level: 4 })
        .map((heading) => heading.textContent),
    ).toEqual([
      'Author B',
      'Author B/Title B',
      'Author C/Sub1',
      'Author C/Sub2',
      'Bad/N�',
      'Flat Folder',
      'Kfx/K',
      'New Author',
      'Unsupported/Fb2',
    ])
    const row = (name: string) => within(list).getByText(name).closest('li')?.textContent
    expect(row('Flat 4.epub')).toBe(
      'Flat 4.epubExtra book in one folderAudiobookshelf holds this file under “Flat 0”. Give it its own folder, then rescan the library in Audiobookshelf.',
    )
    expect(row('New Book.epub')).toContain('Not added')
    expect(row('K.kfx')).toContain('Format not read')
    expect(row('B�.epub')).toContain('File name unreadable')
    expect(within(list).getByText('New Book.epub').tagName).toBe('BDI')
    expect(within(region).queryByText('Every book file found is in Audiobookshelf.')).toBeNull()
  })

  it.each<[Mount['state'], string]>([
    ['waiting', 'Files are counted once this library has been scanned.'],
    ['counting', 'Counting files…'],
    ['unavailable', 'can’t open this library’s folder'],
    ['folder_mismatch', 'are not the same folder'],
    ['no_mount', 'this library has no media mount'],
  ])('says why a mount in state %s has no figures', async (state, reason) => {
    show(async () => view([mount({ state, files: null, added: null, checked_at: null })]))
    const region = await section()
    await waitFor(() => expect(region).toHaveTextContent(reason))
    expect(figures(region)).toEqual([])
    expect(region).not.toHaveTextContent('Checked')
    expect(region).not.toHaveTextContent('Every book file')
    const settings = within(region).queryByRole('link', { name: 'Settings → Libraries' })
    if (state === 'waiting' || state === 'counting') expect(settings).toBeNull()
    else expect(settings).toHaveAttribute('href', '/settings?group=libraries')
  })

  it('reads a partial count as at least that many', async () => {
    show(async () => view([mount({ state: 'partial', files: 250_000, added: 1 })]))
    const region = await section()
    await waitFor(() => expect(region).toHaveTextContent('Some files were not counted'))
    expect(figures(region)[0]).toEqual([
      'Book files found',
      'At least 250,000',
      'Added by Audiobookshelf',
      'At least 1',
      'Works in Mechanical Librarian',
      '10',
    ])
  })

  it('says every file is in Audiobookshelf only where files were found and all were checked', async () => {
    const every = 'Every book file found is in Audiobookshelf.'
    const { queryClient, getFileCensus } = show(async () => view([mount()]))
    expect(await screen.findByText(every)).toBeInTheDocument()
    for (const over of [{ files: 0, added: 0 }, { recent: 1 }, { unknown: 1 }]) {
      getFileCensus.mockResolvedValue(view([mount(over)]))
      await queryClient.invalidateQueries({ queryKey: ['file-census'] })
      await waitFor(() => expect(screen.queryByText(every)).toBeNull())
      getFileCensus.mockResolvedValue(view([mount()]))
      await queryClient.invalidateQueries({ queryKey: ['file-census'] })
      expect(await screen.findByText(every)).toBeInTheDocument()
    }
  })

  it('names the library of a folder where there are two mounts, and the mount’s own folder', async () => {
    show(async () =>
      view(
        [
          mount(),
          mount({ key: 'm2', libraries: ['Audio', 'Spoken'], service_path: '/audio', recent: 1 }),
        ],
        [file(1, { folder: '' }), file(2, { key: 'm2-1', mount: 'm2', folder: '' })],
      ),
    )
    const list = await screen.findByRole('region', { name: 'Files to check' })
    expect(
      within(list)
        .getAllByRole('heading', { level: 4 })
        .map((heading) => [heading.textContent, heading.nextElementSibling?.textContent]),
    ).toEqual([
      ['Library folder', 'Ebooks'],
      ['Library folder', 'Audio, Spoken'],
    ])
    expect(
      screen.getByText('1 file changed recently and will be checked after a later scan.'),
    ).toBeInTheDocument()
  })

  it('turns pages, keeps the shown one meanwhile, and leaves a page that is gone', async () => {
    const user = userEvent.setup()
    let listed = 150
    const { getFileCensus, queryClient } = show(async (page) => ({
      ...view(
        [mount()],
        Array.from({ length: Math.max(0, Math.min(100, listed - (page - 1) * 100)) }, (_, i) =>
          file((page - 1) * 100 + i + 1),
        ),
      ),
      page,
      total: listed + 7,
      listed,
    }))
    const list = await screen.findByRole('region', { name: 'Files to check' })
    expect(within(list).getByText('157 files')).toBeInTheDocument()
    expect(within(list).getByText('The first 150 files are listed.')).toBeInTheDocument()
    expect(within(list).queryByRole('button', { name: /Previous/u })).toBeNull()

    await user.click(within(list).getByRole('button', { name: /Next/u }))
    expect(await screen.findByText('Book 150.epub')).toBeInTheDocument()
    expect(getFileCensus.mock.lastCall?.[0]).toBe(2)
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Files to check' })).toHaveFocus(),
    )
    expect(screen.queryByRole('button', { name: /Next/u })).toBeNull()

    listed = 20
    await queryClient.invalidateQueries({ queryKey: ['file-census'] })
    expect(await screen.findByText('Book 1.epub')).toBeInTheDocument()
    expect(getFileCensus.mock.lastCall?.[0]).toBe(1)
  })

  it('says a failed read, and reads again on Reload', async () => {
    const user = userEvent.setup()
    const { getFileCensus } = show(async () => {
      throw new ApiError(503, 'unavailable')
    })
    const alert = await screen.findByRole('alert')
    getFileCensus.mockResolvedValue(view([mount()]))
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    expect(await screen.findByText('Book files found')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
