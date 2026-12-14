# AGENTS.md

Notes for coding agents (and people) working on this repo. **The repo is public:** never write a
server address, SSH key file name, personal name or e-mail, user id or token into any file, test,
log line or CI output. Log lines carry sizes, seconds and the random job id only.

## What this is

ipabot: a Telegram bot (private by default) that patches iOS apps (`.ipa`) with the cyan tool (inject tweaks, change
name/version/bundle id/icon, remove extensions, fake-sign). User-facing text never names the tool.
It runs as its own Docker Compose project next to a website on one small arm64 server. See README.md
for the full picture.

## Layout

| Path | What |
|---|---|
| `bot/main.py` | aiogram app: the access middleware (`gate`, `group_gate`), per-user limits and feature checks on every path, uploads, the one-panel UI, queueing, delivery (with the icon thumbnail; private or group for group jobs), the group flood limiter (`GroupBot`/`App.limit`), reply to start, Patch again, the tweak library, presets, reply commands, janitor loop |
| `bot/ui.py` | every user-facing string and view (pure functions, no I/O) |
| `bot/access.py` | roles, access modes, features, per-tier limits, the users registry, audit and stats (`Store`, files under `STATE_DIR`; no aiogram) |
| `bot/admin.py` | the control panel (`/admin`): its buttons and prompts, the gate's buttons (I agree, Ask for access, I joined), channel membership with a cache, requests, broadcast, cancelling jobs, 👪 Groups (allow, ignore, rule, delivery, pause, remove) |
| `bot/admin_ui.py` | the panel's texts, keyboards and `adm:`/`acc:` callback grammar (pure) |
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

## Who may use the bot

`ALLOWED_USER_IDS` are the **owners** (env only, never stored): nothing can demote, ban, limit or lock
them out, and the bot refuses to start without one. Everyone else is admin / manager / user (stored in
`<STATE_DIR>/users.json`) or a guest; the owners open the bot to others from `/admin` (README, *Control
panel*). With default settings only the owners can use it, exactly as before the panel existed, and only in private
chats: groups are off until staff turn them on and allow a group (README, *Groups*).
`STATE_DIR` (`/opt/ipabot/state`) is mounted into the bot only, never into the worker. Steps outside
the bot (making the bot a channel or group admin, BotFather texts and privacy mode) are the owner's.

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
- **Access is decided in the outer middleware** (`App.gate`) before any handler, so before any
  `getFile`. Owners pass first; banned users and non-staff pressing `adm:` buttons get nothing (an
  ex-staff member gets one alert, then empty answers: known from this run's panels or, after a restart,
  from a staff role in the audit log; `Admin.was_staff`). Refused people get nothing unless the settings
  say "message", except the flows they can act on (terms, request, membership; maintenance only
  for people who could use the bot otherwise), which always answer `/start`. A strict "closed +
  silent" must stay byte-for-byte silent for strangers: the old stranger checks assert `calls == []`.
  Only someone who used the bot before (`App.was_admitted`: let through this run, a counted job, terms
  accepted, a recipe, or a role in the audit log) gets an empty `answerCallbackQuery` so the spinner stops.
- **Hiding is cosmetic.** Every path checks again: `do_verb` (`verb_features`), uploads and the
  reply-to-start `.ipa` (`features_of_kind`, before the fetch), `library_reserve`, presets
  (`preset_features`), Patch again (`recipe_features`), command messages (`command_features`,
  before anything is fetched), and `start_job` (`queue_refusal`: maintenance, `features_used`, the
  daily limit; then the per-tier queue cap) under the enqueue lock. A `.cyan` needs every feature it
  could carry (`access.CYAN_FEATURES`).
- **One job per user stays the rule.** The 'apps at a time' (staging) limit counts the job being
  set up plus queued and running ones; for non-staff a new `.ipa` no longer replaces the job being
  set up (they discard it first). The session model allows one job, so values above 1 act as 1.
  `start_job` checks the tier's upload and add-on limits again on the files really in the job
  (a 0-byte `file_size` skips the upload-time check). Recipes keep every file's on-disk size:
  `recipe_over_limits` refuses Patch again before any fetch when the `.ipa` or an add-on is over the
  user's limit (an unknown size, 0, counts as over for non-staff), and `restore` re-checks each add-on
  (`item_over`) before fetching it and names a skipped one in the notice.
- **Panel presses re-read the role** (`Admin.press`): permission per verb from `admin_ui.perm_for`,
  the hierarchy again in the `Store`. An open panel prompt takes the staff member's next message
  ahead of every other handler, except a command message other than `/cancel`/`/admin` (`/start`,
  `/status`, reply commands...) and a file or photo that is not a forward to the channel or add-user
  prompt: those close the prompt and are handled as usual (`Admin.passes_prompt`; a forwarded `.ipa`
  to those two prompts must not start a job). It is dropped when its permission goes or after 10
  minutes. 👤 Card on a request notice opens a new panel; the notice is never turned into a panel
  (answering the request edits every notice). The card's Back returns to the list it was opened
  from (`st["from"]` -> `AdminCtx.came_from`: Users tab/page, or Requests).
