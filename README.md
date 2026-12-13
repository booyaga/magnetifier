# magnetifier

magnetifier = magnifier (the detective) + magnet (the torrent).

**A magnet archaeologist.** magnetifier keeps a standing search running
over the BitTorrent DHT and downloads whatever your rules match, with
Transmission doing the downloading. It needs no index site, no tracker and
no outside service: its own crawler walks the DHT, samples the infohashes
other nodes know about, fetches each torrent's exact file list from its
peers, and remembers everything it has seen. Rules on the torrent name and
the file list (keywords, file types, sizes) decide what to take; a global
blacklist decides what is never looked at; when a download is done the
files are moved where they belong (per file type if you like), archives
are extracted, and the torrent with its leftovers is removed. A web page
on the box shows it all and is where the rules and settings are edited.

What it is for: things that no longer have a home. Abandonware, old drive
dumps, scans and image packs, the cover art of one known album, a film
known only by its poster, that one Red Alert map you shared in 2005.
Write a rule, let it run, and the DHT brings the matches by when it
reveals them: sometimes in minutes, sometimes in weeks.

What it is not: a judge. magnetifier finds and downloads by the rules you
give it. Whether a find is the right thing is for you, or for the scripts
you run on its output. What you search for and download is your
responsibility.

Where it is going: a self-contained, agentic magnet archaeologist. The
rule engine should become the most capable one there is for finding and
taking torrents from the DHT, with a simple mode of forms and an advanced
mode where a rule is a small script over everything magnetifier knows.
Hooks already let your own programs judge a find before and after the
download, and one that ships asks a model of yours whether a find is what
a rule is looking for. On top of the hooks, an agent of your own, running
on your local models (Ollama and the like) or a key you supply, can watch
the finds or decide about them to whatever degree you allow. Transmission
stays the downloader, as magnetifier's own copy of one pinned release. The
order and the reasoning are in `DESIGN.md`; the next steps, with their
designs and traps, in `PLAN.md`; the rules for working on it are in
`AGENTS.md`. Contributions are wanted, and `AGENTS.md` says how.

State of the project (version 0.6.0): working, tested with 311 unit tests
and an end-to-end run against a fake Transmission (in which a real hook
process turns one download down), both run on Linux and Windows for every
push, the page in a browser, real crawls of the DHT (a night of crawling
on a home line fetched about ten thousand torrents with their file lists;
a quarter were blocked by the shipped blacklist), and real runs against
Transmission 4.1.4 on Windows: in 0.2.2 a Transmission of the user's, in
0.5.0 magnetifier's own, which `run` starts and stops (both times two
official torrents went from the rules through Transmission into their
destination folders). It has not yet run on a Linux box against a real
Transmission; that is next. Python 3.11 or newer, standard library only.
Since 0.6.0 a setup program for Windows (with the tray) and a setup with
questions for Linux (with a menu). GPL-3.0-or-later (0.4.1 and earlier:
MIT).

## Layout

```
magnetifier.py          the engine and the commands (Python 3.11+, standard library)
crawler.py              the DHT crawler and metadata fetcher (also runs alone: python crawler.py --minutes 2)
matching.py             keywords, blacklist, file filters, rule evaluation
config.py               rules.toml: settings sections, the shipped blacklist, rule defaults
store.py                SQLite: every torrent seen, its decision, the tried flag, your labels, the rule versions
transmission.py         Transmission RPC (urllib, no dependency)
own_transmission.py     magnetifier's own Transmission: the pinned release, its install, start and stop
post.py                 after a download: move by type, extract (two levels), clean up
hookrun.py              hooks: your own programs, run with JSON on stdin; the exit code is the verdict
probe.py                what fetching only the small files of a torrent costs, piece by piece
webui.py                the page's JSON API, served by `run`
web/index.html          the page (one file, no build step)
hooks/echo.py           the smallest hook: answers as it is told (for trying the contract)
hooks/ask-model.py      a hook that asks a model of yours; its settings: hooks/ask-model.example.toml
install.sh, install.ps1 the installers for Linux and Windows (see "Setting it up")
windows/                the Windows setup and tray: tray.pyw (the icon and menu), traycore.py (starts and stops run),
                        launcher.cs (magnetifier.exe), magnetifier.iss (Inno Setup), setup_steps.py (its steps),
                        build.py (builds the setup), make_icons.py (the icons, drawn by code), magnetifier.cmd
linux/                  setup.sh and setup.py (the setup with questions), menu.py (the menu), tui.py (whiptail or plain questions)
rules.example.toml      the example settings and rules; copied to rules.toml on the first run (rules.toml is yours and not in Git)
fixtures/sample.jsonl   eleven made-up torrents (fake hashes) for the tests and the fakes
tests/                  unit tests:  python -m unittest discover -s tests   (311 tests, about two minutes)
tools/fake_transmission.py  a stand-in for Transmission's RPC that "downloads" to a folder (and for its daemon)
tools/own_check.py      run with the real pinned daemon in a scratch folder: started, checked, stopped (nothing downloaded)
tools/fake_firehose.py  publishes a JSON-lines file over ZeroMQ, like magnetico would
tools/e2e.py            fake feed -> magnetifier -> fake Transmission -> files on disk, checks everything
tools/demo.py           the page with moving fake data:  python tools/demo.py --port 5190
.github/workflows/ci.yml  the unit tests, the e2e, both installers and the pinned Transmission (built, started, stopped) on Linux and Windows,
                        the Windows setup (built, installed, tested, uninstalled) and the Linux setup with its service, for every push
requirements.txt        pyzmq, only needed for a zmq:// outside feed and the fake firehose (so for the e2e)
DESIGN.md               the decisions, what is planned, what will bite
PLAN.md                 the next steps in order, each with its design, acceptance test and traps
AGENTS.md               the goal, what must hold, how to check work, how to contribute (for people and their agents)
```

## How it works

1. **Crawl.** `crawler.py` joins the DHT (BEP 5), asks every node it meets
   for a sample of its infohashes (BEP 51, which works from behind a home
   router without a forwarded port), finds peers for each new hash and
   fetches the info dict from them (BEP 10 + BEP 9). The dict's hash is
   checked against the infohash, so the file list is exact and the
   torrent can be handed to Transmission as metainfo, with the unwanted
   files already deselected. Metadata fetching is the bottleneck: on a
   home line about twenty torrents a minute come through at the default
   settings.
2. **Store.** Every torrent seen goes into `magnetifier.sqlite3` with its
   name, file list, size, the decision taken and a *tried* flag. Nothing
   is forgotten, so a new rule can be run over the whole history; a
   torrent that was tried under some rule is never taken again by another
   rule unless the tried flags are reset. The info dict itself (every
   piece hash, about 60 KB) is kept only for torrents a rule took; when a
   later rule takes an old torrent, the crawler fetches the dict again
   from the DHT first and falls back to a magnet if nobody serves it.
   Each torrent also gets a hash of its exact file sizes, which is how a
   renamed re-upload of something already taken is recognised.
3. **Blacklist.** The global blacklist (`[blacklist]`) is checked before any
   rule sees the torrent: words, substrings and regular expressions, on
   the name and the file list. A hit rejects the torrent; the page does
   not show its name. The shipped list is far too broad on purpose
   (people, ages, adult and abuse terms in many languages: 434 words, 43
   substrings, 7 patterns) so that test runs stay safe for work. Trim it
   in the page.
