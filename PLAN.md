# PLAN.md: the road from 0.2.2

Written on 6 December 2026 at version 0.2.2, after the first run against a
real Transmission. It is the ordered plan for the next steps, with enough
design to start each one and the traps that are easy to miss. `AGENTS.md`
holds the goal and the rules; `DESIGN.md` the reasoning behind what exists;
`README.md` what exists. When a step is done, move its summary into
`DESIGN.md` and `README.md` and shorten it here. Dates are when things were
decided, not deadlines.

Updated on 7 December 2026 at 0.3.0: section 3 (hooks) is done, with its
changes of direction written there; section 4 has its piece planner;
section 8 has its first piece; section 9 drops the login form. GitHub
Actions runs the unit tests, the e2e and both installers on Ubuntu and
Windows for every push.

Updated again on 7 December 2026 at 0.4.0: three things for finds that
come back are done, from section 10 and the outside reviews: re-uploads
recognised by their exact file sizes, a second chance (`wake`) for a
download that failed for want of peers when the crawler sees its hash
again, and a version for every rule, kept with what it decided (README,
"Re-uploads, second chances and rule versions"). Section 4 now plans the
probe by piece and skips a torrent whose pieces alone blow the budget;
section 0 has the Transmission 4.1 RPC change.

Updated on 7 December 2026 at 0.4.1: three of section 1's small fixes are
done (Transmission's queue, the `backup` command, the log's rotation), and
the README says how to update an installed copy ("Updating"). The rest of
section 1 is still open.

Updated on 8 December 2026 at 0.5.0: magnetifier runs a Transmission of
its own, pinned to 4.1.4, which `run` starts and stops (section 1a, done);
the license went from MIT to GPL-3.0-or-later; the downloader of our own
is dropped from section 10, since a pinned Transmission gives the control
it was meant to give. Its first real run found relative folders in
`rules.toml` taken from the folder `run` was started in; fixed.

Updated on 8 December 2026 after 0.5.0: the goal of 0.6.0 is a way in for
people who do not use a terminal on Windows and a friendlier one on Linux:
a setup program and a tray launcher for Windows, an installer with dialogs
in the terminal and a menu for Linux (section 1b). The program itself stays
as it is.

## How to use this plan

- One step per branch and pull request, in the order below unless a reason
  is written down here. A step ends with: unit tests, `tools/e2e.py` green
  here and in CI on both systems, README ("What was and was not tested", the test counts in two places, the
  state line) and DESIGN updated, `__version__` bumped.
- Decide small things yourself. Write a change of direction into this file
  first, with a line on why.
- Section 0 is the reason this file exists. Read the part that belongs to
  what you touch before touching it.

## 0. Traps that outlast any single step

### Concurrency

- `Engine.lock` protects the store and the watch list. Nothing that waits on
  the network, a subprocess or a file may run while holding it: the crawler
  thread feeds the engine through `handle`, the page answers under the lock,
  and a one-minute hook under the lock freezes everything. The pattern in
  use: do the slow thing outside the lock, take the lock again, re-check the
  state before acting (`push_stored` and `metainfo_for` do this). Hooks run
  on a worker thread (`HookWorker` in `hookrun.py`), like `PostWorker`.
- The store has one writer, the engine thread, and commits in batches
  (`maybe_commit`). Keep it so; never write from a second connection.

### Exactly once

- A torrent is taken once: `tried` plus a decision. Every new outcome (a
  hook's no, a probe's no) lands in a decision that keeps `tried` set, or
  the next rule takes the torrent again. `reupload` is untried on purpose:
  when the copy that was taken fails, `apply` takes the re-upload.
- Think about the crash between two steps. After a restart `resume()` puts a
  `done` torrent back with `posted = False`, so the moves run again: a move
  whose source is gone and whose target exists is a success, not an error,
  and so is a remove from Transmission that answers "not found".
- Nothing retries forever: one attempt per method, a timeout, a note, a
  terminal decision. The ways back are the reset button and `wake`, which
  takes a `nometa` or `stalled` torrent again only when the crawler sees
  its hash anew, and at most `wake` times (a counter in the store).

### Untrusted strings

- Torrent names and file names come from strangers. They reach subprocesses
  as JSON on stdin or as list arguments, never through a shell
  (`shell=False`, no command strings). The page escapes them already. Paths
  built from them are sanitized first (Windows: `<>:"/\|?*`, trailing dots
  and spaces, reserved names such as `CON`; both systems: `..`, absolute
  paths, length).

### Extraction

- Archives are hostile input. Reject entries with `..` or absolute paths,
  drop symlinks, and use `tarfile`'s data filter where Python has it (3.12,
  and 3.11.4 as an option). With 7z or unrar, extract into an empty folder
  inside staging and check afterwards that nothing landed outside it. Check
  free space first (twice the compressed size at least; `7z l` knows the
  real size). One attempt, a timeout, a note.
- Only paths inside the staging folder are ever deleted. The extraction
  folder lives inside staging for that reason.

### Paths and files

- Windows keeps files open for a moment after `torrent-stop`; a move can
  fail with `PermissionError`. Retry a few times over two seconds, then give
  up with a note.
- A move across filesystems is a copy and a delete (`shutil.move`). Check
  the destination's free space first; a half-copied file on a full disk is
  the worst outcome.
