# Changelog

All notable changes to Stow Sync. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the plugin uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- **Pending local Config Sync helpers are recognised before Config Sync publishes.**
  Stow Sync now mirrors Config Sync v1.6.0's helper scan across local and cloned
  `hypr/{bindings,autostart,hyprland}.lua`, `omarchy/hooks/**`, and `plugins/**`,
  so a regular, non-symlinked `~/.local/bin` helper that Config Sync will carry
  is recommended **Ignore** with the reason **Config Sync will publish it**
  (distinct from **Managed by config-sync** for files already in the clone).
- **Pre-upload clash warning with Config Sync.** Before `push`, when Config Sync
  is installed and connected, Stow Sync runs `config_sync.py status` once (10 s
  timeout, read-only) and warns only if a path in the upload overlaps with a
  publishable change still pending in Config Sync, offering **Publish Config Sync
  first** (cancel) or **Upload anyway** (`--allow-clash`). Any Config Sync error,
  timeout, or missing install degrades silently and uploads as before.

### Changed

- **Config-sync ownership mirror follows Config Sync v1.6.0.** Skip-name
  matching now mirrors Config Sync v1.6.0's `SKIP_NAME_RE` (PR #38), treating
  `.bak`, `.bak.*`, `.bak-*`, `.backup`, `.orig`, `.old`, `.swp`, `.swo`, and
  trailing `~` leftovers as non-config material while keeping real names such as
  `bakery.lua`, `backup-plan.conf`, and `old.conf`. The clone-path mapper now
  also skips those names and skipped/dot directory components across `plugins/`,
  `bin/`, `omarchy/themes/`, and `omarchy/{branding,extensions,hooks,agents}`,
  matching Config Sync's own walker.

### Fixed

- **App history and state are never recommended for adoption.** A candidate
  named `*history*`, `recent*`, `state*.json`, or a folder `sessions`/`logs` is
  now **Ignore** with a plain reason (**App history; not config**, **Recent-files
  list; not config**, **App state; not config**, **Session data; not config**,
  **Log folder; not config**), and a folder holding only such files says **App
  history/state; nothing to keep**. Known shell history files (`.bash_history`,
  `.zsh_history`, `.python_history`, `.node_repl_history`, `.lesshst`) count as
  personal history even when the name does not contain `history`. The rule stays
  narrow: `state.toml` that holds settings is still adoptable, a secret inside a
  history file is still **Never**, and a folder mixing uploadable text with
  ignored entries stays **Review**, naming both sides because adopting the
  directory would copy every file in it.
- **User copies of packaged files are never recommended for adoption.** A direct
  child of `~/.config/systemd/user` or `~/.local/share/applications` that is
  byte-identical to the same name under `/usr/lib/systemd/user` or
  `/usr/share/applications` is now **Ignore** (**Same as `<package>` file;
  package updates bypass it**), because the user copy shadows the packaged file
  and freezes it. `pacman -Qo` names the owner when available (read-only, no
  `sudo`); a symlink to the packaged file is **Ignore** as **Link to the
  packaged file; nothing to copy**, a link to another identical file is **Link
  to an identical file; nothing to copy**, and a file that differs from the
  packaged copy is a real customisation and keeps its normal verdict.
- **Telemetry and machine-identity files are never recommended for adoption.**
  Known telemetry stores (such as `~/.config/nextjs-nodejs`) and small JSON/TOML
  files containing only telemetry/machine-ID keys (e.g. `anonymousId`,
  `machineId`, `deviceId`, `installId`, `telemetry_id`, `salt`) are now
  classified as **Ignore** (**Telemetry ID; private to this machine**). Files
  that mix real settings with telemetry keys, or bare opt-out configs such as
  `{"telemetry": false}`, keep their existing verdict, and secrets still take
  precedence as **Never**.
- **Backup and editor leftovers are never recommended for upload.** Stow Sync's
  own candidate heuristic now classifies `.bak.*`, `.bak-*`, `.backup`, `.orig`,
  `.old`, `.swp`, `.swo`, and trailing `~` files as **Ignore** (**Backup file;
  not a config**), while leaving `.log`, `.tmp`, and real names such as
  `bakery.lua` unchanged.

## 0.4.0 - 2026-11-15

### Added

