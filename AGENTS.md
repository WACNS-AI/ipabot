# AGENTS.md

Notes for coding agents (and people) working on this repo. **The repo is public:** never write a
server address, SSH key file name, personal name or e-mail, user id or token into any file, test,
log line or CI output. Log lines carry sizes, seconds and the random job id only.

## What this is

ipabot: a private Telegram bot that patches iOS apps (`.ipa`) with the cyan tool (inject tweaks, change
name/version/bundle id/icon, remove extensions, fake-sign). User-facing text never names the tool.
It runs as its own Docker Compose project next to a website on one small arm64 server. See README.md
for the full picture.

## Layout

| Path | What |
|---|---|
| `bot/main.py` | aiogram app: allow-list, uploads, the one-panel UI, queueing, delivery (with the icon thumbnail), reply to start, Patch again, the tweak library, presets, reply commands, janitor loop |
| `bot/ui.py` | every user-facing string and view (pure functions, no I/O) |
| `bot/janitor.py` | deletes old job folders, week-old Patch again recipes and the Bot API cache (never the tweak library or the presets) |
| `bot/appinfo.py` | reads Info.plist out of the `.ipa` for the app card (display only), and finds known injected items by member name |
| `common/jobqueue.py` | the file-based queue shared by bot and worker (`<job>/job.json`, `status.json`) |
| `common/options.py`, `common/plistcheck.py` | option validation, plist checks (shared) |
| `common/commands.py` | reply commands: library and preset command names, the reserved list, the option-command table, the message tokenizer (stdlib only) |
| `worker/run.py` | picks queued jobs, runs cyan with a watchdog, writes status, stages and timings |
| `worker/safety.py` | checks every input before cyan runs |
| `worker/preflight.py` | checks on the patched `.ipa` after cyan succeeded (read-only, bounded Mach-O parsing): `warnings` on the DONE status only; never fails a job. `arm64e` fires for a fat arm64+arm64e binary with Thin off (detail "") and for an arm64e-only binary whatever Thin is (detail `ARM64E_ONLY`, mirrored in `bot/ui.py` for its own tip) |
| `worker/thumb.py` | the app's icon as `out/thumb.jpg` (CgBI PNG decode in stdlib, Pillow for the JPEG); best effort, never fails a job |
| `deploy/compose.yml`, `deploy/setup.sh` | what runs on the server, and the deploy script |
| `tests/` | unit tests, `smoke_bot.py` (bot against a fake Bot API), `e2e_worker.py` (real worker image) |
| `scripts/check.ps1`, `scripts/check.sh` | one-command local check |

## The three containers

- `telegram-bot-api`: Telegram's local Bot API server (files up to 2 GB). The only one with internet.
- `bot`: long polling through it, internal network only. Never runs cyan.
- `worker`: runs cyan on one job at a time, `network_mode: none`, 2 GB memory, 1 CPU.

`bot` and `worker` run as uid 101 with `cap_drop: ALL`. `telegram-bot-api`'s entrypoint starts as
root with CHOWN/SETUID/SETGID added back, chowns its dir and drops to uid 101; do not add `user:` to
it or remove its `cap_add`. All three have a read-only root, `no-new-privileges` and
`cpu_shares: 256` (the website keeps the default 1024 and wins when the CPU is busy). The worker's
`stop_grace_period` is `JOB_TIMEOUT_SEC` + 60 s (11m by default, set by `setup.sh`) so a deploy lets
the running job finish.

## Run the checks

Plain Python 3.11+ is enough for most unit tests; the UI tests and the smoke test need
`aiogram==3.34.0`. The scripts make a git-ignored `.venv`, install aiogram and run everything:

- Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/check.ps1`
- Linux / WSL: `bash scripts/check.sh` (needs `python3-venv`; without it, it runs the stdlib tests
  only, prints `check: PARTIAL` and exits 3)

By hand: `python -m unittest discover -s tests -t .` and `python tests/smoke_bot.py .`.
Some worker tests are POSIX-only and skip on Windows; `tests/e2e_worker.py` runs only in CI.

## PR flow

1. Branch from `main`; one topic per PR.
2. CI must be green. Branch protection requires exactly these check names: `test`, `build`, `e2e`.
   Never rename those jobs.
3. The owner reviews and merges. Agents do not merge.
4. A merge to `main` deploys (`deploy` job: build arm64 images, push, run `setup.sh` on the server).
   The deploy waits up to `JOB_TIMEOUT_SEC` + 60 s (11 minutes by default) for queued and running
   jobs and in-flight uploads. By hand, skip the wait with `sudo /opt/ipabot/setup.sh <tag> --force`
   or `sudo FORCE=1 /opt/ipabot/setup.sh <tag>`; `FORCE=1 sudo ...` does not work (sudo drops it).

## Gotchas we already hit

- **LIEF** must be the `manylinux_2_33` aarch64 wheel; the `manylinux2014` build segfaults on arm64.
- **cyan's launcher sets its own `PYTHONPATH`.** The worker runs cyan with a minimal environment, so
  do not rely on anything inherited.
- **`lipo` needs `libllvm14`** in the worker image.
- **Smoke tests:** keep refused request objects alive. Python reuses `id()` of freed objects, so a
  new request could be counted as refused (this was a real flake).
- **`gh run view --log` serves cached logs.** Read job logs from the API
  (`gh api repos/<owner>/<repo>/actions/jobs/<id>/logs`).
- **Artifacts:** download with `curl` and an auth header (`gh api` corrupts zips), and never send the
  token on to the storage redirect.
- **`parse_mode` HTML is global.** Escape every dynamic value through `ui.e` (or `_short`).
- **`callback_data` is at most 64 bytes.**
- **The website shares the server.** Never run `docker ... prune`, never touch the `kingshot`
  project or `/opt/kingshot`, keep every ipabot image tagged.
- **The Bot API data dir is named after the token.** Files in flight sit in
  `<BOT_API_DIR>/<token>/temp/` (the bot reads their sizes for the download percentage). Never log
  or show any path, file name or error text from under that dir; log sizes and exception types only.
- **.deb data members may be .lzma/.xz/.zst/.bz2:** the worker image needs `xz-utils`, `zstd` and
  `bzip2`, and a job that sent tweaks but injected nothing must fail (reason `nothing_injected`); the
  real case was iOSGods' official jailed iGameGod `.deb`.
- **Telegram file ids are capabilities.** Reply to start, Patch again and the tweak library keep
  them in `job.json` (`sources`), `<jobs>/.recipes/<uid>.json` and `<jobs>/.library/<uid>.json`
  only; never log or show one, and never put one in `ui.Ctx` or a callback (library items are
  addressed by a random 6-hex id). `sweep_jobs` must skip `.recipes` (`sweep_recipes` expires it
  after 7 days) and `.library` (never expired), and Patch again's button handler works on the
  recipe, because its job folder is already deleted when the button is pressed.
- **Thin by default:** adding a `.deb`/`.dylib`/`.zip` turns `thin` on unless its key is in
  `spec["touched"]` (options the user set by button in this job); the recipe carries `touched`
  (an older recipe without it counts Thin as set by hand, so Patch again keeps its Thin choice).
- **Reply commands:** a text made only of `/name` tokens (max 20) is a command message
  (`common/commands.tokenize`); it wins over an open value prompt, but the rename prompt (✏️ in
  📚 Library, `Session.awaiting` code `c`) takes the next text when it is a single `/name`. A command
  message naming two or more different commands is routed to `on_text` by a filter registered
  before the `Command(...)` handlers, so `/cancel /igg` never cancels: `/start /help /status /cancel
  /library` inside a list are reported as "only on its own" and block a start. A start waits (lock
  released, up to `COMMANDS_WAIT_SEC`) for the `.ipa` and anything already in `s.pending`, then checks
  that each awaited item really arrived. Library
  items carry `cmd` in `<jobs>/.library/<uid>.json`; `load_library` derives a missing, invalid,
  reserved or duplicate one from the file name and writes the file back once. A replaced item (same
  name, new size) keeps its `cmd`. As a reply to an `.ipa` with no staging job, the job starts at
  once only if every name was known, every tweak was fetched and `/randomid` found a bundle ID;
  library fetches are awaited one by one (reserved in `s.pending` first, lock never held across a
  download). Never log command names or message text. Commands map only to the owner's own library
  items and ipabot's existing options: no built-in tweak catalog.
- **Presets** live in `<jobs>/.presets/<uid>.json` (0600, atomic, at most 10, `sweep_jobs` skips
  it): name, `cmd`, options (never `name`/`version`/`bundle_id`: `APP_KEYS` are per-app), `touched`,
  library item ids (with their names as `labels`, for the "couldn't add" notice), bundle ids (one
  preset per app) and a `default` id. Never a file id. A replaced library item (same name, new size)
  keeps its id so presets still point at it. Auto-apply runs only for a new `.ipa` panel (upload,
  forward, reply to start: `receive_ipa(auto_preset=True)`), never for Patch again or a reply
  command message, nor when a command message or a preset button already set the job up while its
  `.ipa` was arriving (`spec["own_setup"]`, checked in `auto_preset`). Applying sets `touched` from
  the preset, so a preset with Thin off by hand keeps it off when its tweaks arrive. Every apply path
  (button, auto-apply, preset command) gives the preset's hand-set keys their saved value, offs
  included (toggles are stored only when on); on auto-apply only keys the job set by hand win over
  them, not a Thin the job got by itself from a tweak. Library and preset commands share one namespace: `load_library`
  avoids `raw_preset_cmds` (it must not call `load_presets`, which calls `load_library`), and a
  stored library command wins over a clashing preset command (re-derived on load). In a command
  message a tweak named directly and through a preset is fetched once (deduped by id).
- **The app card's "Already contains"** comes from member names only (`appinfo.KNOWN_ITEMS`, fixed
  labels, never a string from the zip); `libswift*.dylib` in `Frameworks/` is Apple's runtime in
  older apps and is not counted as a loose dylib.
- **Pillow exists only in the worker image.** Import `PIL` lazily inside the function that needs
  it; tests that need it skip without it, and the pure-Python parts (CgBI decode, PNG chunks) are
  tested with the stdlib only. CI's `worker-e2e` runs `tests/test_thumb.py` inside the worker image
  with `IPABOT_REQUIRE_PIL=1` (so its Pillow tests can't skip there), then `tests/e2e_worker.py`.
- **Windows consoles** default to cp1252: keep test labels ASCII, or set `PYTHONIOENCODING=utf-8`.
