import { useEffect, useId, useRef, useState } from 'react'

import type { FileCensusView, ReviewHttp } from '../api/http'
import { queryWorkClass, useRetainedQuery } from '../queryWork'
import { routeFailureCopy } from '../routeFailure'
import { ListPager } from './ListControls'
import { RecordedTime } from './RecordedTime'
import { SettingsPathText } from './SettingsPathText'

// The book files on each media mount beside those Audiobookshelf has added
// (#1344): the figures for each mount, then the files to check. Read only.

type Mount = FileCensusView['mounts'][number]
type CensusFile = FileCensusView['files'][number]

const number = (value: number) => value.toLocaleString('en-US')
const counted =
  (one: string, many: string) =>
  (count: number): string =>
    count === 1 ? one : `${number(count)} ${many}`

const copy = {
  heading: 'Files on disk',
  loading: 'Loading files on disk…',
  found: 'Book files found',
  added: 'Added by Audiobookshelf',
  works: 'Works in Mechanical Librarian',
  atLeast: (count: number) => `At least ${number(count)}`,
  checked: 'Checked',
  list: 'Files to check',
  files: counted('1 file', 'files'),
  limited: (count: number) => `The first ${number(count)} files are listed.`,
  root: 'Library folder',
  empty: 'Every book file found is in Audiobookshelf.',
  states: {
    waiting: 'Files are counted once this library has been scanned.',
    counting: 'Counting files…',
    ready: null,
    partial:
      'Some files were not counted, because the library folder is too large or a folder could not be opened.',
    unavailable:
      'Mechanical Librarian can’t open this library’s folder. Check its media mount in Settings → Libraries.',
    folder_mismatch:
      'The media mount and the library folder in Audiobookshelf are not the same folder. Check the mount in Settings → Libraries.',
    no_mount:
      'Files can’t be counted, because this library has no media mount. Add one in Settings → Libraries.',
  } satisfies Record<Mount['state'], string | null>,
  notes: [
    [
      'recent',
      counted(
        '1 file changed recently and will be checked after a later scan.',
        'files changed recently and will be checked after a later scan.',
      ),
    ],
    [
      'unknown',
      counted(
        '1 file could not be checked, because Audiobookshelf did not list the files of its work.',
        'files could not be checked, because Audiobookshelf did not list the files of their work.',
      ),
    ],
    ['links', counted('1 link was not followed.', 'links were not followed.')],
    [
      'hidden_folders',
      counted('1 folder is hidden by an .ignore file.', 'folders are hidden by an .ignore file.'),
    ],
    [
      'unreadable_folders',
      counted('1 folder could not be opened.', 'folders could not be opened.'),
    ],
  ] as const,
  reasons: {
    several_in_item: {
      label: 'Extra book in one folder',
      recovery: 'Give it its own folder, then rescan the library in Audiobookshelf.',
    },
    not_added: {
      label: 'Not added',
      recovery: 'Audiobookshelf has not added this file. Rescan the library in Audiobookshelf.',
    },
    format_not_read: {
      label: 'Format not read',
      recovery:
        'Audiobookshelf does not read this format. Replace the file with an EPUB, or with M4B, M4A or MP3 audio.',
    },
    audiobooks_only: {
      label: 'Ebook in an audiobook library',
      recovery:
        'This library is set to audiobooks only in Audiobookshelf. Move the ebook to another library, or change that setting.',
    },
    name_unreadable: {
      label: 'File name unreadable',
      recovery:
        'The file’s name holds characters Audiobookshelf can’t read. Rename it, then rescan the library in Audiobookshelf.',
    },
  } satisfies Record<CensusFile['reason'], { label: string; recovery: string }>,
}
// The server's page size.
const pageSize = 100

const libraryNames = (mount: Mount) => mount.libraries.join(', ')

function MountFigures({ mount }: { mount: Mount }) {
  const { files, added, checked_at: checkedAt } = mount
  const state = copy.states[mount.state]
  const seen = mount.state === 'partial' ? copy.atLeast : number
  return (
    <li>
      <h3>
        <bdi>{libraryNames(mount)}</bdi>
      </h3>
      {files === null || added === null ? null : (
        <dl>
          <dt>{copy.found}</dt>
          <dd>{seen(files)}</dd>
          <dt>{copy.added}</dt>
          <dd>{seen(added)}</dd>
          <dt>{copy.works}</dt>
          <dd>{number(mount.works)}</dd>
        </dl>
      )}
      {state ? (
        <p>
          <SettingsPathText text={state} />
        </p>
      ) : null}
      {copy.notes.map(([count, words]) =>
        mount[count] ? <p key={count}>{words(mount[count])}</p> : null,
      )}
      {checkedAt === null ? null : (
        <p>
          {copy.checked} <RecordedTime seconds={checkedAt} />
        </p>
      )}
    </li>
  )
}

