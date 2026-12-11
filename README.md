# Noteinator

Talk into your phone, get a searchable lab notebook.

You can't type while wearing gloves or holding a plate. So you either try to remember
what happened and write it up later (you won't), or you record voice memos that pile up
in a folder and never get listened to again. Noteinator takes those recordings and turns
them into structured database entries without you doing anything.

## How it works

One tap on the phone records a note and sends it to the lab server over Tailscale. On the
server, Parakeet transcribes it on the GPU, a local LLM pulls out the distinct points and
files each under a category, and the results go into SQLite with a link back to the
original audio. Nothing leaves the tailnet.

Categories are Observation, Data, Idea, Protocol, ToDo and Maintenance. One rambling
recording usually becomes two or three entries — "I need to split the flasks tomorrow
and also order more pipette tips" is two ToDos, not one note.

Entries are also embedded by a local model, so you can ask the notebook a question in
your own words and get an answer built from the entries that actually bear on it, with
their ids cited. See [Memory](#memory).

A folder watcher runs alongside the upload endpoint, so dropping files into
`incoming_audio/` by any other route (Syncthing, `scp`, whatever) works too.

The transcription model loads when it's first needed and unloads after five idle minutes,
so a service that sits quiet all afternoon isn't holding GPU memory. The first note after
a quiet spell takes about ten seconds longer while it reloads.

## What it's built on

- **Transcription:** `parakeet-tdt-0.6b-v2` via NeMo. Canary-Qwen 2.5B and faster-whisper
  are also wired up if you want to compare.
- **Note extraction:** whatever you've got in Ollama. Anything in the 7–9B range is plenty.
- **Capture:** an iOS Shortcut posting to an HTTP endpoint over Tailscale.
- **Storage:** SQLite, because this is one person's notebook and anything else is overkill.

## Files

```
scribe_v12.py     the service: watcher, upload server, transcription, extraction, DB
extract.py        turns a transcript into notebook entries (shared by scribe and the worker)
classify_note.py  reads a typed note, so it is filed like a recording without being rewritten
asr.py            transcription backends and the idle-unload wrapper
uploader.py       upload endpoint and the phone setup page
compare_asr.py    run several ASR models over your own audio and compare
backfill.py       push an archive of old recordings through the pipeline
stats.py          what's actually in the notebook
app.R             the notebook UI: browse, search, tag, edit, play back
styles.css        styling for the notebook UI
www/fonts/        the notebook's fonts, served locally, with their licences
lit_worker.py     literature pass for flagged notes, and the notebook's Redo button
jobs.py           tracks recordings being processed, so the notebook can show them
demo.py           builds the demo notebook behind the header's Demo button
memory.py         embeds entries so they can be searched by meaning, and related entries found
notebook_query.py what the notebook's Ask box and Related button call
signoff.py        closes out a day and chains its fingerprint to the day before
ask.py            ask your notebook a question, answered from your own entries
noteinator*.service, noteinator-lit.timer   systemd units for all of the above
```

## Setup

```bash
sudo apt install ffmpeg
pip install -r requirements.txt

cp noteinator.env.example noteinator.env
openssl rand -hex 24      # upload token — paste into noteinator.env
tailscale ip -4           # bind address — same
```

Set `OLLAMA_MODEL` to whatever `ollama list` shows, exact name and tag. Anything in the
7-9B range handles this fine. A name that doesn't match returns a 404 and every note
quietly lands in "General".

Start it:

```bash
set -a && source noteinator.env && set +a
python scribe_v12.py
```

From another machine on the tailnet, `curl http://<tailscale-ip>:8765/health` should come
back `{"ok": true}`.

### Running it for real

```bash
cp noteinator.env ~/noteinator.env
mkdir -p ~/.config/systemd/user && cp noteinator.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now noteinator
sudo loginctl enable-linger $USER     # keeps it alive when you log out
```

Logs: `journalctl --user -u noteinator -f`

Note that systemd reads `~/noteinator.env`, not the copy in the repo. Editing the wrong
one and wondering why nothing changed is a rite of passage.

## The phone

Install Tailscale and sign into the same tailnet, then grab the Shortcut:

**[Add the Lab Note shortcut](https://www.icloud.com/shortcuts/dcaf6faab1b44328bd02d80edb62e591)**

It asks for your upload URL on import. Point your camera at the QR code the service prints
on startup, tap to copy, paste it in. Then put it on the Action Button, a Back Tap, or
Siri and you're done.

If you keep Tailscale off to save battery, toggle it around the upload step and give it a
second or two to connect.

## Picking a transcription model

```bash
python compare_asr.py processed_audio/ --backends parakeet canary faster-whisper --limit 12
```

That writes a side-by-side report of every backend over the same files, plus timings. On
real lab speech Parakeet matched Canary at a quarter the size, which is why it's the
default.

The thing benchmarks won't tell you is how a model handles your vocabulary. Parakeet is an
RNN-T and takes no text prompt, so it can't be steered — it hears a long domain term correctly
most of the time and occasionally turns it into a shorter word that sounds like it. Canary and Whisper both accept a
vocabulary hint via `NOTEINATOR_VOCAB`. If domain terms turn out to be what's actually
costing you, that's the tradeoff to revisit.

## Old recordings

```bash
python backfill.py /path/to/old/audio --dest $NOTEINATOR_BASE_DIR/incoming_audio --dry-run
python backfill.py /path/to/old/audio --dest $NOTEINATOR_BASE_DIR/incoming_audio --limit 5
```

Copies, never modifies the source. It strips the archive prefix v10 used to add, and digs
the real recording time out of names like `Audio Recording 2026-02-12 at 6.24.09 PM.m4a`
— without that, every backfilled note gets stamped with whenever those files were last
copied around, which is almost never when you recorded them. Dry run first, always.

## The notebook

`app.R` is where you actually read the thing. Every recording appears as its
transcript, with the entries the LLM pulled out of it folded underneath, your own
tags alongside, and the original audio inline so you can hear what you really said.
It re-reads the database every few seconds, so notes turn up while you're still at
the bench.

It needs R and a handful of packages:

```bash
sudo apt install r-base
Rscript -e 'install.packages(c("shiny", "bslib", "tidyverse", "RSQLite", "DT", "shinyjs", "uuid", "bsicons"))'
```

Then, from the repo directory:

```bash
NOTES_DIR=~/noteinator-data Rscript app.R
```

and open <http://127.0.0.1:3848>. `NOTES_DIR` is the directory holding
`lab_notebook.db` and `processed_audio/` — the same place as `NOTEINATOR_BASE_DIR`.
A fresh clone has no database, so until the pipeline has filed at least one note the
app exits and tells you where it looked.

Audio is served by the app itself under `/audio/`, so playback follows whatever
address you opened the page on and there's no second port to forward.

To read the notebook from another machine, bind it to the Tailscale interface
instead of loopback:

```bash
NOTEINATOR_UI_HOST=$(tailscale ip -4) Rscript app.R
```

Anyone on your tailnet can then read, edit and delete entries — the notebook has no
login of its own, and the tailnet is the only thing in front of it.

### Fixing a misheard word

Click a transcript to correct it. Saving keeps the old wording under **Versions**,
but the notes folded underneath, and any literature search, were made from what
the transcriber *thought* you said. Press **Redo** and `lit_worker.py` rebuilds the
notes from the transcript as it reads now, then searches again; the entry shows a
spinner meanwhile. Tags, attachments and edit history stay put, and nothing is
thrown away: the notes and literature a Redo replaces appear under **Versions**,
below your earlier transcripts. Redo works without OpenClaw too: the notes are
rebuilt and the search is skipped.

### Running the notebook for real

```bash
cp noteinator-ui.service ~/.config/systemd/user/
# point WorkingDirectory at wherever you cloned this, then:
systemctl --user daemon-reload
systemctl --user enable --now noteinator-ui
```

Logs: `journalctl --user -u noteinator-ui -f`

## Literature

The extraction pass also judges whether a note would benefit from a literature
check, and drafts a search query when it would. A worker hands those notes to an
agent, which searches and writes back a short briefing with inline citation
links. The entry then grows a **Literature** button in the notebook. While a note is
waiting for its search or being searched, it shows **Searching…** with a spinner
instead; that gives up after 30 minutes, so a worker that stopped never leaves it
spinning.

The prompt differs by category: an Idea gets asked whether it is already
published and what the nearest prior art is, a Protocol gets asked for validated
published versions, an Observation gets asked whether the effect has been
reported. Each prompt carries a tool budget and a word limit, because an
open-ended "search the literature" sends an agent exploring until it times out.

Each briefing ends with the terms the agent actually passed to the search tool,
and the notebook shows those under the briefing rather than in it. What the agent
searched is not always what it was asked to search, and that is the quickest way
to see why a briefing missed: the card shows the query the extraction pass wrote
at the top, and the agent's own terms at the foot.

The prompt also says how to report an empty database. A search that ran and
matched nothing is a zero, not an unverified result, and the agent is told to
quote the per-database status the search returns rather than guess that a
service is down. Grants, trials and papers are drawn in equal shares, so a
narrow query can fill every slot with papers; the agent is told to spend a call
on grants or trials rather than report the gap.

This part is optional. It needs an [OpenClaw](https://docs.openclaw.ai) gateway
with an agent configured; without one the rest of the pipeline is unaffected --
notes still get flagged, nothing searches them.

```bash
# enable the gateway's OpenAI-compatible endpoint (off by default)
openclaw config set gateway.http.endpoints.chatCompletions.enabled true

# reveal the token -- only prints to an interactive terminal
openclaw gateway auth-token --show
```

Put the gateway details in `noteinator.env`:

```
OPENCLAW_GATEWAY_URL=http://127.0.0.1:18789
OPENCLAW_GATEWAY_TOKEN=<token>
```

That token grants full operator scope on the gateway, so `chmod 600` the file
and keep the gateway on loopback or a tailnet.

The worker asks the agent `grounded-pig` unless `OPENCLAW_AGENT` names another, so
set that to one of your own agents.

```bash
python lit_worker.py --dry-run      # print the prompts, call nothing
python lit_worker.py --limit 3      # process at most three notes
```

`scribe_v12.py` fires the worker whenever it files a flagged note, so results
are usually waiting by the time you open the notebook. `noteinator-lit.timer` is
a backstop for anything whose trigger was missed, not the delivery mechanism.
Set `NOTEINATOR_LIT_TRIGGER=0` to stop scribe starting it.

Any setting the worker wasn't started with is read from `~/noteinator.env` (or the
file `NOTEINATOR_ENV_FILE` names), so it behaves the same whether scribe, the timer
or the notebook's Redo button starts it. Settings already in the environment win.

## Writing a note instead of recording one

**Write**, beside the Ask box, opens a box to type a note. What you type is saved
as both the entry and its transcript, so editing, **Redo** and **Versions** behave
exactly as they do for a recording -- there is just no audio, so no **Play**.

Its category and its literature search are decided the way a recording's are:
`classify_note.py` runs in the background and asks the extraction model to read
the note, while the text itself stays exactly as typed. Pick a category or type
search terms in the dialog and that choice is kept instead, and a search you asked
for is never cancelled by the model deciding otherwise. If the model can't be
reached, the note keeps the category it was given and isn't flagged: a typed note
is never lost and never rewritten.

Either way the literature worker runs afterwards, embedding the note so **Ask**
and **Related** can see it, and searching it if it ended up flagged.

For the times talking isn't an option: a shared room, a long catalogue number,
or someone else at the bench.

## Memory

A notebook you can't search by meaning is a diary. `memory.py` gives every entry
an embedding from a local model, so searching "contamination" finds the entry where
you said "the medium went cloudy overnight" without the words matching.

In the notebook there's an **Ask** box above the feed: type a question, press
Enter, and the answer appears with the entries it came from listed underneath.
Each entry also grows a **Related** button — the other times you said something
like this, from other recordings, with a similarity score.

The same thing from a terminal, with `ask.py`:

```bash
python ask.py "what have I decided about the wash buffer?"
python ask.py --sources "plate reader trouble"        # just the closest entries, no answer
python ask.py -k 15 "everything about the incubator"  # consider more entries
```

The answer is written by the same local model that does extraction, and it is
told to answer *only* from the entries it was handed and to say so when they
don't cover the question. It can still be wrong about what your entries mean --
the cited ids are there so you can check.

The other use is finding entries like a given one, which the notebook UI will
use to surface the earlier times you had the same idea.

Embedding needs a model pulled for it, `bge-m3` unless `OLLAMA_EMBED_MODEL` says
otherwise:

```bash
ollama pull bge-m3
python memory.py --backfill    # embed everything; minutes for a few thousand entries
python memory.py --stats       # counts, and how similar entries actually get
```

After that it keeps itself up to date: the literature worker embeds anything new
or edited each time it runs, and `ask.py` catches up before answering. A Redo or
an edit changes the text, so its embedding is replaced on the next pass. Nothing
leaves the machine -- embedding is an Ollama call like any other.

`--stats` prints counts and the spread of closest-neighbour similarity, no note
text, so it's safe to paste somewhere. Those percentiles are what to judge
"related" against: similarity is relative to how your own notebook is written,
not an absolute scale. **Related** uses `NOTEINATOR_RELATED_MIN` (0.5 by default)
as its floor, and drops entries whose wording is identical to one already listed,
so a thought you recorded twice doesn't fill the list with itself. If Related
feels too strict or too loose, move that number — `--stats` tells you where your
own notebook sits.

Clicking an entry's number -- in **Related**, or in the sources under an **Ask**
answer -- goes to that entry in the feed: it turns to the right page, scrolls to
it and marks it for a few seconds. A category filter or a search that would hide
it is cleared first, and a recording that produced several entries is found by any
of their numbers.

## Watching a recording arrive

The notebook shows a card the moment a recording lands, and moves it along as it
goes: **Receive, Transcribe, Extract, Save**, with the time counting up. When the
notes are saved the card disappears and the entries take its place, highlighted
for a few seconds.

`jobs.py` keeps the card in a `processing_jobs` table that scribe writes as it
works. The row is deleted in the same transaction that saves the notes, so you
never see a card and its finished entries at once, or neither. A recording that
fails keeps its card for fifteen minutes, saying what went wrong, rather than
vanishing. If that table is unavailable the recording is still transcribed and
saved -- showing progress never costs a note.

The notebook polls that small table every 1.5 seconds, separately from the feed,
so a card changing stage doesn't redraw your entries, scroll position or search.

## Showing it to someone

There's a **Demo** button in the notebook's header. Press it and that browser tab
switches to a second notebook full of invented entries; your own is untouched and
still there in any other tab. The header then shows a **Demo** badge, a **Simulate
a recording** button and a way back.

The demo lives at `?demo=1`, so the two are just different addresses of the same
notebook: open your own in one tab and the demo in another, and show the demo on a
projector while your notebook stays private.

**Simulate a recording** walks a pretend recording through all four stages so the
processing card can be seen doing its thing, then saves notes extracted by your
local model from a written-out transcript -- only the audio is pretend, which is
why demo entries have no **Play** button. With no model running it falls back to
prepared notes rather than showing a failure.

Building the demo also embeds its entries with the local embedding model, so **Ask**
and **Related** work there too. If no model is running, the demo still builds and
reads -- Ask is the only part that goes quiet, and entering the demo again once the
model is up fills it in.

The entries are a protein expression and purification project, written for this
purpose: nothing in the demo comes from your notebook. `demo.py` only writes to a
folder it built itself, marked with a `.demo-notebook` file -- it refuses your real
data folder, and any other notebook it can't vouch for.

```bash
python demo.py --build      # rebuild the demo entries (the Demo button does this for you)
python demo.py --where      # which folder it uses, and which is your real one
python demo.py --run        # optional: serve the demo on its own port instead
```

Set `NOTEINATOR_DEMO_DIR` to put the demo notebook somewhere else.

## Seeing what's in there

```bash
python stats.py
python stats.py --days 30
```

Totals, categories, when you record, how much the LLM trims, recent ToDos, and a
month-by-month histogram that makes gaps obvious.

Watch the share of notes filed as **General** — that's the fallback when extraction fails
and the raw transcript gets saved instead. Around 1% is normal and usually just short test
clips. If it climbs, check the service log.

## Configuration

| Variable | Default | |
|---|---|---|
| `NOTEINATOR_BASE_DIR` | cwd | where audio folders and the DB live |
| `NOTEINATOR_ASR` | `parakeet` | `parakeet`, `canary`, `faster-whisper` |
| `NOTEINATOR_IDLE_UNLOAD_MINUTES` | `5` | `0` keeps the model resident |
| `NOTEINATOR_RESTART_ON_IDLE` | — | `1` restarts the process after an idle unload, freeing the last ~1 GB of GPU memory (the CUDA context); uploads fail for that second |
| `NOTEINATOR_UPLOAD_TOKEN` | — | unset disables the upload server entirely |
| `NOTEINATOR_UPLOAD_HOST` | `0.0.0.0` | set this to your Tailscale IP |
| `NOTEINATOR_UPLOAD_PORT` | `8765` | |
| `NOTEINATOR_MAX_UPLOAD_MB` | `200` | |
| `NOTEINATOR_VOCAB` | — | domain terms; Canary and Whisper only |
| `NOTEINATOR_VERBOSE` | — | `1` brings back NeMo's full logging |
| `NOTEINATOR_QR_ASCII` | — | `1` if your terminal mangles the ANSI QR code |
| `NOTES_DIR` | `~/noteinator-data` | notebook UI: where the DB and audio live |
| `OPENCLAW_GATEWAY_URL` | `http://127.0.0.1:18789` | literature: the OpenClaw gateway |
| `OPENCLAW_GATEWAY_TOKEN` | — | literature: gateway token; unset disables the pass |
| `OPENCLAW_AGENT` | `grounded-pig` | literature: which agent to ask |
| `NOTEINATOR_LIT_TRIGGER` | `1` | `0` stops scribe starting the literature worker per note |
| `NOTEINATOR_ENV_FILE` | `~/noteinator.env` | where the worker looks for settings it wasn't started with |
| `NOTEINATOR_UI_HOST` | `127.0.0.1` | notebook UI bind address; your Tailscale IP to share it |
| `NOTEINATOR_UI_PORT` | `3848` | notebook UI port |
| `NOTEINATOR_DEMO_DIR` | `demo-data/` | where the demo notebook lives |
| `NOTEINATOR_DEMO_PORT` | `3849` | port for `demo.py --run`, if you serve the demo separately |
| `NOTEINATOR_DEMO_HOST` | `127.0.0.1` | bind address for `demo.py --run` |
| `OLLAMA_URL` | `http://127.0.0.1:11434/api/generate` | |
| `OLLAMA_MODEL` | — | required; must match `ollama list` exactly |
| `OLLAMA_EMBED_MODEL` | `bge-m3` | memory: which model embeds entries; changing it re-embeds everything |
| `NOTEINATOR_RELATED_MIN` | `0.5` | memory: how similar two entries must be for **Related** to show one |
| `OLLAMA_TIMEOUT` | `180` | seconds |
| `WHISPER_MODEL_SIZE` | `small.en` | faster-whisper only |
| `WHISPER_VOCAB_PROMPT` | — | overrides `NOTEINATOR_VOCAB` for Whisper |
| `PARAKEET_MODEL` | `nvidia/parakeet-tdt-0.6b-v2` | `-v3` is multilingual |
| `CANARY_MODEL` | `nvidia/canary-qwen-2.5b` | |

## Database

```sql
CREATE TABLE lab_notes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp      DATETIME DEFAULT CURRENT_TIMESTAMP,  -- when it was processed (UTC)
    recorded_at    TEXT,                                -- when you actually said it
    category       TEXT DEFAULT 'General',
    content        TEXT NOT NULL,
    raw_transcript TEXT,
    audio_file     TEXT                                 -- filename in processed_audio/
);
```

`needs_lit_search` and `lit_query` are set by the extraction pass; `note_literature`
holds what the agent wrote back, one row per note; its `status` is `searching`
while the agent is working on it, then `ok` or the reason it failed. `redo_request` and
`redo_requested_at` mark a recording queued by the Redo button; the worker clears
them when it's done. `extraction_history` keeps what each Redo replaced (entries,
queries and literature), keyed to the recording's first entry; `entry_history`
keeps earlier transcripts from edits. `note_embeddings` holds one vector per
entry with the model and a hash of the text it came from, which is how edits and
a changed model get noticed; deleting it just means a re-run of `--backfill`.

`processing_jobs` holds the recordings currently being processed, one row each,
deleted as the notes are saved.

`recorded_at` and `audio_file` get added to older databases automatically on first run.
Use `recorded_at` for anything time-based; `timestamp` is processing time in UTC and will
be off by however long the file took to arrive.

## Signing off a day

A notebook is worth more if you can show it hasn't been quietly rewritten.
`signoff.py` closes out a day from the terminal: it records a fingerprint of that
day's entries along with the previous signed day's fingerprint, so each signature
depends on every one before it.

Edit a signed entry afterwards and that day stops matching its signature. Re-sign
an old day to cover that up and every day after it stops matching, which
`--verify` reports as a broken chain. Nothing is locked and nothing is forbidden
-- you can always edit and re-sign -- but the record says what happened.

```bash
python signoff.py                   # today: what's in it, signed or not
python signoff.py --sign --note "ran the split, fridge died"
python signoff.py --verify          # walk every signature in order
python signoff.py --list 14         # the last fortnight
```

The fingerprint covers each entry's id, category, text and recorded time. It does
not cover the transcript, so fixing a misheard word without changing the notes
leaves a signed day intact -- the notes are what you signed. Adding, deleting or
recategorising an entry does change it.

What this does **not** do is prove *when* you signed to anyone else: the timestamp
is your own machine's. It proves the entries haven't changed since, which is the
claim a lab notebook needs. For a trusted date you would publish a chain hash
somewhere outside your control -- a commit, an email, anywhere dated by someone
else.

## What leaves this machine

Very little, and only where you'd expect:

- **Literature searches**, if you set up OpenClaw: the agent sends search keywords
  to the web. Your notes stay here; the agent's model is local.
- **Speech models**, the first time: Parakeet (or Whisper, or Canary) downloads
  from Hugging Face once. After that `asr.py` loads it from the file on disk and
  doesn't contact Hugging Face, including on every reload after an idle unload.
  Hugging Face's usage telemetry is switched off.
- **Ollama models**, when you pull them.

Nothing else. The notebook serves its own fonts (`www/fonts`, SIL Open Font
License, licence beside each file), scripts and styles. Links you click open in
a new tab without telling the other site where the notebook is. Markdown from
the literature agent and the Ask answers is rendered with raw HTML disabled,
images turned into links and only http, https and mailto links kept, so nothing
in a briefing can run or load by itself.

To check the speech model is local: `python3 -c "import asr; print(asr.local_model_source())"`.

## Security

The token travels in the URL query string so the Shortcut only needs one pasted value.
That's fine on a private tailnet, but query strings end up in logs in ways headers don't,
so if you ever expose this beyond Tailscale, switch to `Authorization: Bearer <token>`
— the server accepts both. Don't commit `noteinator.env`.

## Donations

This is free and will stay that way. If it saved you some time and you feel like
throwing something at it:

**BTC:** `bc1qm7ualrt9cchsu3rfr24jrhzwf2scks80qqlpr7`

<img src="docs/btc-qr.png" alt="BTC donation QR code" width="180">

## License

MIT, see [LICENSE](LICENSE).
