import type { Plugin } from 'vite'

export interface PackageNotice {
  name: string
  version: string
  license: string
  files: { name: string; text: string }[]
}

export interface NoticesDocument {
  schema: 'browser-bundle-notices-v1'
  packages: PackageNotice[]
}

export function collectNotices(ids: Iterable<string>, root: string): NoticesDocument

export function thirdPartyNotices(options: { output: string }): Plugin
