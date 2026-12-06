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
Hooks let your own scripts judge a find before, during and after the
download. On top of the hooks, an agent of your own, running on your
local models (Ollama and the like) or a key you supply, can watch the
finds or decide about them to whatever degree you allow. And one day a
downloader of its own, so that not even Transmission is needed. The
order and the reasoning are in `DESIGN.md`; the next steps, with their
designs and traps, in `PLAN.md`; the rules for working on it are in
`AGENTS.md`. Contributions are wanted, and `AGENTS.md` says how.

State of the project (version 0.2.2): working, tested with 153 unit tests,
an end-to-end run against a fake Transmission, the page in a browser, real
crawls of the DHT (a night of crawling on a home line fetched about ten
thousand torrents with their file lists; a quarter were blocked by the
shipped blacklist), and a first run against a real Transmission (4.1.4 on
Windows: two official torrents went from the rules through Transmission
into their destination folders). It has not yet lived on a Linux box; that
is next. Python 3.11 or newer, standard library only. MIT license.

## Layout

```
magnetifier.py          the engine and the commands (Python 3.11+, standard library)
crawler.py              the DHT crawler and metadata fetcher (also runs alone: python crawler.py --minutes 2)
matching.py             keywords, blacklist, file filters, rule evaluation
config.py               rules.toml: settings sections, the shipped blacklist, rule defaults
store.py                SQLite: every torrent seen, its decision, the tried flag
transmission.py         Transmission RPC (urllib, no dependency)
post.py                 after a download: move by type, extract once, clean up
webui.py                the page's JSON API, served by `run`
web/index.html          the page (one file, no build step)
rules.example.toml      the example settings and rules; copied to rules.toml on the first run (rules.toml is yours and not in Git)
fixtures/sample.jsonl   eleven made-up torrents (fake hashes) for the tests and the fakes
tests/                  unit tests:  python -m unittest discover -s tests   (153 tests, ~11 s)
tools/fake_transmission.py  a stand-in for Transmission's RPC that "downloads" to a folder
tools/fake_firehose.py  publishes a JSON-lines file over ZeroMQ, like magnetico would
tools/e2e.py            fake feed -> magnetifier -> fake Transmission -> files on disk, checks everything
tools/demo.py           the page with moving fake data:  python tools/demo.py --port 5190
requirements.txt        pyzmq, only needed for a zmq:// outside feed and the fake firehose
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
   the page (`ask`), or only log.
5. **Transmission.** A match with metadata on file is added paused with
   the unwanted files deselected, then started. A match from an outside
   feed without metadata is added as a magnet; its file list is filtered
   as soon as Transmission has the metadata, and if it then turns out not
   to pass the rule the torrent is removed again (`rejected`). `max_active`
   limits downloads at once; the rest wait in order.
6. **Done.** When Transmission reports a download complete (or, with
   `when_done = "seed"`, finished seeding), the files are moved: each by
   its type to its route or the destination, or the whole torrent folder
   as it is. Archives are extracted (one try per method, with a timeout;
   never retried, so nothing gets stuck on a corrupt file), and deleted
   with all their parts when the extraction worked. Then the torrent is
   removed from Transmission with its data, and the torrent's folder with
   any leftovers (`.part` stubs of deselected files, padding, the rest) is
   deleted from the staging folder. Downloads with no progress for
   `stall_hours` are removed too.

## Setting it up

Two installers do the same job on both systems: a venv, your `rules.toml`
(copied from the example), a check of what the machine has, and the
commands to run next. Both are safe to run again.

Linux (Python 3.11+, `git`; Transmission and the archive tools from your
package manager):

```
sudo apt install transmission-daemon p7zip-full unrar     # Debian/Ubuntu
git clone https://github.com/booyaga/magnetifier.git && cd magnetifier
./install.sh                   # add --service for a systemd unit that starts it at boot
```

Windows (Python 3.11+ from python.org with the `py` launcher; the official
Transmission build from transmissionbt.com):

```
git clone https://github.com/booyaga/magnetifier.git ; cd magnetifier
powershell -ExecutionPolicy Bypass -File install.ps1 -Transmission
transmission\start-transmission.cmd
.venv\Scripts\python.exe magnetifier.py run
```

`-Transmission` sets up the installed Transmission for magnetifier without
touching its normal settings: its own configuration folder under
`transmission\` with RPC on 127.0.0.1:9091 and downloads under
`transmission\downloads`, a starter that runs it minimized with that
configuration, and `staging_dir` in `rules.toml` pointed at that download
folder. (The Windows build ships only the GUI client, which has the same
RPC server built in.)

By hand, the same steps are:

1. Transmission with RPC on (`transmission-daemon`, usually
   `http://127.0.0.1:9091/transmission/rpc`). Put user/password in
   `rules.toml` or the Settings tab if it has them. Note its download
   folder: that is magnetifier's staging folder, and the moves go from
   there to `destination`. If Transmission runs in a container, set
   `staging_dir` (as Transmission sees it) and `staging_dir_local` (as
   magnetifier sees it). `labels` on `torrent-add` need Transmission 4.
