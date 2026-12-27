import { Link, useNavigate } from '@tanstack/react-router'
import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'

import type {
  LibrarySearch,
  NameFold,
  NameGroup,
  NameRole,
  NameVariantsLibrary,
  NameWork,
} from '../api/http'
import { Dropdown } from '../components/Dropdown'
import { Isolates } from '../components/Isolates'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListPager } from '../components/ListControls'
import { SegmentedControl } from '../components/SegmentedControl'
import { bookSearch } from '../coverDecision'
import { isolated } from '../labels'
import { boundedSearchName, workCount } from '../libraryWork'
import { queryWorkClass, useRequiredQuery as useQuery, useRetainedQuery } from '../queryWork'
import { routeFailureCopy } from '../routeFailure'
import { libraryRoute, usePreparation, useReviewContext } from '../router'

// Library's Names view (#1522): within one library, the authors and,
// separately, the narrators stored under more than one form of a name. Read
// only: nothing is merged, proposed or preferred. A form travels in the address
// and in requests only as the token the server issued for it, never as text.

const foldNames: Record<NameFold, string> = {
  composition: 'how accents are stored',
  case: 'capital letters',
  spacing: 'spacing',
  punctuation: 'quotation marks or dashes',
  name_order: 'name order',
}
const foldOrder = Object.keys(foldNames) as NameFold[]
const number = (n: number) => n.toLocaleString('en-US')
const groupCount = (n: number, role: string) =>
  `${number(n)} ${role} ${n === 1 ? 'group' : 'groups'}`
const roleLabel = { authors: 'author', narrators: 'narrator' } as const
const copy = {
  heading: 'Names',
  rule: 'Each group holds forms of a name that differ only in capital letters, spacing, quotation marks, dashes or "Family, Given" order. Initials, accents and other spellings stay apart.',
  library: 'Library',
  roles: 'Authors or narrators',
  summary: (library: NameVariantsLibrary) =>
    (['authors', 'narrators'] as const)
      .map((role) =>
        library[role].groups
          ? `${groupCount(library[role].groups, roleLabel[role])} in ${workCount(library[role].works)}`
          : `No ${roleLabel[role]} groups`,
      )
      .join(' · '),
  more: (n: number) => `${number(n)} more`,
  differ: (folds: readonly NameFold[]) =>
    `Differ in ${foldOrder
      .filter((fold) => folds.includes(fold))
      .map((fold) => foldNames[fold])
      .join(' · ')}`,
  same: 'Looks the same as another form',
  notListed: (n: number) =>
    n === 1 ? '1 more form is not listed' : `${number(n)} more forms are not listed`,
  worksUnder: (form: string) => `Works under ${isolated(form)}`,
  chooseGroup: 'Choose a group to see its forms.',
  chooseForm: 'Choose a form to see its works.',
  empty: 'No author or narrator appears under more than one form.',
  emptyRole: (role: NameRole) => `No ${roleLabel[role]} appears under more than one form.`,
  loading: 'Loading names…',
  gone: 'No work holds this form any more.',
  back: 'All names',
  list: (role: NameRole) =>
    `${role === 'authors' ? 'Authors' : 'Narrators'} under more than one form`,
  group: 'Forms in this group',
}

const phoneQuery = '(max-width: 760px)'
const subscribePhone = (change: () => void) => {
  if (typeof window.matchMedia !== 'function') return () => undefined
  const media = window.matchMedia(phoneQuery)
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}
const isPhone = () =>
  typeof window.matchMedia === 'function' && window.matchMedia(phoneQuery).matches

/** A work opens its review case when it has one, else its Library row (S9). */
const workSearch = (work: NameWork): LibrarySearch =>
  work.review_case_id
    ? bookSearch(work.review_case_id)
    : { lens: 'all', q: boundedSearchName(work.title), work: work.work_id }

function Failure({ error, retry }: { error: unknown; retry: () => void }) {
  return (
    <div className="covers-failure" role="alert">
      <p>{routeFailureCopy(error).message}</p>
      <button type="button" onClick={retry}>
        Reload
      </button>
    </div>
  )
}

// One group's row: its first two forms, each its own element because a form
// can hold a comma, how many more it has, and the works it touches.
function GroupRow({ group }: { group: NameGroup }) {
  const more = group.forms.length - 2 + group.more_forms
  return (
    <>
      <span className="names-row-forms">
        {group.forms.slice(0, 2).map((form) => (
          <span key={form.token} className="names-row-form">
            <bdi>{form.form}</bdi>
          </span>
        ))}{' '}
        {more > 0 ? <span className="names-row-more">{copy.more(more)}</span> : null}
      </span>{' '}
      <span className="names-row-works">{workCount(group.works)}</span>
    </>
  )
}