- Linux paths are case-sensitive and `/` is the only separator; Windows
  limits a path to 260 characters unless prefixed with `\\?\`. Keep
  destination names short and build paths with `pathlib`.

### Transmission facts (4.x; verified on 4.1.4)

- Torrent ids are per session: after a restart the same torrent can carry
  another id. `tick` matches by infohash and re-keys (`renumbered`). Every
  new RPC call is hash-based or uses the id after that remap.
- Status codes: 0 stopped, 1 check pending, 2 checking, 3 download pending
  (Transmission's own queue), 4 downloading, 5 seed pending, 6 seeding. Time
  spent in 1, 2 or 3 is not a stall.
- Transmission has its own download queue (`download-queue-enabled`, five
  by default). If `max_active` exceeds it, the rest sit in status 3. Until
  0.4.1 the stall timer killed them there; now it waits, and `install.ps1`
  turns both queues off in a new configuration: magnetifier is the queue.
  magnetifier's own Transmission (0.5.0) gets both turned off at every
  start.
- `files-unwanted` after a magnet's metadata arrives leaves a window of a
  second where unwanted pieces download; metainfo adds select before the
  start. Probe-first relies on this selection.
- With `rename-partial-files`, unfinished files carry a `.part` suffix.
  Partial pieces of deselected files exist on disk; `torrent-remove` with
  data removes them.
- A torrent whose wanted files are complete counts as complete:
  `percentDone` 1.0, status 6, `isFinished` with ratio limits. Probe-first
  must check its own phase before trusting that.
- `labels` need Transmission 4. `session-close` does not quit the Windows
  GUI client; closing its window does. The daemon quits on it, which is
  how `run` stops its own Transmission.
- Two settings matter, found the hard way: a fixed peer port and
  `bind-address-ipv6` written out as `::` (README, "Transmission").
- The RPC protocol: 4.1 added a JSON-RPC 2.0 API (snake_case names) and
  deprecated the old protocol, which still works (our run on 4.1.4 used
  it). `transmission.py` speaks the old one; adapt it when a release drops
  the old protocol, not before. Then: JSON-RPC 2.0 requests with named
  parameters, snake_case names, `wanted` as booleans, and the server's
  `X-Transmission-Rpc-Version` header on a 409 tells which protocol it
  speaks.

### Network facts

- A machine can have a global IPv6 address and no IPv6 connectivity.
  Everything that resolves AAAA records and does not fall back hangs.
  `check` should say so (section 1).
- The DHT is IPv4 in practice; a box with IPv6 only sees very little.
- A home router's NAT table fills under a crawler; keep `max_rps` modest
  there. Incoming connections need a forwarded port and a firewall rule;
  nothing in magnetifier needs them.

### Configuration discipline

- `rules.toml` is the single source of truth and the loader refuses unknown
  keys. A new key goes into the schema and defaults in `config.py`, into
  `rules.example.toml`, into the README's `rules.toml` section, and into the
  page's editor if a user should see it. Old files must still load.
- Secrets (a model key) never go into `rules.toml` or a hook's settings
  file. Those name an environment variable (`key_env` in
  `hooks/ask-model.toml`), and `[hooks] pass_env` lets it through to the
  hook; nothing else from the environment reaches a hook.

### Release discipline

- `__version__`, the README state line, the two test counts in README,
  "What was and was not tested", DESIGN "Planned", and this file.
- Say what was and was not tested. A feature that passed only against the
  fakes is "not tested against a real Transmission" until it was.
- Nothing personal in the repository: no user names, home paths, search
  terms (`rules.toml` is ignored) or credentials. Commit as the project
  account.

## 1. Small fixes first (one pull request, before the features)

Each is an hour or two and fixes something the first real run showed.

1. Transmission's queue: done in 0.4.1. The stall timer waits while a
   torrent's status is 1, 2 or 3, `transmission-queue` is logged once, and
   `install.ps1` turns both queues off in a new configuration.
2. `check` as a doctor. Add: whether the machine has a global IPv6 address
   and whether an IPv6 connection to a known host succeeds within three
   seconds (warn when there is an address and no connection); Transmission's
   `peer-port`, `peer-port-random-on-start`, `download-queue-enabled`
   against `max_active`; free space in staging (`free-space` RPC) and in
   each destination (`shutil.disk_usage`). Each line says what to do.
3. Moves on Windows: retry up to three times over two seconds on
   `PermissionError`.
4. A `backup` command: done in 0.4.1 (README, "The store", with the cron
   and Task Scheduler lines).
5. Log size: done in 0.4.1. The `log` file rotates at 50 MB keeping three;
   under systemd, journald, with `log` left empty.
6. Page: per download, what explains a stall: peers connected, web seeds
   sending, rate, error string (`peersConnected`, `webseedsSendingToUs` join
   `DOWNLOAD_FIELDS`).
7. e2e: restart the fake Transmission mid-run with renumbered ids (a
   `--renumber` option in `tools/fake_transmission.py`), so the hash
   following is exercised end to end.

## 1a. magnetifier's own Transmission: done in 0.5.0

Decided and built on 8 December 2026. Until 0.4.1 magnetifier talked to
whatever Transmission the user had: any version, the user's settings, its
own queue, on Linux another user's files. Each difference was a trap
(sections 0 and 2), and a test run showed how hard it is to tell a dry run
from a setup that does not work. Since 0.5.0 magnetifier runs a
Transmission of its own: 4.1.4, pinned in `own_transmission.py`, started
and stopped by `run`, with its own settings, ports and folder, under the
same user (README, "Transmission"; DESIGN). A Transmission the user
already has is left alone. It replaced the downloader of our own (section
10), and magnetifier went from MIT to GPL-3.0-or-later with it, so that a
patched Transmission could one day ship next to it under the same terms.
A patch is allowed; none is planned.

The pinned files, also in the code:

- Windows: `transmission-4.1.4-x64.msi` (23,457,792 bytes, sha256
  `cf51e5772f39a3ead3c8f763b689399b9b4b8b016a4c0ca68ab5d6c634be2e1c`),
  unpacked with `msiexec /a`: nothing installed, no administrator. Kept:
  the daemon, `transmission-remote`, the four DLLs the daemon needs and the
  web interface (`public_html`).
- Linux: `transmission-4.1.4.tar.xz` (11,901,656 bytes, sha256
  `86e7aa020cdf64826447034bc85f4d3b7c848d8c0891d9dc9b9fddfb2c805d22`),
  built with CMake as the daemon alone. Debian and Ubuntu need
  `build-essential cmake pkg-config libcurl4-openssl-dev libssl-dev`.
- Other systems (macOS, the BSDs): `own = false` and a Transmission of
  your own.

Tested: unit tests against a stand-in daemon (the fake Transmission as a
real process); `transmission install` and `tools/own_check.py` with the
real daemon on Windows; a real run on Windows with the Debian 13.8.0
netinst and a Doom shareware item from archive.org, from `inject --push`
into the destination folder, both files matching their published hashes,
and `run` stopped by Ctrl+Break with the daemon closed in order. Both came
from web seeds; Debian's tracker does not answer from the test line. With
peers: the daemon, handed 46 peers that had answered a handshake, was
connected to 42 of them after ten seconds; with no tracker and no web
seed, from an empty state, its first peer through the DHT came after 141
seconds without `dht.bootstrap` (and once not within five minutes), and
after 30 and 90 seconds with it (DESIGN). CI builds and checks it on
Ubuntu and Windows (`own-transmission`
job). Not yet: the build on a real Linux box.

Traps, for whoever touches it next:

- The daemon rewrites `settings.json` when it quits. Write it only while
  the daemon is stopped, which is before `run` starts it.
- Ctrl+C must reach magnetifier alone, which then stops the daemon in
  order. Windows: the daemon starts without a console, in its own process
  group (`CREATE_NO_WINDOW`, `CREATE_NEW_PROCESS_GROUP`) and in a
  kill-on-close job object, so that a closed console window, which ends
  `run` without its cleanup, ends the daemon too. Linux: its own session
  (`start_new_session`); SIGTERM and SIGHUP end `run` like Ctrl+C. Under
  systemd, `KillMode=mixed`, so that the stop signal goes to magnetifier and
  systemd's last kill still reaches the daemon.
- `msiexec` takes its command line as one string, and the paths have
  spaces: quote them. The MSI holds no license file; `SOURCE.txt` says
  where the source and the license are.
- The pin lives in the code (`own_transmission.py`: version, addresses,
  hashes). A newer Transmission is a release of magnetifier: new hashes, a
  real run, then `transmission install --force` for the user.
- A `transmission/config` from 0.2.2's `install.ps1 -Transmission` (the
  GUI's) carries over: the daemon reads the same settings file and the
  same torrents. The GUI must not run with it at the same time; the peer
  port in use tells.
- Relative folders in `rules.toml` are taken from its folder (fixed in
  0.5.0; DESIGN), so a test configuration in a scratch folder keeps its
  files there.
- Transmission 4.1.4 drops tracker replies for a torrent whose tracker
  list changed while it runs (DESIGN). A test that hands it peers through
  a tracker must give that tracker when the torrent is added, or restart
  the daemon after editing the trackers; otherwise the daemon seems to
  ignore the peers.
- Changing `utp-enabled` over RPC while the daemon runs left it without
  UDP sockets on Windows ("Couldn't create any UDP sockets": no DHT and no
  uTP until a restart). Change it in `settings.json` while it is stopped.
- `run` writes `dht.bootstrap` from `[crawler] bootstrap` before every
  start; Transmission reads it only when it starts.

On Linux: a full run on a VPS (the daemon built there, downloads on, run
as a systemd service) worked on 8 December 2026. What it showed still
belongs in README (section 2).

## 1b. 0.6.0: setup and tray for Windows, terminal setup and menu for Linux

Built on 13 December 2026, with the user's picks (Transmission bundled
into the setup; the rest as below). Where the build went another way
than this plan:

- Python 3.14 (3.14.11) in the setup, not 3.13: 3.13 no longer gets
  Windows builds (3.13.18 has none). The whole unit suite passes on it.
- The setup is `magnetifier-<version>-setup.exe`; Inno Setup 7.1.1.
- The Linux setup writes the page's address into `rules.toml`, not into the
  drop-in, so a `run` from the terminal behaves as the service does. A
  `--web` in an existing unit (the VPS pack's) is read as the default.
- A silent install does not start the tray (`skipifsilent`); a silent
  update keeps "Start with Windows" as the tray last set it.
- Notifications when a download finishes: none.
- `linux/` ships in the Windows copy too (its tests run there).

Tested here: the tray's process control (an ordered stop by Ctrl+Break
from a process without a console, the kill after the timeout, an exit by
itself), single instance and `--quit`, the icons; the setup built, a
silent install, the tray with `run` and the page, an update over a running
copy (stopped in order, the store and `rules.toml` backed up, a dropped
file removed, user files kept), start with Windows and PATH set and
removed again exactly, a silent update keeping the tray's autostart
choice, an uninstall keeping the data; the unit suite with the bundled
Python. Not yet: the wizard clicked through, a real download through an
installed copy, the Linux setup outside CI, and the user's Linux box.

Decided on 8 December 2026. Four new ways in, one release (0.6.0):

1. Windows: a setup program, `magnetifier-setup-0.6.0.exe`, that brings
   its own Python, so nothing has to be installed first.
2. Windows: a launcher, `magnetifier.exe`, that lives in the tray.
3. Linux: an installer with dialogs in the terminal (`whiptail`).
4. Linux: an interactive menu in the terminal over the existing commands.
   Windows users have the page and the tray, so there is no Windows menu.

The rule for all four: the program stays as it is. The commands,
`rules.toml` and its schema, the files and folders next to
`magnetifier.py`, the page, `install.ps1` and `install.sh` (and their
options) and the store do not change for them. The new pieces only call
what exists: `magnetifier.py` commands, `config.load_config` and
`save_config` (as the page and the installers already do), `install.sh`.
If one of them needs something the program lacks, that is a change of
direction and goes here first.

### Where the new files go

```
windows/
  tray.pyw            the tray: icon, menu, starts and stops run (ctypes, standard library)
  traycore.py         what the tray does without the icon: start, stop, status, autostart (tested)
  launcher.cs         magnetifier.exe: starts python\pythonw.exe tray.pyw; carries the icon
  magnetifier.iss     the Inno Setup script
  build.py            builds dist\magnetifier-setup-<version>.exe from what git holds at HEAD
  make_icons.py       writes the .ico files (running, stopped, error) from code
