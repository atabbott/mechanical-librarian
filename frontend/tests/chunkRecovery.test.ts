import { act, cleanup, render, screen } from '@testing-library/react'
import { Component, Suspense, createElement } from 'react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  ChunkRecoveryError,
  configureChunkRecovery,
  loadRouteChunk,
  recoverableLazy,
  refreshPreloadsThenReload,
  reloadCurrentApplication,
} from '../src/chunkRecovery'

const build = 'a'.repeat(64)

describe('route chunk recovery', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/')
    configureChunkRecovery(build)
  })

  it('reloads at most once for the current build and then exposes persistent failure', async () => {
    let attempted: string | undefined
    const reload = vi.fn()
    const runtime = {
      attemptedBuild: () => attempted,
      markAttempt: (identity: string) => {
        attempted = identity
      },
      reload,
    }
    const missing = () => Promise.reject(new TypeError('missing chunk'))

    await expect(loadRouteChunk(missing, build, runtime)).rejects.toMatchObject({
      exhausted: false,
    })
    expect(attempted).toBe(build)
    expect(reload).toHaveBeenCalledOnce()

    await expect(loadRouteChunk(missing, build, runtime)).rejects.toEqual(
      expect.objectContaining<Partial<ChunkRecoveryError>>({ exhausted: true }),
    )
    expect(reload).toHaveBeenCalledOnce()
  })

  it('keeps the one-attempt marker after a successful recovered import', async () => {
    let attempted = build
    const reload = vi.fn()
    const runtime = {
      attemptedBuild: () => attempted,
      markAttempt: (identity: string) => {
        attempted = identity
      },
      reload,
    }

    await expect(
      loadRouteChunk(async () => ({ default: 'loaded' }), build, runtime),
    ).resolves.toEqual({ default: 'loaded' })
    await expect(
      loadRouteChunk(() => Promise.reject(new Error('later missing chunk')), build, runtime),
    ).rejects.toMatchObject({ exhausted: true })
    expect(reload).not.toHaveBeenCalled()
  })

  const recordingRuntime = () => {
    let attempted: string | undefined
    const runtime = {
      attemptedBuild: () => attempted,
      markAttempt: (identity: string) => {
        attempted = identity
      },
      reload: vi.fn(),
    }
    return { runtime, reload: runtime.reload, attempted: () => attempted }
  }

  class Boundary extends Component<{ children: ReactNode }, { error: unknown }> {
    override state: { error: unknown } = { error: undefined }
    static getDerivedStateFromError(error: unknown) {
      return { error }
    }
    override render() {
      const { error } = this.state
      if (error === undefined) return this.props.children
      return createElement(
        'p',
        { role: 'alert' },
        error instanceof ChunkRecoveryError && error.exhausted ? 'exhausted' : 'reloading',
      )
    }
  }
  const renderPage = (Page: ReturnType<typeof recoverableLazy>) =>
    render(
      createElement(
        Boundary,
        null,
        createElement(Suspense, { fallback: 'loading' }, createElement(Page)),
      ),
    )

  it('lets an intent preload fail without spending the one recovery reload', async () => {
    const recovery = recordingRuntime()
    const load = vi
      .fn<() => Promise<{ default: () => ReactNode }>>()
      .mockRejectedValueOnce(new TypeError('missing chunk'))
      .mockResolvedValue({ default: () => createElement('p', null, 'Loaded page') })
    const Page = recoverableLazy(load, recovery.runtime)

    await expect(Page.preload?.()).resolves.toBeUndefined()
    expect(recovery.reload).not.toHaveBeenCalled()
    expect(recovery.attempted()).toBeUndefined()

    // A later successful intent fills the router wrapper, so the page renders
    // without suspending.
    await Page.preload?.()
    renderPage(Page)
    expect(screen.getByText('Loaded page')).toBeVisible()
    expect(recovery.reload).not.toHaveBeenCalled()
  })

  it('reloads once for a render-path chunk failure and then shows exhaustion', async () => {
    const recovery = recordingRuntime()
    const missing = () => Promise.reject(new TypeError('missing chunk'))

    await act(async () => {
      renderPage(recoverableLazy(missing, recovery.runtime))
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('reloading')
    expect(recovery.reload).toHaveBeenCalledOnce()
    expect(recovery.attempted()).toBe(build)
    cleanup()

    // The reloaded document builds its wrappers again over the same marker.
    await act(async () => {
      renderPage(recoverableLazy(missing, recovery.runtime))
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('exhausted')
    expect(recovery.reload).toHaveBeenCalledOnce()
  })

  it('marks the current build before an explicit recovery reload', () => {
    let attempted: string | undefined
    const reload = vi.fn()
    const runtime = {
      attemptedBuild: () => attempted,
      markAttempt: (identity: string) => {
        attempted = identity
      },
      reload,
    }

    reloadCurrentApplication(build, runtime)

    expect(attempted).toBe(build)
    expect(reload).toHaveBeenCalledOnce()
  })
})

describe('the recovery attempt kept across a reload', () => {
  afterEach(() => vi.unstubAllGlobals())
  const missing = () => Promise.reject(new TypeError('missing chunk'))
  const freshRuntime = () => ({
    attemptedBuild: () => undefined,
    markAttempt: vi.fn(),
    reload: vi.fn(),
  })

  it('remembers the build it reloaded for beside what the history entry already holds', async () => {
    window.history.replaceState({ key: 'entry-1', index: 3 }, '', '/library?lens=all')
    configureChunkRecovery(build)
    const reload = vi.fn()
    const { href } = window.location
    vi.stubGlobal('location', { href, reload })
    await expect(loadRouteChunk(missing)).rejects.toMatchObject({ exhausted: false })
    await vi.waitFor(() => expect(reload).toHaveBeenCalledOnce())
    // The router finds its own entry again after the reload.
    expect(window.history.state).toMatchObject({ key: 'entry-1', index: 3 })
    vi.unstubAllGlobals()
    expect(window.location.search).toBe('?lens=all')

    // The reloaded page starts over from the same history entry.
    configureChunkRecovery(build)
    const reloaded = freshRuntime()
    await expect(loadRouteChunk(missing, undefined, reloaded)).rejects.toMatchObject({
      exhausted: true,
    })
    expect(reloaded.reload).not.toHaveBeenCalled()
  })

  it('starts on a history entry that holds nothing and still has its one reload', async () => {
    window.history.replaceState(null, '', '/')
    configureChunkRecovery(build)
    const runtime = freshRuntime()
    await expect(loadRouteChunk(missing, undefined, runtime)).rejects.toMatchObject({
      exhausted: false,
    })
    expect(runtime.reload).toHaveBeenCalledOnce()
  })

  it.each([
    ['no build identity', undefined],
    ['an identity longer than a build’s', 'a'.repeat(65)],
  ])('asks for a manual reload when the page names %s', async (_name, identity) => {
    window.history.replaceState({}, '', '/')
    configureChunkRecovery(identity)
    const runtime = freshRuntime()
    // Without a build to remember, reloading by itself could repeat forever.
    await expect(loadRouteChunk(missing, undefined, runtime)).rejects.toMatchObject({
      exhausted: true,
    })
    expect(runtime.reload).not.toHaveBeenCalled()
  })
})

describe('reloading after a failed page file', () => {
  it('asks for every preloaded script file afresh, then reloads, even when one fails', async () => {
    // Safari's engine would otherwise answer the failed file from memory (#2596).
    const links = [
      '/assets/review-app/assets/ActivityPage-a.js',
      '/assets/review-app/assets/x-b.js',
    ]
    for (const href of links) {
      const link = document.createElement('link')
      link.rel = 'modulepreload'
      link.href = href
      document.head.append(link)
    }
    const order: string[] = []
    const fetcher = vi.fn<typeof fetch>(async (input) => {
      const href = input instanceof Request ? input.url : input.toString()
      order.push(`fetch ${href}`)
      if (href.includes('ActivityPage')) throw new TypeError('offline')
      return new Response('')
    })
    try {
      await refreshPreloadsThenReload(() => order.push('reload'), fetcher)
      expect(order).toEqual([
        `fetch ${new URL(links[0] ?? '', document.baseURI).href}`,
        `fetch ${new URL(links[1] ?? '', document.baseURI).href}`,
        'reload',
      ])
      for (const [, init] of fetcher.mock.calls) {
        expect(init?.cache).toBe('reload')
        // A request that hangs cannot hold the reload.
        expect(init?.signal).toBeInstanceOf(AbortSignal)
      }
    } finally {
      document.head.querySelectorAll('link[rel="modulepreload"]').forEach((link) => link.remove())
    }
  })

  it('reloads at once when nothing was preloaded', async () => {
    const fetcher = vi.fn<typeof fetch>()
    const reload = vi.fn()
    await refreshPreloadsThenReload(reload, fetcher)
    expect(fetcher).not.toHaveBeenCalled()
    expect(reload).toHaveBeenCalledOnce()
  })
})
