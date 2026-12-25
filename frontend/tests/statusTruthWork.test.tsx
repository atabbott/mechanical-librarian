// Status-sentence truth check (25 Dec 2026): each test states what a
// work-page sentence claims and fails where the code shows it in a state that
// makes the claim untrue. Synthetic data only.
import { render, screen } from '@testing-library/react'
import type { ComponentProps } from 'react'
import { createRef } from 'react'
import { describe, expect, it } from 'vitest'

import type { CaseDetailView } from '../src/api/http'
import { AutomaticHandlingPanel } from '../src/routes/AutomaticHandling'
import { ReviewCompletion } from '../src/routes/ReviewCompletion'
import { detail } from './fixtures'

type Field = CaseDetailView['fields'][number]
const base = detail.fields[0]
if (!base) throw new Error('fixture requires a title field')

const decision = (
  outcome: 'accept' | 'keep_current' | 'reject',
  selected: Field['proposedValues'][number] | null,
): NonNullable<Field['humanDecision']> => ({
  actor: 'owner',
  application: 'apply',
  application_reason: null,
  decision_id: `decision-${outcome}`,
  destination: 'title',
  occurred_at: 1,
  outcome,
  proposal_id: base.proposalId,
  review_case_id: 'case-1',
  target_fingerprint: base.targetFingerprint,
  selected_value: selected,
})

describe('Review complete: "Mechanical Librarian started writing each one when you chose it."', () => {
  // True when: every listed field has a write that started when the owner
  // chose it.
  const renderCompletion = (fields: readonly Field[]) =>
    render(
      <ReviewCompletion
        fields={fields}
        writesActive
        completionRegion={createRef<HTMLElement>()}
        attention={
          {
            isPending: false,
            isPlaceholderData: false,
            isFetchingNextPage: false,
            isError: false,
          } as unknown as ComponentProps<typeof ReviewCompletion>['attention']
        }
        hasNextWork={false}
        searching={false}
        outsideSearch={undefined}
        inspect={() => undefined}
        reviewNextWork={() => undefined}
        restartSentence=""
      />,
    )

  it('is said when every listed field is written and may start', () => {
    renderCompletion([
      {
        ...base,
        effectCapability: 'allowed',
        humanDecision: decision('accept', { kind: 'text', value: 'New title' }),
      },
    ])
    expect(
      screen.getByText(
        /1 field recorded\. Mechanical Librarian started writing each one when you chose it\./u,
      ),
    ).toBeVisible()
  })

  it('is not said over a field whose write is paused', () => {
    // The field's own box reads "Change recorded · Paused" (effectSummary).
    renderCompletion([
      {
        ...base,
        effectCapability: 'unexpected_effect_behavior',
        humanDecision: decision('accept', { kind: 'text', value: 'New title' }),
      },
    ])
    expect(screen.getByText(/1 field recorded\./u)).toBeVisible()
    expect(
      screen.queryByText(/Mechanical Librarian started writing each one when you chose it\./u),
    ).toBeNull()
  })

  it('is not said over a declined change, which writes nothing', () => {
    renderCompletion([
      {
        ...base,
        effectCapability: 'allowed',
        humanDecision: decision('reject', null),
      },
    ])
    expect(screen.getByText(/1 field recorded\./u)).toBeVisible()
    expect(
      screen.queryByText(/Mechanical Librarian started writing each one when you chose it\./u),
    ).toBeNull()
  })
})

describe('Automatic handling: "Automatic stays off for this field until you choose Resume automatic handling."', () => {
  // True when: the owner has not yet chosen Resume automatic handling for the
  // held field, so choosing it is the step still to take.
  it('is not said once Resume was requested and the button reads New check requested', () => {
    const handling = {
      automaticCompletedForSelected: true,
      automaticPanelVisible: false,
      automaticReload: null,
      automaticReturnFailed: false,
      automaticShown: null,
      automaticTrigger: createRef<HTMLButtonElement>(),
      closeAutomaticPanel: () => undefined,
      keepManualHandling: createRef<HTMLButtonElement>(),
      returnAutomatic: { isPending: false, mutate: () => undefined },
      selectedAutomaticKey: 'case-1:title:fingerprint-1',
      setAutomaticPanel: () => undefined,
    } as unknown as ComponentProps<typeof AutomaticHandlingPanel>['handling']
    render(
      <AutomaticHandlingPanel
        handling={handling}
        reviewCaseId="case-1"
        selected={{
          ...base,
          manualHold: true,
          manualReturnRequested: true,
          humanDecision: null,
        }}
      />,
    )
    expect(screen.getByRole('button', { name: 'New check requested' })).toBeVisible()
    expect(
      screen.queryByText(
        'Automatic stays off for this field until you choose Resume automatic handling.',
      ),
    ).toBeNull()
  })
})
