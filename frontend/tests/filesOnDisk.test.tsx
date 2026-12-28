import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useRef } from 'react'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, ReviewApiClient } from '../src/api/http'
import type { FileCensusView, ReviewHttp } from '../src/api/http'
import { FilesOnDisk, FilesToCheckLink } from '../src/components/FilesOnDisk'
import { useFileCensus } from '../src/fileCensus'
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

function Section({ http }: { http: Pick<ReviewHttp, 'getFileCensus'> }) {
  const census = useFileCensus(http)
  const heading = useRef<HTMLHeadingElement>(null)
  return (
    <>
      <FilesToCheckLink census={census} heading={heading} />
      <FilesOnDisk census={census} heading={heading} />
    </>
  )
}
const show = (read: ReviewHttp['getFileCensus']) => {
  const getFileCensus = vi.fn<ReviewHttp['getFileCensus']>(read)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <Section http={{ getFileCensus }} />
    </QueryClientProvider>,
  )
  return { getFileCensus, queryClient }
}
const section = () => screen.findByRole('region', { name: 'Files in the library folder' })
const figures = (of: HTMLElement) =>
  [...of.querySelectorAll('dl')].map((list) =>
    [...list.querySelectorAll('dt, dd')].map((part) => part.textContent),
  )
const filesToCheck = () => screen.findByRole('region', { name: /files? to check$/u })

