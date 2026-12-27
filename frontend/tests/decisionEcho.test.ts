import { QueryClient } from '@tanstack/react-query'
import { expect, it, onTestFinished } from 'vitest'

import {
  beginDecisionEcho,
  classifyDecisionEcho,
  endDecisionEcho,
  settleDecisionEcho,
} from '../src/decisionEcho'
import type { LiveUpdate } from '../src/liveUpdates'

const surfaces = [
  ['library', 'all'],
  ['attention', 'workspace'],
  ['activity', 'all'],
  ['review-case', 'case-1'],
]
// A tab that has read each surface once, and which of them it must read again.
const tab = () => {
  const client = new QueryClient()
  onTestFinished(() => client.clear())
  for (const key of surfaces) client.setQueryData(key, 'shown')
  return {
    client,
    stale: () =>
      surfaces.filter((key) => client.getQueryState(key)?.isInvalidated).map(([name]) => name),
  }
}
const row = (sequence: number, subject = 'case-1'): LiveUpdate => ({
  sequence,
  subject,
  topic: 'library',
})

it('holds a row’s update until every decision in flight on its case has answered', () => {
  const { client, stale } = tab()
  beginDecisionEcho(client, 'case-1')
  beginDecisionEcho(client, 'case-1')
  expect(classifyDecisionEcho(client, row(9))).toBe('hold')

  endDecisionEcho(client, 'case-1', [5])
  expect(stale()).toEqual([])
  endDecisionEcho(client, 'case-1', [7])
  expect(stale()).toEqual(['library', 'attention'])
  expect(classifyDecisionEcho(client, row(11))).toBe('act')
})

it('keeps a decision in flight through the answer to one on a case already left', () => {
  const { client } = tab()
  beginDecisionEcho(client, 'case-1')
  settleDecisionEcho(client)
  beginDecisionEcho(client, 'case-2')
  endDecisionEcho(client, 'case-1', [])
  expect(classifyDecisionEcho(client, row(9, 'case-2'))).toBe('hold')
})

it('recognises each position its decisions caused once, as a restart can hand it out again', () => {
  const { client } = tab()
  endDecisionEcho(client, 'case-1', [41])
  endDecisionEcho(client, 'case-1', [51])
  expect(classifyDecisionEcho(client, row(41))).toBe('defer')
  expect(classifyDecisionEcho(client, row(51))).toBe('defer')
  expect(classifyDecisionEcho(client, row(41, 'case-2'))).toBe('act')
})

it('acts on the case’s own update at a position its decision caused', () => {
  const { client } = tab()
  endDecisionEcho(client, 'case-1', [40, 41])
  expect(classifyDecisionEcho(client, { ...row(40), topic: 'case' })).toBe('act')
})

it.each([
  [
    'it put off as its own',
    'defer',
    (client: QueryClient) => endDecisionEcho(client, 'case-1', [9]),
  ],
  ['still held', 'hold', (client: QueryClient) => beginDecisionEcho(client, 'case-1')],
] as const)(
  'reads the lists, and nothing else, on leaving with an update %s',
  (_, taken, decide) => {
    const { client, stale } = tab()
    decide(client)
    expect(classifyDecisionEcho(client, row(9))).toBe(taken)
    expect(stale()).toEqual([])
    settleDecisionEcho(client)
    expect(stale()).toEqual(['library', 'attention'])
  },
)
