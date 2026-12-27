# Install Mechanical Librarian {{version}}

This folder runs the published image `{{image}}` with Docker Compose.

## Requirements

- A Linux amd64 Docker host.
- Docker Engine 25 or newer and Docker Compose v2.24.4 or newer.
- An Audiobookshelf server, 2.26.0 or later, and an API key for it.
- Your ebook and audiobook folders, readable on the Docker host.

## Check the download

Do this check in the download folder, not in this unpacked folder. The
download folder is the one that holds
`mechanical-librarian-{{version}}-bundle.tar.gz` and `SHA256SUMS`. It is
one level above this folder. Run this there:

```text
sha256sum --ignore-missing -c SHA256SUMS
```

`SHA256SUMS` lists every file in the release, not only the bundle. You
need only the bundle and `SHA256SUMS`. The `--ignore-missing` option skips
the release files you did not download.

It prints `mechanical-librarian-{{version}}-bundle.tar.gz: OK` when the
download matches the release. On any other result, delete both downloaded
files and the `mechanical-librarian-{{version}}` folder, and download both
files again.

`FAILED` means the bundle does not match the release. `no file was
verified` means `SHA256SUMS` has no line for the bundle under its current
name. On macOS, the built-in `sha256sum` prints nothing in that case and
reports success, so treat no output the same way. You likely downloaded
the wrong `SHA256SUMS` or renamed the bundle.

## Install

`compose.yaml` is the only file you edit. Run every command below in this
folder.

1. Set the address. `ML_ORIGIN` in `compose.yaml` is the exact address your
   browser uses to open Mechanical Librarian. As supplied it is
   `http://localhost:8080`, which works for a browser on the Docker host. To
   open it from another machine, change the `ports` line and `ML_ORIGIN`
   together. For a host at `192.0.2.10` (replace with your address):

   ```yaml
   ports:
     - "192.0.2.10:8080:8443"
   environment:
     ML_ORIGIN: http://192.0.2.10:8080
   ```

   That address is plain HTTP, which sends your password unencrypted. Use it
   only on a network you control. For HTTPS, see
   [Network access](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#network-access).

2. Add each media folder in two places in `compose.yaml`. Each place has a
   commented example line to copy.

   Under `volumes`, a read-only line: the folder on the Docker host, a colon,
   its path in the container, then `:ro`.

   ```yaml
   volumes:
     - mechanical-librarian-data:/data
     - /srv/media/books:/media/books:ro
   ```

   Under `environment`, an `ML_MOUNT_` line: the path Audiobookshelf reports
   for the folder, a colon, then the same path in the container.

   ```yaml
   environment:
     ML_ORIGIN: http://localhost:8080
     ML_MOUNT_BOOKS: /library/books:/media/books
   ```

   When Audiobookshelf runs in Docker, the path it reports is the one inside
   its own container, not the folder's path on the host. Give each folder its
   own name after `ML_MOUNT_`, starting with a letter, in capital letters,
   digits and underscores, such as `ML_MOUNT_AUDIOBOOKS`. Setup checks each
   library's folders against these lines.
   [Media mounts](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#media-mounts)
   has the rules.

3. Start it:

   ```text
   docker compose up -d
   ```

   If the container does not start, `docker compose logs mechanical-librarian`
   names the setting it could not use.

4. Print the setup claim token:

   ```text
   docker compose exec mechanical-librarian cat /data/private/setup-claim-token
   ```

5. Open `http://localhost:8080`, or the address you set in step 1. Setup asks
   for the token first.
   [First-run setup](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#first-run-setup)
   lists its steps.

After you change `compose.yaml` later, run `docker compose up -d` again to
apply the change. `docker compose restart` keeps the old values.

Mechanical Librarian writes nothing to Audiobookshelf until you allow writes
for a library in Activity.

Stop it with `docker compose down`. Adding `-v` deletes everything it has
stored. Every release folder on this host shares that data, so `-v` in any
of them, an old one included, deletes it. Before you install a later release,
read
[Upgrades](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/upgrades.md)
and
[Backups and recovery](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/backups-and-recovery.md).
