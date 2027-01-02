# Mechanical Librarian

Keeps the metadata and covers of an Audiobookshelf ebook and audiobook library correct.

[Latest release](https://github.com/atabbott/mechanical-librarian/releases/latest), [install guide](#install), [licence: AGPL-3.0-or-later](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/library-dark.png">
  <img alt="Library with Pride &amp; Prejudice (Complete and Unabridged) open. The title needs your choice: keep the current title, or choose Pride and Prejudice from Open Library or Pride and Prejudice: A Novel from Google Books. A note says the sources disagree." src="docs/images/readme/library-light.png">
</picture>

Mechanical Librarian runs as one container beside [Audiobookshelf](https://www.audiobookshelf.org/). It reads your ebook and audio files, asks public catalogues about each work and decides each field separately. It writes only through Audiobookshelf's API, then reads the value back to confirm it.

## How it decides

Fixed rules make the routine choices, so the same evidence gives the same answer. A field is decided automatically only when the option chosen has passed qualification, which measures it against real libraries. Every other field goes to Attention, the queue of fields that need your choice. Attention puts the options side by side, with the sources behind each one.

Nothing is written to a library until you give write permission for that library. Before each write, Mechanical Librarian checks that the work has not changed since it looked. If someone edited the work in the meantime, it writes nothing and says why. A choice you made comes back as a question.

An AI model from Anthropic, OpenAI or OpenRouter is optional. With one connected, Mechanical Librarian has it review covers for defects and give description advice. A taste profile learns which covers you prefer from the ones you pick, and suggests switches. The model never receives your Audiobookshelf API key and cannot write.

## Screens

Screenshots use public-domain books.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/covers-dark.png">
  <img alt="Covers suggesting a switch for Frankenstein. The current cover is 160 × 240 px from Audiobookshelf and is marked Under 300 px. The suggested cover is the same edition at 600 × 900 px from Open Library." src="docs/images/readme/covers-light.png">
</picture>

Covers compares every cover found in your files and the catalogues. It suggests a switch when the current cover is under 300 px, is the wrong shape, names another book, or has a sharper copy of the same edition. Each cover is shown whole, and you can choose any readable one.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/policy-dark.png">
  <img alt="Library policy, Identity section. Title and subtitle, authors and narrators, and language each have a setting of Automatic, Ask me or Ignore, and an option. A bar at the bottom has the steps Validate, Preview and Activate." src="docs/images/readme/policy-light.png">
</picture>

Policy sets each field to Automatic, Ask me or Ignore. Validate and preview checks a change and shows what it would do before you activate it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/activity-dark.png">
  <img alt="Activity, with the list headed Ledger filtered to Your choices. Title changes for Alice in Wonderland and Moby-Dick and a cover switch for Frankenstein each show Accepted and Verified. A title choice for Pride &amp; Prejudice (Complete and Unabridged) shows Accepted, then Asked again." src="docs/images/readme/activity-light.png">
</picture>

Activity lists every change and whether the read-back matched. Your choices and automatic choices are both in Events, each under its own filter. One choice here was asked again: the work was edited in Audiobookshelf after the choice, so Mechanical Librarian wrote nothing.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/phones-dark.png">
  <img alt="Three phone screens: the Pride and Prejudice title question, the Frankenstein cover comparison and the Activity list headed Ledger, filtered to Your choices" src="docs/images/readme/phones-light.png">
</picture>

Every screen works on a phone and by keyboard, in light and dark themes. The workspace is built to WCAG 2.2 AA and is usable with text at 200%.

## What it covers

The fields are title and subtitle, authors and narrators, series, publication date, publisher, language, description, genres, tags, ISBN, ASIN and cover.

For ebooks it reads the EPUB package, or the AZW3 or MOBI file header, and asks Hardcover, Open Library, Inventaire, Google Books and iTunes Search. For audiobooks it reads the audio files' tags and chapters and asks Audible, Audnexus, AudioSilo, Hardcover and Open Library. You can switch each source off in setup or in Settings.

Duplicates lists the works your library holds more than once and which copy to keep. It is read-only and removes nothing.

## What it never does

- Edit your ebook or audio files. Media folders are mounted read-only.
- Edit Audiobookshelf's database. Every change goes through its API.
- Write to a library where writes are off.
- Give an AI model your Audiobookshelf API key or a way to write.
- Run destructive work unattended.

## Install

Install with Docker Compose, from the release bundle. You need:

- a Linux amd64 machine with Docker Engine 25 or newer and Docker Compose 2.24.4 or newer
- Audiobookshelf 2.26.0 or later, and an API key for it
- your ebook and audiobook folders, readable on the Docker host

The bundle runs the published image, so nothing is built from source.

`compose.yaml` is the only file you edit.

1. From the [latest release](https://github.com/atabbott/mechanical-librarian/releases/latest), download `mechanical-librarian-<version>-bundle.tar.gz` and `SHA256SUMS` into one folder. Check the download there, then unpack it. Replace `<version>` with the release's version.

   ```text
   sha256sum --ignore-missing -c SHA256SUMS
   tar xzf mechanical-librarian-<version>-bundle.tar.gz
   cd mechanical-librarian-<version>
   ```

   The check prints `mechanical-librarian-<version>-bundle.tar.gz: OK` when the download matches the release.

2. Set the address. As supplied, the service answers at `http://localhost:8080`, for a browser on the Docker host. To open it from another machine, change the `ports` line and `ML_ORIGIN` together. For a host at `192.0.2.10`:

   ```yaml
   ports:
     - "192.0.2.10:8080:8443"
   environment:
     ML_ORIGIN: http://192.0.2.10:8080
   ```

   Plain HTTP sends your password unencrypted, so use it only on a network you control. For HTTPS, see [Network access](docs/operations/deployment.md#network-access).

3. Add each media folder in two places. Under `volumes`, a read-only line: the folder on the Docker host, a colon, its path in the container, then `:ro`. Under `environment`, an `ML_MOUNT_<NAME>` line: the path Audiobookshelf reports for the folder, a colon, then the same path in the container.

   ```yaml
   volumes:
     - mechanical-librarian-data:/data
     - /srv/media/books:/media/books:ro
   environment:
     ML_ORIGIN: http://localhost:8080
     ML_MOUNT_BOOKS: /library/books:/media/books
   ```

4. Start it:

   ```text
   docker compose up -d
   ```

   If the container does not start, `docker compose logs mechanical-librarian` names the setting it could not use.

5. Print the setup claim token:

   ```text
   docker compose exec mechanical-librarian cat /data/private/setup-claim-token
   ```

6. Open `http://localhost:8080`, or the address you set, and enter the claim token.

Setup has five steps before Start:

1. Create a password.
2. Connect Audiobookshelf.
3. Choose libraries. Setup finds their folders on the read-only mounts.
4. Choose metadata sources.
5. Add an AI model, if you want one.

After you change `compose.yaml` later, run `docker compose up -d` again. `docker compose restart` keeps the old values.

`INSTALL.md` in the bundle and [Media mounts](docs/operations/deployment.md#media-mounts) have the rules for mounts. The image is signed and comes with a software bill of materials.

To upgrade, start the new release. It keeps your settings, choices, write permissions and history, and takes a restore point first when it has to change the stored data. [Upgrades](docs/operations/upgrades.md) has the detail.

## Help

- Ask a question in [discussions](https://github.com/atabbott/mechanical-librarian/discussions).
- Report a defect in [issues](https://github.com/atabbott/mechanical-librarian/issues).
- Report a vulnerability privately, as [SECURITY.md](SECURITY.md) describes.
- Read [how choices are made](docs/product/automation-policy.md), the [changelog](CHANGELOG.md), the [roadmap](docs/product/roadmap.md) or [contributing](CONTRIBUTING.md).

## Licence

[AGPL-3.0-or-later](LICENSE). The workspace bundles the Inter typeface under the [SIL Open Font License 1.1](LICENSES/Inter-OFL-1.1.txt).
