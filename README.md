# ipabot

A **private** Telegram bot that patches iOS apps (`.ipa`) with
[cyan](https://github.com/asdfzxcvbn/pyzule-rw): inject tweaks, change name, version, bundle id or icon, remove
extensions or the watch app, and fake-sign. It runs on the owner's existing Oracle server (arm64) next to
the website. It does not need another server or an open port.

> **Rights.** Use this only on apps and tweaks you have the right to modify. It is a private tool for the
> owner, not a way to hand out modified apps to other people.

## How it works

```
Telegram ⇄ telegram-bot-api (local mode, up to 2 GB files) ⇄ bot ──jobs folder──▶ worker (cyan, no network)
```

| Container | What it does | Limits |
|---|---|---|
| `telegram-bot-api` | Telegram's own Bot API server, run in `--local` mode. It is the only container with internet access | 512 MB memory, 0.5 CPU |
| `bot` | Long polling through the server above. Decides who may use it (owners, roles, the control panel), takes uploads, asks for options, queues jobs, sends results back. **Never runs cyan** | 512 MB memory, 0.5 CPU, internal network only |
| `worker` | Runs cyan on one job at a time, with a time limit. Deletes the inputs afterwards | 2 GB memory, 1 CPU, `network_mode: none` |

**Shared by all three:**
- They run as a non-root user (uid 101).
- `read_only` root filesystem.
- `cap_drop: ALL`, `no-new-privileges` and `pids_limit`.
- Logs are capped at 3 × 10 MB.
- No container gets the Docker socket, and no port is published.

**Exception:** the Bot API server starts as root, so its entrypoint can set the owner of its data folder; then it drops to uid 101. It keeps only `CHOWN`, `SETUID` and `SETGID`.

**The jobs folder** is `/opt/ipabot/jobs`. It holds one folder per job, with a `status.json` file in each (`common/jobqueue.py`).

### Safety checks (in `worker/safety.py`, done before cyan runs)

**The `.ipa`:**
- No `..` or absolute paths.
- Symlinks may not point outside the archive.
- Limits on total unpacked size and on the number of entries.
- Exactly one `.app`.

**Files to inject:**
- A `.deb` must be a real `ar` archive.
- A `.dylib` must be Mach-O.
- A `.zip` of frameworks, appex or bundles is unpacked by our own code. Symlinks are refused, and the bytes actually written are counted.

**`.cyan` files:** cyan copies `config.json` straight into its own arguments, so a crafted file could set the output path. Only the keys `cgen` writes are accepted.

**`.plist` and `.entitlements` files:** at most 256 KB, no `<!ENTITY` or internal DTD, a dictionary at the top with string keys, at most 512 top-level keys and 8 levels of nesting. The bot checks this and re-writes the file as plain XML under a fixed name; the worker checks it again before passing it to cyan with `-l` or `-x`.

**The app card:** the bot reads only `Payload/<X>.app/Info.plist` from the `.ipa`, after checking the zip's end record (no zip64, entry and directory-size limits), with 1 MB caps, in a thread with a 10 s time limit. Nothing is extracted, and the values are only displayed.

**All values typed in chat:**
- Checked against a strict pattern.
- Passed to cyan as separate arguments, never through a shell.

**While cyan runs, a watchdog kills it on any of these:**
- the time limit is reached;
- the user cancels;
- the job folder grows past the limit (this catches archives that lie about their size).

**Disk:**
- The bot moves every received file out of the Bot API server's cache straight away.
- A clean-up runs every 5 minutes. It deletes job folders and cached files older than `JOB_TTL_MIN`.
- New jobs are refused when free disk space drops below `MIN_FREE_DISK_GB`.

## Using the bot

1. Send `/start` to read how it works and the limits.
2. Send the `.ipa`. A single **panel** message appears and stays with the job. While the file arrives it shows a bar with the percentage and MB received; then it shows the app's name, version, bundle ID, minimum iOS version and extension count (read from its `Info.plist`, display only), what you added and what will change. If the app already carries injected items (iGameGod, CydiaSubstrate/libsubstrate, ElleKit, Orion or Cephei, found by name in the archive) or loose `.dylib` files in the `.app` or its `Frameworks/` folder (Apple's `libswift*.dylib` don't count), the card says *⚠️ Already contains: …*: patching an already-patched app can break it, so use the original `.ipa` if you have it. This is a warning only; nothing is blocked.
3. If you want, send add-ons at any time. Each accepted file gets a 👌 reaction and the panel moves to the bottom of the chat:
   - `.deb` or `.dylib` files;
   - a `.zip` holding `Name.framework`, `Name.appex` or `Name.bundle` folders (Telegram cannot send folders, so zip them);
   - `.cyan` option files made with `cgen`;
   - a `.plist` whose keys are merged into the app's `Info.plist`;
   - an `.entitlements` file, applied when cyan signs the app (most sideloaders re-sign and may replace it).
   `.plist` and `.entitlements` files must be dictionaries under 256 KB. The bot checks them and stores a clean copy as `merge.plist` / `app.entitlements`; your file name is never used as a path. Sending a new one replaces the old one.
4. Use the panel buttons:
   - **⚙️ Options**: tap a switch to turn it on ✅ or off ▫️. **Thin to arm64** turns itself on when you add a `.deb`, `.dylib` or `.zip` (its label then says *recommended with tweaks*), unless you already set it by hand in this job; removing the tweaks does not turn it off again. Why: old `arm64e` slices in injected libraries crash on iOS 26, and every `arm64e` device runs `arm64` code, so Thin keeps only `arm64`. This is not yet verified on a device for iGameGod. The **🎮 Game** switches set Info.plist keys: *120 Hz (ProMotion)* (`CADisableMinimumFrameDurationOnPhone`), *Game Mode* (`GCSupportsGameMode`), *iPad full screen* (`UIRequiresFullScreen`) and *Liquid Glass off* (`UIDesignRequiresCompatibility`), all set to true.
   - **✏️ Name & icon**: set the name, version, bundle ID or minimum iOS version (send the new value as a message), or the icon (send a photo or a `.png`/`.jpg`). **↩️ Use original** removes an override. The bundle ID prompt has **🎲 Random suffix**: the app's own bundle ID plus `.` and 6 random letters and digits (tap again for a new one). A new ID installs next to the original; iCloud, Game Center and saved progress tied to the old ID don't carry over.
   - **📎 Add-ons**: lists everything you added with its size; tap 🗑 to remove a file, or 💾 to keep a `.deb`, `.dylib`, `.zip` or `.cyan` in your library.
   - **📚 Library (n)** (on Home when your library is not empty): your saved add-ons, up to 20, each with its command (like `/igg`, see Reply commands below). **➕** adds one to the job (fetched again from Telegram, with the same checks and limits as an upload); **✏️** renames its command; **🗑** forgets it (no confirm: jobs keep their own copy). Saving a file with the same name and size again changes nothing; the same name with another size replaces the saved one (one current version of a tweak) and keeps its command. The library keeps Telegram file IDs, names, sizes, kinds and command names in `jobs/.library/<user id>.json` (mode 0600). The janitor never deletes it.
   - **⭐ Presets (n)** (on Home): your saved setups, up to 10. **⭐ Save as preset** (in ⚙️ Options) asks for a name (1 to 24 characters; the same name replaces that preset) and keeps the job's options (not the per-app name, version or bundle ID) and those of its add-ons that are in your 📚 Library (the notice names the others: save them to the library first). It also remembers the app's bundle ID for that preset (one preset per app). In the presets view, **⭐ name** applies a preset to the job (its options, and its library tweaks fetched again from Telegram; any that are no longer in the library are named and dropped from the preset), **☆/★** makes it your default, **✏️** renames its command and **🗑** deletes it (no confirm). When you send a new `.ipa` (upload, forward or reply to start), the preset remembered for that app is applied at once, else your default preset; the panel says so and you can still change anything before Start. Patch again and reply commands are not affected: they carry their own setup. Neither is a job you already set up with a command message or a preset while its `.ipa` was still arriving. Each preset has a command too (from its name: *Free Fire* is `/freefire`), which works like a library command in reply commands and is listed by `/library`. Presets live in `jobs/.presets/<user id>.json` (mode 0600: names, commands, options, library item IDs with their file names, and bundle IDs; never a Telegram file ID). The janitor never deletes it.
   - **🧪 Advanced**: compression level, *Ignore encryption check*, and the Info.plist merge and entitlements uploads.
   - **🚀 Start patching** queues the job (it is hidden while a file is still downloading). **🗑 Discard** deletes everything.
5. The same panel then shows *Queued (position n of m) → Patching (elapsed time) → Uploading*, with **🛑 Cancel job** while it waits or runs. While patching it lists the stages with the unpack and pack percentages and how many tweaks have been injected so far (with the latest one's name); while sending it shows the elapsed time. The panel is edited at most every few seconds. The result arrives as a reply to the panel, named `<new name or .ipa name>-patched.ipa`, with the app's icon as its thumbnail when the worker could read one, and a caption listing the app, sizes, time taken and the changes. If something fails, the panel shows the reason, a 💡 hint and the last lines of cyan's output. After a successful patch the worker checks the output (read-only, time-boxed) and the Done panel and the caption say *⚠️ N checks to look at* when it found something: a tweak that was already in the app and replaced, a library that a tweak needs but that is not in the app, a jailbreak-only path, `arm64e` code with Thin off, a tweak with only `arm64e` code (no `arm64` build, which Thin can't fix, so it is flagged with Thin on too), no `arm64` code, or an encrypted framework. These are warnings only; the app is always sent.
6. **Shortcuts, no re-upload:**
   - **Reply to start:** reply to any message in the bot chat that holds an `.ipa` (yours, or a patched result) with a `.deb`, `.dylib`, `.zip`, `.cyan`, `.plist` or `.entitlements` file. With no job in progress, the bot starts a job from that `.ipa` and adds your file to it. If you are already setting up a job, the file is added to that job; the job is not replaced.
   - **🔁 Patch again:** on the Done panel of your latest job (and on its failed panel unless a file was rejected, its "couldn't be sent" panel, and its Cancelled panel if you stopped it after Start). It starts a new job with the same `.ipa`, add-ons and options, fetched again from Telegram. Then you add, remove or swap tweaks and tap Start; it never starts on its own. If a file can't be fetched any more, the panel names it. If the job you are setting up already has add-ons, the bot asks before replacing it. To make this work, each job you start saves its Telegram file IDs and options in `jobs/.recipes/<user id>.json`. There is one file per user (mode 0600, only the latest job), and the janitor deletes it after 7 days.
   - **Reply commands:** reply to a message that holds an `.ipa` with a text made only of commands, like `/igg /thin` (spaces or new lines between them, up to 20; `/igg@yourbot` works too). The bot starts a job from that `.ipa`, adds every named library tweak (fetched again from Telegram, same checks), applies every named option and **starts patching at once**. If the `.ipa` or a tweak is still arriving, it starts as soon as everything is in (the panel says so). If a command is unknown, a tweak can't be fetched, or `/randomid` can't read the app's bundle ID, it does not start: the panel names the problem, and you fix it and tap Start. While you are setting up a job, send the commands without replying: they go to that job, which starts only if you add `/go`. With no job and no reply the bot lists your commands, and so does `/library` sent on its own. `/start`, `/help`, `/status`, `/cancel` and `/library` work only on their own: inside a list of commands (in any position, like `/cancel /igg`) they do nothing, the panel says so and the job does not start. A text that is not only commands is handled as before. Library commands are your own saved tweaks: each gets a name from its file name when saved (lowercase letters and digits; versions, architectures and words like *tweak* or *jailed* are dropped; anything with *igamegod* in it is `/igg`; a clash gets 2, 3, ...). Rename one with ✏️ in 📚 Library: 2 to 20 characters, lowercase letters, digits or `_`, starting with a letter, not one of the commands below and not used by another item or preset. A preset's command (see ⭐ Presets) adds the preset's options and library tweaks; library and preset commands share one set of names. Option commands:

     | Command | Option |
     |---|---|
     | `/thin` | Thin to arm64 |
     | `/noext` | Remove extensions |
     | `/noenc` | Remove encrypted extensions only |
     | `/nowatch` | Remove watch app |
     | `/fakesign` | Fake-sign |
     | `/nolimits` | Remove device restrictions (`UISupportedDevices`) |
     | `/docs` | Enable documents |
     | `/120hz` | 120 Hz (ProMotion) |
     | `/gamemode` | Game Mode |
     | `/fullscreen` | iPad full screen |
     | `/noglass` | Liquid Glass off |
     | `/randomid` | Random bundle-ID suffix on the app's own bundle ID |

     Reserved (never a library command): `/start`, `/help`, `/status`, `/cancel`, `/library`, `/go`, `/admin` and the option commands. While the rename prompt is open, the next text is the new name (a text naming two or more commands still runs as commands); while another prompt (like the app name) is open, a text made only of commands is still taken as commands.
7. `/status` brings your panel back to the bottom of the chat (or shows the queue and free disk when you have no job). `/cancel` deletes a job you are setting up, or stops a queued or running one. `/library` lists your library, preset and option commands.

**Who can use it:** by default, only the Telegram user IDs listed in `ALLOWED_USER_IDS` (the **owners**). Anyone else gets no reply at all, not even to button presses. The command menu is set only for the owners, so strangers see none. The owners can open the bot to more people from the control panel (below); nothing changes until they do.

## Control panel and opening the bot to others

`/admin` (private chat, staff only) opens the control panel: one message, edited in place. Everything it changes is
saved in the bot's own state folder (`STATE_DIR`, `/opt/ipabot/state` on the server), which the worker never sees.
By default the bot works **in private chats only**; a channel is used only to check who is a member. It can also
work inside groups the owners allow (👪 Groups, below).

**Roles.** Owners are the IDs in `ALLOWED_USER_IDS`: they can never be demoted, banned, limited, blocked by
maintenance or locked out by a setting or a broken file. Below them, set from the panel: **admin** (everything but
other admins), **manager** (users, requests, stats and the queue), **user** (may use the bot). Anyone else is a
**guest**. Nobody can act on someone at their own level or above, nor change their own role.

**Who may use it (🔐 Access):**

| Guests | Meaning |
|---|---|
| `none` (default) | only users with a role |
| `members` | anyone who is a member of the channel(s) in 📢 Channels (any one, or all of them) |
| `request` | anyone may tap **🙋 Ask for access**; staff approve or deny it in 🙋 Requests |
| `open` | anyone |

Users with a role can also be required to be channel members. Non-staff accept a short notice once (only patch apps
and tweaks you have the right to modify). Refused people get no reply (silent) or a short message, as set there.

**The rest of the panel:** 🧩 Features (who may use tweaks, icon, plists, options, edits, the library, presets,
Patch again, reply commands: everyone / users / staff / owners), 📏 Limits per tier (upload size, jobs per day,
jobs being set up, add-ons, and the queue for non-staff; never above the `.env` limits), 👥 Users (find, add, roles,
ban, today's count), 🙋 Requests, 🛠 Maintenance (new jobs from non-staff are refused; running jobs finish),
📊 Stats & queue (cancel a job; 👪 marks a group job), 📣 Broadcast (plain text, admins and owners), 📜 Audit,
✏️ Texts, 👪 Groups (owners and admins). Staff jobs go to
the front of the queue. Every limit and feature is checked again when a job is started, not only hidden on the panel;
🔁 Patch again checks the `.ipa` and every add-on it would fetch again against the user's current upload limit first.
A broadcast stops by itself when its sender loses the broadcast permission. While a panel prompt waits for your
answer, `/start`, `/status`, `/library`, reply commands and files are handled as usual and close the prompt
(the channel and add-user prompts still take a forward).

**Upgrading:** `/admin` is now a reserved command. A library item or preset whose command was `/admin` gets a new
command, derived from its name again (`admin.deb` becomes `/admin2`), the first time the library or presets are
loaded, without a notice; `/library` lists the new name, and ✏️ in 📚 Library renames it.

**Steps only the owner can do (outside the bot):**
1. To use a channel for membership checks, add the bot to that channel as an **administrator** (no rights are
   needed beyond being an admin; *invite users* lets it make a join link). Telegram only answers membership
   questions to an admin bot. Then in 📢 Channels tap ➕ and forward a post from the channel, or send its
   `@username` or ID.
2. Anyone who knows the bot's username can already message it. In **@BotFather** you may set its description,
   about text and picture for new people. Keep **inline mode off**.
3. Open it: 🔐 Access → choose the guests mode. Check 📏 Limits first.
4. For groups (optional): see *Groups* below. Making the bot a group admin, or turning its privacy mode off in
   @BotFather, is the owner's step.

If the settings or users file is ever unreadable, the bot falls back to owners only, keeps the bad file as
`settings.json.bad` / `users.json.bad` (the copy from an earlier incident is kept as `.bad.1`) and says so on the
panel's home. From a damaged users file the bot recovers every entry it still can; the warning says how many roles
and bans that is, and ✅ Accept current state keeps them (with nothing recovered, accepting resets all roles and bans).

**Inline mode stays off.** Do not enable it in @BotFather: the bot only accepts messages and button presses.

### Groups

Off by default: until an owner or admin turns on **👪 Groups → Bot in groups** and allows a group, the bot ignores
every group exactly as before (it does not even answer there).

**Adding a group.** Turn groups on, then add the bot to the group in Telegram yourself (as an owner or admin of the
bot): it sends you **✅ Allow / 🚫 Ignore** in private, and the group is also listed under 👪 Groups. 🚫 Ignore
also makes the bot leave the group. If someone without that right adds the bot to a group that isn't allowed, it
leaves (*Leave groups added by others*, on by default; for a supergroup after a few seconds, in case it is an
allowed group being upgraded). An owner or admin who sends `/start` in a group that isn't allowed gets the same Allow message.

**Per group** (👪 Groups → the group): who may use the bot there (**everyone** in the group, with guest limits
unless they have a role, never banned people; or **users & staff** only), where patched apps go (**in private**,
the default, or **in the group** as a reply to the user's `.ipa`), pause / resume, and remove (the bot leaves the
group; a job still running there finishes, but its result can't be posted in the group any more). Inside a group
channel membership is never needed (the group is the gate); the rights notice still applies to non-staff, with an
**✅ I agree** only that person can press.

**Using it in a group.** Send an `.ipa`: the bot answers with *your* panel (its first line says whose app it is),
in the same forum topic. Only you can press its buttons; anyone else gets *This panel belongs to …*. Your tweaks and
other files sent there go to your job; other people's files are ignored. When the panel asks for a value (a name,
a version...), **reply to the panel** with it: only your own reply counts (the bot sees replies to it even with
privacy mode on). An icon is a photo or image sent as a reply to the icon prompt. `/start`, `/help`, `/status`,
`/cancel` and `/go` work there, with or without `@botname`. One setup per person across all chats: with a setup in
private or in another group you get *You already have an app set up in another chat*, and nothing is replaced.

**Private only:** the tweak library, presets (and their auto-apply), 🔁 Patch again and reply commands. Their
buttons are hidden in groups and every path answers *Open me in private for that*, with a link. Nothing from your
private library or presets is ever shown in a group, and a group job leaves your Patch again recipe as it was.

**Delivery in private** needs you to have started the bot in private once; if Telegram refuses (you never did),
the app is posted in the group instead, with a note.

**Quiet by design.** Refusals in a group are silent, except your own `/start` (one short reason), the rights notice,
*Turn off "Remain anonymous"* for an anonymous admin (at most every 10 minutes per group), and alerts on buttons.
Telegram allows about 20 messages a minute in one group, so everything the bot sends or edits in a group waits at
least 3.5 s after its previous message there (all jobs together), progress there is updated at most every 10 s, and
the bot adds no reactions there. In a busy group a button is answered (its alert shown) before its panel edit waits
for the group's turn, so the panel itself may change a little later. A flood wait from Telegram holds the whole
group: nothing else is sent there until it ends, except the patched app, which waits for it.

**Seeing files (the owner's step).** With BotFather's privacy mode on (the default), a bot in a group sees only
commands and replies to it. To pick up an `.ipa` sent there without replying, either make the bot an **admin** of the
group, or in @BotFather run `/setprivacy` → *Disable*, then remove the bot from the group and add it again. 👪 Groups
shows ✓ or ⚠️ for each group, and `/start` in a group tells staff when the bot can't see everything. A group keeps
the privacy mode it had when the bot was added, so ✓ for a plain member is known only from that moment; after a
demotion, or for a group allowed later without that, it shows ❔ (unknown, and staff get the hint) until the bot is
made admin or re-added. Unless the bot is known to see everything (✓), the group welcome and the panel ask users to
send their `.ipa` and tweaks as replies to the bot's message, which works in both modes.

If a group becomes a supergroup, its entry and its jobs move to the new chat id by themselves.

### Options → cyan flags

| Button | Flag |
|---|---|
| Remove extensions | `-e` |
| Remove encrypted extensions (hidden while *Remove extensions* is on, which covers it) | `-g` |
| Remove Watch app | `-w` |
| Fake-sign | `-s` |
| Thin to arm64 | `-q` |
| No device limits | `-u` |
| Documents | `-d` |
| Name | `-n` |
| Version | `-v` |
| Bundle ID | `-b` |
| Min iOS | `-m` |
| Icon | `-k` |
| Info.plist merge (🧪 Advanced) | `-l` |
| Entitlements (🧪 Advanced) | `-x` |
| Compression 0 / 1 / 6 / 9 (🧪 Advanced) | `-c` |
| Ignore encryption check (🧪 Advanced) | `--ignore-encrypted` |
| 🎮 Game switches | one `-l` plist (merged with your Info.plist merge; your keys win) |
| Files to inject | `-f` |
| `.cyan` files | `-z` |

cyan is always called with `--overwrite`; `-c` defaults to 6. Every flag and value is its own argument; no shell is used.

*Ignore encryption check* only turns off cyan's own refusal of an encrypted main binary: if the binary really is encrypted, the patched app will not launch. It cannot be set from a `.cyan` file, and the worker's own safety checks stay on.

## Settings

All settings come from `/opt/ipabot/.env`, which the deploy job writes. Changing one means a redeploy, not a code change.

| Name | Default | |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Secret |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | — | Secret, from my.telegram.org |
| `ALLOWED_USER_IDS` | — | Secret. Comma-separated. The owners. The bot refuses to start if this is empty |
| `STATE_DIR` | `/state` | Panel settings, roles, users, audit and stats (bot only; the worker never mounts it) |
| `MAX_UPLOAD_MB` | 1536 | Per file |
| `MAX_UNPACKED_MB` | 4096 | Unpacked app size |
| `JOB_TIMEOUT_SEC` | 600 | Per job |
| `MAX_QUEUE` | 3 | Jobs queued or running, across all users (the panel can lower it for non-staff) |
| `MAX_FILES_PER_JOB` | 20 | Extra files per job |
| `MIN_FREE_DISK_GB` | 10 | Refuse new jobs below this |
| `JOB_TTL_MIN` | 60 | Clean-up age for leftover files |

To change a limit, set the repository **variable** `IPABOT_LIMITS` to lines such as `MAX_UPLOAD_MB=1000`, then run the deploy workflow.

## Deploying

The **deploy** workflow (`.github/workflows/deploy.yml`) has three jobs:

1. **test** runs the unit tests and the bot smoke test on a normal GitHub runner.
2. **build** builds both images on GitHub's arm64 runner (`ubuntu-24.04-arm`).
   - Pull requests only build, to prove the images still build.
   - On `main`, it pushes them to `ghcr.io/wacns-ai/ipabot-bot` and `ghcr.io/wacns-ai/ipabot-worker`, tagged `sha-<commit>`.
   - In a public repo these runners are free.
3. **deploy** runs on `main` only.
   - Over SSH, it copies `deploy/compose.yml` and `deploy/setup.sh` to `/opt/ipabot` and writes `/opt/ipabot/.env` (mode 600) from the secrets.
   - It then runs `setup.sh sha-<commit>`, which:
     - logs in to ghcr.io with the job's short-lived token. The login is kept in a throwaway Docker config, never in root's own, which the website's deploy uses;
     - pulls the images;
     - waits for queued and running jobs, and for a result still being uploaded, to finish: at most `JOB_TIMEOUT_SEC` + 60 s (11 minutes by default). Jobs still being set up are reset. To skip the wait when running it by hand, use `sudo /opt/ipabot/setup.sh sha-<commit> --force` or `sudo FORCE=1 /opt/ipabot/setup.sh sha-<commit>` (`FORCE=1 sudo ...` does not work: sudo drops it);
     - runs `docker compose -p ipabot up -d --remove-orphans` inside `/opt/ipabot` only;
     - checks that the 3 containers are running;
     - checks that `https://kingshot.wacns.com/healthz` still returns `"db":"ok"`;
     - deletes older `ipabot-*` images, keeping the newest 3.

The server only pulls images, so a deploy puts no build load on it.

**What it never does:**
- touch `/opt/kingshot`, the `kingshot` project or its network;
- run any `prune` command;
- open a port.

**Why images are tagged:** the website's deploy runs `docker image prune -f`, which only removes untagged images. Every image here is tagged, so it survives.

### One-time setup (owner)

**The easy way:** run the setup wizard from Git Bash, in the repo folder:

```
bash scripts/setup-github.sh
```

It opens each page, tells you what to copy, checks each value, and saves it straight into the repo's GitHub
secrets. It also:
- finds the SSH key on your PC that can log in to the server;
- reads the server's host key from your `known_hosts` file;
- logs the bot out of Telegram's cloud Bot API, which is needed once before it can use the local server;
- tries to protect `main`.

The manual steps it automates are below.

1. **Create the bot.** In Telegram, open **@BotFather**, send `/newbot`, and keep the token.
2. **Get the API keys.** Go to https://my.telegram.org, open **API development tools**, create an app, and keep `api_id` and `api_hash`.
3. **Find your user ID.** In Telegram, send any message to **@userinfobot** and keep the number it replies with.
4. **SSH: reuse the website's deploy key** (the owner's choice).
   - The bot deploys to the same server, as the same `ubuntu` user, with the same key. That key is already authorized on the server, so nothing changes there.
   - GitHub never shows a secret again once it is saved, so paste the same private key and host key that `Kingshot-Utils` uses into this repo, under the same names (step 5).
   - **Note:** anyone who can change this repo's workflows can use that key, and through `sudo` that means root on the server. Only give write access to people you trust, and protect `main`.
5. **Set up GitHub.** In **Settings → Secrets and variables → Actions**, add these at repository level. The workflow itself only deploys from `main`, and fork pull requests never receive secrets. In **Settings → Environments**, limit the `production` environment to the `main` branch.
   - Repository **secrets**:
     - `TELEGRAM_BOT_TOKEN`
     - `TELEGRAM_API_ID`
     - `TELEGRAM_API_HASH`
     - `ALLOWED_USER_IDS` (your ID; separate several IDs with commas)
     - `DEPLOY_SSH_KEY`: the **same** private key as `Kingshot-Utils`
     - `DEPLOY_SSH_HOST_KEY`: the **same** value as `Kingshot-Utils`. Either a `known_hosts` line or a bare `ssh-ed25519 …` key works
     - `DEPLOY_HOST`: the server address, the same as the website's. It is a **secret**, not a variable, so GitHub masks it in this public repo's logs
   - Repository **variables**:
     - `DEPLOY_USER` (optional, default `ubuntu`);
     - `IPABOT_LIMITS` (optional).
   - In **Settings → Branches**, protect `main`, because a merge deploys. This is free for public repos.
6. **Deploy.** Merge the first pull request, or run the **deploy** workflow from the Actions tab.

### Checks after the first deploy

- `docker ps`: the `kingshot-*` containers show the same images and their uptime did not reset.
- `curl -fsS https://kingshot.wacns.com/healthz` returns `"db":"ok"`.
- `free -m` while a job runs: memory stays well under 12 GB. The worker is capped at 2 GB.
- The network is cut off inside the worker:
  `docker exec ipabot-worker-1 python -c "import socket; socket.create_connection(('1.1.1.1',53),3)"` must fail.
- The root filesystem is read-only inside the worker:
  `docker exec ipabot-worker-1 touch /x` must fail.

## Updating cyan or the libraries

- **cyan:** change `CYAN_COMMIT` and the `--checksum` value in `worker/Dockerfile`. For the checksum, run `curl -sL https://github.com/asdfzxcvbn/pyzule-rw/archive/<commit>.tar.gz | sha256sum`.
- **Python packages:** change the versions in `deploy/lock.sh` and run it.
- Do either in its own pull request, with a note on what changed upstream. Test a known `.ipa` before merging.
- **Keep LIEF at 0.15.1** unless upstream says otherwise: see "Research" below.

## Tests

- `python -m unittest discover -s tests -t .` covers the safety checks, the queue, the worker's command building, the time limit and kill, and the clean-up.
- With `aiogram==3.34.0` installed, the same command also runs `tests/test_ui.py` (every panel view, the callback grammar, escaping and length limits); without aiogram those tests are skipped.
- `tests/test_thumb.py` covers the thumbnail: Apple's CgBI PNGs decoded with the stdlib (a synthetic one is built in the test), normal PNGs, oversized or bomb PNGs refused, missing icons; the Pillow parts (the JPEG, quality lowered until it fits 200 KB, transparency flattened on white) skip where Pillow is not installed, and the `worker-e2e` workflow runs this file inside the worker image, where they must run.
- `tests/e2e_worker.py` runs real patch jobs through the worker inside the real worker image, locked down as on the server: a `.dylib` with every common option, a `.deb`, an icon, the advanced options (Info.plist merge, entitlements, compression 1, ignore encryption check), the 🎮 Game switches (their keys end up in the output `Info.plist`), the icon thumbnail (`out/thumb.jpg`, at most 320 px and 200 KB), the checks after patching (an injected dylib that needs a missing `@rpath` library gives `missing_dep`, a fat `arm64`+`arm64e` dylib with Thin off gives `arm64e`, an `arm64e`-only dylib with Thin on gives `arm64e` with detail *no arm64 build*, a clean job gives none), and a hostile `.ipa`. CI runs it on GitHub's arm64 runner (`worker-e2e` workflow).
- `python tests/smoke_bot.py .` (needs `aiogram==3.34.0`) drives the bot's handlers against a fake Bot API: allow-list (messages and buttons), the panel lifecycle, uploads (including two at once, `.plist`, refused and oversized files), removing add-ons, options, stale buttons, the queue limit, queueing, sending the result as a reply to the panel (with the icon thumbnail when the worker made one), the failure view, the shortcuts, Thin on by default with tweaks, the tweak library (save, add, remove, the 20-item cap, other users' ids, a restart, the janitor), the random bundle-id suffix, the reply commands (start from a reply, unknown commands, fetch failures, a staging job, `/go`, `/go` while the `.ipa` is still arriving, the same reply sent twice, the bot's own commands inside a list, `@botusername`, mixed text, renames, `/library`, file ids kept out of the logs) and the presets (save, apply, the default and the per-app preset applied to a new `.ipa`, none for a reply command, delete, rename, a preset command, a library item that is gone, the janitor), the *Already contains* card line and the checks on the Done panel, and the control panel (defaults: strangers get nothing and cause no download; roles and the hierarchy with crafted buttons; a demoted admin's old buttons; each guests mode with channel membership, its cache and *I joined*; requests; the rights notice; maintenance; every feature refused on each path; the per-tier upload, add-on, daily and queue limits; staff priority; stats; cancelling from the panel; broadcast with flood waits, blocked users and Stop; button sizes with 13-digit ids; a corrupt settings file; no names or texts in the logs), and groups (off by
default: no handler, call or download; not allowed; added by a stranger (the bot leaves) or by the owner (Allow);
the rights notice only its user can accept, crafted gate buttons naming other ids (a fixed alert, no name), banned
users' gate buttons (an empty answer); who gets into the users registry from a group (never chatter, never 'blocked'
cleared); the panel in the forum topic answering the `.ipa`; another member's
presses; every private-only path; prompt answers by reply only; one setup per user across chats; delivery in
private, the fallback to the group on Forbidden, delivery in the group; anonymous admins, channel forwards, other bots,
banned users, rule roles, a paused group; the 3.5 s gap and 10 s progress spacing measured on a virtual clock (the
constants pinned), a flood wait that starts while other calls wait for their slot, a press in a busy group answered
before its edit waits; migration to a supergroup, also when the bot's own update for the new chat comes first;
the 👪 Groups view's buttons and permissions; Ignore leaves the group; promote/demote and can_read (privacy mode
only trusted at the moment the bot joins); no names, titles or texts in the logs).
- `tests/test_preflight.py` (stdlib only) covers the checks on the patched `.ipa`: the Mach-O parser on synthetic thin and fat binaries, `@rpath` resolution, each warning code, the limits and the time box, and that it never raises. `tests/test_appinfo.py` covers the app card, including the known injected items and loose dylibs found by name.
- `tests/test_commands.py` (stdlib only) covers command names derived from file names and preset names, renames, the reserved list and the message tokenizer.