function FileToCheck({ file }: { file: CensusFile }) {
  const { label, recovery } = copy.reasons[file.reason]
  return (
    <li>
      <strong>
        <bdi>{file.name}</bdi>
      </strong>
      <span>{label}</span>
      <p>
        {file.item_title === null ? null : (
          <>
            Audiobookshelf holds this file under “<bdi>{file.item_title}</bdi>”.{' '}
          </>
        )}
        {recovery}
      </p>
    </li>
  )
}

/** The page's files under their folders, in the server's order. */
const byFolder = (files: readonly CensusFile[]) => {
  const folders: { first: CensusFile; files: CensusFile[] }[] = []
  for (const file of files) {
    const last = folders.at(-1)
    if (last?.first.mount === file.mount && last.first.folder === file.folder) last.files.push(file)
    else folders.push({ first: file, files: [file] })
  }
  return folders
}

export function FilesOnDisk({ http }: { http: Pick<ReviewHttp, 'getFileCensus'> }) {
  const id = useId()
  const [page, setPage] = useState(1)
  const read = useRetainedQuery({
    queryKey: ['file-census', page] as const,
    queryFn: (context) => http.getFileCensus(page, context.signal, queryWorkClass(context)),
    retry: false,
  })
  const settled = !read.isPending && !read.isPlaceholderData
  // A page move puts focus on the list's heading once its files are on screen:
  // the button that moved is far from them, or gone.
  const list = useRef<HTMLHeadingElement>(null)
  const moving = useRef(false)
  useEffect(() => {
    if (!moving.current || !settled) return
    moving.current = false
    list.current?.focus()
  }, [page, settled])
  const turn = (to: number) => {
    moving.current = true
    setPage(to)
  }

  const shown = read.data
  const pages = shown ? Math.max(1, Math.ceil(shown.listed / pageSize)) : page
  // Files leave the list as they are put right, so this can be past its last page.
  if (settled && page > pages) setPage(pages)
  const mounts = new Map(shown?.mounts.map((mount) => [mount.key, mount]))
  const several = (shown?.mounts.filter((mount) => mount.service_path !== null).length ?? 0) > 1
  // Said only where files were found and none of them is left unchecked.
  const every =
    shown?.total === 0 &&
    shown.mounts.some((mount) => mount.files) &&
    shown.mounts.every((mount) => !mount.recent && !mount.unknown)
  return (
    <section className="files-on-disk" aria-labelledby={`${id}-title`}>
      <h2 id={`${id}-title`}>{copy.heading}</h2>
      {shown ? (
        <>
          <ul>
            {shown.mounts.map((mount) => (
              <MountFigures key={mount.key} mount={mount} />
            ))}
          </ul>
          {every ? <p>{copy.empty}</p> : null}
          {shown.total ? (
            <section aria-labelledby={`${id}-list`} aria-busy={read.isPlaceholderData || undefined}>
              <h3 id={`${id}-list`} ref={list} tabIndex={-1}>
                {copy.list}
              </h3>
              <p>{copy.files(shown.total)}</p>
              {shown.listed < shown.total ? <p>{copy.limited(shown.listed)}</p> : null}
              <ol>
                {byFolder(shown.files).map(({ first, files }) => {
                  const mount = mounts.get(first.mount)
                  return (
                    <li key={first.key}>
                      <h4>
                        <bdi>{first.folder || copy.root}</bdi>
                      </h4>
                      {several && mount ? (
                        <p>
                          <bdi>{libraryNames(mount)}</bdi>
                        </p>
                      ) : null}
                      <ul>
                        {files.map((file) => (
                          <FileToCheck key={file.key} file={file} />
                        ))}
                      </ul>
                    </li>
                  )
                })}
              </ol>
              {pages > 1 ? (
                <ListPager
                  page={shown.page}
                  previous={shown.page > 1 ? { go: () => turn(shown.page - 1) } : undefined}
                  next={shown.page < pages ? { go: () => turn(shown.page + 1) } : undefined}
                  busy={read.isPlaceholderData}
                />
              ) : null}
            </section>
          ) : null}
        </>
      ) : read.isError ? (
        <div className="covers-failure" role="alert">
          <p>{routeFailureCopy(read.error).message}</p>
          <button type="button" onClick={() => void read.refetch()}>
            Reload
          </button>
        </div>
      ) : (
        <p role="status">{copy.loading}</p>
      )}
    </section>
  )
}
