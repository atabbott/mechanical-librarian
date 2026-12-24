import { queryOptions } from '@tanstack/react-query'

import type { CoverCalibrationView, TasteProfileView } from './api/http'
import { queryWorkClass } from './queryWork'
import type { useReviewContext } from './router'

// Covers' picks toward the first taste profile (#1372 PR 3): the taste read
// that To decide's Start entry and Taste profile share, the set of works the
// picks walk, when Start is offered, and how the picks so far are said.

// A build running or polled at this pace until it ends.
const buildingPollMilliseconds = 5_000

/** The taste read, shared with To decide's Start entry (#1372 PR 3). */
export const tasteQuery = (http: ReturnType<typeof useReviewContext>['http']) =>
  queryOptions({
    queryKey: ['covers', 'taste'] as const,
    queryFn: (context) => http.getTasteProfile(context.signal, queryWorkClass(context)),
    refetchInterval: (query) =>
      query.state.data?.build?.failure === null ? buildingPollMilliseconds : false,
    staleTime: 15_000,
    retry: false,
  })

/**
 * The works whose cover the owner can pick now, in the order the picks walk
 * them: the picks screen's set, and the count Start is offered on (#2384).
 */
export const calibrationQuery = (http: ReturnType<typeof useReviewContext>['http']) =>
  queryOptions({
    queryKey: ['covers', 'calibration'] as const,
    queryFn: (context) => http.getCoverCalibration(context.signal, queryWorkClass(context)),
    staleTime: 0,
    refetchOnWindowFocus: false,
    retry: false,
  })

/** Whether picks are owed: a taste model, no profile, fewer than 25 picks. */
export const picksDue = (taste: TasteProfileView) =>
  taste.configured && taste.profile === null && taste.chosen < taste.required

/**
 * The ready set Start may be judged on: the last read's answer, only while
 * that read succeeded. A failed re-read keeps the earlier answer in the
 * query, which is no longer the set the picks would walk (#2384).
 */
export const readySet = <T>(read: { isSuccess: boolean; data?: T | undefined }) =>
  read.isSuccess ? read.data : undefined

/**
 * Whether Start is offered (#2384): picks are owed and enough works are ready
 * to finish them, so a session that starts can reach 25. Before the set has
 * been read, or when its read failed, nothing is offered.
 */
export const picksOffered = (
  taste: TasteProfileView | undefined,
  ready: CoverCalibrationView | undefined,
) =>
  taste !== undefined &&
  picksDue(taste) &&
  ready !== undefined &&
  ready.items.length >= taste.required - taste.chosen

// Taste profile's line in Start's place while too few works are ready (#2384):
// it names the works the picks still need, never how many are ready.
export const picksNotReady = (owed: number) =>
  owed === 1
    ? 'You can start when 1 work has two different covers to pick from.'
    : `You can start when ${String(owed)} works have two different covers to pick from.`

// After an upgrade that left earlier picks out of the count (ADR-0108), the
// line above Start says the count started again (#2039).
export const picksSaved = (chosen: number, required: number, sinceUpgrade: boolean) =>
  `${String(Math.min(chosen, required))} of ${String(required)} picks saved${sinceUpgrade ? ' since the upgrade' : ''}.`
