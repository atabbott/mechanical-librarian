import { useEffect, useState } from 'react'
import type { ProviderThrottleEntry, SettingsView } from '../api/http'
import {
  needsYou,
  providerLabels,
  remedyLabel,
  sourceCandidates,
  sourceRecordId,
  throttleLine,
  entryKey,
  timerDelay,
} from '../providerThrottling'
import { usePreparation } from '../router'
import type { Document } from '../settingsDraft'

const RecoveryLine = ({
  entry,
  document,
}: {
  entry: ProviderThrottleEntry
  document: SettingsView['document']
}) => {
  const [clock, setClock] = useState(0)
  const now = new Date()
  const next = Math.min(
    ...[entry.notice_at, entry.next_retry_at].flatMap((at) =>
      at !== null && at * 1000 > now.getTime() ? [at * 1000] : [],
    ),
  )
  useEffect(() => {
    if (!Number.isFinite(next)) return
    const timer = setTimeout(() => setClock((value) => value + 1), timerDelay(next, Date.now()))
    return () => clearTimeout(timer)
  }, [next, clock])
  const library = document.libraries.find((item) => item.name === entry.library)
  return (
    <p>
      <strong>{library?.display_name ?? library?.name ?? entry.library}</strong>
      {' · '}
      {needsYou(entry, now.getTime()) ? 'Needs you' : 'Automatic retry'}
      <br />
      {throttleLine(entry, now)
        .replace(' Otherwise fix the source, then retry.', '')
        .replace('Fix the source, then retry.', '')}
      {entry.remedy ? <> {remedyLabel(entry.remedy)}.</> : null}
    </p>
  )
}

export const SourceRecovery = ({
  source,
  document,
}: {
  source: Document['providers'][number]
  document: SettingsView['document']
}) => {
  const throttling = usePreparation().data?.provider_throttling
  const entries = throttling?.entries ?? []
  const own = entries.filter((entry) => {
    const candidates = sourceCandidates(entry, document)
    return candidates.length === 1 && candidates[0]?.name === source.name
  })
  return own.length ? (
    <div
      role="group"
      className="settings-source-recovery"
      aria-label={`${providerLabels[source.adapter] ?? source.adapter}${document.providers.filter((item) => item.adapter === source.adapter).length > 1 ? ` · ${source.name}` : ''} recovery`}
    >
      {own.map((entry) => (
        <RecoveryLine key={entryKey(entry)} entry={entry} document={document} />
      ))}
      {own.some((entry) => entry.remedy !== null) ? (
        <p>
          Saving a key does not retry waiting lookups.
          {throttling?.retry === 'available' && own.some((entry) => entry.deferred > 0)
            ? ' Use Retry now after saving.'
            : ''}
        </p>
      ) : null}
    </div>
  ) : null
}

export const UnattributedSourceRecovery = ({
  document,
}: {
  document: SettingsView['document']
}) => {
  const preparation = usePreparation()
  const entries = preparation.data?.provider_throttling?.entries
  if (!entries)
    return <p className="settings-source-notes">Source recovery status is unavailable.</p>
  const unresolved = entries.filter((entry) => sourceCandidates(entry, document).length !== 1)
  return unresolved.length ? (
    <div className="settings-source-recovery">
      {unresolved.map((entry) => {
        const candidates = sourceCandidates(entry, document)
        return (
          <div key={entryKey(entry)}>
            <strong>{providerLabels[entry.adapter] ?? entry.adapter}</strong>
            <RecoveryLine entry={entry} document={document} />
            <p>
              {candidates.length
                ? 'More than one account serves this library. Check which account needs attention.'
                : 'This wait cannot be matched to a saved source account. Check your source assignments.'}
            </p>
            {candidates.map((source) => (
              <a key={source.name} href={`#${sourceRecordId(source.name)}`}>
                {source.name}
              </a>
            ))}
          </div>
        )
      })}
    </div>
  ) : null
}
