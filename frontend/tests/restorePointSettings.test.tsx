import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AmbiguousMutationError,
  ApiError,
  BuildMismatchError,
  CsrfRenewedError,
  SessionExpiredError,
} from '../src/api/http'
import type { ReviewHttp } from '../src/api/http'
import { formatDate } from '../src/dates'
import { RestorePointSettings } from '../src/components/RestorePointSettings'
import type { RestorePointState } from '../src/components/RestorePointSettings'
import { createHttp } from './fixtures'

// Settings' restore point row (#2164): shown only while one is kept, with
// the day the server deletes it (#2187), one question before the delete, one
// request at a time, and a line for each outcome. An outcome the browser
// cannot know is settled by reading again.

const revision = 'a'.repeat(64)
// Each test runs on 1 March 2026 at noon UTC; only Date is faked. Days are
// at noon UTC, so each is the same in every time zone the tests run in.
const year = 2026
const now = Date.UTC(year, 2, 1, 12)
const thisYear = Date.UTC(year, 5, 15, 12) / 1000
const nextYear = Date.UTC(year + 1, 0, 12, 12) / 1000
const lastMonth = Date.UTC(year, 1, 1, 12) / 1000
// The words as shipped (option A, #2164; the day, #2187).
const restorePointCopy = {
  title: 'Restore point',
  // The day's spaces are no-break; Testing Library's text match reads them
  // as spaces, so only `noBreak` keeps them.
  description: (deletesAt: number, noBreak = false) => {
    const day = formatDate(deletesAt, new Date())
    return `A copy of the database from before an upgrade, kept until ${noBreak ? day.replaceAll(' ', '\u00a0') : day}.`
  },
  undated: 'A copy of the database from before an upgrade.',
  trigger: 'Delete restore point',
  question: 'Delete the restore point? It cannot be undone.',
  confirmGroup: 'Confirm delete restore point',
  confirm: 'Delete restore point',
  sending: 'Deleting…',
  keep: 'Keep restore point',
  done: 'The restore point was deleted.',
  changed: 'The restore point changed, so nothing was deleted. Press again to delete it.',
  unsafe:
    '/data/regeneration-backup is not a private folder Mechanical Librarian made, so nothing was deleted. Move it out of /data.',
  failed: 'The restore point was not deleted. Try again.',
  noAnswer: 'No answer came back. Try again.',
  staleLead: 'The restore point was not deleted.',
}

const Row = ({ http }: { http: ReviewHttp }) => {
  const state = useState<RestorePointState>({ kind: 'idle' })
  return <RestorePointSettings http={http} state={state} />
}

// `kept` is what each read answers, in order; the last answer repeats. A
// kept restore point is deleted on `deletesAt`.
const httpWith = (
  kept: (string | null)[],
  remove?: ReviewHttp['deleteRestorePoint'],
  deletesAt: number | null = thisYear,
) => {
  const http = createHttp()
  let read = 0
  http.getRestorePoint = vi.fn(async () => {
    const answer = kept[Math.min(read++, kept.length - 1)] ?? null
    return { revision: answer, deletes_at: answer === null ? null : deletesAt }
  })
  if (remove) http.deleteRestorePoint = vi.fn(remove)
  return http
}
const setup = (http: ReviewHttp) => {
  const user = userEvent.setup()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={client}>
      <Row http={http} />
    </QueryClientProvider>,
  )
  return { user, http, client, ...view }
}
const settled = async (client: QueryClient) => {
  await waitFor(() => expect(client.getQueryState(['restore-point'])?.status).not.toBe('pending'))
  await act(async () => new Promise((resolve) => setTimeout(resolve, 0)))
}
const trigger = () => screen.getByRole('button', { name: restorePointCopy.trigger })
const confirmArea = () => screen.getByRole('group', { name: restorePointCopy.confirmGroup })
const confirm = () => within(confirmArea()).getByRole('button', { name: restorePointCopy.confirm })
const refusing = (error: unknown) =>
  httpWith([revision], async () => {
    throw error
  })
const asked = async (http: ReviewHttp) => {
  const view = setup(http)
  await view.user.click(await screen.findByRole('button', { name: restorePointCopy.trigger }))
  return view
}