2. Tools for archives: `apt install p7zip-full unrar` (zip and tar work
   without them; rar needs unrar or 7z; 7z needs 7z). The Settings tab says
   which it found.
3. Python 3.11 or newer. Only a `zmq://` outside feed needs a package:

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
Python because the crawler opens a UDP socket, and one for Transmission.

### Transmission

Two settings in Transmission's `settings.json` turned out to matter. Both
were found on the first real run (Transmission 4.1.4 on Windows; the Linux
daemon runs the same code):

- Keep `peer-port` fixed. With `peer-port-random-on-start`, the GUI client
  ended up with its DHT/uTP socket on another port than the peer port and
  found no peers through the DHT at all. `install.ps1` writes a fixed port
  (51424; `-PeerPort` changes it). The daemon's default is fixed already.
- Write `"bind-address-ipv6": "::"` out. Left unset, Transmission 4.1 binds
  its web requests (tracker announces, web seeds) to the computer's global
  IPv6 address. Where the router advertises IPv6 that does not reach the
  internet (Windows then shows "IPv6: no network access"), every tracker
  with an AAAA record and every web seed stalls, while peers over IPv4
  still work. With `::` the request is free to fall back to IPv4.
  `install.ps1` writes it; for the daemon add it by hand.

Transmission numbers its torrents per session, so after a restart the same
torrent can carry another number; magnetifier follows them by infohash and
logs `renumbered` when that happens. magnetifier's own Transmission on
Windows is a second instance with its own configuration folder and port; a
Transmission you already use is left alone. Windows asks once whether
Transmission may accept connections: allowing it lets peers reach you;
downloading works either way.

## The page

Served by `run` on `web` from `rules.toml` (default `0.0.0.0:5190`; `""` or
`--no-web` turns it off). No login: it is for a box on your own network.
The strip at the top shows the crawl rate, how much is stored and blocked,
matches, downloads, how many wait for your OK, whether Transmission
answers, the rules that are on and the size of the blacklist.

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
  already tried. "Apply rules to seen torrents" previews how many untried
  torrents the current rules would take and asks before taking them.
  Every save rewrites `rules.toml`.
- **Live feed**: the last torrents the crawler fetched, newest first, with
  a text filter, a pause, and "hide blocked" (blocked torrents are shown
  only as "blocked by the global blacklist"). Any row can be downloaded
  with all files.
- **Matches**: every decision taken, filterable by decision; a name opens
  the file list with what was wanted and the magnet link.
- **Settings**: every setting of `rules.toml`, in collapsed sections:
  Downloads (timers, limits, destination, routes by file type, moving,
  extraction, collisions), Transmission, Crawler, Global blacklist,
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
| `check` | parses `rules.toml`, prints the settings and the rules, counts the blacklist, tries `session-get` on Transmission, says which archive tools exist |
| `run [--dry-run] [--no-crawler] [--source …] [--log-all] [--web HOST:PORT] [--no-web] [--exit-after S]` | the loop: crawl, store, match, push, watch, post-process, serve the page. `--source` adds an outside feed: `zmq://host:port` (magnetico), `jsonl:FILE` (`--follow` to tail), `sqlite:FILE` |
| `replay FILE [--push]` | runs the rules over a JSON-lines capture; dry unless `--push` |
| `inject <magnet \| infohash \| file.torrent \| JSON line> [--push] [--rule NAME]` | feeds one torrent through the rules and says why each rule did or did not match; `--push` sends it |
| `rerun RULE [--push] [--all]` | applies one rule to the untried history (`--all`: also the tried) |
| `apply [--push]` | applies all rules to the untried history; counts only, unless `--push` |
| `reset [--apply]` | clears the tried flags: everything not in Transmission may be taken again (`--apply`: and is, at once) |
| `stats` | counts by decision from the store |

