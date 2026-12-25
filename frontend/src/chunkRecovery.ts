import { lazyRouteComponent } from '@tanstack/react-router'

import type { ReactNode } from 'react'

const stateKey = '__ml_chunk_retry_build'
const buildPattern = /^[0-9a-f]{64}$/

interface ChunkRecoveryRuntime {
  attemptedBuild(): string | undefined
  markAttempt(buildIdentity: string): void
  reload(): void
}

/**
 * Safari's engine keeps a failed modulepreload's failure across a reload and
 * never asks for that file again, so the reload could not recover (#2596).
 * Asking for every preloaded script file afresh first replaces what it kept.
 * A request that fails or takes over three seconds does not hold the reload.
 */
export const refreshPreloadsThenReload = async (
  reload: () => void,
  fetcher: typeof fetch = fetch,
) => {
  const preloaded = [
    ...document.querySelectorAll<HTMLLinkElement>('link[rel="modulepreload"]'),
  ].map((link) => link.href)
  await Promise.allSettled(
    preloaded.map((href) => fetcher(href, { cache: 'reload', signal: AbortSignal.timeout(3000) })),
  )
  reload()
}

const browserRuntime: ChunkRecoveryRuntime = {
  attemptedBuild: () => {
    const state: unknown = window.history.state
    return typeof state === 'object' &&
      state !== null &&
      !Array.isArray(state) &&
      typeof (state as Record<string, unknown>)[stateKey] === 'string'
      ? (state as Record<string, string>)[stateKey]
      : undefined
  },
  markAttempt: (buildIdentity) => {
    const state: unknown = window.history.state
    const current =
      typeof state === 'object' && state !== null && !Array.isArray(state)
        ? (state as Record<string, unknown>)
        : {}
    window.history.replaceState({ ...current, [stateKey]: buildIdentity }, '', window.location.href)
  },
  reload: () => void refreshPreloadsThenReload(() => window.location.reload()),
}

export class ChunkRecoveryError extends Error {
  constructor(readonly exhausted: boolean) {
    super(
      exhausted
        ? 'Reloading did not help. Check that the Mechanical Librarian service is running, then reload.'
        : 'Reloading to open the new version.',
    )
    this.name = 'ChunkRecoveryError'
  }
}

let currentBuildIdentity: string | undefined
let attemptedBuildIdentity: string | undefined

export const configureChunkRecovery = (buildIdentity: string | undefined) => {
  currentBuildIdentity =
    buildIdentity && buildPattern.test(buildIdentity) ? buildIdentity : undefined
  attemptedBuildIdentity = browserRuntime.attemptedBuild()
}

export const loadRouteChunk = async <Value>(
  load: () => Promise<Value>,
  buildIdentity = currentBuildIdentity,
  runtime: ChunkRecoveryRuntime = browserRuntime,
): Promise<Value> => {
  try {
    return await load()
  } catch {
    if (!buildIdentity || !buildPattern.test(buildIdentity)) {
      throw new ChunkRecoveryError(true)
    }
    const attempted = attemptedBuildIdentity ?? runtime.attemptedBuild()
    if (attempted === buildIdentity) throw new ChunkRecoveryError(true)
    attemptedBuildIdentity = buildIdentity
    runtime.markAttempt(buildIdentity)
    runtime.reload()
    throw new ChunkRecoveryError(false)
  }
}

export const reloadCurrentApplication = (
  buildIdentity = currentBuildIdentity,
  runtime: ChunkRecoveryRuntime = browserRuntime,
) => {
  if (buildIdentity && buildPattern.test(buildIdentity)) {
    attemptedBuildIdentity = buildIdentity
    runtime.markAttempt(buildIdentity)
  }
  runtime.reload()
}

export const recoverableLazy = <Properties extends object>(
  load: () => Promise<{ default: (properties: Properties) => ReactNode }>,
  runtime: ChunkRecoveryRuntime = browserRuntime,
) => {
  const component = lazyRouteComponent(() => loadRouteChunk(load, undefined, runtime))
  const fill = component.preload
  // Intent only warms the chunk. A failure is left to the render path, which
  // alone may spend the one recovery reload, so hovering a link can never
  // reload the page out from under an unsaved draft.
  component.preload = () =>
    load().then(
      () => fill?.(),
      () => undefined,
    )
  return component
}