/** The works holding the chosen form, 20 to a page, each opening in Library. */
function FormWorks(props: {
  at: { connection: string; library: string; role: NameRole }
  form: { token: string; form: string }
}) {
  const { http } = useReviewContext()
  const headingId = useId()
  // The page of this form's works; a new form starts at its first page.
  const [paged, setPaged] = useState<{ token: string; cursor: string; page: number }>()
  const at = paged?.token === props.form.token ? paged : undefined
  const read = useQuery({
    queryKey: [
      'name-variants',
      'works',
      props.at.connection,
      props.at.library,
      props.at.role,
      props.form.token,
      at?.cursor ?? '',
    ] as const,
    queryFn: (context) =>
      http.getNameWorks(
        { ...props.at, form: props.form.token, cursor: at?.cursor },
        context.signal,
        queryWorkClass(context),
      ),
    retry: false,
  })
  const page = at?.page ?? 1
  // A page move puts focus on the new page's first work once that page is on
  // screen, as Covers' pager does; the button that moved may be gone (#2194).
  const section = useRef<HTMLElement>(null)
  const turning = useRef<string | null>(null)
  const turn = (cursor: string, to: number) => {
    turning.current = to > 1 ? cursor : ''
    setPaged(to > 1 ? { token: props.form.token, cursor, page: to } : undefined)
  }
  const previousCursor = read.data?.previous_cursor
  const nextCursor = read.data?.next_cursor
  const shownCursor = at?.cursor ?? ''
  useEffect(() => {
    const wanted = turning.current
    if (wanted === null) return
    if (read.isError) {
      turning.current = null
      return
    }
    if (wanted !== shownCursor || !read.isSuccess) return
    turning.current = null
    section.current?.querySelector<HTMLElement>('.names-work-list a')?.focus()
  }, [shownCursor, read.isSuccess, read.isError])
  // Under an author form every work holds that form, so a work's line names
  // only its other authors; under a narrator form it names them all.
  const authorsOf = (work: NameWork) =>
    props.at.role === 'authors'
      ? work.authors.filter((author) => author !== props.form.form)
      : work.authors
  return (
    <section ref={section} className="names-works" aria-labelledby={headingId}>
      <h2 id={headingId}>
        <Isolates text={copy.worksUnder(props.form.form)} />
      </h2>
      {read.isPending ? (
        <p role="status">{copy.loading}</p>
      ) : read.isError ? (
        <Failure error={read.error} retry={() => void read.refetch()} />
      ) : read.data.form === null ? (
        <p className="covers-empty">{copy.gone}</p>
      ) : (
        <>
          <ol className="names-work-list">
            {read.data.works.map((work) => {
              const authors = authorsOf(work)
              return (
                <li key={work.work_id}>
                  <Link to="/library" search={workSearch(work)}>
                    <bdi>{work.title}</bdi>
                  </Link>
                  {authors.length ? (
                    <ul className="names-work-authors">
                      {authors.map((author, i) => (
                        <li key={`${author}-${String(i)}`}>
                          <bdi>{author}</bdi>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              )
            })}
          </ol>
          {previousCursor || nextCursor ? (
            <ListPager
              page={page}
              previous={previousCursor ? { go: () => turn(previousCursor, page - 1) } : undefined}
              next={nextCursor ? { go: () => turn(nextCursor, page + 1) } : undefined}
            />
          ) : null}
        </>
      )}
    </section>
  )
}

function GroupDetail(props: {
  group: NameGroup
  at: { connection: string; library: string; role: NameRole }
  form: string | undefined
  onForm: (token: string) => void
  onBack: () => void
  detailId: string
  busy: boolean
}) {
  const { group, busy } = props
  const chosen = group.forms.find((form) => form.token === props.form)
  return (
    <section
      className="names-detail"
      aria-label={copy.group}
      aria-busy={busy || undefined}
      id={props.detailId}
      tabIndex={-1}
    >
      <button type="button" className="names-back" onClick={props.onBack}>
        {copy.back}
      </button>
      {group.folds.length ? <p className="names-differ">{copy.differ(group.folds)}</p> : null}
      <ul className="names-forms">
        {group.forms.map((form) => (
          <li key={form.token}>
            <button
              type="button"
              aria-current={form.token === chosen?.token ? 'true' : undefined}
              aria-disabled={busy || undefined}
              onClick={busy ? undefined : () => props.onForm(form.token)}
            >
              <span className="names-form-text">
                <bdi>{form.form}</bdi>
              </span>{' '}
              <span className="names-form-works">{workCount(form.works)}</span>
              {form.composition_only ? (
                <>
                  {' '}
                  <span className="names-form-same">{copy.same}</span>
                </>
              ) : null}
            </button>
          </li>
        ))}
      </ul>
      {group.more_forms ? (
        <p className="names-more-forms">{copy.notListed(group.more_forms)}</p>
      ) : null}
      {chosen ? (
        <FormWorks key={chosen.token} at={props.at} form={chosen} />
      ) : (
        <p className="names-choose">{copy.chooseForm}</p>
      )}
    </section>
  )
}

export default function NamesView() {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const { http } = useReviewContext()
  const noLibraryConnected = usePreparation().data?.libraries.length === 0
  const phone = useSyncExternalStore(subscribePhone, isPhone, () => false)
  const id = useId()
  const summary = useQuery({
    queryKey: ['name-variants', 'summary'] as const,
    queryFn: (context) => http.getNameVariants(context.signal, queryWorkClass(context)),
    retry: false,
  })
  const libraries = summary.data?.libraries ?? []
  const chosen = libraries.find((item) => item.library === search.library) ?? libraries[0]
  const role: NameRole = search.role ?? 'authors'
  const empty = chosen !== undefined && !chosen.authors.groups && !chosen.narrators.groups
  const at = chosen && { connection: chosen.connection, library: chosen.library, role }
  // The page on screen stays while the next one reads; another library or
  // role is a new list and shows its loading line.
  const groups = useRetainedQuery({
    queryKey: [
      'name-variants',
      'groups',
      at?.connection ?? '',
      at?.library ?? '',
      role,
      search.cursor ?? '',
    ] as const,
    queryFn: (context) =>
      http.getNameGroups(
        {
          connection: at?.connection ?? '',
          library: at?.library ?? '',
          role,
          cursor: search.cursor,
        },
        context.signal,
        queryWorkClass(context),
      ),
    enabled: at !== undefined && !empty,
    retry: false,
  })
  const listed =
    groups.data && groups.data.library === at?.library && groups.data.role === role
      ? groups.data
      : undefined
  const open = listed?.groups.find((group) => group.token === search.group)

  // Opening a group moves focus to it; leaving it, by "All names" or Back,
  // returns focus to its row in the list.
  const side = useRef<HTMLElement>(null)
  const rows = useRef(new Map<string, HTMLButtonElement>())
  const shown = useRef(search.group)
  useEffect(() => {
    const before = shown.current
    shown.current = search.group
    if (before === search.group) return
    if (search.group !== undefined) document.getElementById(`${id}-detail`)?.focus()
    else if (before !== undefined) rows.current.get(before)?.focus()
  }, [id, search.group])

  // Every move names the library, when the owner has several, and the role; the
  // rest is what the move keeps.
  const go = (
    next: { library?: string; role?: NameRole } & Pick<
      LibrarySearch,
      'group' | 'form' | 'cursor' | 'page'
    >,
    replace = false,
  ) => {
    const { library = chosen?.library, role: toRole = role, ...rest } = next
    return navigate({
      search: {
        lens: search.lens,
        view: 'names',
        ...(libraries.length > 1 && library ? { library } : {}),
        ...(toRole === 'narrators' ? { role: toRole } : {}),
        ...rest,
      },
      replace,
      resetScroll: false,
    })
  }
  const paging = (group?: string) => ({
    ...(search.cursor ? { cursor: search.cursor } : {}),
    ...(search.cursor && search.page ? { page: search.page } : {}),
    ...(group ? { group } : {}),
  })
  // A page move starts the list at its top with focus on its first group once
  // the new page is on screen, as Covers' pager does; the button that moved may
  // be gone (#2194). Another library or role, or a failed read, cancels it.
  const turning = useRef<{ library: string; role: NameRole; cursor: string } | null>(null)
  const turn = (cursor: string, to: number) => {
    turning.current = { library: at?.library ?? '', role, cursor: to > 1 ? cursor : '' }
    void go(to > 1 ? { cursor, page: to } : {})
      // A move the router gives up leaves the page, and focus, where they were.
      .catch(() => {
        turning.current = null
      })
  }
  const shownLibrary = at?.library ?? ''
  const shownCursor = search.cursor ?? ''
  // The last page's groups, on screen while another reads: they keep focus, and
  // nothing acts on them (#2808).
  const retained = groups.isPlaceholderData
  const pageShown = listed !== undefined && !retained
  useEffect(() => {
    const wanted = turning.current
    if (!wanted) return
    if (wanted.library !== shownLibrary || wanted.role !== role || groups.isError) {
      turning.current = null
      return
    }
    if (wanted.cursor !== shownCursor || !pageShown) return
    turning.current = null
    if (side.current) side.current.scrollTop = 0
    side.current?.querySelector<HTMLButtonElement>('.names-list button')?.focus()
  }, [shownLibrary, role, shownCursor, pageShown, groups.isError])

  const heading = (
    <header className="library-header">
      <div className="library-title">
        <h1 data-route-focus tabIndex={-1}>
          Library
        </h1>
        <LibraryViewSwitch view="names" />
      </div>
    </header>
  )
  if (noLibraryConnected || (summary.isSuccess && !libraries.length))
    return (
      <div className="library-page variant-m-workspace names-page">
        {heading}
        <p className="covers-empty">
          No works yet. Add a library in{' '}
          <Link to="/settings" search={{ group: 'libraries' }}>
            Settings
          </Link>
          .
        </p>
      </div>
    )
  if (summary.isPending || !chosen || !at)
    return (
      <div className="library-page variant-m-workspace names-page">
        {heading}
        {summary.isError ? (
          <Failure error={summary.error} retry={() => void summary.refetch()} />
        ) : (
          <p role="status">{copy.loading}</p>
        )}
      </div>
    )
  const page = search.page ?? 1
  const previousCursor = listed?.previous_cursor
  const nextCursor = listed?.next_cursor
  return (
    <div className="library-page variant-m-workspace names-page">
      {heading}
      <div
        className={`library-workspace names-compare${open ? ' has-selection' : ''}${empty ? ' names-compare-empty' : ''}`}
      >
        <section ref={side} className="library-works names-side" aria-labelledby={`${id}-title`}>
          <div className="library-works-heading">
            <h2 id={`${id}-title`}>{copy.heading}</h2>
            {empty ? null : <span>{copy.summary(chosen)}</span>}
          </div>
          <p className="names-rule">{copy.rule}</p>
          {libraries.length > 1 ? (
            <div className="names-library">
              <span aria-hidden="true">{copy.library}</span>
              <Dropdown
                ariaLabel={copy.library}
                compact
                value={chosen.library}
                options={libraries.map((item) => ({ value: item.library, label: item.label }))}
                onChange={(next) => void go({ library: next })}
              />
            </div>
          ) : null}
          {empty ? (
            <p className="covers-empty">{copy.empty}</p>
          ) : (
            <>
              <div className="names-role">
                <SegmentedControl
                  label={copy.roles}
                  value={role}
                  options={[
                    { value: 'authors', label: 'Authors' },
                    { value: 'narrators', label: 'Narrators' },
                  ]}
                  onChange={(next) => void go({ role: next })}
                />
              </div>
              {listed === undefined ? (
                groups.isError ? (
                  <Failure error={groups.error} retry={() => void groups.refetch()} />
                ) : (
                  <p role="status">{copy.loading}</p>
                )
              ) : listed.groups.length ? (
                <>
                  <ol
                    className="names-list"
                    aria-label={copy.list(role)}
                    aria-busy={retained || undefined}
                  >
                    {listed.groups.map((group) => (
                      <li
                        key={group.token}
                        className={group.token === open?.token ? 'is-current' : undefined}
                      >
                        <button
                          type="button"
                          ref={(node) => {
                            if (node) rows.current.set(group.token, node)
                            else rows.current.delete(group.token)
                          }}
                          aria-current={group.token === open?.token ? 'true' : undefined}
                          aria-disabled={retained || undefined}
                          onClick={
                            retained ? undefined : () => void go(paging(group.token), !isPhone())
                          }
                        >
                          <GroupRow group={group} />
                        </button>
                      </li>
                    ))}
                  </ol>
                  {previousCursor || nextCursor ? (
                    <ListPager
                      page={page}
                      previous={
                        previousCursor ? { go: () => turn(previousCursor, page - 1) } : undefined
                      }
                      next={nextCursor ? { go: () => turn(nextCursor, page + 1) } : undefined}
                      busy={retained}
                    />
                  ) : null}
                </>
              ) : (
                <p className="covers-empty">{copy.emptyRole(role)}</p>
              )}
            </>
          )}
        </section>
        {empty ? null : (
          <div className="workspace-detail">
            {open ? (
              <GroupDetail
                key={open.token}
                group={open}
                at={at}
                form={search.form}
                onForm={(form) => void go({ ...paging(open.token), form }, true)}
                onBack={() => void go(paging())}
                detailId={`${id}-detail`}
                busy={retained}
              />
            ) : listed?.groups.length && !phone ? (
              <p className="names-choose">{copy.chooseGroup}</p>
            ) : null}
          </div>
        )}
      </div>
    </div>
  )
}