describe('Restore point', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'], now })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows nothing while none is kept', async () => {
    const { client, container } = setup(httpWith([null]))
    await settled(client)
    expect(container).toBeEmptyDOMElement()
  })

  it('shows nothing while the read loads', () => {
    const http = createHttp()
    http.getRestorePoint = vi.fn(() => new Promise<never>(() => undefined))
    const { container } = setup(http)
    expect(container).toBeEmptyDOMElement()
  })

  it('shows nothing when the read fails', async () => {
    const http = createHttp()
    http.getRestorePoint = vi.fn(async () => {
      throw new ApiError(503, 'unavailable')
    })
    const { client, container } = setup(http)
    await settled(client)
    expect(client.getQueryState(['restore-point'])?.status).toBe('error')
    expect(container).toBeEmptyDOMElement()
  })

  it('shows the row title, description and one danger button while one is kept', async () => {
    setup(httpWith([revision]))
    const button = await screen.findByRole('button', { name: restorePointCopy.trigger })
    expect(screen.getByText(restorePointCopy.title)).toBeVisible()
    const description = restorePointCopy.description(thisYear)
    expect(screen.getByText(description)).toBeVisible()
    expect(screen.getAllByRole('button')).toHaveLength(1)
    expect(button).toHaveClass('button-danger')
    expect(button).toHaveAccessibleDescription(restorePointCopy.description(thisYear, true))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it.each([
    ['this year', thisYear, false],
    ['next year', nextYear, true],
  ])('says the day it is deleted, %s', async (_name, deletesAt, withYear) => {
    setup(httpWith([revision], undefined, deletesAt))
    await screen.findByRole('button', { name: restorePointCopy.trigger })
    const description = screen.getByText(restorePointCopy.description(deletesAt))
    expect(description).toBeVisible()
    expect(description.textContent.includes(String(year + 1))).toBe(withYear)
    expect(description.textContent.includes(String(year))).toBe(false)
  })

  it('keeps the day on one line', async () => {
    setup(httpWith([revision], undefined, thisYear))
    await screen.findByRole('button', { name: restorePointCopy.trigger })
    const description = screen.getByText(restorePointCopy.description(thisYear))
    expect(formatDate(thisYear, new Date())).toContain(' ')
    expect(description.textContent).toBe(restorePointCopy.description(thisYear, true))
  })

  it.each([
    ['passed', lastMonth],
    ['come', now / 1000],
  ])('says no day once the day has %s', async (_name, deletesAt) => {
    setup(httpWith([revision], undefined, deletesAt))
    const button = await screen.findByRole('button', { name: restorePointCopy.trigger })
    expect(screen.getByText(restorePointCopy.undated)).toBeVisible()
    expect(button).toHaveAccessibleDescription(restorePointCopy.undated)
  })

  it('drops the day once it passes while the row stays open', async () => {
    // A second ahead: the row's own timer, not a remount or a read, drops it.
    const soon = now / 1000 + 1
    const http = httpWith([revision], undefined, soon)
    setup(http)
    await screen.findByRole('button', { name: restorePointCopy.trigger })
    expect(screen.getByText(restorePointCopy.description(soon))).toBeVisible()
    vi.setSystemTime(now + 2000)
    await waitFor(() => expect(screen.getByText(restorePointCopy.undated)).toBeVisible(), {
      timeout: 5000,
    })
    expect(http.getRestorePoint).toHaveBeenCalledTimes(1)
  })

  it('says no day when the restore point has none', async () => {
    setup(httpWith([revision], undefined, null))
    const button = await screen.findByRole('button', { name: restorePointCopy.trigger })
    expect(screen.getByText(restorePointCopy.undated)).toBeVisible()
    expect(button).toHaveAccessibleDescription(restorePointCopy.undated)
  })

  it('keeps no day in the cached read once deleted', async () => {
    const { user, client } = await asked(httpWith([revision, null], async () => undefined))
    await user.click(confirm())
    await screen.findByRole('status')
    expect(client.getQueryData(['restore-point'])).toEqual({ revision: null, deletes_at: null })
  })

  it('asks once more and focuses the question; Keep returns to the button', async () => {
    const { user, http } = await asked(httpWith([revision]))
    const group = confirmArea()
    const question = within(group).getByText(restorePointCopy.question)
    await waitFor(() => expect(question).toHaveFocus())
    expect(confirm()).toHaveClass('button-danger')
    await user.click(within(group).getByRole('button', { name: restorePointCopy.keep }))
    await waitFor(() => expect(trigger()).toHaveFocus())
    expect(screen.queryByRole('group')).not.toBeInTheDocument()
    expect(http.deleteRestorePoint).not.toHaveBeenCalled()
  })

  it('is reached and confirmed by keyboard alone', async () => {
    const { user, http } = setup(httpWith([revision, null]))
    await screen.findByRole('button', { name: restorePointCopy.trigger })
    await user.tab()
    expect(trigger()).toHaveFocus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(screen.getByText(restorePointCopy.question)).toHaveFocus())
    await user.tab()
    expect(confirm()).toHaveFocus()
    await user.keyboard('{Enter}')
    const status = await screen.findByRole('status')
    await waitFor(() => expect(status).toHaveFocus())
    expect(http.deleteRestorePoint).toHaveBeenCalledExactlyOnceWith(revision)
  })

  // The notice's "this upgrade's copy is kept" is read again after any delete,
  // since an interrupted one may remove that copy and keep a newer one (#2195).
  it.each([
    ['goes through', async () => undefined],
    [
      'is refused',
      async () => {
        throw new Error('interrupted')
      },
    ],
  ])('reads the upgrade notice again after a delete that %s', async (_name, remove) => {
    const http = httpWith([revision, null], remove)
    const { user, client } = await asked(http)
    client.setQueryData(['upgrade-notice'], { notice: null })
    expect(client.getQueryState(['upgrade-notice'])?.isInvalidated).toBe(false)
    await user.click(confirm())
    await waitFor(() => expect(client.getQueryState(['upgrade-notice'])?.isInvalidated).toBe(true))
  })

  it('sends one request with the revision it read, however often it is pressed', async () => {
    let finish: () => void = () => undefined
    const http = httpWith(
      [revision, null],
      () =>
        new Promise<void>((resolve) => {
          finish = resolve
        }),
    )
    const { user } = await asked(http)
    act(() => {
      fireEvent.click(confirm())
      fireEvent.click(confirm())
    })
    const sending = await screen.findByRole('button', { name: restorePointCopy.sending })
    expect(sending).toHaveAttribute('aria-disabled', 'true')
    expect(
      within(confirmArea()).getByRole('button', { name: restorePointCopy.keep }),
    ).toBeDisabled()
    await user.click(sending)
    expect(http.deleteRestorePoint).toHaveBeenCalledExactlyOnceWith(revision)
    await act(async () => {
      finish()
      await Promise.resolve()
    })
    expect(http.deleteRestorePoint).toHaveBeenCalledOnce()
  })

  it('says it was deleted, focuses that line and offers no button after the read', async () => {
    const { user, http } = await asked(httpWith([revision, null]))
    await user.click(confirm())
    const status = await screen.findByRole('status')
    expect(status).toHaveTextContent(restorePointCopy.done)
    await waitFor(() => expect(status).toHaveFocus())
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    expect(screen.getByText(restorePointCopy.title)).toBeVisible()
  })

  it.each([
    ['restore_point_changed', restorePointCopy.changed],
    ['restore_point_unsafe', restorePointCopy.unsafe],
    ['stale', restorePointCopy.failed],
  ])('names a %s refusal and returns focus to the button', async (code, line) => {
    const { user, http } = await asked(refusing(new ApiError(409, code)))
    await user.click(confirm())
    expect(await screen.findByRole('alert')).toHaveTextContent(line)
    await waitFor(() => expect(trigger()).toHaveFocus())
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('asks to press again after a refreshed session', async () => {
    const { user } = await asked(refusing(new CsrfRenewedError()))
    await user.click(confirm())
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Your session was refreshed. Press again.',
    )
  })

  it.each([
    ['a server failure', new ApiError(503, 'unavailable')],
    ['no answer', new AmbiguousMutationError()],
  ])('reads again after %s and says it was deleted when none is kept', async (_name, error) => {
    const http = refusing(error)
    http.getRestorePoint = vi
      .fn()
      .mockResolvedValueOnce({ revision, deletes_at: thisYear })
      .mockResolvedValue({ revision: null, deletes_at: null })
    const { user } = await asked(http)
    await user.click(confirm())
    const status = await screen.findByRole('status')
    expect(status).toHaveTextContent(restorePointCopy.done)
    await waitFor(() => expect(status).toHaveFocus())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  // The read after a lost answer, held until `settle` gives its answer.
  const heldReRead = () => {
    let settle: (kept: string | null) => void = () => undefined
    const http = refusing(new AmbiguousMutationError())
    http.getRestorePoint = vi
      .fn()
      .mockResolvedValueOnce({ revision, deletes_at: thisYear })
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            settle = (kept) => resolve({ revision: kept, deletes_at: kept && thisYear })
          }),
      )
    return { http, settle: (kept: string | null) => settle(kept) }
  }

  it.each([
    ['none is kept', null],
    ['one is still kept', 'b'.repeat(64)],
  ])('says Deleting… until the read after a lost answer finds %s', async (_name, kept) => {
    const { http, settle } = heldReRead()
    const { user } = await asked(http)
    await user.click(confirm())
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    // No outcome is shown, or announced, before the read says which it was.
    const sending = screen.getByRole('button', { name: restorePointCopy.sending })
    expect(sending).toHaveAttribute('aria-disabled', 'true')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    await act(async () => {
      settle(kept)
      await Promise.resolve()
    })
    if (kept === null) {
      const status = await screen.findByRole('status')
      expect(status).toHaveTextContent(restorePointCopy.done)
      await waitFor(() => expect(status).toHaveFocus())
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.queryByRole('button')).not.toBeInTheDocument()
    } else {
      expect(await screen.findByRole('alert')).toHaveTextContent(restorePointCopy.noAnswer)
      await waitFor(() => expect(trigger()).toHaveFocus())
      expect(screen.queryByRole('status')).not.toBeInTheDocument()
    }
    expect(document.activeElement).not.toBe(document.body)
  })

  it('sets the folder in the unsafe line as code that wraps at its slash', async () => {
    const { user } = await asked(refusing(new ApiError(409, 'restore_point_unsafe')))
    await user.click(confirm())
    const alert = await screen.findByRole('alert')
    const paths = [...alert.querySelectorAll('code')]
    expect(paths.map((path) => path.textContent)).toEqual(['/data/regeneration-backup', '/data'])
    expect(paths[0]?.querySelector('wbr')).not.toBeNull()
  })

  it('deletes only the restore point the question was asked about', async () => {
    // A newer restore point read while the question is open is not deleted
    // under it: the press sends the revision the question was asked about.
    const newer = 'c'.repeat(64)
    const http = httpWith([revision, newer], async () => {
      throw new ApiError(409, 'restore_point_changed')
    })
    const { user, client } = await asked(http)
    await act(async () => client.invalidateQueries({ queryKey: ['restore-point'] }))
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    await user.click(confirm())
    expect(http.deleteRestorePoint).toHaveBeenCalledExactlyOnceWith(revision)
    expect(await screen.findByRole('alert')).toHaveTextContent(restorePointCopy.changed)
  })

  it('says no answer came back when the read after a lost answer fails too', async () => {
    const http = refusing(new AmbiguousMutationError())
    http.getRestorePoint = vi
      .fn()
      .mockResolvedValueOnce({ revision, deletes_at: thisYear })
      .mockRejectedValue(new ApiError(503, 'unavailable'))
    const { user } = await asked(http)
    await user.click(confirm())
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    expect(await screen.findByRole('alert')).toHaveTextContent(restorePointCopy.noAnswer)
    await waitFor(() => expect(trigger()).toHaveFocus())
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(document.activeElement).not.toBe(document.body)
  })

  it('says no answer came back when one is still kept after reading again', async () => {
    const changed = 'b'.repeat(64)
    const http = refusing(new ApiError(503, 'unavailable'))
    http.getRestorePoint = vi
      .fn()
      .mockResolvedValueOnce({ revision, deletes_at: thisYear })
      .mockResolvedValue({ revision: changed, deletes_at: thisYear })
    const { user } = await asked(http)
    await user.click(confirm())
    expect(await screen.findByRole('alert')).toHaveTextContent(restorePointCopy.noAnswer)
    await waitFor(() => expect(trigger()).toHaveFocus())
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    // A second press sends the revision read again.
    http.deleteRestorePoint = vi.fn(async () => undefined)
    await user.click(trigger())
    await user.click(confirm())
    expect(http.deleteRestorePoint).toHaveBeenCalledExactlyOnceWith(changed)
  })

  it('offers a reload on a newer build and reads nothing again', async () => {
    const { user, http } = await asked(refusing(new BuildMismatchError()))
    await user.click(confirm())
    expect(await screen.findByText(restorePointCopy.staleLead)).toBeVisible()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Reload' })).toHaveFocus())
    expect(http.getRestorePoint).toHaveBeenCalledOnce()
    // Pressing again could only meet the same build, so Delete is not offered.
    expect(screen.queryByRole('button', { name: restorePointCopy.trigger })).not.toBeInTheDocument()
    expect(screen.getAllByRole('button')).toHaveLength(1)
  })

  it('goes back to the button when the session expired', async () => {
    const { user } = await asked(refusing(new SessionExpiredError()))
    await user.click(confirm())
    expect(await screen.findByRole('button', { name: restorePointCopy.trigger })).toBeVisible()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.queryByRole('group')).not.toBeInTheDocument()
  })

  // The page keeps the row's state while the owner visits another section, so
  // a delete still sending can end while the row is off the page.
  const Page = ({ http, shown }: { http: ReviewHttp; shown: boolean }) => {
    const state = useState<RestorePointState>({ kind: 'idle' })
    return shown ? <RestorePointSettings http={http} state={state} /> : null
  }
  const heldDelete = (kept: (string | null)[]) => {
    let answer: (error?: Error) => void = () => undefined
    const http = httpWith(
      kept,
      () =>
        new Promise<void>((resolve, reject) => {
          answer = (error) => (error === undefined ? resolve() : reject(error))
        }),
    )
    return { http, answer: (error?: Error) => answer(error) }
  }
  const page = async (http: ReviewHttp) => {
    const user = userEvent.setup()
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const at = (shown: boolean) => (
      <QueryClientProvider client={client}>
        <Page http={http} shown={shown} />
      </QueryClientProvider>
    )
    const view = render(at(true))
    await user.click(await screen.findByRole('button', { name: restorePointCopy.trigger }))
    await user.click(confirm())
    return {
      user,
      client,
      leave: () => view.rerender(at(false)),
      back: () => view.rerender(at(true)),
    }
  }

  it('reads again after a lost answer that arrives while the row was left', async () => {
    const { http, answer } = heldDelete([revision, null])
    const { leave, back } = await page(http)
    leave()
    await act(async () => {
      answer(new AmbiguousMutationError())
      await Promise.resolve()
    })
    // Nothing observes the read while the row is off the page; it runs anyway.
    await waitFor(() => expect(http.getRestorePoint).toHaveBeenCalledTimes(2))
    back()
    const status = await screen.findByRole('status')
    expect(status).toHaveTextContent(restorePointCopy.done)
    // An outcome already there when the row comes back moves no focus.
    expect(status).not.toHaveFocus()
  })

  it('focuses the outcome of a delete that ends after the row was left and come back to', async () => {
    const { http, answer } = heldDelete([revision, null])
    const { leave, back } = await page(http)
    leave()
    back()
    const sending = await screen.findByRole('button', { name: restorePointCopy.sending })
    act(() => sending.focus())
    await act(async () => {
      answer()
      await Promise.resolve()
    })
    const status = await screen.findByRole('status')
    expect(status).toHaveTextContent(restorePointCopy.done)
    await waitFor(() => expect(status).toHaveFocus())
    expect(document.activeElement).not.toBe(document.body)
  })

  it('leaves focus the owner moved elsewhere when a delete ends after the row came back', async () => {
    const { http, answer } = heldDelete([revision, null])
    const { leave, back } = await page(http)
    leave()
    back()
    await screen.findByRole('button', { name: restorePointCopy.sending })
    // Focus elsewhere on the page, as in the password fields above the row.
    const elsewhere = document.createElement('input')
    document.body.append(elsewhere)
    act(() => elsewhere.focus())
    await act(async () => {
      answer()
      await Promise.resolve()
    })
    expect(await screen.findByRole('status')).toHaveTextContent(restorePointCopy.done)
    expect(elsewhere).toHaveFocus()
    elsewhere.remove()
  })
})
