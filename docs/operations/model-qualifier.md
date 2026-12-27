# Model qualifier

`scripts/model_qualifier.py` qualifies a candidate model for the four AI
tasks (cover review, description advice, taste profiles and suggestions) on a
frozen case pack: your answers to a fixed set of cases, kept on your Mac. It
is a workbench tool, not part of the installed product. Building, labelling
and sealing the pack send nothing to a model and need no key. A run sends the
pack's cases to the candidate and to today's recommended model for each task,
scores both against your answers, and says whether the candidate passes.
[ADR-0110](../architecture/decisions/0110-qualify-model-families-on-a-private-pack.md)
records the method.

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
runs made before will not match it. The labelling pages are never sealed.

## 4. Preflight

Save your OpenRouter key on its own in a file only you can read, for example
`~/.openrouter-key`, then run `chmod 600 ~/.openrouter-key`. The key is never
printed or written anywhere else. A run that sends nothing to OpenRouter
needs no key (see [Run a local model](#7-run-a-local-model)).

```
uv run python scripts/model_qualifier.py preflight --pack PACK \
    --candidate openrouter:vendor/model-name \
    --tasks cover,description,taste-profile,suggestions \
    --openrouter-key-file ~/.openrouter-key
```

- `--candidate`: the engine and the exact model id. The engines are
  `openrouter` and `llamacpp`, a model on your own Mac (see
  [Run a local model](#7-run-a-local-model)).
- `--tasks`: any of the four, separated by commas.
- `--openrouter-key-file`: your key file. Needed only when a request goes to
  OpenRouter.
- `--spend-cap-usd`: the most the run may spend, $10 unless you say, at most
  $100.
- `--builds`: taste profiles built by each model, 3 unless you say.
- `--cover-vocabulary revised`: send the revised cover questions instead of
  the current ones the app sends.

The preflight makes only OpenRouter's free key and model checks. For a local
candidate it also asks the server what it is serving and reads the model
files. It sends no request that runs a model. It prints the pack, the
candidate, each task's reference, each OpenRouter model's prices, the requests
per task, the most the run can cost and a confirmation code. Requests are
counted by the model that answers them. If the most the run can cost is above
the cap, the preflight says so: the run then stops early if its charges come
near the cap. The code covers the pack, the models, their prices and every
option, so a change to any of them needs a new preflight.

Each reference is read from the app: the recommended cover reviewer, taste
builder and suggestion judge. Description advice is compared with the model
the app's cost evidence measured. The reference judge also judges every taste profile, so profiles
from both builders are judged the same way. On taste profiles the candidate
only builds profiles, so most of that task's requests go to the reference.

## 5. Run

Run the command the preflight printed, with `NEW_FOLDER` replaced by a folder
that does not exist yet. Requests go one at a time, the candidate's and the
reference's in turn, and both see byte-identical inputs. A full run is about
1,300 requests, most of them taste picks, and takes one to two hours with an
OpenRouter candidate. It
prints progress every 25 requests. A full run with the default options costs
about $3 at today's reference prices. The worst case the preflight prints is
several times that, because it assumes every reply is as long as allowed.

The run stops:

- before any request that could pass the cap
- when OpenRouter does not report a charge, or reports more than the
  request's worst case
- after five failures in a row
- when you press Ctrl-C
- when a reply holds your key
- when a local server or its model files change

It never retries, and a stopped run cannot be resumed. A request OpenRouter
refuses (400, 401, 402, 403, 404 or 429) costs nothing. A reply the app
refuses does not stop the run.

`--reference-run RUN` reuses an earlier run's reference replies instead of
asking the reference again. The earlier run must have used the same pack,
reference models, instructions, schemas, cover questions and `--builds`.
Measuring the reference in every run is the default, because a model can
change behind the same name.

The run folder is private, like the pack:

- `plan.json`: the plan the code was made from, and when the run started.
- `requests/`: each request's admitted reply, failure and charge.
- `result.json`: counts only, with no case, text, word, image or title. For a
  local candidate it also names the server build and the model files, by file
  name with no path. It is the only file safe to share.

`score` rebuilds `result.json` from the run folder and the pack, with no
network, and prints the same lines as the run:

```
uv run python scripts/model_qualifier.py score --run RUN --pack PACK
```

## 6. Read the result

The run prints one line per task:

- Passed: every candidate request was answered, the app's own checks admitted
  every reply, and the score is at least the reference's. A tie passes.
- Failed: the app refused a candidate reply, or the score is worse.
- Incomplete: the run stopped, or a request got no answer, so the models
  could not be compared. The line says how many requests were answered. Put
  right what the failures or stop line names, then run the preflight again
  and start a new run. If suggestions is incomplete with neither line, a
  reference taste profile was refused (see below).

Both models are scored on the same cases:

- Cover review counts field errors, so lower is better. A field is one
  cover's answer to one question you did not mark Can't tell. A model's
  `unknown` on such a field is an error. With the current questions, 8 of
  the 11 are scored: those with a revised answer to compare.
- Description advice counts descriptions right: admitted, with the answer you
  expected (or Either), no Must go word, every Must stay word, and a Ready
  answer that meets the app's floor for writing without you.
- Taste profiles and suggestions count picks matched to the art you picked.
  Taste profiles compares each builder's profiles under the reference judge.
  Suggestions compares the two judges under the reference's profiles.
  Keeping the current cover, or abstaining, is right when you kept it.

The difference line is candidate minus reference, with a 95% interval from
10,000 paired resamples over cases. For cover review it counts field errors,
so a positive difference means the candidate made more errors. For
description advice it counts descriptions right, and for taste it counts
percentage points of picks matched, so a positive difference there means the
candidate did better. It is there for information. The verdict
is the plain comparison and sets no margin. With models of equal skill the
candidate passes somewhat more than half the time, and at about 120 held-out
picks a 4-point taste gap is inside the noise. The reference taste builder
and the taste design were chosen on these cases, which favours the reference
slightly.

A reference reply the app refuses counts as wrong for the reference and never
fails the candidate. If a reference taste profile is refused, the reference
judge's picks under it count as wrong for the reference, and suggestions is
incomplete, because the candidate judge has no profile to work from. Reusing
that run with `--reference-run` gives the same result, so start a new run
without it.

`result.json` also holds each task's secondary counts: errors by question,
rare answers hit and missed, words removed and kept, switches and
abstentions.

The failures line uses these codes:

| Code | Meaning |
|---|---|
| `output_rejected` | The model answered, and the app's checks refused the reply. |
| `malformed_response` | The reply was not the JSON the request asked for. |
| `response_too_large` | The reply was larger than the app accepts. |
| `request_rejected` | The app refused to build the request. Nothing was sent. |
| `malformed_request`, `profile_mismatch` | The request did not match the model's settings in the app. Nothing was sent. Report it as a bug. |
| `invalid_key` | OpenRouter refused the key. Check the key in your key file. |
| `quota_exhausted` | The account is out of credit. Add credit to your OpenRouter account. |
| `spend_limit_reached` | The key reached its credit limit. Raise the limit on OpenRouter. |
| `rate_limited` | OpenRouter is limiting requests. Wait a minute, then run the preflight again. |
| `model_unavailable`, `data_policy_refused` | The model is not listed, or your OpenRouter privacy settings do not allow it. Check the model id, or allow the model in those settings. |
| `model_text_only`, `image_limit_exceeded` | The model cannot read images, or takes fewer than the request holds. Leave cover, taste-profile and suggestions out of `--tasks`. |
| `transport`, `unreachable`, `timed_out` | For an OpenRouter request: the connection failed, OpenRouter answered with a redirect, a server error or a reply that broke the protocol, or the answer did not arrive in time. Try again later. |
| `request_refused` | OpenRouter accepted the key but refused the request: it was blocked (moderation, one of your guardrails, or your region), or the app does not recognise the reason (such as a 400). Try again later. |
| `request_refused` or `transport` from a local server | The server did not accept the request. A request longer than the server's context fails this way. Start the server with a larger `-c`. |
| `unreachable` from a local server | The server did not answer. Start it again. |
| `timed_out` from a local server | The answer did not arrive within `--local-deadline-seconds`. Pass a larger value. |
| `server_changed` | The local server, its settings or one of its model files changed, so the run stopped. Start the server as it was, or run the preflight again to qualify what it serves now. |
| `unknown_charge` | A taste request was sent to OpenRouter, but its outcome and charge are unknown. Check the charge in your OpenRouter activity. |
| `key_in_reply` | A reply held your key. It was not saved. Make a new key. |

## 7. Run a local model

The candidate can be a model on your own Mac, served by llama.cpp's
`llama-server`. Name it `--candidate llamacpp:NAME`, where `NAME` is the alias
you gave the server with `--alias`. The app cannot use a local model. A pass
here is evidence for a possible later backend, as
[future reviewer backends](../product/future-reviewer-backends.md) describes.

Requests to the candidate go only to `http` on `127.0.0.1`, `::1` or
`localhost`. Any other address is refused, so the pack stays on your Mac. The
reference models are still OpenRouter models, so a run that measures the
reference sends the pack's cases to OpenRouter as before. With
`--reference-run` and without the taste-profile task, nothing goes to
OpenRouter and no key is needed. The taste-profile task always asks the
reference judge, so it always needs the key.

### Start the server

`brew install llama.cpp` installs `llama-server`. Any GGUF vision model with
its projector file works. The example below is Qwen3-VL 8B Instruct from
`Qwen/Qwen3-VL-8B-Instruct-GGUF` on Hugging Face: a model file of 8.7 GB and a
projector file of 0.75 GB.

```
mkdir -p ~/models
curl -L -o ~/models/Qwen3VL-8B-Instruct-Q8_0.gguf \
    https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF/resolve/main/Qwen3VL-8B-Instruct-Q8_0.gguf
curl -L -o ~/models/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf \
    https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF/resolve/main/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf
```

```
llama-server -m ~/models/Qwen3VL-8B-Instruct-Q8_0.gguf \
    --mmproj ~/models/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf \
    --alias qwen3-vl-8b --host 127.0.0.1 --port 8080 -c 81920 -np 1
```

`-c` is the context size in tokens. `-np 1` gives the one request the whole
context: requests go one at a time. With this model, a context of 81,920
tokens needs about 12 GB of memory for the server's cache, on top of the
9.5 GB of model and projector files. That is about 22 GB in all, an estimate
that is not measured on a Mac, so use a Mac with 32 GB of memory or more. On
a Mac with less, use a smaller model. Leave the server running in its own
Terminal window until the run ends.

### Options

- `--local-server URL`: the server's address, `http://127.0.0.1:8080` unless
  you say. Only `http` on `127.0.0.1`, `::1` or `localhost`, with no path.
- `--local-projector-file PATH`: the projector file you started the server
  with, the one after `--mmproj`. The preflight reads it to record its size
  and SHA-256. Needed when cover, taste-profile or suggestions is in `--tasks`.
- `--local-deadline-seconds N`: how long one request to the server may take,
  600 unless you say, from 30 to 3600.

`--openrouter-key-file` is needed only when a request goes to OpenRouter.

### What the preflight prints

The preflight asks the server what it is serving and reads the model file the
server names, so the server must run on the same Mac with files you can read.
It prints the server build, the model file's name, quantisation, size and
SHA-256, the projector file, the context size and the slot count. When no
request goes to OpenRouter it also prints "Nothing goes to OpenRouter: every
request goes to your own server."

The preflight also records the server's chat template, the text llama.cpp
uses to turn each request into the model's prompt. It does not print the
template, and it records only the template's SHA-256. A server that reports
no chat template is refused as one this tool cannot read. A model or
projector file that changes while the preflight reads it is refused too.
Wait until any download or copy of the file has finished, then run the
preflight again.

What the preflight prints and the template's SHA-256 go into `plan.json`,
`result.json` and the confirmation code, with file names only and no paths.
A different model file, projector file, chat template or server setting
needs a new preflight.

Requests to the server cost nothing, and the spending cap counts only
OpenRouter requests. Each request to the server uses temperature 0 and seed 0
and asks for the app's reply schema as the server's structured output. The
app's own checks then admit or refuse each reply, as for any other model.

### If the server changes

Before every request to it, the run checks that the server still reports the
same model, build, settings and chat template. It also checks that the model
and projector files are the files the preflight read, with nothing changed
since. A file that was replaced or edited stops the run even if it has the
same size and modification time. So does a file that was moved, or one whose
permissions changed. Any change stops the run with `server_changed`. If the
server changed, start it again as it was. If a file changed, run the
preflight again to qualify what the server serves now.

### One sitting

A first local run also measures the reference on OpenRouter, so it needs your
key. A full run costs about $3 at today's reference prices. These steps use the
example model and a pack with cover and taste cases. Add `description` to a
`--tasks` list only if your pack has labelled descriptions.

1. Start the server with the command above and wait until it says it is
   listening.
2. Run the preflight for cover review. It is the short part: 60 cover cases,
   about 120 requests, the reference's on OpenRouter.

   ```
   uv run python scripts/model_qualifier.py preflight --pack PACK \
       --candidate llamacpp:qwen3-vl-8b \
       --tasks cover \
       --local-projector-file ~/models/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf \
       --openrouter-key-file ~/.openrouter-key
   ```

3. Check the model file, the projector file, the context size and the largest
   request it printed.
   Then run the command it printed, with `NEW_FOLDER` replaced by a folder
   that does not exist yet.
4. Run the preflight for the taste tasks. They are most of the requests: the
   candidate builds 3 profiles and makes about 360 judgements.

   ```
   uv run python scripts/model_qualifier.py preflight --pack PACK \
       --candidate llamacpp:qwen3-vl-8b \
       --tasks taste-profile,suggestions \
       --local-projector-file ~/models/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf \
       --openrouter-key-file ~/.openrouter-key
   ```

   Check the number of images in the largest request it printed. Multiply it
   by 620 and add 8,000. If the result is more than the `-c` you started the
   server with, stop the server and start it again with a larger `-c`. Then
   run this preflight again before you run anything.

5. Run the command it printed, with another new folder.
6. Read each run's result lines as [Read the result](#6-read-the-result)
   says. Each run folder has its own `result.json`.

To run all three in one go instead, use
`--tasks cover,taste-profile,suggestions` in one preflight. A later local
candidate can pass `--reference-run RUN` for each of these runs to reuse its
reference replies. Cover review then needs no key.

### Long requests and a slow server

The preflight prints how many images the largest request to the server holds.
A cover image of 320 by 480 was about 620 prompt tokens with a 2B Qwen3-VL
model, so set `-c` to about 620 tokens for each of those images plus 8,000 for
the instructions and the reply (an estimate for other models). A taste-profile
build can send up to 100 images, about 70,000 tokens, and a larger context
needs more memory. A request longer than the server's context fails, and the
run shows it as a `transport` failure. Stop the server, start it with a larger
`-c`, and run the preflight again.

On 4 CPU cores with no GPU, the same 2B model took about 45 seconds for a
request with one cover and about 160 seconds for one with three. A Mac with
Apple silicon should be much faster, but that is not measured. A request the
server does not answer within `--local-deadline-seconds` is `timed_out`. Pass
a larger value, up to 3600, and run the preflight again. The run never
retries, and five failures in a row stop it.
