# Contributing

## Documentation discipline

**Every functional change updates its documentation in the same change.** Not in a
follow-up, not "later" — docs that lag the code are worse than no docs, because they are
confidently wrong.

### If you change X, update Y

| Change | Update |
|---|---|
| An API endpoint (`src/core.py`, `_ApiHandler`) | README *Local Control API* table · `src/shub_ctl.py` if it needs a subcommand · CHANGELOG |
| A UI feature, setting, or extension behaviour | README *Features* / *Usage* · CHANGELOG |
| Recording internals — `hls_relay.py`, `recorder.py`, any resolver, ffmpeg flags | `docs/RecordingLogics.md` · CHANGELOG |
| A new or removed dependency | `requirements.txt` · README *Requirements* · CHANGELOG |
| Platform behaviour you discovered by testing | `docs/RecordingLogics.md` — record the observation *and its date* |

Always add a `docs/CHANGELOG.md` entry under `## [Unreleased]`, categorised
`Added` / `Changed` / `Fixed`, written for a user rather than a reviewer.

## Validating a change

```bash
python -m py_compile src/*.py
node --check extension/Chromium/popup.js
```

Run both before you call anything done. For recording changes, a clean compile proves
close to nothing: record a real stream from the affected platform and confirm with
`ffprobe` that the file has a video stream at the expected resolution and a sane duration.
A file ffmpeg exits 0 on can still be unplayable.

## House rules

- **Never call a modal from the API path or any background-triggered code.** It blocks the
  UI thread and freezes the app. Use the no-dialog `_api_*` variants.
- **Resolvers return a manifest URL. They never download.** The relay owns every byte —
  that is what keeps prefetching, quality pinning and metering uniform across platforms.
- **`is_live()` is tri-state.** `None` means the check failed and must never be treated as
  offline. See `docs/RecordingLogics.md`.
- **Keep the two extension builds in sync.** `extension/Chromium/*.js` and
  `extension/Firefox/*.js` differ only in `chrome.` vs `browser.` lines. The sole exception
  is `contextMenus.removeAll`, which is promise-based on Firefox and callback-based on
  Chromium.
- **Don't hardcode a platform's container.** Twitch serves both fMP4 and MPEG-TS depending
  on the channel; detect it via `hls_relay.stream_container()`.
- **Don't lowercase YouTube identifiers.** Handles and `UC…` channel ids are
  case-sensitive.

## Releases

Work accumulates under `## [Unreleased]`; don't bump a version per change. To cut a
release: move `[Unreleased]` into `## VX.Y — <date>`, reset `[Unreleased]`, commit, then

```bash
git tag -a vX.Y -m "StreamingHub vX.Y"
```

Never move or delete a tag that has already been pushed.
