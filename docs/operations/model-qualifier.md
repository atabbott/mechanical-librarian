# Model qualifier

`scripts/model_qualifier.py` qualifies a candidate model for the four AI
tasks (cover review, description advice, taste profiles and suggestions) on a
frozen case pack: your answers to a fixed set of cases, kept on your Mac. It
is a workbench tool, not part of the installed product. This page covers
building, labelling and sealing the pack. Nothing here sends anything to a
model or needs a key.

The pack is one private folder (owner-only: folders 700, files 600). It holds
covers from your library, provider descriptions and your answers, so it never
leaves your Mac. Its layout and file formats are described at the top of
`scripts/qualifier_pack.py`.

## 1. Build the pack

Each builder adds one part to the same folder. Pass a new or empty folder, or
the pack folder you are building. A part that already exists is refused, so
build into a new folder to start again. Each builder prints the cases it kept,
what it left out and why.

### Cover review cases

```
uv run python scripts/model_qualifier.py pack covers \
    --packets PACKETS --previews PREVIEWS --labels LABELS --out PACK
```

- `PACKETS`: the cover packet set the October cover bake-off built (one
  packet document and medium per case).
- `PREVIEWS`: the folder of transport previews it read, named by their
  SHA-256.
- `LABELS`: the labels file the October labelling workbench saved, or the
  adjudicated overlay of it. The overlay with the latest conventions is the
  better choice.

Every packet must still pass the app's current cover packet check. A case
whose packet is refused or whose preview is missing is left out, never
repaired. It keeps 60 cases (`--cases N` to change), cases with a rare flag
(placeholder, tie-in, other language, prominent promotion, format marking)
first. Your earlier flags fill in answers on the sheet where they map to a
question. You check every cover yourself.

### Taste cases

```
uv run python scripts/model_qualifier.py pack taste \
    --cases SELECTION --previews PREVIEWS --out PACK
```

- `SELECTION`: the case file the October taste selection study wrote (your
  pick, each image's size and art group).
- `PREVIEWS`: the transport preview folder, as above.

25 complete cases become the calibration picks a profile is built from
(`--calibration N`, at most 25). Every other complete case with another art to
suggest is held out for judging, unless your pick is beyond the 12 covers a
suggestion can show. Your October picks are the answers, so taste
needs no new labelling. These cases were also used to choose the reference
taste builder and the taste design, which favours the reference slightly.

### Description cases

Copy the app's database first, as step 1 of the
[cover observation smoke](cover-observation-smoke.md#1-copy-the-data) shows
(only `application.sqlite3` is needed), then:

```
uv run python scripts/model_qualifier.py pack descriptions \
    --database COPY/application.sqlite3 --out PACK
```

It opens the copy read-only and takes 50 works (`--cases N`), half with two or
more provider descriptions when the copy has enough, as the app would send them.
`--cleanup` sets the cleanup choices the cases are sent with: any of
`marketing`, `sales` and `praise`, separated by commas (all three by default,
as in the app). Delete the copy afterwards.

## 2. Label

```
uv run python scripts/model_qualifier.py label covers --pack PACK
uv run python scripts/model_qualifier.py label descriptions --pack PACK
```

Each command writes a page into `PACK/labelling/` and prints its path. Open it
in Chrome or Firefox. The pages make no network requests and show no model
answer. Your answers save in the browser as you go, so you can stop and come
back. If the sheet says it is not keeping your answers, use another browser.

- On the cover sheet, answer the 11 questions for each cover from the image
  alone, then tick Checked. Answers carried from your earlier flags are filled
  in. "Flagged earlier" marks a question you flagged then that still needs
  your answer. "Can't tell" means the question is not scored for that cover.
- On the description sheet, select words and press Must go (no rewrite may
  keep them) or Must stay (every rewrite must keep them), or the G or S key.
  Then choose the answer you expect from the adviser: Ready to write, Needs
  you, or Either. A selection widens to whole words. At most 20 entries a
  list.

Press Save answers, then import the file it downloaded. Save answers puts
only checked covers in the file. If an earlier file is there, your browser
adds a number to the new file's name, such as `cover-answers (2).json`.
Import the newest one.

```
uv run python scripts/model_qualifier.py answers covers \
    --pack PACK --file ~/Downloads/cover-answers.json
uv run python scripts/model_qualifier.py answers descriptions \
    --pack PACK --file ~/Downloads/description-answers.json
```

Import refuses a file saved from another pack's sheet, one changed after the
sheet saved it, and a word that is not in its description. Importing again
replaces the earlier answers, so save from the sheet whenever you have done
more and import the new file.

Load answers file reads a saved file back into the sheet. Use it to carry on
in another browser, or after the browser has lost what it kept.

## 3. Seal

```
uv run python scripts/model_qualifier.py pack seal --pack PACK
```

Sealing checks every case again with the app's own checks, refuses a pack
with cases still unanswered, and writes `PACK/pack.json`: the digest of every
file. It prints the case counts and the pack digest. If you change answers or
add a part afterwards, import them and seal again. The digest changes, and
runs made before will not match it. The
labelling pages are never sealed.