## Development

Read [AGENTS.md](AGENTS.md) first: layout, PR flow, required checks and the gotchas already hit.
One command runs the unit tests and the bot smoke test in a git-ignored `.venv` (it installs `aiogram==3.34.0`):

- Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/check.ps1`
- Linux / WSL: `bash scripts/check.sh`

## Research (2026-12-09)


All versions and dates below were read from `gh api`, PyPI and Docker Hub on 2026-12-09.

### 1. Is cyan still the current tool?

The repo is https://github.com/asdfzxcvbn/pyzule-rw. It is **alive but frozen**.

- **Status:** Not archived. Unlicense (`LICENSE` is the public-domain Unlicense text). About 315 stars. 0 open issues.
- **Last commit:** `740d3716dcd98c20c000f12cdb88f1f0b2a533a4` on 2025-03-18.
- **Last release:** v1.4.4 on 2025-02-15.
- **Issues:** The author still answers them in 2025–2026 (#13 to #21, all closed).
- **Successor:** None. The author's newest project, [ipapatch](https://github.com/asdfzxcvbn/ipapatch) (MIT, v2.1.4 on 2026-12-06), only injects a plugin fix into an app. It does not replace cyan.
- **Flags:** The source of truth is `cyan/__main__.py` at the pinned commit. See the flag table above.

#### Findings that matter on aarch64 Linux

- **No `insert_dylib` for aarch64.** cyan ships `ldid`, `lipo`, `otool` and `install_name_tool` for `Linux/aarch64`, but not `insert_dylib`. On aarch64 it injects dylibs with **LIEF** instead.
- **LIEF must be pinned to 0.15.1.** In [issue #13](https://github.com/asdfzxcvbn/pyzule-rw/issues/13), dylib injection on ARM produced IPAs that signers crashed on. The author fixed it by installing **LIEF 0.15.1**. The current LIEF is 1.0.0.
  - LIEF 0.15.1 has aarch64 wheels only up to CPython 3.13, so the worker uses **Python 3.13**.
- **Pillow** is needed for icon changes (`-k`).
- **Bundled tools:** `ldid` is static. `lipo` needs `libstdc++`, which is present in the Debian base image.
- **cyan unpacks into `tempfile.TemporaryDirectory()`.** The worker points `TMPDIR` at the job's folder on disk, so large apps are not unpacked into memory.

#### How cyan handles untrusted files (read from its source)

- **The `.ipa`:** unpacked with `unzip` or `zipfile`. Both drop `..` and absolute paths. There is no zip-bomb guard, so we add one.
- **`.deb` files:** unpacked with `ar -x`, then `tar -xf`. GNU tar strips leading `/` and refuses members containing `..`.
- **`.cyan` files:** zip files. Their `config.json` keys are copied straight into cyan's arguments, so we accept only an allow-list of keys.
- **Subprocesses:** all called with argument lists. No `shell=True` anywhere.

### 2. Other tools

| Tool | Last commit | Licence | arm64 Linux | Notes |
|---|---|---|---|---|
| [cyan](https://github.com/asdfzxcvbn/pyzule-rw) | 2025-03-18 | Unlicense | Yes, with LIEF 0.15.1 | Does everything we need. **Chosen** |
| [b1atant/blunt-rw](https://github.com/b1atant/blunt-rw) (cyan fork) | 2026-04-18 | Unlicense | Same as cyan | 6 commits ahead: plist DOCTYPE fix, newer CydiaSubstrate, `-a` to inject into extensions, inject-to-path. One maintainer |
| [zsign](https://github.com/zhlynn/zsign) | 2026-10-20 | MIT | Yes, official aarch64 build (v1.1.3) | Maintained signer with dylib injection and name, id and icon edits. No `.deb`, framework or appex handling |
| [ipapatch](https://github.com/asdfzxcvbn/ipapatch) | 2026-12-09 | MIT | Yes | Plugin, share-sheet and VPN fix only. Could be an optional extra step later |
| [xkvm-ios-injector](https://github.com/blessed0x/xkvm-ios-injector) | 2026-09-13 | MIT | Not verified | New: 4 stars, installed with `curl \| bash` |
| [ruzule](https://github.com/lquartararo/ruzule) | 2026-02-02 | Unlicense | Binary exists | Rust rewrite of cyan, abandoned after one day |
| Azule, pyzule | 2024 | — | — | Archived |
| ivinject, cyan-cpp | 2026 | MIT | No | macOS only and Windows only |

### 3. Existing Telegram bots

**None wraps cyan, pyzule or azule for injection.** The bots that exist only sign IPAs with zsign.

- **[AppleEcosystem/iPAWiND](https://github.com/AppleEcosystem/iPAWiND)** (MIT, 88 stars, aiogram 2). Unmaintained. It has **shell-injection flaws**: it passes user-typed text into `create_subprocess_shell` and builds SQL with f-strings.
- **my-ipa-signer.** Safer code, but it has no licence, so it cannot be forked.

So this bot was written from scratch.

### 4. Library and Bot API server

- **aiogram 3.34.0** (2026-11-22). Supports a local Bot API server with `TelegramAPIServer.from_base(url, is_local=True)`.
  - python-telegram-bot 22.8 (2026-06-12) would also work, but its last release is older.
- **Bot API server:** tdlib/telegram-bot-api (BSL-1.0). The latest commit is `5df614c91dab` on 2026-11-21 (Bot API 10.5). The repo has no tags.
  - We use the multi-arch image `aiogram/telegram-bot-api:10.5`, pinned by digest `sha256:c3949b65…904b`.
  - Building tdlib ourselves on the server is possible but takes 30 minutes or more.

### 5. Pins

| Item | Pin |
|---|---|
| cyan | Commit `740d3716…`, and the sha256 of its source archive, in `worker/Dockerfile` |
| lief, pillow | `0.15.1`, `13.0.0`, hash-pinned in `worker/requirements.lock` |
| aiogram and its dependencies | `3.34.0`, hash-pinned in `bot/requirements.lock` |
| Base image | `python:3.13.18-slim-bookworm@sha256:f0fa218d…` |
| Bot API image | `aiogram/telegram-bot-api@sha256:c3949b65…` |

### 6. Building

The first version built the images on the server, because the repo was private and GitHub's arm64 runner would have used up paid minutes. That runner is free for public repos, so the images are now built on GitHub and only pulled by the server.