4. **Rules.** Tried from the top; the first that matches decides. A rule
   says which keywords must or must not appear (in the name, the file
   list or both), which file types to take or skip, how big files and the
   torrent may be, and what to do: download, download after your OK on
   the page (`ask`), or only log. If a `before_download` hook is set, the
   match waits as `judging` until your program has answered ("Hooks"). A
   match whose files, by their exact sizes, were taken already under
   another name is not taken again (`reupload`).
5. **Transmission.** A match with metadata on file is added paused with
   the unwanted files deselected, then started. A match from an outside
   feed without metadata is added as a magnet; its file list is filtered
   as soon as Transmission has the metadata, and if it then turns out not
   to pass the rule the torrent is removed again (`rejected`). `max_active`
   limits downloads at once; the rest wait in order.
6. **Done.** When Transmission reports a download complete (or, with
   `when_done = "seed"`, finished seeding), an `after_download` hook may
   still turn it down, which removes it with its data. Otherwise the files
   are moved: each by its type to its route or the destination, or the
   whole torrent folder as it is. Archives are extracted one at a time,
   the smallest first (one try per method, with a timeout; never retried,
   so nothing gets stuck on a corrupt file), each deleted with all its
   parts as soon as it has extracted, so a nearly full disk unpacks as many
   as it can. Archives that an archive unpacked are extracted too, right
   after it (two levels; one found deeper stays a file). Then the torrent is
   removed from Transmission with its data, and the torrent's folder with
   any leftovers (`.part` stubs of deselected files, padding, the rest) is
   deleted from the staging folder. Downloads with no progress for
   `stall_hours` are removed too (time spent in Transmission's own queue
   does not count). When the crawler meets such a torrent
   in the DHT again, or one that never got its metadata, its rule takes it
   once more, at most `wake` times.

## Setting it up

The short way, since 0.6.0: on Windows, the setup program, which brings
its own Python and magnetifier's own Transmission and puts magnetifier in
the notification area ("Windows: the setup and the tray"); on Linux,
`bash linux/setup.sh`, which asks a few questions and does the rest
("Linux: the setup with questions, and the menu"). Both do what the
installers below do, and the program they install is the same.

Two installers do the same job on both systems: a venv, your `rules.toml`
(copied from the example), a check of what the machine has, and the
commands to run next. With `--transmission` (`-Transmission` on Windows)
they also put magnetifier's own Transmission in place and point
`rules.toml` at it. Both are safe to run again.

Linux (Python 3.11+, `git`; the build tools for Transmission and the
archive tools from your package manager):

```
sudo apt install build-essential cmake pkg-config libcurl4-openssl-dev libssl-dev p7zip-full unrar   # Debian/Ubuntu
git clone https://github.com/booyaga/magnetifier.git && cd magnetifier
./install.sh --transmission    # add --service for a systemd unit that starts it at boot
.venv/bin/python magnetifier.py run
```

Windows (Python 3.11+ from python.org with the `py` launcher):

```
git clone https://github.com/booyaga/magnetifier.git ; cd magnetifier
powershell -ExecutionPolicy Bypass -File install.ps1 -Transmission
.venv\Scripts\python.exe magnetifier.py run
```

`--transmission` runs `python magnetifier.py transmission install`, which
fetches the pinned Transmission release (4.1.4) from Transmission's GitHub
releases, checks its size and SHA-256 against the ones in
`own_transmission.py`, and puts the daemon into `transmission/4.1.4/`: on
Linux built from the official source (the daemon alone, a few minutes), on
Windows unpacked from the official MSI (nothing is installed in Windows;
the GUI is left out). Then it sets `own = true` under `[transmission]` in
`rules.toml` and moves the url to `http://127.0.0.1:9092/transmission/rpc`
when it was the usual 9091, so that it does not meet a Transmission of
yours. On Windows `-PeerPort` sets its peer port (51424 by default), and
`transmission\start-transmission.cmd`, the starter of 0.2.2 to 0.4.1, is
removed. A Transmission you already have is left alone ("Transmission").

By hand, the same steps are:

1. Transmission: `python magnetifier.py transmission install` and
   `own = true` with a url on this machine, as above. Or a Transmission
   of yours with `own = false` ("A Transmission of your own").
2. Tools for archives: `apt install p7zip-full unrar` (zip and tar work
   without them; rar needs unrar or 7z; 7z needs 7z). The Settings tab says
   which it found.
3. Python 3.11 or newer. Only a `zmq://` outside feed (and `tools/e2e.py`,
   whose fake feed speaks ZeroMQ) needs a package:

   ```
   python3 -m venv .venv && . .venv/bin/activate
   pip install -r requirements.txt        # pyzmq; skip it if no zmq feed is used
   python magnetifier.py check            # creates rules.toml from the example, validates it, tries Transmission
   python magnetifier.py run --dry-run    # crawls, stores and logs matches; sends nothing
   python magnetifier.py run              # for real
   ```

   The crawler needs outgoing UDP and TCP. A fixed `port` under
   `[crawler]`, forwarded on the router, also brings in announces, but it
   is not needed. Keep `max_rps` low behind a home router (a crawler fills
   its NAT table). Then open `http://<box>:5190/`. `install.sh --service`
   writes the systemd unit; by hand it is `WorkingDirectory` = the folder,
   `ExecStart` = `.venv/bin/python magnetifier.py run`, `Restart=always`.

On Windows, the first `run` may bring up a Windows Firewall prompt for
Python because the crawler opens a UDP socket, and one for
transmission-daemon ("Transmission"). The crawler and the downloads work
whichever way they are answered.

### Windows: the setup and the tray

