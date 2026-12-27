import { useEffect, useId, useRef, useState } from 'react'

import type { FileCensusView, ReviewHttp } from '../api/http'
import { listPhrase } from '../labels'
import { queryWorkClass, useRetainedQuery } from '../queryWork'
import { routeFailureCopy } from '../routeFailure'
import { ListPager } from './ListControls'
import { RecordedTime } from './RecordedTime'

// The book files on each media mount beside those Audiobookshelf has added
// (#1344): the figures for each mount, then the files to check. Read only.

type Mount = FileCensusView['mounts'][number]
type CensusFile = FileCensusView['files'][number]

const number = (value: number) => value.toLocaleString('en-US')
const counted =
  (one: string, many: string) =>
  (count: number): string =>
    count === 1 ? one : many.replace('{n}', number(count))

const separate =
  'Give each book there a folder of its own and leave no book file beside those folders, then rescan the library in Audiobookshelf.'

const copy = {
  heading: 'Files in the library folder',
  loading: 'Loading files in the library folder…',
  figures: { files: 'Book files', added: 'In Audiobookshelf', works: 'Works' },
  atLeast: (count: number) => `At least ${number(count)}`,
  counted: 'Counted',
  list: counted('1 file to check', '{n} files to check'),
  limited: (count: number) => `The first ${number(count)} are listed.`,
  root: 'Library folder',
  empty: 'No file to check.',
  size: (bytes: number) => {
    const size = bytes / 1_048_576
    return size < 0.1
      ? 'Under 0.1 MB'
      : `${size.toLocaleString('en-US', { maximumFractionDigits: 1 })} MB`
  },
  states: {
    waiting: 'Files are counted once this library has been scanned.',
    counting: 'Counting files…',
    ready: null,
    partial:
      'The count stopped before every folder was read. Files in the folders not read are not listed.',
    unavailable:
      'Mechanical Librarian can’t read this library’s folder, or finds no book file in it. Check the folder’s volume in compose.yaml.',
    folder_mismatch:
      'The folder Mechanical Librarian is given for this library is not the library’s folder in Audiobookshelf, so the files are not compared. Make the media folder in your deployment’s settings name the library’s folder in Audiobookshelf.',
    no_mount:
      'Mechanical Librarian is given no folder for this library, so its files are not counted. Add it as a media folder in your deployment’s settings, then start Mechanical Librarian again.',
  } satisfies Record<Mount['state'], string | null>,
  notes: [
    [
      'recent',
      counted(
        'Mechanical Librarian first saw 1 file less than an hour before it last read Audiobookshelf. It compares the file after a later scan.',
        'Mechanical Librarian first saw {n} files less than an hour before it last read Audiobookshelf. It compares them after a later scan.',
      ),
    ],
    [
      'unknown',
      counted(
        '1 file was not compared. Mechanical Librarian could not read which files Audiobookshelf lists there, or the folder belongs to an Audiobookshelf library that is not set up here.',
        '{n} files were not compared. Mechanical Librarian could not read which files Audiobookshelf lists there, or the folder belongs to an Audiobookshelf library that is not set up here.',
      ),
    ],
    [
      'links',
      counted(
        '1 link was not followed, so what it points to is not counted.',
        '{n} links were not followed, so what they point to is not counted.',
      ),
    ],
    [
      'hidden_folders',
      counted(
        'Audiobookshelf skips 1 folder that holds a file named .ignore. Its files are not counted.',
        'Audiobookshelf skips {n} folders that hold a file named .ignore. Their files are not counted.',
      ),
    ],
    [
      'unreadable_folders',
      counted(
        'Mechanical Librarian could not open 1 folder, so its files are not counted.',
        'Mechanical Librarian could not open {n} folders, so their files are not counted.',
      ),
    ],
  ] as const,
  // What each reason says of one file, and of several.
  reasons: {
    several_in_item: {
      label: 'Extra file in a work',
      line: [
        `Audiobookshelf holds this file inside another work. ${separate}`,
        `Audiobookshelf holds these files inside another work. ${separate}`,
      ],
    },
    not_added: {
      label: 'Not added',
      line: [
        'Audiobookshelf has not added this file. Rescan the library in Audiobookshelf.',
        'Audiobookshelf has not added these files. Rescan the library in Audiobookshelf.',
      ],
    },
    format_not_read: {
      label: 'Format Audiobookshelf does not read',
      line: [
        'Audiobookshelf does not read this format. Replace the file with an EPUB, AZW3 or MOBI ebook, or with M4B, M4A or MP3 audio.',
        'Audiobookshelf does not read the format of these files. Replace them with EPUB, AZW3 or MOBI ebooks, or with M4B, M4A or MP3 audio.',
      ],
    },
    audiobooks_only: {
      label: 'Ebook in an audiobooks-only library',
      line: [
        'Audiobookshelf adds no ebooks to a library set to audiobooks only. Move the ebook to another library, or turn that setting off in Audiobookshelf.',
        'Audiobookshelf adds no ebooks to a library set to audiobooks only. Move these ebooks to another library, or turn that setting off in Audiobookshelf.',
      ],
    },
    name_unreadable: {
      label: 'Name Audiobookshelf can’t read',
      line: [
        'Audiobookshelf can’t read a character in this file’s path. Rename the file or the folder, then rescan the library in Audiobookshelf.',
        'Audiobookshelf can’t read a character in the paths of these files. Rename the files or the folder, then rescan the library in Audiobookshelf.',
      ],
    },
  } satisfies Record<CensusFile['reason'], { label: string; line: [string, string] }>,
}
// The server's page size.
const pageSize = 100