Global options: `-c FILE` (another `rules.toml`), `--db FILE` (another
store). Every event is one JSON line on stdout (and in `log` if set):
`start`, `crawler-start`, `crawler-stop`, `blocked`, `match`, `added`,
`selected`, `dup`, `rejected`, `metadata-timeout`, `gone`, `renumbered`, `done`,
`stalled`, `post-start`, `post`, `post-done`, `refetch`, `pruned`, `rules-saved`,
`rules-reloaded`, `settings-saved`, `history-applied`, `tried-reset`,
`error`; `seen` for every torrent with `--log-all`. A status line goes to
stderr every minute.

## rules.toml

One file, six sections, edited by the page (its comments do not survive a
save, except the header). It is created from `rules.example.toml` on the
first run and is yours from then on (Git ignores it). Paths are relative
to the file. Every key has a
default, so a section may be left out; unknown keys and sections are
refused, so a typo cannot be silently ignored. The page shows a help text
for every setting; the defaults with one-line explanations are at the top
of `config.py`.

- `[magnetifier]`: `db`, `web`, `log`, `log_all`, `commit_every`,
  `history_days` (drop untried torrents older than this; 0 = keep).
- `[crawler]`: `enabled`, `port`, `max_rps`, `fetch_concurrency`,
  `fetch_timeout`, `fetch_peers`, `fetch_attempts`, `fetch_retry_hours`,
  `max_fetch_queue`, `bootstrap`, `source` (an outside feed).
- `[transmission]`: `url`, `user`, `password`, `staging_dir`,
  `staging_dir_local`.
- `[downloads]`: `poll_interval`, `metadata_timeout`, `stall_hours`,
  `max_active`, `when_done` (`move` | `seed`), `seed_hours`,
  `destination`, `move` (`by_type` | `all` | `none`), `routes`
  (`[{types = ["iso", "img"], dir = "/data/iso"}]`), `keep_structure`,
  `extract`, `extract_into_folder`, `extract_timeout`, `delete_archives`,
  `on_collision` (`rename` | `skip` | `overwrite`).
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
`move`, `keep_structure`, `extract`, `routes`.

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
torrents. `label` is set on the torrent in Transmission.

Four example rules ship: Linux ISOs, Doom shareware, photo packs (with
"ask me first" off; the demo and the end-to-end test switch it on), and a
log-only one for archives. `[defaults]` skips executables and scripts for
every rule; the Doom rule sets `ext_deny = []` to take its `.exe`.

## Downloads, from match to finished

Decisions a torrent can carry: `none` (seen, matched nothing), `blocked`,
`log`, `dry`, `queued` (waits for your OK), `waiting` (for a free slot),
`pending` (in Transmission, waiting for metadata), `download`, `done`
(complete, being post-processed), `finished`, `post-failed`, `stalled`,
`dup` (Transmission already had it), `rejected`, `nometa`, `gone` (removed
from Transmission by hand), `error`, `dismissed`. `none`, `log`, `dry` and
`blocked` count as untried; everything else is tried and is skipped by
later rules, "Apply rules to seen torrents" and `rerun`, until the flags
are reset.

`metadata_timeout` (default 600 s) bounds the wait for a magnet's metadata;
after it the torrent is removed and marked `nometa`. Torrents still in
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
on the page. Multi-part archives (`.part1.rar`, `.r00`, `.7z.001`) are
recognised and all parts are deleted after a successful extraction. After
a successful move the torrent is removed from Transmission with
`delete-local-data` and the torrent's own folder under the staging folder
is removed; magnetifier never deletes outside that folder.

## The store

