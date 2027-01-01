// The work search outlives the case-specific branches inside LibraryPage.
import type { ComponentProps } from 'react'
import { FindThisBookSession } from './FindThisBook'
import LibraryPage from './LibraryPage'

export default function LibraryWorkspace(props: ComponentProps<typeof LibraryPage>) {
  return (
    <FindThisBookSession>
      <LibraryPage {...props} />
    </FindThisBookSession>
  )
}