const libraryNames = (mount: Mount) => listPhrase(mount.libraries)

function MountFigures({ mount, named }: { mount: Mount; named: boolean }) {
  const { files, added, checked_at: checkedAt } = mount
  const state = copy.states[mount.state]
  const seen = mount.state === 'partial' ? copy.atLeast : number
  return (
    <li>
      {named ? (
        <h3>
          <bdi>{libraryNames(mount)}</bdi>
        </h3>
      ) : null}
      {files === null || added === null ? null : (
        <>
          <dl>
            <div>
              <dt>{copy.figures.files}</dt>
              <dd>{seen(files)}</dd>
            </div>
            <div>
              <dt>{copy.figures.added}</dt>
              <dd>{seen(added)}</dd>
            </div>
            <div>
              <dt>{copy.figures.works}</dt>
              <dd>{number(mount.works)}</dd>
            </div>
          </dl>
          {checkedAt === null ? null : (
            <p>
              {copy.counted} <RecordedTime seconds={checkedAt} />
            </p>
          )}
        </>
      )}
      {state ? <p>{state}</p> : null}
      {copy.notes.map(([count, words]) =>
        mount[count] ? <p key={count}>{words(mount[count])}</p> : null,
      )}
    </li>
  )
}

/** The files of one folder that share a reason and, inside a work, its title. */
function FilesToCheck({ files }: { files: readonly [CensusFile, ...CensusFile[]] }) {
  const [{ reason, item_title: title }] = files
  const { label, line } = copy.reasons[reason]
  const several = files.length > 1
  return (
    <li>
      <strong>{label}</strong>
      <p>
        {title === null ? (
          line[several ? 1 : 0]
        ) : (
          <>
            Audiobookshelf holds {several ? 'these files' : 'this file'} inside “<bdi>{title}</bdi>
            ”. {separate}
          </>
        )}
      </p>
      <ul>
        {files.map((file) => (
          <li key={file.key}>
            <bdi>{file.name}</bdi> {file.size === null ? null : <span>{copy.size(file.size)}</span>}
          </li>
        ))}
      </ul>
    </li>
  )
}

type Group = [CensusFile, ...CensusFile[]]
/** `files` in groups of one `key`, each where its first file is. */
const grouped = (files: readonly CensusFile[], key: (file: CensusFile) => unknown[]) => {
  const groups = new Map<string, Group>()
  for (const file of files) {
    const name = JSON.stringify(key(file))
    const group = groups.get(name)
    if (group) group.push(file)
    else groups.set(name, [file])
  }
  return [...groups.values()]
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
  const several = mounts.size > 1
  // A count that stopped early can have missed one.
  const none =
    shown?.total === 0 &&
    shown.mounts.some((mount) => mount.state === 'ready') &&
    !shown.mounts.some((mount) => mount.state === 'partial')
  return (
    <section className="files-on-disk" aria-labelledby={`${id}-title`}>
      <h2 id={`${id}-title`}>{copy.heading}</h2>
      {shown ? (
        <>
          <ul>
            {shown.mounts.map((mount) => (
              <MountFigures key={mount.key} mount={mount} named={several} />
            ))}
          </ul>
          {none ? <p>{copy.empty}</p> : null}
          {shown.total ? (
            <section aria-labelledby={`${id}-list`} aria-busy={read.isPlaceholderData || undefined}>
              <h3 id={`${id}-list`} ref={list} tabIndex={-1}>
                {copy.list(shown.total)}
              </h3>
              {shown.listed < shown.total ? <p>{copy.limited(shown.listed)}</p> : null}
              <ol>
                {grouped(shown.files, (file) => [file.mount, file.folder]).map((files) => {
                  const [first] = files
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
                        {grouped(files, (file) => [file.reason, file.item_title]).map((group) => (
                          <FilesToCheck key={group[0].key} files={group} />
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