linux/
  setup.sh            a short shim: finds python3 3.11 or newer, then runs setup.py
  setup.py            the installer with dialogs (standard library)
  menu.py             the menu; installed as the command magnetifier-menu
  tui.py              whiptail through subprocess, with plain prompts as the fallback
tests/test_traycore.py, tests/test_tui.py
```

The build's downloads and output (`.tools/`, `dist/`) go into
`.gitignore`. `run.log` and `setup-<time>.log` are already covered by its
`*.log`. Binaries are never committed. The setup program is attached to the GitHub
Release, with its `.sha256`.

### 1. The Windows setup program

Built with Inno Setup (free; its license allows this use), driven by
`windows/build.py`. The same script runs on this PC and in CI:

1. `git archive HEAD` into a staging folder: the program as it is.
2. The Python 3.13 "embeddable package" from python.org, pinned by size and
   sha256 in `build.py`, unpacked into `python\`. It has `pythonw.exe`,
   `ctypes`, `sqlite3`, `lzma` and `tomllib`; it has no pip and no venv,
   and needs neither.
3. Transmission: `magnetifier.py transmission install` on the build
   machine (the pinned MSI, checked by hash), and its files are bundled
   into `transmission\4.1.4\`. The setup then works offline, and no msiexec
   runs on the user's PC. GPL: `COPYING` and `SOURCE.txt` go with it (the
   MSI holds no license file; SOURCE.txt names the source).
   The alternative is to run `transmission install` during setup (a 23 MB
   download then). Bundling is my pick.
4. `launcher.cs` compiled with the C# compiler that comes with Windows'
   .NET Framework 4 (`csc.exe`, so nothing to download), with the icon and
   the version in the file.
5. Inno Setup, pinned and unpacked into `.tools\` (its installer's
   `/PORTABLE=1`), compiles `magnetifier.iss`.

The installed folder has the repository's layout plus two things, so
everything that resolves "next to `magnetifier.py`" works unchanged:

```
%LOCALAPPDATA%\Programs\magnetifier\
  magnetifier.exe         the launcher
  python\                 the bundled Python
  magnetifier.py, ...     the program, as in the repository
  windows\tray.pyw ...
  transmission\4.1.4\     the bundled daemon
  rules.toml, magnetifier.sqlite3, backups\, transmission\config\, library\   (the user's; made at first start or by the wizard)
```

The setup:

- Is per user, without administrator rights (`PrivilegesRequired=lowest`).
  The folder must be writable, because the store and `rules.toml` live
  there, so Program Files is out.
- Has a wizard with three choices: the folder; the page on this PC only
  (`127.0.0.1`, default) or on the local network; start with Windows
  (default on). It also offers a Start-menu entry, a desktop icon (off),
  and the command `magnetifier` on the user's PATH (off; a `magnetifier.cmd`
  that calls `python\python.exe magnetifier.py %*`).
- Makes `rules.toml` from the example only when there is none, then sets
  `own = true`, the url on 9092, `destination = "library"` and the chosen
  `web`, as the VPS pack did.
- On an update: asks the tray to stop magnetifier in order
  (`magnetifier.exe --quit`, which waits), runs `backup`, copies `rules.toml`
  to `backups\rules.toml.before-<version>`, replaces only the program's
  files (and removes those the new version no longer has, from the old
  version's manifest), then starts the tray again.
- Uninstalls by stopping magnetifier the same way, then removing the
  program, the Start-menu and autostart entries and the PATH entry. It asks
  whether to delete the user's data as well (default: keep). Inno Setup only
  removes what it installed.

### 2. The tray launcher

`magnetifier.exe` starts `python\pythonw.exe windows\tray.pyw`. Only one
tray runs (a named mutex); a second start opens the page instead.

- Starts `python\python.exe magnetifier.py run` as a child, without a window
  (`CREATE_NO_WINDOW`, `CREATE_NEW_PROCESS_GROUP`). Its output goes to
  `run.log`, with the previous one kept as `run.log.1`.
- Stops it in order with Ctrl+Break, as a terminal would. The tray has no
  console of its own, so it attaches to the child's
  (`AttachConsole(pid)`), sends `CTRL_BREAK_EVENT` to its group, and
  detaches. `run` then stops its own Transmission (`transmission-stop`
  `closed`). It waits up to 90 seconds; only then does it kill the child.
- The icon has three states: running, stopped, error. The tooltip shows a
  status line from `/api/status` every 10 seconds (torrents in the store,
  downloads active).
- The menu: Open page; Open downloads folder; Start / Stop; Start with
  Windows (a tick; `HKCU\...\Run`); Open folder (logs, rules); Quit (stops
  in order, then exits).
- If `run` ends by itself (exit code 3 when its Transmission quit, or a
  crash): it restarts up to three times in ten minutes, then the error
  icon and a balloon naming `run.log`. Port 5190 already answering at
  start (another `run`) means the page opens and nothing starts.
- Windows logging off or shutting down: the tray's window (a hidden
  top-level window, not a message-only one, which gets no broadcasts)
  handles `WM_QUERYENDSESSION` and `WM_ENDSESSION` by stopping in order.

`traycore.py` holds everything except the icon and the menu, so the unit
tests drive it with a stand-in for `run`: start, ordered stop, kill after
the timeout, restart limit, single instance, autostart entry. `tray.pyw
--selftest` creates the icon, removes it and exits 0, for CI.

### 3. The Linux installer with dialogs

`bash linux/setup.sh` in the unpacked or cloned folder. It installs in
place, as `install.sh` does. `install.sh` and its options stay as they are
for scripts and CI. The shim refuses without a terminal and names
`install.sh` instead. With `whiptail` (on Debian and Ubuntu by default)
the questions are dialogs; without it, plain questions. The screens, in
order:

1. What will happen, and the checks: python3 3.11 or newer with `venv`;
   free space; whether the ports (5190, 9092, 51424) are free.
2. Download, or crawl only (`--dry-run`).
3. magnetifier's own Transmission (default yes): it shows the missing
   build packages and offers `apt-get install` for them. The build shows
   the percentages `transmission install` prints, in a gauge.
4. The archive tools: offers `p7zip-full`, and `unrar` where apt has it.
5. The page: this machine only (default), the local network, or off; the
   port.
6. Where finished downloads go (default `library`).
7. A systemd service (default yes). Optional extras: a nightly backup
   timer (keep 3), and the commands `magnetifier` and `magnetifier-menu`
   in `/usr/local/bin`.
8. A summary, then the work, with its log in `setup-<time>.log`.

What it does is what `install.sh` does: it calls `install.sh` with
`--transmission` and `--service` as chosen. Settings go through
`config.save_config`, after a copy into `backups/`. Crawl-only is a
systemd drop-in (`magnetifier.service.d/mode.conf`), so the unit stays
`install.sh`'s; the drop-in also carries `--web` and, from the VPS pack,
`ProtectSystem=strict`, `ReadWritePaths=` the folder and the destination,
`PrivateTmp`, `NoNewPrivileges` and `KillMode=mixed`. Run again, it
reads the current choices and offers them as the defaults: that is how to
change them, or to update after a `git pull`.

`sudo` is asked for once in the plain terminal (`sudo -v`) before the
first dialog that needs it, because a password prompt cannot sit behind a
whiptail screen. Without sudo, the steps that need it are skipped and
named.

### 4. The Linux menu

`magnetifier-menu`, or `python3 linux/menu.py`. One screen, each entry
one existing command, its output in a scrolling box:

- Status: the service and `/api/status`, in a few lines.
- Search the store (`find WORDS`); newest; downloads (`find --decision
  download`, `--decision finished`).
- Start, stop, restart the service. Without a service: run in this
  terminal (Ctrl+C returns to the menu).
- Follow the log (`journalctl -u magnetifier -f`, or the log file).
- Edit `rules.toml` in `$EDITOR` (`nano` when unset), then `check`. A
  refusal is shown; `run` reloads a good file by itself.
- Back up now; magnetifier's own Transmission (`transmission status`);
  `check`; how to reach the page through an SSH tunnel.

`tui.py` is shared by the installer and the menu. The unit tests drive
both with a stand-in `whiptail` (a script that answers from a list) and
with the plain-prompt fallback.

### CI

- `windows-setup` (windows-latest): `build.py`, then a silent install into
  a temporary folder (`/VERYSILENT /DIR=...`). Then the bundled Python
  runs `check` and `tools/own_check.py`, and `tray.pyw --selftest`. A
  silent update over it must keep `rules.toml` and the store. A silent
  uninstall must leave the data. The `.exe` and its `.sha256` are kept as
  the job's artifact.
- `linux-setup` (ubuntu-latest, which has systemd and sudo without a
  password): `setup.sh` with the stand-in whiptail. One pass without a
  service; one with the service, the backup timer and the commands. It
  checks the unit, the drop-in and the page, then `menu.py` with scripted
  choices.
- A tag `v0.6.0` starts a release job (`contents: write` for that job
  only) that attaches the setup program and its `.sha256` to the GitHub
  Release. Making the release is outward-facing: only when asked.

### The order of work

1. `windows/traycore.py` and its tests, then `tray.pyw` (one step:
   the tray works from a source checkout with any Python).
2. `launcher.cs`, `make_icons.py`, `build.py`, `magnetifier.iss`; the
   local build and a silent install into a scratch folder.
3. The `windows-setup` CI job.
4. `linux/tui.py` and its tests, then `setup.py` and `setup.sh`.
5. `linux/menu.py`.
6. The `linux-setup` CI job; README ("Windows: setup and tray", "Linux:
   setup and menu"), DESIGN, `__version__` 0.6.0. Then the commit, and the
   push and the release when asked.

### Testing it

- Windows, here: the local build, then an install into a scratch folder
  with its own ports in its `rules.toml` (9196, 51428, 5195), so it does not
  meet the PC's own setup. The tray started, a real download from the
  section 11 recipe, an ordered stop, an update over it, an uninstall.
  Nothing runs at Windows start during the tests; the autostart tick is
  tested and removed.
- Linux: CI, then the user on a Linux box. On a box that already runs the
  service (the VPS), `setup.sh` in that folder is an update of that
  install. That is a real test of the update path, and the unit stays
  the same.

### Traps

- The embeddable Python's `python313._pth` decides `sys.path`. With it, the
  script's own folder may not be on the path, and `PYTHONPATH` is
  ignored. Add the install folder (`..`) to the `._pth`, and check that
  `import config` works from `tray.pyw` and from `magnetifier.py`.
- Windows Firewall asks the first time the bundled `python.exe` (the
  crawler's UDP, and the page when it is on the network) and
  `transmission-daemon.exe` listen. They are new paths, so it asks again
  even where it was answered for the old ones. A per-user setup cannot add
  firewall rules; the wizard's last page says what the prompts are.
  Downloading works either way.
- SmartScreen warns about an unsigned setup program ("unknown publisher").
  Signing costs money; not planned. Antivirus programs sometimes flag new
  unsigned launchers; keep `launcher.cs` small and readable, and say so in
  README.
- Inno Setup's own "close applications" (Restart Manager) would end
  `python.exe` without the ordered stop. Use `magnetifier.exe --quit` first
  and leave Restart Manager as the fallback.
- `AttachConsole` fails while the tray is attached to another console. Do
  one stop at a time, and `FreeConsole` before and after.
- The PC's own setup in the repository folder keeps working as it does.
  The setup program installs elsewhere and never touches it. Moving one's
  data into the installed copy is a copy of `rules.toml` and the store
  (README says how), not something the setup does unasked.
- `whiptail` sizes: fit the dialogs to `tput lines` and `cols`; long output
  goes into a `--scrolltext` box, never a message box.

### Open, the user's call (user-visible)

My picks are above. Still to settle:

- The tray's menu entries and the status line.
- The wizard's questions and their defaults: page on this PC only;
  start with Windows on.
- Whether the uninstaller's "delete my data" defaults to keep.
- Notifications when a download finishes: a balloon, off by default, or
  none.
- Bundling Transmission into the setup program, or fetching it during
  setup.

## 2. The first run on Linux

Expected to work with small changes: the code is standard library and
path-agnostic, and since 0.3.0 CI runs the unit tests, the e2e and
`install.sh` on Ubuntu. What is left is a real Transmission, the archive
tools and systemd. Do it on a throwaway VM or the eventual box with the
recipe in section 11.

Since 0.5.0 the run uses magnetifier's own Transmission (section 1a),
built on the box by `transmission install`. That removes the first three
traps below; they still apply with `own = false` and a packaged daemon.

Traps

- The packaged `transmission-daemon` runs as its own user
  (`debian-transmission` on Debian and Ubuntu) and writes files as that
  user. magnetifier must be able to move and delete them: run it as that
  user, or put both in one group and set Transmission's `umask` to 2, or
  run as root (not recommended). Check `ls -l` on a finished download before
  blaming the code.
- The daemon rewrites `settings.json` on exit. Edit it while the daemon is
  stopped, or change live settings with `transmission-remote`.
- `staging_dir` is the daemon's `download-dir`; `incomplete-dir-enabled`
  stays off, and so do `download-queue-enabled` and `seed-queue-enabled`
  (section 0).
- The build: a compiler, CMake and the development packages of curl and
  OpenSSL (section 1a). `transmission install` names what is missing
  before it downloads anything.
- Tool names: `7z` from the `7zip` package (new) or `p7zip-full` (old),
  `7zz` from upstream, `unrar` (non-free) or `unrar-free`, whose options
  differ (`find_tool` must not take `unrar-free` for `unrar`).
- systemd: `After=transmission-daemon.service`; `Restart=always` with a start
  limit; `WorkingDirectory` is the folder, so relative paths resolve there.
  `python3-venv` must be installed for `python3 -m venv`.
- The example binds the page to all interfaces. On a shared or public box
  bind `127.0.0.1` and tunnel (section 9).
- Destinations on another disk mean cross-filesystem moves (section 0).

Done when both test torrents finish end to end on Linux, `install.sh
--service` starts the unit, README says so, and the Linux-specific changes
are in a pull request with notes.

## 3. Hooks: done in 0.3.0

Built as designed here, with the contract in README "Hooks": `hookrun.py`
runs them; the engine's `judging` step (in `KEEP_INFO`) hands them to a
`HookWorker` and takes the result back under the lock; post-processing
runs `after_download` before the moves and `after_move` after them; a
torrent still `judging` at startup is judged again; event `hook`; the
`hook` command; the Hooks box in Settings; the note on the Matches rows
and in the torrent detail; `hooks/echo.py` and `hooks/ask-model.py`; fake
hooks in `tests/test_hooks.py` (including the lock left free while a slow
hook runs, and a timeout that stops the hook and the process it started);
the e2e has a hook turn one download down. A user can write a script that
says no to a download and see why on the page.

Changes from the design that was here, and why:

- Exit codes 0, 10 and 20 instead of 0, 1 and 2: Python exits with 1 on a
  crash and with 2 on a usage error, and neither may read as a verdict.
- A `before_download` "ask" goes to `queued` (waits for the user), not to
  `waiting`: `_promote_waiting` pushes waiting torrents by itself as soon
  as a slot is free.
- After a download, "ask" keeps the files with the note; there is no queue
  to wait in at that point.
- A dry engine (`run --dry-run`) runs no hooks; `[hooks] dry_run` is the
  way to watch verdicts without acting on them.
- `wanted` narrows only a `before_download` yes that leads straight to a
  push.
- No `match.tokens` and no `store.times_seen` in the payload: neither is
  tracked yet. Add them when they are; fields are only ever added.
- `[hooks] pass_env` names what a hook may see of the environment (a key
  for a model); everything else is left out.
- A rule's own hooks are set in `rules.toml`; the page keeps them when it
  saves the rule but has no fields for them.
- The module is `hookrun.py`: a `hooks.py` next to the `hooks/` folder is
  a trap for imports.
- The model hook is `hooks/ask-model.py`, not `ask-ollama.py`: its
  settings are in a file of its own, and it speaks Ollama's API and the
  OpenAI chat API (section 8).

Still open from this section: the probe's call of `after_download` with
`probe: true` (section 4).

## 4. Probe first

A rule takes the small files first, a hook or the user judges them, and only
then the big files are selected in the same torrent.

Rule keys: `probe_first = true`; `probe_max_file_size = "8M"` (files at most
this size form the probe; they pass the blacklist but not `ext_allow`, which
applies to the final selection); `probe_types = []` (optional narrowing,
such as `["jpg", "png", "nfo", "txt"]`); `probe_timeout = "30m"`.

Choosing the files: `probe.plan_probe` (0.3.0; the `probe-plan` command
shows it) takes the files up to `probe_max_file_size` of `probe_types`,
counts the pieces they touch and how much of other files comes with them,
and with a budget keeps the cheapest files first. Plan by piece, never by
file size (see Traps). Use it for the selection, put its numbers
(`download`, `along`) in the probe's note, and add a `probe_budget` key
(bytes of whole pieces, not of files) once real torrents show what a sane
default is. A torrent whose pieces alone blow the budget is skipped: an
empty plan (`probe-plan` exits 1) means decision `rejected` with the cost
in the note, never a whole download instead; `push` on the page still
takes it if the user wants it.

Mechanics

- Push as today with `files-unwanted` for everything but the probe. Phase
  `probing` in `Watched`, decision `probing` in the store (in `KEEP_INFO`).
- `tick`: the probe is complete when every wanted file has `bytesCompleted
  == length` in the `files` field (not `percentDone`, which also reads 1.0
  here). Then run `after_download` with `probe: true` and the probe paths.
  Exit 0: `files-wanted` for the rule's final selection, `torrent-start`
  if Transmission stopped it (ratio limits do that), phase `download`. Exit
  10: remove with data, `rejected`. Exit 20: `queued`, with the probe files
  viewable on the page (served read-only from staging through an endpoint
  limited to the probe paths of queued torrents; images and text only).
- No hook configured: the probe goes to the queue for the user. That is the
  "look at the cover" case.
- A probe that does not finish within `probe_timeout` is `stalled`.

Traps

- Pieces, not files: Transmission fetches whole pieces, and a file costs
  every piece it touches. A 4 KB info file that straddles two 16 MiB
  pieces costs 32 MiB, nearly all of it bytes of its neighbours, which
  land in `.part` files. Expected, not a leak; `plan_probe` says how much
  (`download`, `along`), and the budget counts those bytes.
- After the probe completes, Transmission reports the torrent complete
  (status 6). The done detection in `_tick_download` must not run in phase
  `probing`.
- Re-selecting files changes `sizeWhenDone`, `leftUntilDone` and
  `percentDone` back down; the stall timer starts afresh at the switch.
- `seed_hours` and `when_done` apply after the real download, not the probe.

Tests: the fake Transmission gets per-file `bytesCompleted` and a way to
complete only the wanted files. Cases: hook yes, hook no, no hook (queue),
probe timeout, Transmission stopped the torrent after the probe.

## 5. Archives as containers

Per rule an archive is the goal (kept closed and moved by type, multi-part
sets together), a container (opened; only the listed types kept and routed;
the rest deleted), or ignored (never selected). Today's behaviour, extract
once and keep everything, becomes container mode with `keep_types` empty.

Rule keys: `archives = "goal" | "container" | "ignore"` (default `goal`);
`keep_types = []` (defaults to `ext_allow`); `archive_depth = 1` (nested
archives opened to this depth); `on_incomplete_set = "reject" | "take"`.

Mechanics

- Selection: when the first part of a set is wanted, all its parts are
  wanted whatever their extensions (`.r00`, `.7z.002`, `.z01`);
  `archive_kind` already knows first parts. Sets with missing parts are
  rejected before the push when `on_incomplete_set` is `reject`.
- Container: extract into `<staging>/<torrent>/.magnetifier-extract/<archive>/`,
  apply the rule's file filter (types, sizes, keywords, blacklist) to what
  came out, move the kept files by their type routes, delete the extraction
  folder and the archive (inside staging, so allowed). Repeat for archives
  among the kept files until `archive_depth`.
- Goal: no extraction; `route` by the archive's type as for any file.

Traps: "Extraction" in section 0, plus: `7za` cannot read rar; `unrar-free`
is not `unrar`; a zip with `.z01` sidecars is one set; `.tar.gz` is one
archive, not a tar inside a gz; extension case; names inside archives that
are invalid on Windows (sanitize when moving out).

Tests: archives built in the test (zip and tar from Python; 7z and rar only
when the tools exist, skipped otherwise), hostile entries (`../x`, absolute,
symlink), multi-part zips, nesting to depth 2, the three modes, incomplete
sets.

## 6. Page work that goes with sections 3 to 5

- The "why" of every decision in one place: rule, tokens, file filter
  result, hook verdict and note, probe state. Stored in `note` (text) and
  `post` (JSON) as today; shown in the match and download detail.
- A queue row shows the probe files (images inline, text in a box) when it
  came from a probe.
- Settings: the hooks box (done in 0.3.0), archive mode in the rule editor
  (5), the probe keys (4).
- One file, no framework, served by the same process, as today.

## 7. Advanced rules as scripts

A rule may be a Python function over a documented object, for people who
outgrow the form. Both modes share one engine and one test suite.

Design

- `rules.toml`: `[[rule]] name = "..." script = "rules/doom.py"`. The other
  keys, where set, still apply as a pre-filter; the script decides the rest.
- The script defines `def decide(c) -> Decision`. `c` is a `Candidate`:
  `name`, `tokens`, `size`, `files` (path, size, type, tokens), `infohash`,
  `seen_at`, `times_seen`, `blocked_by`, `rule` (the rule's own keys), and
  helpers `c.has(*words)`, `c.files_of(*types)`, `c.total_of(*types)`.
  `Decision(action="download" | "skip" | "ask" | "log", wanted=None,
  note="", label=None)`.
- Scripts run in-process: thousands of candidates an hour make a subprocess
  each too slow. They are the user's own code, trusted like `rules.toml`.
  Guard with try/except (an exception is `skip` with the error as the note,
  logged once per script per reload), measure time, and warn on the page
  when a script averages over 50 ms.
- Reload with `rules.toml` (the file watcher exists): import the module
  fresh; a syntax error shows in the rules error box and the previous
  version keeps running.
- Form rules compile to the same `Match`; `matching.evaluate` stays the one
  engine. The page gets a script editor with the existing Test button, which
  runs `decide` on the fixtures and on a pasted torrent.

Traps: heavy imports slow every reload; state kept across calls leaks; file
reads per call starve the crawler. Document "pure, fast, no I/O" and ship
`rules/example.py`.

## 8. The agent

An optional judge and summariser on the user's own model (Ollama first) or
a key the user supplies. Built on hooks and the store; the application never
calls a model unless configured.

Done in 0.3.0: `hooks/ask-model.py`, a `before_download` hook with its
own settings file (`hooks/ask-model.toml`, from the example next to it):
`provider` (`ollama` | `openai`, the latter for llama.cpp, LM Studio, vLLM
or a hosted service), `url`, `model`, `key_env`, `timeout`,
`min_confidence`, `no_brief`, `max_files`, `structured`, and `[briefs]`, a
brief per rule name. It sends the brief, the name and the file list (in a
block marked as data, since the names come from strangers), asks for
`{"verdict": "yes|no|unsure", "confidence": 0..1, "why": "..."}` with a
JSON schema at temperature 0, and maps `unsure` or low confidence to ask;
an unreachable model or an answer of the wrong shape exits 3, an error
for `on_error`. The why is the hook's note, so it is stored and shown.
Tested against a fake server only.

Change of direction: there is no `[agent]` section in `rules.toml`. The
app never calls a model, so the model's settings belong to the program
that does, and `rules.toml` only names it. Whatever the agent grows into
keeps its settings the same way.

Design for what is left

- Limits, when the hook decides more than a yes or no per torrent:
  `may = ["judge"]` (later `"approve"` within limits and `"summarize"`),
  `max_approvals_per_day`, `max_gb_per_day`, `dry_run = true` by default;
  in the hook's settings file.
- Judging probes: the same hook at `after_download` with `probe: true`
  sends the small files too (text inline, images as base64 for a
  multimodal model).
- Summaries: a `summary` command and a page card: what was found, taken and
  rejected and why over the last night, from the store, with an optional
  model paraphrase.
- Provider code: one function per provider, JSON over `urllib`, no SDKs
  (the standard-library rule); `ask-model.py` has Ollama and the OpenAI
  chat API, and Anthropic's Messages API would be a third. Read the
  provider's current documentation for endpoints and model names when
  implementing; they change, and memory is wrong about them.
- Privacy: only names, file lists and probe files go to the model; with
  Ollama nothing leaves the machine. Say so on the page.

Traps: models say yes too easily; the threshold and the daily limits are the
brakes, and `dry_run` stays the default until the user has watched a few
nights. Images can be large; downscale them. A local model on a small box can
take minutes; the hook timeout must allow it, and the queue does not wait on
it because hooks run on their own thread.

## 9. Before a box on the internet

- The page: bind `127.0.0.1` and reach it over an SSH tunnel (`ssh -L
  5190:127.0.0.1:5190 box`), or put a reverse proxy with its own
  authentication in front and add its host name to `web_hosts`. There is
  no login form and none is planned (changed on 7 December 2026; AGENTS.md
  declines a login system). Since 0.3.0 the server refuses a write without
  the `X-Magnetifier` header, from another origin, or for a host name it
  does not know, and the page cannot be framed. That covers other web
  sites in your own browser (cross-site requests, DNS rebinding), not
  someone who can reach the port. Nothing in the page is safe to expose
  without the tunnel or the proxy.
- A dedicated user and a systemd unit with `ProtectSystem=strict`,
  `ReadWritePaths=` for the folder, staging and destinations,
  `PrivateTmp=yes`, `NoNewPrivileges=yes`.
- The provider's acceptable-use policy on BitTorrent and the DHT; some
  forbid it. Decide before renting.
- Backups of the store (`backup` from cron, with `--to` on another disk),
  logs to journald, a disk-space guard (stop pushing when the staging disk
  is under a threshold; `check` warns), time synchronised.
- Bandwidth: `max_rps` for the crawler, Transmission's speed limits,
  `max_active`.

## 10. Later

- A qBittorrent adapter (its Web API behind the same interface as
  `transmission.py`: add, get by hash, set wanted, start, stop, remove with
  data), for people who would rather use theirs. Only when someone asks.
- Dropped on 8 December 2026: a downloader of our own. magnetifier's own,
  pinned Transmission (section 1a) gives the control it was meant to give,
  and Transmission's license allows a patch where one is ever needed.
- Notifications (an `after_move` hook can already post anywhere),
  peer-count rules (needs an adapter that reports scrape counts),
  BitTorrent v2.
- Re-uploads by content: the size hash (0.4.0) misses single files of a
  whole number of MiB, and so most Linux ISOs, which are padded to whole
  MiB. For single-file torrents the `pieces` field is the same for the
  same file at the same piece length; a hash of it, taken when the info
  dict arrives, would catch them. Only if the misses show up in practice.

## 11. How to verify: the recipes

Unit tests: `python -m unittest discover -s tests` (259 tests, about a
minute). End to end: `python tools/e2e.py` (fake feed, fake Transmission
that writes files; needs pyzmq). Page: `python tools/demo.py`. CI:
`.github/workflows/ci.yml` runs the first two and both installers on
Ubuntu and Windows for every push, and since 0.5.0 a job that installs
the pinned Transmission (built from source on Ubuntu, from the MSI on
Windows) and runs `tools/own_check.py` with it; look at the run before
calling a step done.

A hook on one torrent: `python magnetifier.py hook before_download
<file.torrent> --payload` prints what the hook would get, and without
`--payload` runs it and prints the verdict; nothing is stored or sent. For
the model hook with a real model: Ollama running with a model pulled,
`hooks/ask-model.example.toml` copied to `hooks/ask-model.toml` with
`model` and a brief for the rule, then the same command.

magnetifier's own Transmission for a moment: `python magnetifier.py
transmission install`, then `python tools/own_check.py` (`run` in a
scratch folder starts the real daemon, checks what it answers and stops
it; nothing is downloaded).

Real run, with official or freeware torrents only (a Debian or Ubuntu
netinst, the Doom shareware sets on archive.org), after `transmission
install`:

1. A test configuration apart from your own: copy `rules.example.toml` to a
   scratch folder; set `db`, the `web` port, `transmission.url` and
   `peer_port` to ports your own setup does not use (9195 and 51427, say),
   `staging_dir`, `destination` and the routes (relative folders are taken
   from the scratch folder); keep two rules that match the test torrents
   with `ask = false` (the example's `linux-iso` and `doom-shareware` do);
   crawler off. With `own = true` the scratch folder gets a `transmission/`
   of its own for the daemon's state; the program is the one installed
   next to `magnetifier.py`.
2. `python magnetifier.py -c <scratch>/rules.toml run --no-crawler --web
   127.0.0.1:5193 --exit-after 2400`; watch the page and the log.
3. `python magnetifier.py -c <scratch>/rules.toml inject <file.torrent>
   --push` for each torrent: `run` sends it within seconds.
4. Done when both are `finished`, the files are in the destination folders
   and match their published hashes (Debian's `SHA256SUMS`, archive.org's
   md5 in the item's metadata), Transmission's list is empty and the
   staging folder is empty; after Ctrl+C, `transmission-stop` says
   `closed`, nothing answers on the url and the peer port is free. Delete
   the downloads afterwards.

Report what was and was not tested, with the Transmission version and the
operating system, in README.

## 12. Upstream

Two findings about Transmission 4.1.4 deserve an issue each in its tracker,
with the evidence in README "Transmission": the GUI's DHT socket off the
peer port with a random port, and `bind-address-ipv6` left unset binding
web requests to a global IPv6 address without fallback. The maintainer
decides whether and when.