- **A bad state file fails closed** (`Store`): an unreadable `settings.json`/`users.json` is renamed
  to `<name>.bad` (an earlier copy moves to `<name>.bad.1`; at most two) and the bot runs for the
  owners only until an owner taps ✅ Accept current state (`Store.clear_bad`). A bad `users.json` is
  salvaged entry by entry at load (`Store.salvaged` counts; only counts are logged) and the panel
  warning says how many roles and bans accepting keeps.
- **Broadcasts are plain text:** pass `parse_mode=None` explicitly (the bot's default is HTML). A
  running broadcast re-checks its sender's `broadcast` permission before every message (and
  `start_broadcast` under the store lock), so demoting or banning the sender stops it.
- **Stats count a finished job once** (`App.record`, just before the job folder is deleted).
- **Never log** a user's name, username, a broadcast text or a channel title; user ids are fine.
- **Groups are off by default** and `group_gate` returns before anything (no `seen`, no call) while they are:
  the old smoke check "group chat gets no reply" must stay `calls == []`. Only a real user passes (not an
  anonymous admin `sender_chat`, an automatic forward or a bot), in an allowed unpaused group, admitted by
  `Store.group_access` (never `access()`/membership). Chatter (not a file, photo, command or reply to the bot) is
  dropped in the gate. Banned people get an empty callback answer, before any gate (`acc:`) button is looked at. Only
  an admitted (OK) user is registered (`group_seen`), and only when already known, pressing a button, or writing to
  the bot (an `.ipa`, a command for it, a reply to it): never chatter, and group activity never clears `blocked`. A
  gate button naming another id never reads the registry: the name only for a rights notice the bot sent to that
  user in that chat (`App.terms_msgs`), else `NOT_YOURS_ALERT`. `my_chat_member` (in `allowed_updates`) adds pending
  groups / leaves / marks gone / sets `can_read`; the bot appearing in an unknown supergroup waits `migrate_wait`
  (5 s) and looks again under the store lock (an upgrade's migrate message may come second). `can_read` is True
  for admin/creator; for a plain member it is getMe's privacy setting only at a join (left -> member; for a pending
  group remembered in `joined_read` for Allow), otherwise None (unknown): a group keeps the privacy mode it had when
  the bot joined. 🚫 Ignore on a pending group also leaves it. `migrate_to/from_chat_id` moves the group and its
  jobs (panel ids dropped).
- **Group jobs** carry `spec["chat_id"]` (the group), `thread_id` (forum topic, only when `is_topic_message`) and
  `reply_to` (the user's `.ipa`). Every send for the job passes `message_thread_id`; a new group panel answers
  `reply_to`. A press on someone else's panel gets `ui.owner_only_alert`. One setup per user across chats: every
  path that would add to or replace a setup checks `chat_of(job) == chat` first (`open_job` raises otherwise).
  Private-only features (`access.PRIVATE_ONLY`) are refused on every path in a group with `ui.notice("private_only")`
  / `ui.PRIVATE_ONLY_ALERT`; auto-apply never runs and a group job saves no recipe. In a group, text counts only as
  a reply to the user's own prompt (their panel), an icon only as a reply to the icon prompt, and other people's
  files are ignored silently.
- **The group flood limiter** is `GroupBot.__call__` -> `App.limit` (not a session middleware: tests swap the
  session). Every Send/Edit/Delete/reaction into a group starts `group_gap` (3.5 s) after the previous one there;
  progress edits (tracker, download %, upload clock) go through `progress_due` (slot free and `group_progress`, 10 s,
  per job) and are dropped otherwise (coalesced). While a group is held by a flood wait, calls fail at once with
  `GroupHeld` (a RetryAfter that callers never re-hold on, or every tap would push the wait back) except the
  document, which waits for the end of it (`ghold`, on the limiter's clock). The hold is checked again every time a
  waiting call wakes up, so calls already queued never go out during a flood wait. A button press in a group is
  answered before its panel edit waits (`CB_ANSWER` set by `on_button`, `answer_early`: refusal paths answer with
  their alert before `show`, and `limit` answers an unanswered press empty before it sleeps); keep that order on any
  new path that returns an alert after showing something in a group. No reactions or chat actions into groups; bumps edit in place there except for
  `/start`/`/status`. The clock (`gclock`) and sleep (`gsleep`) are injectable; the smoke test runs them 50x fast
  and reads the limiter's own record (`App.group_calls`).
- **Windows consoles** default to cp1252: keep test labels ASCII, or set `PYTHONIOENCODING=utf-8`.