- **An acknowledged config-sync folder is listed, not hidden.** A folder
  config-sync owns that this machine already acknowledged — the terminal
  folders, from a first run before ownership existed — now appears under
  **Hidden** with **Recommended: Ignore**, the reason **Managed by
  config-sync**, an **Ignored** chip and a quiet **Adopt anyway**, exactly like
  an owned file. It still counts for nothing: not the status sentence, the
  badge, the notifications or **Accept recommendations**. A known path
  config-sync does not own stays unlisted, so a machine without config-sync
  keeps today's panel.
- **A generated launcher shim is machine state.** A file that carries a tool's
  regeneration marker as its own comment line is recommended **Ignore** with
  the reason **Generated by Junie CLI; the tool rewrites it**, beside the uv,
  pipx, mise and npm shebang rule: `JUNIE_MANAGED_SHIM` names **Junie CLI**,
  whose shim `~/.local/bin/junie` is rewritten on every update. The markers
  live in one list, the marker must be a comment line of its own so an owner's
  script that mentions one is untouched, and a secret inside the file
  is still **Never stow this**. The `~/.local/bin/junie` ignore entry is no
  longer needed.
- **Stow Sync recognises config-sync.** On a machine that runs
  `gladimdim.config-sync`, a new config whose path config-sync already carries
  is recommended **Ignore** with the reason **Managed by config-sync**, so the
  two tools stop offering the same file: Hyprland, the bar and menu, hooks,
  agents, theme, plugins and the helpers they call stay config-sync's, the rest
  stays Stow's. The answer comes from config-sync's own clone, read once per
  `status` with one `git ls-files` (2 s timeout, 20 000-file cap) and mapped
  back to home paths with config-sync's own tables; Stow Sync never imports it
  and never runs one of its actions. `machine_local` paths (`hypr/monitors.lua`
  and today `terminals/ghostty.config`) stay unowned, a folder counts as owned
  only when every file in it is owned, a secret inside an owned path is still
  **Never stow this**, and a machine without config-sync keeps exactly today's
  payload and badge. The `ignore` entries for `~/.local/bin/hyprglass-bar`,
  `~/.config/alacritty`, `~/.config/kitty` and `~/.config/foot` are no longer
  needed.
- **Overview lists the crossings.** A read-only group, **Also carried by
  config-sync**, shows the Stow package targets config-sync also carries, with
  the package in the row. It never adds to the status sentence, the badge, the
  notifications or **Needs fixing**, and it is absent when there are none.

### Fixed

- **`ignore` and `unignore` read their positional paths.** `ignore ~/x`
  answered `ok` and wrote nothing, because both commands only read the JSON
  list on stdin that the panel sends. They now accept paths as arguments too,
  normalize and dedupe them together with the stdin list, keep the panel's
  stdin call unchanged, never read a terminal (a typed command used to wait for
  an EOF that never came), and fail with a clear error on an unknown option
  such as `--path` instead of a silent no-op.
- **An acknowledged path keeps config-sync's verdict.** A path already in this
  machine's baseline was not judged at all, so an owned folder that the
  baseline already held — `~/.config/alacritty`, `~/.config/kitty` and
  `~/.config/foot` on the owner's machine, from a first run before ownership
  existed — reported an **empty** verdict instead of **Ignore** with
  **Managed by config-sync**, and dropping its `ignore` entry looked like
  config-sync was not recognised. The ownership answer now applies to known
  candidates too; every other known candidate keeps its empty verdict, so a
  machine without config-sync is unchanged. `kitty.conf.bak.DIbKyz` is not
  config-sync material (its `SKIP_NAME_RE` skips `*.bak*`), so the stray backup
  does not block the kitty folder. Covered end to end by
  `tests/e2e_config_sync.py`.