`magnetifier-<version>-setup.exe` (on the release page, with its
`.sha256`) installs magnetifier for your Windows user, without
administrator rights, into `%LOCALAPPDATA%\Programs\magnetifier`. It
brings what it needs: Python (3.14, the embeddable package from
python.org) and magnetifier's own Transmission (4.1.4, as `transmission
install` puts it in place; its licence and source are next to the setup).
Nothing else is installed in Windows. Its questions: the folder; whether
the page may be opened from other devices on your network (by default
only on this PC, `127.0.0.1:5190`); start with Windows (on); a Start
menu entry (on); a desktop icon (off); the `magnetifier` command on your
PATH, for a terminal (off). A new `rules.toml` is the example with
magnetifier's own Transmission, the page as chosen, and finished downloads
into `library\` in that folder.

The program is unsigned, so Windows SmartScreen may warn before it runs
("More info", then "Run anyway"). The first time magnetifier runs, Windows
may ask whether `python.exe` and `transmission-daemon.exe` may accept
connections; allowing them lets other peers reach you, and downloading
works either way.

`magnetifier.exe` puts a magnet in the notification area: red while
magnetifier runs, grey when it is stopped, grey with a red mark after an
error. It starts `run` without a window, its output into `run.log` in
the folder (the one before kept as `run.log.1`), and its tooltip says how
many torrents the store holds and how many are downloading. A right-click
opens the menu: Open the page (also a double-click), Open the downloads
folder, Stop / Start magnetifier, Start with Windows (a tick), Open the
magnetifier folder (`rules.toml`, the logs), and Quit, which stops
magnetifier in order (it stores what it has and stops its Transmission,
which can take a few seconds) before the icon goes. When Windows signs you
out, the tray stops it the same way. If `run` ends by itself, the tray
starts it again, up to three times in ten minutes; then the icon shows
the error and a message names `run.log`. A second start of
`magnetifier.exe` opens the page (or starts magnetifier when it is
stopped). If the page's port already answers when
the tray starts (another magnetifier runs), it starts nothing and says so.
The tray's own messages go into `tray.log`.

Running the setup again, or a newer one, updates the copy: it stops
magnetifier in order, makes a `backup` of the store, copies `rules.toml`
to `backups\rules.toml.before-<version>`, replaces the program's files
(and removes the ones the new version no longer has), and keeps your
settings, the store, the logs and the downloads. "Start with Windows"
stays as you last set it in the tray. Uninstalling (Windows' "Installed
apps") stops magnetifier, removes the program, the Start menu entry,
start with Windows and the PATH entry, and then asks whether to delete
your data too: `rules.toml`, the store, the backups, the logs and what was
downloaded into that folder. The answer it suggests is no. Downloads that
went to a folder elsewhere are never touched.

The folder has the repository's layout plus `magnetifier.exe`, `python\`,
`bin\magnetifier.cmd` and `transmission\4.1.4\`, so everything in this
README applies to it: `bin\magnetifier.cmd find debian` runs a command,
`rules.toml` is next to `magnetifier.py`. To move a copy you ran from a
clone into it, quit the tray, copy your `rules.toml` and
`magnetifier.sqlite3` into the folder, and start it again.

The setup is built with `python windows/build.py` on Windows (it fetches
the pinned Python, Inno Setup and Transmission into `.tools\`, checks their
sizes and hashes, and writes `dist\`); CI builds it, installs it silently,
runs the tests with the Python it brings, and uninstalls it, for every
push. `magnetifier.exe` is a few lines of C# (`windows/launcher.cs`);
the tray is `windows/tray.pyw` and `windows/traycore.py`.

### Linux: the setup with questions, and the menu

In the folder you cloned or unpacked:

```
bash linux/setup.sh
```

It installs in place, as `install.sh` does (and calls `install.sh` for that
part), after these questions, which are dialogs when `whiptail` is there
(on Debian and Ubuntu it is) and plain questions otherwise: the checks
(Python, its venv, free space, the ports), download or crawl only
(`--dry-run`), magnetifier's own Transmission (it offers to `apt-get` what
the build needs), the archive tools (`p7zip-full`, and `unrar` where apt
has it), the page (this machine only, the local network, or off; the
port), where finished downloads go (`library`), and a systemd service with,
if you like, a nightly backup of the store (the newest three are kept) and
the commands `magnetifier` and `magnetifier-menu` in `/usr/local/bin`. A
summary comes before anything changes. `sudo` is asked for once, in the
terminal, when a step needs it; without it, those steps are skipped and
named.

The service is `install.sh`'s unit plus a drop-in,
`/etc/systemd/system/magnetifier.service.d/mode.conf`, that holds crawl
only or not, the ordered stop (90 seconds) and the limits of a server
install: it may write only in its folder and the download folders. The
page and the destination go into `rules.toml`, through the same writer as
the page's, after a copy of the file into `backups/`. Everything the setup
does goes into `setup-<time>.log`. Run it again to change an answer, or to
update after a `git pull`: it offers what is set now as the defaults, and
restarts the service.

`magnetifier-menu` (or `python3 linux/menu.py`) is a menu over the
commands: the status (the service and the page's figures), a search of the
store, the newest torrents, what is downloading and what has finished,
start / stop / restart (without a service: run in this terminal, Ctrl+C
returns), the log as it grows, `rules.toml` in your editor followed by
`check`, a backup now, `transmission status`, `check`, and how to open
the page through an SSH tunnel. Each entry runs one command and shows its
output.

`install.sh` and its options stay as they are, for scripts.

### Transmission

With `own = true`, what the installers and `rules.example.toml` set up,
`run` starts magnetifier's own Transmission and stops it again; nothing
else needs to run. It is one pinned release (4.1.4), so the downloader
magnetifier talks to is the one it was tested with. Its files are next to
`rules.toml`:

```
transmission/4.1.4/       the program; SOURCE.txt says where it came from and under which license
transmission/config/      its settings and state (settings.json, dht.bootstrap, the torrents it has, the DHT's state)
transmission/downloads/   where it downloads (magnetifier's staging folder), unless staging_dir says otherwise
transmission/daemon.log   what it printed (moved to daemon.log.1 at 10 MB)
```

At every start `run` writes into `settings.json` what magnetifier depends
on, and leaves your other keys alone: RPC on the url's address and port
(only this machine may connect), the download folder, a fixed peer port,
`"bind-address-ipv6": "::"` and Transmission's own queues off (the reasons
are under "A Transmission of your own"). A new settings file starts with
the DHT, peer exchange and uTP on, local peer discovery and port
forwarding (UPnP, NAT-PMP) off, and no seeding limits; change those in
`transmission/config/settings.json` while `run` is stopped (Transmission
rewrites the file when it quits). Next to it `run` writes `dht.bootstrap`,
the crawler's bootstrap nodes (`[crawler] bootstrap`) in Transmission's
format. On its own, Transmission starts its DHT from a single host: in two
tries from an empty state on the test line, its first peer through the
DHT came after 141 seconds, and the other time not within five minutes.
With the file it came after 30 and 90 seconds, and fifty peers half a
minute after that. Once its DHT is
going, Transmission keeps the nodes it knows in `dht.dat` when it quits
and starts from those the next time. `run` does not start when another
Transmission answers on the url, or when the RPC or peer port is taken,
and says which. While `run` runs, Transmission's own web interface is at
`http://127.0.0.1:9092/transmission/web/` (the url's port). `check` and
`python magnetifier.py transmission status` show the program, its version,
the folders and whether it runs; both warn when the program is not the
pinned version, and `transmission install --force` puts it back.

When `run` ends, its Transmission ends with it. Ctrl+C (Ctrl+Break on
Windows; on Linux SIGTERM, or SIGHUP when the terminal closes) asks it to
quit, and it is killed if it has not after 30 seconds. On Windows it also
ends when `run`'s process is ended outright, by closing its console
window, say. A Transmission of ours that outlived a killed `run` is
replaced by the next one. If it quits by itself, `run` stops as well, with
exit code 3, so that a service manager starts both again. `replay`,
`inject`, `rerun` and `apply` with `--push`, and `reset --apply`, cannot
reach it while `run` is not running: they leave their matches as
`waiting`, and `run` sends them within seconds.

Windows asks once, at the first `run`, whether transmission-daemon may
accept connections. Allowing it lets peers connect to you: those on your
own network, and those from the internet where the router forwards the
peer port to this computer (with port forwarding off, Transmission does
not ask the router itself). Downloading works either way, since
Transmission also connects out to the peers it finds.

Transmission 4.1.4 has a fault of its own, found while testing 0.5.0 (in
`resetTorrent`, in its `announcer.cc`): once a torrent's tracker list
changes while it runs, it drops the peers those trackers send. That
happens to a magnet when its metadata arrives, and to a torrent whose
trackers are edited in Transmission's web interface. Such a torrent still
finds peers through the DHT and peer exchange, and the next `run` starts
Transmission afresh, which reads the trackers again. What magnetifier
sends is not affected: its magnets carry no trackers, and it never changes
a torrent's trackers.

#### A Transmission of your own (own = false)

With `own = false` magnetifier talks to the Transmission at `url` (usually
`http://127.0.0.1:9091/transmission/rpc`) and leaves starting and stopping
it to you. Put user and password in `rules.toml` or the Settings tab if it
has them. Its download folder is magnetifier's staging folder, and the
moves go from there to `destination`. If Transmission runs in a container,
set `staging_dir` (as Transmission sees it) and `staging_dir_local` (as
magnetifier sees it). `labels` on `torrent-add` need Transmission 4.

Three settings in its `settings.json` matter; magnetifier's own
Transmission gets all three from `run`. Change them while Transmission is
stopped: it rewrites the file when it quits. The first two were found on
the first real run (Transmission 4.1.4 on Windows; the Linux daemon runs
the same code):

- Keep `peer-port` fixed. With `peer-port-random-on-start`, the GUI client
  ended up with its DHT/uTP socket on another port than the peer port and
  found no peers through the DHT at all. The daemon's default is fixed
  already.
- Write `"bind-address-ipv6": "::"` out. Left unset, Transmission 4.1 binds
  its web requests (tracker announces, web seeds) to the computer's global
  IPv6 address. Where the router advertises IPv6 that does not reach the
  internet (Windows then shows "IPv6: no network access"), every tracker
  with an AAAA record and every web seed stalls, while peers over IPv4
  still work. With `::` the request is free to fall back to IPv4.
- Turn Transmission's own queues off: `"download-queue-enabled": false`
  and `"seed-queue-enabled": false`. magnetifier is the queue
  (`max_active`). With Transmission's queue on, downloads past five (its
  default) wait there with the status "queued": magnetifier does not
  count that as a stall and logs `transmission-queue` once per torrent,
  but they start only when Transmission lets them.

Transmission numbers its torrents per session, so after a restart the same
torrent can carry another number; magnetifier follows them by infohash and
logs `renumbered` when that happens.

### Updating

1. Stop magnetifier: Ctrl+C, or `sudo systemctl stop magnetifier`.
2. `python magnetifier.py backup` ("The store").
3. `git pull` in its folder. Your `rules.toml`, the hooks' settings, the
   store, the log and the backups are not in Git, so a pull never touches
   them.
4. Start it again. A newer version brings the store up to date the first
   time it opens it (0.4.0, for one, added three columns and hashed the
   file sizes of everything stored, once); a new setting has its default
   until you change it. `python magnetifier.py --version` says which
   version you have; `check` shows the settings.

From 0.4.x to 0.5.0, which brings magnetifier's own Transmission: after
the pull, run the installer again with `--transmission` (`-Transmission`),
or `python magnetifier.py transmission install` and `own = true` by hand.
Without that, `run` keeps using your Transmission as before (a
`rules.toml` without `own` means `own = false`). On Windows the
configuration folder that `start-transmission.cmd` used,
`transmission\config`, becomes the own Transmission's, settings and
torrents included, so downloads under way go on; stop the GUI that used it
before the first `run`. `transmission/` is not in Git either. When a later
pull pins another release, `run` stops and names the command
(`transmission install`) that puts it next to the old one, whose folder
can then be deleted.

To go back, check out the older version (`git log` lists them) and copy
the backup back in ("The store"): an older version does not know what a
newer one added to the store.

A copy the Windows setup installed is updated by running the newer setup
("Windows: the setup and the tray"); it does steps 1, 2 and 4 itself. On
Linux, after the `git pull`, `bash linux/setup.sh` again (Enter keeps
every answer) restarts the service on the new version.

## The page

Served by `run` on `web` from `rules.toml` (default `0.0.0.0:5190`; `""` or
`--no-web` turns it off). No login: it is for a box on your own network
(on a box that others can reach, bind `127.0.0.1` and use an SSH tunnel).
What it guards against instead is other web sites in your own browser: a
POST must carry the header `X-Magnetifier: 1`, which the page sends and
another site's page cannot (a script sends it with `curl -H
"X-Magnetifier: 1"`); a POST from another origin is refused; the host name
the browser asked for must be an IP address, `localhost`, this machine's
own name (also with `.local`) or a name in `web_hosts` (`["*"]` allows
any), which stops DNS rebinding; and the page cannot be shown in a frame.

The strip at the top shows the crawl rate, how much is stored and blocked,
matches, downloads, how many wait for your OK or for a hook, whether
Transmission answers, the rules that are on and the size of the blacklist.

- **Overview**: what is downloading (progress, speed, status); what waits
  for a free slot; what waits for your OK (rules with "ask me first":
  Download / Dismiss); the last 30 finished (moved, extracted, cleaned up,
  with errors if any); "Try a magnet": paste a magnet link, an infohash or
  a JSON line to see what each rule would do, and download it with a rule
  or with all files.
- **Rules**: the list in the order they are tried; switch on/off, move up
  and down, edit in a form. The common fields are at the top; sizes,
  regexes, per-file limits, label and where the files go are under "More
  options". "Test against what has been seen" runs the form's rule over
  the stored history and lists what it would take, marking what was
  already tried, and, where you have labelled torrents, how the rule fares
  against your labels. "Apply rules to seen torrents" previews how many untried
  torrents the current rules would take and asks before taking them.
  Every save rewrites `rules.toml`.
- **Live feed**: the last torrents the crawler fetched, newest first, with
  a text filter, a pause, and "hide blocked" (blocked torrents are shown
  only as "blocked by the global blacklist"). Any row can be downloaded
  with all files.
- **Matches**: every decision taken, filterable by decision; a name opens
  the file list with what was wanted, the magnet link, and buttons that
  label the torrent relevant or irrelevant to its rule.
- **Settings**: every setting of `rules.toml`, in collapsed sections:
  Downloads (timers, limits, destination, routes by file type, moving,
  extraction, collisions), Transmission, Hooks, Crawler, Global blacklist,
  General, and Maintenance: "Reset the tried flags" (with the warning that
  re-downloads will follow, and the choice to apply the rules at once),
  "Apply rules to seen torrents", and dropping untried torrents older
  than a number of days. Settings marked "restart" take effect after a
  restart; the rest at once.

If `rules.toml` is broken by a hand edit, the strip says so and the last
good rules stay in force.

## Commands

| command | what it does |
| --- | --- |
| `check` | parses `rules.toml`, prints the settings and the rules, counts the blacklist, says which archive tools exist; with `own = true` shows magnetifier's own Transmission (program, version, folders, whether it runs), otherwise tries `session-get` on yours |
| `transmission install [--force] [--jobs N]` | puts the pinned Transmission in place ("Setting it up"); the one command that fetches anything. `--force` installs it again; `--jobs` sets the compile jobs on Linux |
| `transmission status` | one JSON line: the pinned version, the program and its version, the folders, whether it runs; exits 1 when the pinned version is not in place |
| `run [--dry-run] [--no-crawler] [--source …] [--log-all] [--web HOST:PORT] [--no-web] [--exit-after S]` | the loop: crawl, store, match, push, watch, post-process, serve the page. `--source` adds an outside feed: `zmq://host:port` (magnetico), `jsonl:FILE` (`--follow` to tail), `sqlite:FILE` |
| `replay FILE [--push]` | runs the rules over a JSON-lines capture; dry unless `--push` |
| `inject <magnet \| infohash \| file.torrent \| JSON line> [--push] [--rule NAME]` | feeds one torrent through the rules and says why each rule did or did not match; `--push` sends it |
| `rerun RULE [--push] [--all]` | applies one rule to the untried history (`--all`: also the tried) |
| `apply [--push]` | applies all rules to the untried history; counts only, unless `--push` |
| `reset [--apply]` | clears the tried flags: everything not in Transmission may be taken again (`--apply`: and is, at once) |
| `stats` | counts by decision from the store |
| `backup [--to DIR] [--keep N]` | a checked copy of the store, safe while `run` is running, in `backups/` next to the store or in `--to`; keeps the newest `--keep` (5; 0 keeps all) and deletes older copies of this store, nothing else; one JSON line out ("The store") |
| `find [words …] [--files] [--rule R] [--decision D] [--label relevant\|irrelevant\|any] [--label-rule R] [--type jpg,png] [--min-size S] [--max-size S] [--days N] [--rule-version V] [--same-files HASH] [--limit N]` | searches the store: one JSON line per torrent, newest first, with its magnet link; every word must be in the name (`--files`: or in a file path); `--rule-version`: what that version of a rule decided; `--same-files`: the other torrents with exactly the same file sizes; blocked torrents never come out; exits 1 when nothing is found |
| `versions [RULE]` | every version of the rules the store has kept: its definition, when it was first seen, what it decided, and whether it is the one in force |
| `label HASH relevant\|irrelevant\|clear [--rule R] [--note TEXT]` | marks a stored torrent relevant or irrelevant to a rule (by default the rule that took it) |
| `score [RULE]` | how each rule fares against your labels: relevant torrents taken and missed (with the reason), irrelevant ones taken, precision and recall |
| `hook HOOK <magnet \| infohash \| file.torrent \| JSON line> [--rule R] [--payload]` | runs the configured hook on one torrent and prints its verdict; nothing is stored or sent; exits like the hook (0, 10, 20; 3 on an error). `--payload` only prints what the hook would get |
| `probe-plan <infohash \| magnet \| file.torrent> [--max-file-size 8M] [--type nfo,jpg] [--budget 64M]` | what fetching only the small files of a torrent costs, piece by piece ("Probe plan") |

Global options: `-c FILE` (another `rules.toml`), `--db FILE` (another
store). Every event is one JSON line on stdout (and in `log` if set):
`start`, `crawler-start`, `crawler-stop`, `blocked`, `match`, `added`,
`selected`, `dup`, `rejected`, `metadata-timeout`, `gone`, `renumbered`, `done`,
`stalled`, `transmission-queue`, `woken`, `post-start`, `post`, `post-done`,
`refetch`, `hook`, `labelled`, `pruned`, `rules-saved`, `rules-reloaded`,
`settings-saved`, `history-applied`, `tried-reset`, `transmission-start`,
`transmission-stop`, `transmission-exit`, `error`; `seen` for
every torrent with `--log-all`. A status line goes to stderr every minute.
The `log` file rotates at 50 MB and keeps three old ones (`.1` is the
newest), each line whole in one file. Under systemd, journald keeps
stdout already, so `log` can stay empty there.

Every capability is a command first, with JSON out where a script would
read it; the page and the hooks build on the same functions. A script or
an agent of yours should use these commands rather than open the SQLite
file or talk to Transmission itself.

## rules.toml

One file, seven sections, edited by the page (its comments do not survive a
save, except the header). It is created from `rules.example.toml` on the
first run and is yours from then on (Git ignores it). Paths are relative
to the file. Every key has a
default, so a section may be left out; unknown keys and sections are
refused, so a typo cannot be silently ignored. The page shows a help text
for every setting; the defaults with one-line explanations are at the top
of `config.py`.

- `[magnetifier]`: `db`, `web`, `web_hosts` (host names besides this
  machine's own under which the page may be reached), `log` (a file that
  keeps the events too; rotated at 50 MB), `log_all`,
  `commit_every`, `history_days` (drop untried torrents older than this;
  0, the default, keeps everything).
- `[crawler]`: `enabled`, `port`, `max_rps`, `fetch_concurrency`,
  `fetch_timeout`, `fetch_peers`, `fetch_attempts`, `fetch_retry_hours`,
  `max_fetch_queue`, `bootstrap` (the DHT nodes to start from, for the
  crawler and for magnetifier's own Transmission), `source` (an outside
  feed).
- `[transmission]`: `own` (magnetifier's own Transmission, which `run`
  starts and stops; false = one of yours at `url`), `url`, `user`,
  `password`, `staging_dir`, `staging_dir_local`, `peer_port` (the own
  one's port for peers, TCP and UDP; 51424).
- `[downloads]`: `poll_interval`, `metadata_timeout`, `stall_hours`,
  `wake` (how often a torrent that failed for want of peers is taken again
  when the DHT shows it again; 2, 0 = never), `max_active`, `when_done`
  (`move` | `seed`), `seed_hours`,
  `destination`, `move` (`by_type` | `all` | `none`), `routes`
  (`[{types = ["iso", "img"], dir = "/data/iso"}]`), `keep_structure`,
  `extract`, `extract_into_folder`, `extract_timeout`, `delete_archives`,
  `on_collision` (`rename` | `skip` | `overwrite`).
- `[hooks]`: `before_download`, `after_download`, `after_move` (each a
  command as a list, `[]` = none), `timeout`, `on_error` (`ask` | `skip`
  | `allow`), `dry_run`, `pass_env` ("Hooks").
- `[blacklist]`: `enabled`, `scope` (`name` | `files` | `both`), `words`,
  `substrings`, `regex`.
- `[defaults]`: any rule key except `name`; applies to every rule that
  does not set the key itself. The editor shows a default as the field's
  placeholder.
- `[[rule]]`, one per rule, in the order they are tried.

## Rules

Keys: `name`, `enabled`, `action` (`download` | `log`), `ask`,
`require_any`, `require_all`, `exclude`, `substring`, `regex`,
`regex_exclude`, `scope`, `ext_allow`, `ext_deny`, `min_allowed_share`,
`size_min`, `size_max`, `file_size_min`, `file_size_max`, `max_files`,
`files_need_keywords`, `files_use_blacklist`, `label`, `destination`,
`move`, `keep_structure`, `extract`, `routes`, `before_download`,
`after_download`, `after_move`.

Keywords match whole words after NFKC + casefold, so `ubuntu` matches
`Ubuntu-24.04` but not `ubuntu2`; `"blade runner"` is a phrase;
`substring = true` matches inside words; `regex` / `regex_exclude` run on
the original name and paths, case-insensitively. `exclude` (the rule's own
blacklist) always wins. `scope` says where keywords look: `name`, `files`
or `both` (the default).

Files: `ext_allow` / `ext_deny` take extensions (`jpg`) or patterns
(`r[0-9][0-9]`, `*.7z.[0-9][0-9][0-9]`); files that do not pass are
deselected in Transmission, not downloaded. `min_allowed_share` is the
share of the torrent's bytes that must be in wanted files; `size_min` /
`size_max` apply to the wanted bytes, `file_size_min` / `file_size_max` to
each file, `max_files` to the torrent. Padding files are ignored. Keywords
and the blacklist do not filter files by default: `files_need_keywords`
takes only files whose own name has the rule's keywords, and
`files_use_blacklist` leaves out files with a blacklist word instead of
rejecting the whole torrent. Sizes are written as `"500 MB"`, `"8 GB"`,
`"200 KB"` or as a number of bytes.

Where the files go: `destination`, `routes`, `move`, `keep_structure` and
`extract` on a rule override the `[downloads]` setting for that rule's
torrents. `label` is set on the torrent in Transmission. A rule's own
`before_download`, `after_download` or `after_move` replaces the hook in
`[hooks]` for its torrents, and `[]` switches that hook off for them; these
are set in `rules.toml`, and the page keeps them when it saves the rule.

Four example rules ship: Linux ISOs, Doom shareware, photo packs (with
"ask me first" off; the demo and the end-to-end test switch it on), and a
log-only one for archives. `[defaults]` skips executables and scripts for
every rule; the Doom rule sets `ext_deny = []` to take its `.exe`.

## Downloads, from match to finished

Decisions a torrent can carry: `none` (seen, matched nothing), `blocked`,
`log`, `dry`, `judging` (a `before_download` hook is deciding), `queued`
(waits for your OK), `waiting` (for a free slot), `pending` (in
Transmission, waiting for metadata), `download`, `done` (complete, being
post-processed), `finished`, `post-failed`, `stalled`, `dup` (Transmission
already had it), `reupload` (the same files as a torrent taken already;
the note names it), `rejected` (by the rule's file filter once the
metadata came, or by a hook), `nometa`, `gone` (removed from Transmission
by hand), `error`, `dismissed`. `none`, `log`, `dry`, `blocked` and
`reupload` count as untried; everything else is tried and is skipped by
later rules, "Apply rules to seen torrents" and `rerun`, until the flags
are reset.

`metadata_timeout` (default 600 s) bounds the wait for a magnet's metadata;
after it the torrent is removed and marked `nometa`. `stall_hours`
(default 48) removes a download that made no progress for that long,
with its data, and marks it `stalled`; time a torrent spends checking its
data or waiting in Transmission's own download queue does not count
(`transmission-queue` is logged once when it waits there). Torrents still in
Transmission when magnetifier restarts are picked up again. A torrent
removed from Transmission by hand is marked `gone`.

Post-processing runs in its own thread after `done`. With
`move = "by_type"`, each wanted file goes to the first route whose types
match its extension (the rule's routes are tried before the global ones),
else to the destination, flat unless `keep_structure`; with `"all"` the
torrent's top folder (or single file) is moved as it is; with `"none"`, or
with no destination, nothing is moved and the torrent stays in
Transmission. Name collisions are handled per `on_collision`. Extraction:
zip and tar with Python's own modules, then 7z as the second method; rar
with unrar, then 7z; 7z with 7z. Each method is run once, with
`extract_timeout`; a failure leaves the archive as it is and is reported
on the page (what it had partly written into the folder it made is
removed: on a full disk that is space the next one needs), and the next
archive is still tried. A torrent's archives
are extracted one at a time, the smallest first (a multi-part archive
counted with all its parts), and with `delete_archives` each is deleted
as soon as it has extracted, before the next one starts: on a nearly full
disk as many as possible get unpacked. The archives that one unpacked
(only what it wrote, not what was already beside it) are extracted the
same way right after it, before the next of the torrent's own; an archive
inside those stays a file, so a pack of packs is opened and a deeper
nesting is not followed. Multi-part archives (`.part1.rar`,
`.r00`, `.7z.001`) are recognised and all parts are deleted after a
successful extraction. After a successful move the torrent is removed from
Transmission with `delete-local-data` and the torrent's own folder under
the staging folder is removed; apart from archives that have been
extracted, magnetifier never deletes outside that folder.

## Hooks

Your own programs, run at three points with one JSON object on stdin.
magnetifier judges nothing itself; hooks do.

- `before_download`: a rule wants a torrent and nothing has been sent yet.
  The torrent waits as `judging` meanwhile.
- `after_download`: the wanted files are complete and not yet moved.
- `after_move`: the files are where they belong; the answer is logged only.

The answer is the exit code: **0** yes (download it, keep it), **10** no
(skip it; after a download: remove it with its data, decision `rejected`),
**20** ask (before a download: into the queue on the page with the hook's
note; after a download: keep the files, with the note). Anything else, a
timeout, or a program that does not start is an error, and `on_error`
decides: `ask`, `skip` (as no) or `allow` (as yes). The codes are 10 and
20 rather than 1 and 2 because a crashing Python script exits with 1 and a
usage error with 2, and neither may read as a verdict.

A hook may print one JSON object on stdout (all of stdout, or its last
line): `{"note": "...", "wanted": [file indices]}`. The note is stored and
shown on the page; `wanted` narrows the files a `before_download` yes
takes.

```toml
[hooks]
before_download = ["python", "hooks/ask-model.py"]   # a list: no shell, no quoting rules
after_download = []
after_move = []
timeout = 120          # seconds; then it is stopped with everything it started
on_error = "ask"       # ask | skip | allow
dry_run = false        # true: run it and log the verdict, then act as if it said yes
pass_env = []          # environment variables a hook may see, e.g. ["OPENAI_API_KEY"]
```

`python` and `python3` mean the Python that runs magnetifier, so one
`rules.toml` works on Linux and Windows; a relative path is taken from the
folder of `rules.toml`, which is also the hook's working directory. A hook
sees a small environment (`PATH`, `HOME`, `TEMP` and the like, plus
`MAGNETIFIER_HOOK` and `MAGNETIFIER_CONFIG_DIR`) and nothing else unless
`pass_env` names it. Hooks run one at a time on their own thread; the
engine and the page do not wait for them. A torrent still `judging` when
magnetifier stops is judged again at the next start. `run --dry-run` runs
no hooks.

What a hook gets (fields are only ever added, never renamed):

```json
{"hook": "before_download", "magnetifier": {"version": "0.5.1"},
 "torrent": {"infohash": "…", "name": "…", "size": 1234, "files_known": true,
             "files": [{"index": 0, "path": "…", "size": 1234, "type": "iso", "wanted": true}]},
 "rule": {"name": "linux-iso", "label": "", "action": "download"},
 "match": {"wanted": [0]},
 "store": {"seen_at": 1765000000, "decision": "judging"}}
```

After a download there is also `paths`: `staging` and `files` for
`after_download`, `moved` and `extracted` for `after_move`. Padding files
are left out of `files`; the indices are positions in the torrent's file
list. `python magnetifier.py hook before_download <magnet | infohash |
file.torrent> --payload` prints the object for any torrent; without
`--payload` the hook runs and its verdict is printed, and nothing is
stored or sent. Every run is logged as event `hook`, with the verdict, the
exit code, the time it took and the note.

Two hooks ship in `hooks/`:

- `echo.py yes|no|ask [note]`: answers as it is told and prints what it
  got to stderr. For trying the contract.
- `ask-model.py`: asks a language model whether the torrent is what the
  rule is looking for. Its settings are in a file of its own: copy
  `hooks/ask-model.example.toml` to `hooks/ask-model.toml` (Git ignores
  it), set `model`, and write a brief per rule in plain words. It speaks
  Ollama's API and the OpenAI chat API (llama.cpp, LM Studio, vLLM, or a
  hosted service with a key in the variable that `key_env` names, passed
  on with `pass_env`). The model gets the brief, the torrent's name and its
  file list, nothing else; with a model on your own machine nothing
  leaves it. `unsure`, or an answer less sure than `min_confidence`,
  becomes ask; an unreachable model is an error (`on_error`). A model can
  only turn down what a rule took, never add to it.

## Labels, find and score

`label` marks a stored torrent relevant or irrelevant to a rule, from the
command line or with the buttons on a torrent's detail on the page.
`score` then says how each rule fares: which relevant torrents it took and
which it missed (with the reason it missed them), and which irrelevant
ones it took. The rule test on the page shows the same for the rule being
edited. Labels are how a change to a rule, or a hook, is measured rather
than guessed. They live in their own table, and a labelled torrent is
never pruned. `find` searches the store and prints each torrent as one
JSON line with its magnet link, for scripts and for looking around.

## Probe plan

BitTorrent moves pieces, not files. A file costs every piece it touches,
so a small file that shares a piece with a big neighbour pulls part of
that neighbour along. `probe-plan` shows what fetching only the small
files of a torrent would cost: per file the pieces and the bytes of other
files that come with them, and in all the pieces, the download and its
share of the torrent. `--budget` keeps the cheapest files until the budget
is spent. On two archive.org torrents, 64 KB of small files cost 1 MB of
download. Torrents made with BEP 47 padding files start each file on a
piece boundary, so there a small file costs only its own pieces. It reads
a `.torrent` file or the info dict the store keeps for torrents a rule
took; nothing is fetched. The probe-first download that will use it comes
next (`PLAN.md`, section 4).

## Re-uploads, second chances and rule versions

Finds come back: under another name, after a quiet spell, or after the
rule that took them has changed.

**Re-uploads.** The same files often come back under another name, and
another name means another infohash. The store keeps a hash of each
torrent's exact file sizes (padding left out). A match with the same sizes
as a torrent taken already (judging, queued, waiting, in Transmission or
finished) is not taken again: its decision is `reupload`, and the note
names the copy. It stays untried, so if that copy fails, "Apply rules to
seen torrents" takes the re-upload instead, and its Download button takes
it at once. `find --same-files HASH` lists every copy. Sizes that say too
little are not compared: under 1 MiB in all, or a single size under 100
MiB or of a whole number of MiB. Disk images and test files come in such
sizes, and so do many Linux ISOs, which are padded to whole MiB, so a
re-upload of one of those is downloaded again. Different files with
exactly the same sizes would pass for the same; the note says which.

**Second chances.** A download that never got its metadata (`nometa`) or
made no progress (`stalled`) failed for want of peers. When our crawler
meets its hash in the DHT again, someone has it again: its rule takes it
as a fresh match (a hook or "ask me first" decides again), at most `wake`
times per torrent (`[downloads]`, default 2). Only our own crawler wakes
torrents, not outside feeds or replays, and it remembers the last 300,000
hashes it saw, so the same hash does not come back at once.

**Rule versions.** Every rule has a version, 12 hex characters computed
from what decides its matches: keywords, patterns, types, sizes and file
options, with `[defaults]` merged in, as compiled (`"1G"` and `1073741824`
are the same). The name, action, label, hooks and where the files go are
not part of it. The store keeps every version it has seen, with its
definition, and each decision records the version that made it; a torrent
keeps that version while it downloads, even if the rule changes meanwhile.
`versions` lists them with what each decided, `find --rule-version V`
lists the torrents, `check` shows the version in force, and `match` events
carry it. So after a change you can still ask what the old rule matched.

## The store

`magnetifier.sqlite3` (WAL mode) keeps every torrent seen: hash, name, file
list, size, when, the decision, the rule and its version, the Transmission
id, the post-processing result, the tried flag, the hash of the file sizes
and how often it was woken; and your labels and every rule version. It is
the duplicate filter and the memory for "Test against what has been seen",
"Apply rules to seen torrents", `find`, `score` and `versions`. A store
from 0.3.0 gets the new columns when 0.4.0 first opens it, and the file
sizes of every torrent in it are hashed then, once (2.2 s for 200,000
made-up torrents on a desktop PC). It grows with the
crawl: about 5 KB per torrent, so some 40 to 50 MB for a night on a home
line. By default nothing is ever dropped. `history_days` drops untried
torrents older than that many days (never tried or labelled ones), and
Maintenance on the page does the same on demand. "Reset the tried flags"
makes every
torrent that is not in Transmission untried again, including torrents
that were downloaded and moved: the rules then take them again, which
means re-downloads. That is what the warning on the page says.

`backup` copies the store while `run` keeps going: SQLite's `VACUUM INTO`
reads one consistent snapshot and leaves the store as it is (0.9 s for a
414 MB store of 100,000 made-up torrents on a desktop PC, the store in the
disk cache). The copy goes to `backups/` next to the store, or to `--to
DIR` (another disk is better), named with the date and time
(`magnetifier-20261207-040000.sqlite3`), and is checked with `PRAGMA
quick_check` before the oldest copies beyond `--keep` (5) are deleted;
only files named like a copy of this store are ever deleted. Every night
at four, on Linux (`crontab -e`):

```
0 4 * * * cd /path/to/magnetifier && .venv/bin/python magnetifier.py backup
```

and on Windows, in PowerShell (the task runs while you are logged in):

```
$a = New-ScheduledTaskAction -Execute "C:\path\to\magnetifier\.venv\Scripts\python.exe" -Argument "magnetifier.py backup" -WorkingDirectory "C:\path\to\magnetifier"
Register-ScheduledTask -TaskName magnetifier-backup -Action $a -Trigger (New-ScheduledTaskTrigger -Daily -At 4am)
```

To restore a copy: stop magnetifier, move the store and its `-wal` and
`-shm` files aside, copy the backup in under the store's name, and start
it again.

## Testing with real torrents

Download an official `.torrent` (Ubuntu's are on ubuntu.com; Doom
shareware is on archive.org) and

```
python magnetifier.py inject ubuntu-24.04.1-desktop-amd64.iso.torrent
python magnetifier.py inject ubuntu-24.04.1-desktop-amd64.iso.torrent --push
```

or paste its magnet into the page's "Try a magnet" box. With magnetifier's
own Transmission, `--push` leaves the match `waiting` until `run` runs;
with `run` already running (in another window), it is sent within
seconds. For the DHT path,
let `run --dry-run` go for a while and watch the feed and the Matches tab.
To see what a hook would say about the same torrent before anything is
sent:

```
python magnetifier.py hook before_download ubuntu-24.04.1-desktop-amd64.iso.torrent
```

## What was and was not tested

- Unit tests (311, `tests/`): tokenizer and keywords, the blacklist, file
  filters and rule evaluation; bencode, magnet and `.torrent` parsing;
  `rules.toml` read/write/reload and refusals; the store and its
  migration; post-processing with real files in temporary folders (moves
  by type, structure kept or flattened, collisions, extraction with one
  attempt per method, smallest first, archives inside archives (two levels,
  not three), multi-part deletion, cleanup); the engine against a
  fake Transmission (metainfo and magnet paths, rejection, `nometa`,
  `done` with and without post-processing, stall, a wait in
  Transmission's own queue (no stall, logged once), seed mode, `gone`,
  `dup`, errors, resume after restart, torrents numbered anew by a
  restarted Transmission, dry-run, log-only rules, the queue, manual
  pushes, `max_active`, history apply and reset, which torrents keep their
  info dict and the refetch on a late push, settings and rule writes);
  every API route and the guard in front of them (the header, host names,
  origins, framing, and a refused POST that gets its 403 rather than a
  reset connection); hooks as real processes (the exit codes, the JSON on
  stdout, a timeout that stops the hook together with the process it
  started, the small environment, the engine's `judging` step with the
  lock free while a hook runs, the hooks in post-processing, the `hook`
  command); labels, `find` and `score`; the piece arithmetic of
  `probe-plan` (a small file across a piece boundary, BEP 47 padding, the
  short last piece, the budget); `hooks/ask-model.py` against a fake model
  server, for both APIs; re-uploads (the size hash and its limits, the
  `reupload` decision, apply taking the copy once the first one failed, a
  dry run, `find --same-files`); second chances (the crawler's signal, the
  cap, a rule gone, another copy taken meanwhile, "ask me first" asking
  again, a dry engine); rule versions (what changes a version and what does
  not, the version a torrent keeps while the rule changes, `versions`,
  `find --rule-version`); a 0.3.0 store opened by 0.4.0; the log's
  rotation (every line whole in one file, the old files kept, a file
  another program holds open); `backup` (a consistent copy while another
  connection holds an unfinished write, the check, the oldest copies
  removed and nothing else); magnetifier's own Transmission with a
  stand-in daemon (its settings written with yours kept, the DHT's
  bootstrap file from the crawler's list, start and stop,
  a foreign Transmission or a taken port refused, a leftover of ours
  replaced, one that will not quit killed, one that dies stopping `run`
  with exit code 3, a signal ending `run` and its daemon in order, on
  Windows the daemon ending with a killed `run`, pushes from the command
  line handed to `run`) and its install (size and hash checked, a failed
  install leaving the old program, a source archive that would write
  outside its folder refused); relative folders in `rules.toml` taken from
  its folder; and the crawler's message handling with a fake BEP 9 peer.
- `tools/e2e.py` passes: eleven fixture torrents through the fake feed and
  the shipped rules into the fake Transmission, which writes the files;
  magnetifier moves ISOs and the zip to their routes, extracts the zip,
  deletes it, leaves the deselected readme behind, empties the staging
  folder, removes the torrents with their data, and the API is exercised
  on the way (queue approve/dismiss, hidden names in the feed, rule test,
  rule save and refusal of unknown keys, settings mask/save/refusal,
  history preview, try magnet, torrent detail, downloads). An
  `after_download` hook, a real Python process, turns one finished
  download down; that torrent is removed with its data and marked
  `rejected`, and its file never reaches the destination.
- Both run on GitHub Actions for every push: Ubuntu and Windows, Python
  3.11 and 3.13, followed by `install.sh` on Ubuntu and `install.ps1` under
  Windows PowerShell 5.1. Since 0.5.0 a further job installs the pinned
  Transmission on both (built from source on Ubuntu, from the MSI on
  Windows) and runs `tools/own_check.py` with it.
- `probe-plan` on two real torrents from archive.org (the Doom shareware
  sets): 64 KB of small files there cost 1 MB of download.
- The page was viewed in a browser on `tools/demo.py` data: all five
  tabs, the rule editor with "More options", the rule test, the history
  preview, the reset dialog; for 0.3.0, a label set from a torrent's
  detail, a `before_download` hook saved in the Hooks box (the running
  engine called it for the next matches), and the rule test with its
  score against the labels, all through the guarded API; for 0.4.0,
  re-uploads in the Matches tab (the demo's feed repeats the fixtures
  under new hashes: the repeats came out as `reupload` naming the first
  copy, except the single-file 631 MiB Debian ISO, as the size rule says)
  and the `wake` setting saved from the page.
- Real crawls on Windows, on a home line: a short one in dry-run mode and
  an overnight one of 8.4 hours with "ask me first" rules (about 19
  torrents a minute fetched with their file lists, a quarter blocked by
  the shipped blacklist, the matches waiting in the queue as they should).
- In 0.2.2, a Transmission of the user's (4.1.4, the Windows GUI with its
  RPC server, set up by the `install.ps1 -Transmission` of then): the
  Debian 13 netinst and the Doom
  shareware torrents, injected with `--push`, went through the rules into
  Transmission, downloaded (Debian from its web seed at 15 MB/s, Doom from
  one peer), were moved to their destination folders (the ISO by its `iso`
  route, the 7z archive to the default folder), the 7z extraction failed
  once for lack of a tool and was noted and left as it is, both torrents
  were removed from Transmission with their data, and the staging folder
  was empty afterwards. Before the two settings under "Transmission" were
  found, the same run sat at 0 bytes for half an hour.
- In 0.5.0, magnetifier's own Transmission (the pinned 4.1.4 daemon on
  Windows, on a home line whose router forwards no port to it): the same
  two torrents, injected while `run` ran, went through the rules into it
  and were done within a minute, both from their web seeds (Debian at
  15 MB/s; its tracker did not answer from that line, to any program).
  The ISO arrived with Debian's SHA-256, the Doom zip with archive.org's
  MD5 and was extracted, archive.org's pictures and metadata were left
  out, Transmission and the staging folder were empty afterwards, and
  Ctrl+Break ended `run` with exit code 0 and the daemon with it, its
  ports free again. The first attempt found that relative folders in
  `rules.toml` were taken from the working directory rather than from its
  folder (fixed before the second). From peers rather than web seeds:
  handed 46 peers that had answered a handshake (through a tracker on
  127.0.0.1), the daemon was connected to 42 of them after ten seconds and
  downloaded from 48 peers at the 1 MB/s the test allowed, the DHT and
  peer exchange adding more. With no tracker and no web seed, from an
  empty state, the DHT alone brought the first peer after 141 seconds in
  one try and none within five minutes in another; with `dht.bootstrap`,
  which `run` has written since, after 30 and 90 seconds. The same tests
  found the fault in Transmission 4.1.4 described under "Transmission".