`magnetifier.sqlite3` (WAL mode) keeps every torrent seen: hash, name, file
list, size, when, the decision, the rule, the Transmission id, the
post-processing result, and the tried flag. It is the duplicate filter and
the memory for "Test against what has been seen" and "Apply rules to seen
torrents". It grows with the crawl (about 5 KB per torrent, some 5 MB a
night on a home line); `history_days` drops untried torrents after a
while, and Maintenance on the page does the same on demand. "Reset the
tried flags" makes every
torrent that is not in Transmission untried again, including torrents
that were downloaded and moved: the rules then take them again, which
means re-downloads. That is what the warning on the page says.

## Testing with real torrents

Download an official `.torrent` (Ubuntu's are on ubuntu.com; Doom
shareware is on archive.org) and

```
python magnetifier.py inject ubuntu-24.04.1-desktop-amd64.iso.torrent
python magnetifier.py inject ubuntu-24.04.1-desktop-amd64.iso.torrent --push
```

or paste its magnet into the page's "Try a magnet" box. For the DHT path,
let `run --dry-run` go for a while and watch the feed and the Matches tab.

## What was and was not tested

- Unit tests (153, `tests/`): tokenizer and keywords, the blacklist, file
  filters and rule evaluation; bencode, magnet and `.torrent` parsing;
  `rules.toml` read/write/reload and refusals; the store and its
  migration; post-processing with real files in temporary folders (moves
  by type, structure kept or flattened, collisions, extraction with one
  attempt per method, multi-part deletion, cleanup); the engine against a
  fake Transmission (metainfo and magnet paths, rejection, `nometa`,
  `done` with and without post-processing, stall, seed mode, `gone`,
  `dup`, errors, resume after restart, torrents numbered anew by a
  restarted Transmission, dry-run, log-only rules, the queue, manual
  pushes, `max_active`, history apply and reset, which torrents keep their
  info dict and the refetch on a late push, settings and rule writes);
  every API route; and the crawler's message handling with a fake BEP 9
  peer.
- `tools/e2e.py` passes: eleven fixture torrents through the fake feed and
  the shipped rules into the fake Transmission, which writes the files;
  magnetifier moves ISOs and the zip to their routes, extracts the zip,
  deletes it, leaves the deselected readme behind, empties the staging
  folder, removes the torrents with their data, and the API is exercised
  on the way (queue approve/dismiss, hidden names in the feed, rule test,
  rule save and refusal of unknown keys, settings mask/save/refusal,
  history preview, try magnet, torrent detail, downloads).
- The page was viewed in a browser on `tools/demo.py` data: all five
  tabs, the rule editor with "More options", the rule test, the history
  preview, the reset dialog.
- Real crawls on Windows, on a home line: a short one in dry-run mode and
  an overnight one of 8.4 hours with "ask me first" rules (about 19
  torrents a minute fetched with their file lists, a quarter blocked by
  the shipped blacklist, the matches waiting in the queue as they should).
- A real Transmission (4.1.4, the Windows GUI with its RPC server, set up
  by `install.ps1 -Transmission`): the Debian 13 netinst and the Doom
  shareware torrents, injected with `--push`, went through the rules into
  Transmission, downloaded (Debian from its web seed at 15 MB/s, Doom from
  one peer), were moved to their destination folders (the ISO by its `iso`
  route, the 7z archive to the default folder), the 7z extraction failed
  once for lack of a tool and was noted and left as it is, both torrents
  were removed from Transmission with their data, and the staging folder
  was empty afterwards. Before the two settings under "Transmission" were
  found, the same run sat at 0 bytes for half an hour.
- Not tested: Linux itself (paths, p7zip, unrar, systemd; `install.sh` has
  only been read, not run), a `zmq://` or `sqlite:` feed against a real
  magnetico, the refetch of a dropped info dict against the real DHT, and
  a Transmission restart under a real run (the renumbering is covered by
  the unit tests).

## Not in this version

Hooks for your own scripts, probe-first downloads and archives as
containers (all in `DESIGN.md`, in that order), a login for the page,
notifications, search over the store, a re-upload
fingerprint, peer-count rules, a qBittorrent adapter, BitTorrent v2
torrents (the crawler fetches v1 info dicts).