describe('Files in the library folder (#1344)', () => {
  it('shows the captured figures, and each file to check with what to do', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(capture.body))
    const client = new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      fetch,
    })
    const answer = await client.getFileCensus(3)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual(['/api/v1/library/file-census?page=3'])

    show(async () => answer)
    const list = await filesToCheck()
    const region = await section()
    expect(figures(region)).toEqual([
      ['Book files', '42', 'In Audiobookshelf', '38', 'Works', '20'],
    ])
    expect(within(region).getByText(/^Counted /u)).toBeInTheDocument()
    expect(
      within(region).getByText('2 links were not followed, so what they point to is not counted.'),
    ).toBeInTheDocument()
    expect(
      within(region).getByText(
        'Audiobookshelf skips 1 folder that holds a file named .ignore. Its files are not counted.',
      ),
    ).toBeInTheDocument()
    expect(region).not.toHaveTextContent('could not')

    // One library folder needs no caption.
    expect(
      within(region)
        .getAllByRole('heading', { level: 3 })
        .map((heading) => heading.textContent),
    ).toEqual(['12 files to check'])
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
      'Bad/N\ufffd',
      'Flat Folder',
      'Kfx/K',
      'New Author',
      'Unsupported/Fb2',
    ])
    const folder = (name: string) =>
      within(list).getByRole('heading', { name }).nextElementSibling?.textContent
    const separate =
      'Give each book there a folder of its own and leave no book file beside those folders, then rescan the library in Audiobookshelf.'
    expect(folder('Flat Folder')).toBe(
      `Extra file in a workAudiobookshelf holds these files inside “Flat 0”. ${separate}` +
        ['1', '2', '3', '4'].map((n) => `Flat ${n}.epub Under 0.1 MB`).join(''),
    )
    expect(folder('Author C/Sub1')).toContain('holds this file inside “')
    expect(folder('New Author')).toBe(
      'Not added to AudiobookshelfRescan the library in Audiobookshelf.New Book.epub Under 0.1 MB',
    )
    expect(folder('Kfx/K')).toContain('Format Audiobookshelf does not read')
    expect(folder('Bad/N\ufffd')).toContain('Name Audiobookshelf can’t read')
    expect(within(list).getByText('New Book.epub').tagName).toBe('BDI')
    expect(region).not.toHaveTextContent('No file to check.')
  })

  it('says each reason once for the files of a folder it applies to', async () => {
    const megabyte = 1_048_576
    show(async () =>
      view(
        [mount()],
        [
          file(1, { size: 3.25 * megabyte }),
          file(2, { reason: 'format_not_read', size: null }),
          file(3, { size: 1_234 * megabyte }),
          file(4, { folder: 'Ada Example/Sub' }),
          file(5, { reason: 'several_in_item', item_title: 'One' }),
          file(6, { reason: 'several_in_item', item_title: 'Two' }),
          file(7, { reason: 'several_in_item' }),
          file(8),
        ],
      ),
    )
    const list = await filesToCheck()
    const [folder] = within(list).getAllByRole('heading', { level: 4 })
    const groups = [...(folder?.nextElementSibling?.children ?? [])].map((group) => [
      group.querySelector('strong')?.textContent,
      group.querySelector('p')?.textContent.split('. ')[0],
      [...group.querySelectorAll('li')].map((row) => row.textContent.trim()),
    ])
    expect(groups).toEqual([
      [
        'Not added to Audiobookshelf',
        'Rescan the library in Audiobookshelf.',
        ['Book 1.epub 3.3 MB', 'Book 3.epub 1,234 MB', 'Book 8.epub Under 0.1 MB'],
      ],
      [
        'Format Audiobookshelf does not read',
        'Replace the file with an EPUB, AZW3 or MOBI ebook, or with M4B, M4A or MP3 audio.',
        ['Book 2.epub'],
      ],
      [
        'Extra file in a work',
        'Audiobookshelf holds this file inside “One”',
        ['Book 5.epub Under 0.1 MB'],
      ],
      [
        'Extra file in a work',
        'Audiobookshelf holds this file inside “Two”',
        ['Book 6.epub Under 0.1 MB'],
      ],
      [
        'Extra file in a work',
        'Audiobookshelf holds this file inside another work',
        ['Book 7.epub Under 0.1 MB'],
      ],
    ])
    expect(within(list).getAllByRole('heading', { level: 4 })).toHaveLength(2)
  })

  it.each<[Mount['state'], string]>([
    ['waiting', 'Files are counted once this library has been scanned.'],
    ['counting', 'Counting files…'],
    [
      'unavailable',
      'Mechanical Librarian can’t read this library’s folder, or finds no book file in it.',
    ],
    ['folder_mismatch', 'is not the library’s folder in Audiobookshelf'],
    ['no_mount', 'Mechanical Librarian is given no folder for this library'],
  ])('says why a library folder in state %s has no figures', async (state, reason) => {
    // The page states a time for a count that could not be compared too.
    show(async () => view([mount({ state, files: null, added: null })]))
    const region = await section()
    await waitFor(() => expect(region).toHaveTextContent(reason))
    expect(figures(region)).toEqual([])
    expect(region).not.toHaveTextContent('Counted ')
    expect(region).not.toHaveTextContent('No file to check')
  })

  it('reads a partial count as at least that many', async () => {
    show(async () => view([mount({ state: 'partial', files: 250_000, added: 1 })]))
    const region = await section()
    await waitFor(() => expect(region).toHaveTextContent('The count stopped before'))
    expect(figures(region)[0]).toEqual([
      'Book files',
      'At least 250,000',
      'In Audiobookshelf',
      'At least 1',
      'Works',
      '10',
    ])
    expect(region).not.toHaveTextContent('No file to check')
  })

  it('counts what it leaves out in words, and lists nothing where nothing is left', async () => {
    show(async () =>
      view([
        mount({
          recent: 1,
          unknown: 2_000,
          links: 1,
          hidden_folders: 2,
          unreadable_folders: 1,
        }),
      ]),
    )
    const region = await section()
    await within(region).findByText('No file to check.')
    for (const note of [
      'Mechanical Librarian first saw 1 file less than an hour before it last read Audiobookshelf. It compares the file after a later scan.',
      '2,000 files were not compared: Audiobookshelf’s lists for their folders could not be read, or the folders belong to a library that is not set up here.',
      '1 link was not followed, so what it points to is not counted.',
      'Audiobookshelf skips 2 folders that hold a file named .ignore. Their files are not counted.',
      'Mechanical Librarian could not open 1 folder, so its files are not counted.',
    ])
      expect(within(region).getByText(note)).toBeInTheDocument()
  })

  it.each<[CensusFile['reason'], string, string]>([
    ['not_added', 'Rescan the library in Audiobookshelf.', 'Rescan the library in Audiobookshelf.'],
    [
      'format_not_read',
      'Replace the file with an EPUB, AZW3 or MOBI ebook, or with M4B, M4A or MP3 audio.',
      'Replace the files with EPUB, AZW3 or MOBI ebooks, or with M4B, M4A or MP3 audio.',
    ],
    [
      'audiobooks_only',
      'Move the ebook to another library, or turn that setting off in Audiobookshelf.',
      'Move the ebooks to another library, or turn that setting off in Audiobookshelf.',
    ],
    [
      'name_unreadable',
      'Rename the file or the folder that holds the character shown as \ufffd, then rescan the library in Audiobookshelf.',
      'Rename the files or the folder that hold the character shown as \ufffd, then rescan the library in Audiobookshelf.',
    ],
  ])('says what to do about one file and about several for %s', async (reason, one, several) => {
    show(async () =>
      view(
        [mount()],
        [
          file(1, { reason, folder: 'One' }),
          file(2, { reason, folder: 'Two' }),
          file(3, { reason, folder: 'Two' }),
        ],
      ),
    )
    const list = await filesToCheck()
    expect(
      within(list)
        .getAllByRole('heading', { level: 4 })
        .map((heading) => heading.nextElementSibling?.querySelector('p')?.textContent),
    ).toEqual([one, several])
  })

  it('lets a folder path break after each slash only', async () => {
    show(async () => view([mount()], [file(1, { folder: 'Ada Example/Series/One' })]))
    const heading = within(await filesToCheck()).getByRole('heading', { level: 4 })
    expect(heading.innerHTML).toBe('<bdi>Ada Example/<wbr>Series/<wbr>One</bdi>')
  })

  it('names the libraries of each folder where there are two, and the library folder itself', async () => {
    show(async () =>
      view(
        [mount(), mount({ key: 'm2', libraries: ['Audio', 'Spoken'], service_path: '/audio' })],
        [file(1, { folder: '' }), file(2, { key: 'm2-1', mount: 'm2', folder: '' })],
      ),
    )
    const list = await filesToCheck()
    expect(
      within(list)
        .getAllByRole('heading', { level: 4 })
        .map((heading) => [heading.textContent, heading.nextElementSibling?.textContent]),
    ).toEqual([
      ['Library folder', 'Ebooks'],
      ['Library folder', 'Audio and Spoken'],
    ])
    expect(
      screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent),
    ).toEqual(['Ebooks', 'Audio and Spoken', '2 files to check'])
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
    const list = await filesToCheck()
    expect(within(list).getByText('157 files to check')).toBeInTheDocument()
    expect(within(list).getByText('The first 150 are listed.')).toBeInTheDocument()
    expect(within(list).queryByRole('button', { name: /Previous/u })).toBeNull()

    await user.click(within(list).getByRole('button', { name: /Next/u }))
    expect(await screen.findByText('Book 150.epub')).toBeInTheDocument()
    expect(getFileCensus.mock.lastCall?.[0]).toBe(2)
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: '157 files to check' })).toHaveFocus(),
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
    expect(await screen.findByText('Book files')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
