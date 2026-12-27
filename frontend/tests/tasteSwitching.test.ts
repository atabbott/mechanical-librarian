import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { expect, it, vi } from 'vitest'

import { ApiError, BuildMismatchError } from '../src/api/http'
import type { ReviewHttp, SettingsView } from '../src/api/http'
import type * as Router from '../src/router'
import { useTasteSwitching } from '../src/tasteSwitching'
import { createHttp } from './fixtures'
import { savedDocument, view as settingsView } from './settingsFixtures'

const context = vi.hoisted((): { value: unknown } => ({ value: null }))
vi.mock('../src/router', async (original) => ({
  ...(await original<typeof Router>()),
  useReviewContext: () => context.value,
}))

type Mode = SettingsView['document']['cover_preferences']['taste_switching']
const stored = (taste_switching: Mode): SettingsView => {
  const value = settingsView()
  return {
    ...value,
    document: {
      ...value.document,
      cover_preferences: { ...value.document.cover_preferences, taste_switching },
    },
  }
}
const mount = (http: ReviewHttp) => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  context.value = { http, queryClient }
  return renderHook(() => useTasteSwitching(true), {
    wrapper: ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children),
  }).result
}
/** Switching as the page opens it, over a server that saves what it is sent. */
const open = async (mode: Mode) => {
  let current = stored(mode)
  const writeSettings = vi.fn<ReviewHttp['writeSettings']>(async (write) => {
    current = { ...current, document: savedDocument(write.document) }
    return current
  })
  const switching = mount({ ...createHttp(), getSettings: async () => current, writeSettings })
  await waitFor(() => expect(switching.current.preferences).toBeDefined())
  return { switching, writeSettings }
}
const refused = () => new ApiError(409, 'stale_revision')

it('says the settings could not be read after one failed read', async () => {
  const getSettings = vi.fn<ReviewHttp['getSettings']>(() =>
    Promise.reject(new ApiError(500, 'unavailable')),
  )
  const switching = mount({ ...createHttp(), getSettings })
  await waitFor(() => expect(switching.current.settings.isError).toBe(true))
  expect(getSettings).toHaveBeenCalledTimes(1)
})

it('says only what became of the latest save', async () => {
  const { switching, writeSettings } = await open('automatic')
  writeSettings.mockRejectedValueOnce(refused())
  act(() => switching.current.tick(false))
  await waitFor(() => expect(switching.current.failure).toBe('refused'))

  act(() => switching.current.tick(false))
  await waitFor(() => expect(switching.current.status).toBe('Switching saved.'))
  expect(switching.current.failure).toBeNull()

  writeSettings.mockRejectedValueOnce(refused())
  act(() => switching.current.tick(true))
  await waitFor(() => expect(switching.current.failure).toBe('refused'))
  expect(switching.current.status).toBe('')
})

it('opens the preview without what an earlier save said', async () => {
  const { switching, writeSettings } = await open('automatic')
  act(() => switching.current.choose('suggest_only'))
  await waitFor(() => expect(switching.current.status).toBe('Switching saved.'))
  act(() => switching.current.choose('automatic'))
  expect(switching.current).toMatchObject({ previewing: true, status: '' })

  writeSettings.mockRejectedValueOnce(refused())
  act(() => switching.current.turnOn())
  await waitFor(() => expect(switching.current.failure).toBe('refused'))
  act(() => switching.current.notNow())
  act(() => switching.current.choose('automatic'))
  expect(switching.current).toMatchObject({ previewing: true, failure: null })
})

it('closes the preview on Suggest only and saves nothing', async () => {
  const { switching, writeSettings } = await open('suggest_only')
  act(() => switching.current.choose('automatic'))
  expect(switching.current.previewing).toBe(true)
  act(() => switching.current.choose('suggest_only'))
  expect(switching.current.previewing).toBe(false)
  expect(writeSettings).not.toHaveBeenCalled()
})

it('keeps the preview as it is while Turn on is saving', async () => {
  const { switching, writeSettings } = await open('suggest_only')
  writeSettings.mockImplementationOnce(() => new Promise(() => undefined))
  act(() => switching.current.choose('automatic'))
  act(() => switching.current.turnOn())
  await waitFor(() => expect(switching.current.saving).toBe(true))
  act(() => switching.current.choose('suggest_only'))
  expect(switching.current.previewing).toBe(true)
  expect(writeSettings).toHaveBeenCalledTimes(1)
})

it('says the page is out of date when a newer build refuses the save', async () => {
  const { switching, writeSettings } = await open('automatic')
  writeSettings.mockRejectedValueOnce(new BuildMismatchError())
  act(() => switching.current.choose('suggest_only'))
  await waitFor(() => expect(switching.current.failure).toBe('build'))
  expect(switching.current.automatic).toBe(true)
})
