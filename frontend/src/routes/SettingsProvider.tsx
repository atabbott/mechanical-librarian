import { useEffect, useRef } from 'react'
import { useRouterState } from '@tanstack/react-router'
import type { ComponentProps } from 'react'
import type { SettingsView } from '../api/http'
import { settingsProviderKeyless } from '../api/http'
import { FieldInput, FieldRow } from '../components/FieldRow'
import { SegmentedControl } from '../components/SegmentedControl'
import { SourceLibraries } from '../components/SourceLibraries'
import { SourceRecovery } from '../components/SourceRecovery'
import { controlId, descriptionId, offOn } from '../fieldControls'
import { sourceRecordId } from '../providerThrottling'
import {
  hasCoverSwitch,
  onOffWord,
  providerLabel,
  switchSource,
  tickSource,
} from '../settingsDraft'
import type { Document, SecretWrite } from '../settingsDraft'
import { SettingsSecret } from './SettingsSecret'

// The provider record owns its controls and recovery, while the editor owns the shared draft.
export const SettingsProvider = ({
  provider,
  index,
  view,
  draft,
  base,
  locked,
  saving,
  secrets,
  recordRow,
  fieldError,
  update,
  setSecret,
}: {
  provider: Document['providers'][number]
  index: number
  view: SettingsView
  draft: Document
  base: Document
  locked: boolean
  saving: boolean
  secrets: Record<string, SecretWrite>
  recordRow: (
    fieldId: string,
  ) => Pick<ComponentProps<typeof FieldRow>, 'fieldId' | 'error' | 'changed' | 'locked'>
  fieldError: (fieldId: string) => string | undefined
  update: (change: (value: Document) => void) => void
  setSecret: (fieldId: string, value: SecretWrite | undefined) => void
}) => {
  const record = useRef<HTMLDivElement>(null)
  const hash = useRouterState({ select: (state) => state.location.hash })
  useEffect(() => {
    if (hash !== sourceRecordId(provider.name)) return
    const frame = requestAnimationFrame(() => record.current?.focus())
    return () => cancelAnimationFrame(frame)
  }, [hash, provider.name])
  const secretId = `provider.${provider.name}.key`
  const label = providerLabel(provider.adapter)
  return (
    <div ref={record} className="settings-record" id={sourceRecordId(provider.name)} tabIndex={-1}>
      <h3>
        {label}
        {draft.providers.filter((item) => item.adapter === provider.adapter).length > 1 ? (
          <>
            {' '}
            <code>{provider.name}</code>
          </>
        ) : null}
      </h3>
      <SourceRecovery source={provider} document={view.document} />
      <FieldRow
        {...recordRow(`provider.${provider.name}.enabled`)}
        group
        title="Use this source"
        description="Off also removes it from every library that uses it."
      >
        {locked ? (
          <strong>{onOffWord(provider.enabled)}</strong>
        ) : (
          <SegmentedControl
            id={controlId(`provider.${provider.name}.enabled`)}
            label={`Use ${label}`}
            describedBy={descriptionId(`provider.${provider.name}.enabled`)}
            options={offOn}
            value={provider.enabled ? 'on' : 'off'}
            onChange={(choice) =>
              update((value) => switchSource(value, provider.name, choice === 'on'))
            }
          />
        )}
      </FieldRow>
      {hasCoverSwitch(provider) ? (
        <FieldRow
          {...recordRow(`provider.${provider.name}.cover_enabled`)}
          group
          title="Cover evidence"
          description="Adds this source’s cover image to the covers considered for each work."
        >
          {locked ? (
            <strong>{onOffWord(provider.cover_enabled)}</strong>
          ) : (
            <SegmentedControl
              id={controlId(`provider.${provider.name}.cover_enabled`)}
              label={`${label} cover evidence`}
              describedBy={descriptionId(`provider.${provider.name}.cover_enabled`)}
              options={offOn}
              value={provider.cover_enabled ? 'on' : 'off'}
              disabled={!provider.enabled}
              onChange={(choice) =>
                update((value) => {
                  const item = value.providers.at(index)
                  if (item && hasCoverSwitch(item)) item.cover_enabled = choice === 'on'
                })
              }
            />
          )}
        </FieldRow>
      ) : null}
      {provider.adapter === 'audible_catalog' ? (
        <FieldRow title="Marketplace order" managed locked={locked}>
          <strong>{provider.marketplaces.join(', ')}</strong>
        </FieldRow>
      ) : null}
      {settingsProviderKeyless(provider.adapter) ? null : 'contact_email' in provider ? (
        <FieldRow
          {...recordRow(`provider.${provider.name}.contact_email`)}
          title="Contact email"
          description="Sent to Open Library with each lookup, as it asks."
        >
          {locked ? (
            <span>{provider.contact_email ?? 'Not configured'}</span>
          ) : (
            <FieldInput
              fieldId={`provider.${provider.name}.contact_email`}
              error={fieldError(`provider.${provider.name}.contact_email`)}
              type="email"
              maxLength={254}
              value={provider.contact_email ?? ''}
              onChange={(event) =>
                update((value) => {
                  const item = value.providers[index]
                  if (item && 'contact_email' in item)
                    item.contact_email = event.currentTarget.value || null
                })
              }
            />
          )}
        </FieldRow>
      ) : (
        <FieldRow {...recordRow(secretId)} group={!locked} title="API key">
          {locked ? (
            <strong>
              {view.secrets.find((item) => item.field_id === secretId)?.indicator ??
                'Not configured'}
            </strong>
          ) : (
            <SettingsSecret
              key={view.document.revision}
              saving={saving}
              fieldId={secretId}
              label={`${label} API key`}
              error={fieldError(secretId)}
              view={view}
              pending={secrets[secretId]}
              onChange={(value) => setSecret(secretId, value)}
            />
          )}
          <a
            href={
              provider.adapter === 'google_books'
                ? 'https://developers.google.com/books/docs/v1/using'
                : 'https://hardcover.app/account/api'
            }
            target="_blank"
            rel="noreferrer"
          >
            Get a {label} key
          </a>
        </FieldRow>
      )}
      {provider.enabled && !locked ? (
        <SourceLibraries
          source={provider}
          libraries={draft.libraries}
          saved={base.libraries}
          onToggle={(name, ticked) =>
            update((value) => {
              const item = value.libraries.find((library) => library.name === name)
              if (item) tickSource(item, provider.name, ticked)
            })
          }
        />
      ) : null}
    </div>
  )
}
