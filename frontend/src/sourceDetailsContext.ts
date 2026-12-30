import { createContext } from 'react'

// The Library cue opens the shell's existing popover and remembers its opener.
export const SourceDetailsContext = createContext<(opener: HTMLElement) => void>(() => undefined)
