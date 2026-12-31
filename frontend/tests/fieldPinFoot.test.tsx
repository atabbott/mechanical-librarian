import { act, render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'

import { FieldPinFoot } from '../src/routes/FieldDecisionPin'
import { detail } from './fixtures'

const field = detail.fields[0]
if (!field) throw new Error('fixture requires a field')
const foot = (busy: boolean, status: string) => (
  <FieldPinFoot
    field={field}
    reviewCaseId="case-1"
    pinOnScreen={false}
    pressed={false}
    status={status}
    alert={false}
    busy={busy}
    onUnpin={() => undefined}
  />
)
const nextFrame = () => act(() => new Promise((resolve) => requestAnimationFrame(resolve)))

it('takes focus after a settled press only when the foot says something', async () => {
  const { rerender } = render(foot(true, ''))
  rerender(foot(false, ''))
  await nextFrame()
  expect(document.body).toHaveFocus()

  rerender(foot(true, ''))
  rerender(foot(false, 'Unpinned.'))
  await nextFrame()
  expect(screen.getByRole('status')).toHaveFocus()
})