- In 0.6.0, the setups. The tray's process control through a stand-in
  for `run`, from a process without a console as the tray is: the ordered
  stop by Ctrl+Break, the kill after the timeout, an exit by itself, the
  output file and its rotation, the restart limit, the autostart entry
  (under a test key), one tray per `rules.toml` and `--quit`, the icon's
  self-test; the setup's own steps (which files an update removes, never
  one outside the folder; the new `rules.toml`; the PATH entry); the Linux
  setup's and menu's questions through a stand-in whiptail and as plain
  prompts, what the setup reads from an installed system (the VPS pack's
  unit included) and the units and commands it writes. On Windows 10 by
  hand: the setup built, installed silently into a scratch folder, the
  tray started with `run` (the page answered) and stopped in order in under
  a second, the setup run again over the running copy (magnetifier
  stopped in order, the store and `rules.toml` backed up, a file the older
  version had removed, the user's files kept), start with Windows and the
  PATH entry set and then removed by the uninstaller exactly as they were,
  a silent update keeping the tray's "Start with Windows" either way, and
  the uninstaller keeping the data and leaving no program file or
  `__pycache__` behind. The whole unit suite passes with the Python the
  setup brings (3.14). Not tested yet: the setup's wizard clicked through
  by a person, a real download through an installed copy, the Linux
  setup outside CI, and the firewall and SmartScreen prompts.
- Not tested: a real run on Linux (CI runs the tests, the e2e,
  `install.sh` and the own Transmission's build and start on Ubuntu, but
  no download, p7zip, unrar or systemd), a real daemon ending with a
  `run` that was killed or whose console was closed (only the stand-in
  daemon), `ask-model.py` against a real model (only against the fake
  server), hooks under a real Transmission (only the fake), a `zmq://` or
  `sqlite:` feed against a real magnetico, the refetch of a dropped info
  dict against the real DHT, a Transmission restart under a real run
  (the renumbering is covered by the unit tests), a second chance in a
  real crawl (the crawler's signal and the engine's answer are tested
  apart, each with a stand-in for the other), Transmission's own queue
  under a real Transmission (only the fake's status), and an update of an
  installed copy by the steps under "Updating".

## Not in this version

Probe-first downloads (`probe-plan` already computes what they cost),
archives as containers, rules as scripts, and an agent beyond the model
hook (all in `PLAN.md`, in that order); notifications, re-uploads
recognised by content rather than file sizes, peer-count rules, a
qBittorrent adapter, BitTorrent v2 torrents (the crawler fetches v1 info
dicts), magnetifier's own Transmission on macOS and the BSDs (`own =
false` with a Transmission of yours works there). There is no login for
the page, and none is planned ("The page").

## License

magnetifier is free software under the GNU General Public License,
version 3 or (at your option) any later version: `LICENSE`. Copyright (C)
2026 booyaga. Versions up to 0.4.1 were released under the MIT license,
and those releases stay under it.

Transmission is not part of this repository. `transmission install` fetches
the official release from Transmission's own GitHub releases, and the
folder it makes holds `SOURCE.txt`, which says where the files came from
and under which terms: Transmission is under the GNU GPL, version 2 or 3
(or a later one endorsed by its authors), with permission to link
OpenSSL; its source is on the same release page.