- **A helper that cannot start no longer freezes the panel.** If the helper
  process failed to launch, its queue slot stayed taken for good and every later
  refresh and action waited behind it until the shell was reloaded. The panel now
  settles that one request exactly once ("The Stow Sync helper could not
  start."), frees the queue and carries on with the next request; an answer that
  arrives late can never be shown as another request's result.
- **Apply accepts the plan you just reviewed on a machine that skips a package.**
  The plan was built with this machine's `skip_packages`, but Apply rebuilt it
  without them and refused the unchanged plan with **The setup plan changed.
  Review it again.** It now rebuilds it the same way, so the skipped package
  stays untouched and only a real change to the selection invalidates the plan.
- **Undo stays pending when a service will not stop.** A failed
  `systemctl --user disable --now`, a timeout or a start error used to be
  recorded as a disabled service and Undo still unstowed everything and said
  **Setup undone**. Undo now confirms every shutdown before it unstows anything
  (a unit that no longer exists counts as stopped), answers with the failed
  unit and its error as an urgent line, keeps the backup pending and finishes on
  a retry. **Setup backups** names each unit still holding a pending Undo, with
  its error, under the summary, and the wizard keeps **Undo this setup** until
  the backend says the setup is undone. A refused or errored Undo no longer
  claims the setup is undone either.
- **Publish no longer dies before git finishes.** The Publish steps asked for 30
  seconds while git is allowed 300 for a push and several sequential calls for a
  commit, so a slow push was killed and its git left running. One table now
  holds every budget (Publish's steps use the plain `push`/`commit` numbers),
  the panel passes it down as a deadline, the helper clamps every child to the
  time left so it always answers first, and a terminated helper kills its
  children instead of orphaning them.

## 0.3.1 - 2026-11-11

### Added

- **Upload is always reachable.** The Overview action row now carries an
  **Upload** button whenever any repository has commits ahead, and the Changes
  tab carries **Upload N commits**, even while another action (Publish, Update,
  Review, a package to fix) is the recommended one. Both open the same confirm
  card and push every repo that is ahead; before, Upload only existed as the
  primary button and disappeared as soon as anything else needed attention.
- **"Needs fixing" explains every package.** Each package is its own row with
  its state in plain words (**Missing links**, **A real file is in the way**,
  **Broken links**), its affected paths (first three, then "+N more") and one
  recommended action: **Link this** for a missing link, **Review** for a
  conflict or a broken link — never an automatic overwrite.
- **The link confirm shows the dry-run plan.** Pressing Link runs
  `stow --dry-run` for that one package and lists every action path by path
  ("will link X → Y", "will replace the link X with a folder" for an
  `UNLINK`/`MKDIR` pair, "conflict at Z"), names the package and says nothing
  else follows. Only a conflict-free pending package gets a **Link** button; a
  conflict, a broken link, a refused plan or an empty plan only closes.
- **Per-machine skips.** An optional `machines.<hostname>` section with
  `skip_packages` and `skip_paths` leaves a package or a path alone on one
  machine without affecting another, so a shared dotfiles config can say
  "`mise-mac` never restows here". A skipped package is out of health, the
  badge, the count, notifications and Needs fixing, and the Packages tab shows
  it as **Skipped on this machine**. **Skip on this machine** in a row shows the
  exact config change before saving it, and writes through the Stow link
  instead of replacing it; `skip --package|--path [--dry-run]` does the same
  from a terminal. The setup wizard also honours `machines.<host>.skip_packages`.
- **A broken `machines` section never crashes.** One clear error is reported in
  the panel and the section is ignored, which keeps today's behaviour.
- **Skip only the pending paths of a partly linked package.** A package that is
  otherwise linked — `omarchy`, where only the Mac wallpaper is unlinked on
  purpose — now offers **Skip these paths on this machine**, which writes those
  paths into `machines.<host>.skip_paths` through the same preview card, so the
  rest of the package keeps being checked. The whole-package skip stays for
  packages with nothing linked (`mise-mac`), and on a partly linked package its
  preview warns that every link of that package will be left out on this
  machine. `skip` accepts `--path` more than once, so one preview and one write
  cover every pending path.
- **Packages tab says when a check failed.** A package whose `stow` check
  crashed now shows **Check failed: <error>** instead of looking healthy.

### Changed

- **No button in a Needs fixing row is highlighted.** The plugin cannot know
  whether linking a package is right for this machine — a Mac-only package such
  as `mise-mac` looked exactly as recommended as one that should be linked — so
  **Link this** and **Skip on this machine** now share the same quiet outline
  and the accent colour stays on the new-config rows, where the verdict is the
  plugin's own.
- **Fix packages is gone.** It restowed only the first unhealthy package and
  gave no guidance; every package now has its own row and its own action, so
  there is no multi-package walk to explain.

### Fixed

- **Writing the config through its Stow link.** `ignore`/`unignore` and the new
  skip action used to replace a symlinked `config.json` with a regular file.
  The real file is now resolved with `realpath` and written only when it stays
  inside `$HOME`; the link is preserved, and a link pointing outside `$HOME` is
  refused.
- **`restow --dry-run` reports conflicts with the plan** instead of failing
  before the panel can show what a package would do.

## 0.3.0 - 2026-11-07

### Added

- **New config candidates get a verdict and a reason.** The backend judges every
  candidate from its own bytes — no network, no model — and reports `never`,
  `ignore`, `upload` or `review` with a one-line plain reason: a credential
  store or a secret match is `never`, tool-generated launchers and machine state
  are `ignore`, a small text config with no machine-specific path is `upload`,
  and everything doubtful is `review`. Reads are bounded, so `status` stays fast
  and a bound turns into `review` instead of a guess.
- **Hidden group.** `never` and `ignore` candidates move out of the new-config
  list into a collapsible **Hidden** group that keeps their reason. `never`
  offers no Adopt button; `ignore` can still be adopted by hand. Neither writes
  to the config's `ignore` list.
- **Accept recommendations (N).** One click in the New config files card (or the
  Overview banner) adopts every `upload` candidate through the existing Adopt
  path, after a confirm card that lists each path, package and reason. Nothing
  is committed or uploaded: publishing stays the Publish step.
- `status` candidates now carry `verdict` and `reason`.
- **The secret scan knows credentials carried inside a URL.** Discord, Slack and
  Teams webhooks, a Sentry DSN or cron check-in URL, any `https://user:pass@` or
  `https://<token>@` URL, and an env-style setting whose name says secret
  (`*_WEBHOOK`, `*_DSN`, `*_TOKEN`, `*_SECRET`, `*_KEY`, `*_PASSWORD` with a
  non-empty value) are now `never` in a candidate and block a commit. A `never`
  reason names the rule that matched ("canary.env: Discord webhook URL; never
  stow it"), never the value.
- **Owner-only files and project-bound units are `review`.** A candidate nobody
  but its owner can read (mode `600`, or any mode without group/other read) is
  not recommended for upload: git records only the executable bit, so stowing and
  publishing it would widen who can read it. A user unit whose `ExecStart` points
  into `~/Projects`, and a `.timer`/`.path` that triggers such a service, belong
  to that project rather than to dotfiles.
- **Every candidate row says its pick.** The row names the choice in plain
  words — **Recommended: Adopt**, **Recommended: Ignore**, **Suggested: Ignore**
  or **Never stow this** — and fills that button with the accent colour; the
  other stays a quiet outline. A `review` row now suggests the safer Ignore with
  a short why instead of leaving both buttons equal: a project-bound unit says
  it belongs to the project in `~/Projects`, an owner-only file says it is
  private, and any other doubt says to check it first. A `never` row keeps no
  Adopt button, as a credential store always did.
- **One colour rule on every surface.** Accent means the recommended choice,
  muted grey is state or information, red is never. The same rule covers the
  Hidden rows and the group's **Accept recommendations (N)** action: an
  already-ignored row shows a neutral **✓ Ignored** state chip (muted text, no
  accent, the button radius, the check next to the word) with a quiet **Adopt
  anyway** instead of a lonely opposite button. A permanent legend under the
  status sentence — a soft accent strip (8 % fill, 35 % border, no icon), "The
  highlighted button is the recommended choice." — and the help overlay state the
  rule once, including the accent/grey/red sentence.

### Changed

- The panel no longer draws a scroll bar, which collided with the cards and the
  panel border: the mouse wheel, the touchpad and the arrow keys still scroll
  every list, and the content keeps the panel padding.
- The new-config badge, the Overview banner sentence, the bar tone and the `a`
  key count only `upload` and `review` candidates; the `a` key prefers a
  recommendation and never picks a hidden one.
- Candidate reasons are specific to the file: an `upload` names the file and
  what it holds (TOML sections, JSON with your own comments, a script) and
  states only what the scan proved ("no secret match"), instead of a generic
  "no private data found". A directory names the files inside it, and a reason
  stays one line.

### Fixed

- A D-Bus interface name is no longer read as a secret setting: a portal config
  key such as `org.freedesktop.impl.portal.Secret` is a plain desktop config,
  while `secret=`, `client_secret=` and `API_SECRET=` still count as secrets.
- A machine-state name (a real SQLite file, an oversized log) stays `ignore`
  instead of falling into `review`, and a secret in the readable bytes still
  wins over that name.
- An empty new-config folder, or one holding only empty machine-state folders,
  is `ignore` with a "nothing to keep" reason instead of asking for a decision
  with nothing inside to adopt.
- The Accept recommendations confirm card replays the plan it listed, so a
  background refresh while the card is open cannot change the approved paths.
- The generic `assignment` secret rule only reads a value from the line below its
  key when the key is YAML-style (`password:`), so an empty `SOMETHING_TOKEN=` in
  an env file no longer borrows the next setting's name, while a hand-edited YAML
  value — base64 padding and a `user:pass` pair included — is still caught.
