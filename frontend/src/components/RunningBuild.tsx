import type { SettingsView } from '../api/http'

/** The foot of Settings: the build that is running, its licence and its source. */
export const RunningBuild = ({ running }: { running: SettingsView['running'] }) => (
  <p className="settings-running">
    <span>
      {running.version !== null
        ? `Version ${running.version}`
        : running.commit !== null
          ? `Unreleased build, commit ${running.commit.slice(0, 8)}`
          : 'Unreleased build'}
    </span>
    <a href={running.licence_url} target="_blank" rel="noreferrer">
      AGPL-3.0-or-later licence
    </a>
    <a href={running.source_url} target="_blank" rel="noreferrer">
      Source code
    </a>
  </p>
)
