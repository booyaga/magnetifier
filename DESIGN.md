# magnetifier — design notes

What was decided and why, kept short. What exists and how it is used is in
`README.md`.

magnetifier = magnifier (the detective) + magnet (the torrent): a standing
search over the BitTorrent DHT that downloads what your rules match, with
Transmission doing the downloading, and hands the result to whatever you
run downstream.

## Decisions

- **The crawler is our own code.** It started as the idea of gluing
  magnetico to Transmission; it became its own DHT crawler (standard
  library only) so that the file list is exact, the info dict can be handed
  to Transmission with the unwanted files already deselected, and there is
  no outside service to depend on. magnetico stays usable as an optional
  outside feed.
- **Transmission stays the downloader**, behind its RPC. magnetifier adds,
  selects files, watches, removes. It does not speak BitTorrent for the
  data itself.
- **magnetifier runs a Transmission of its own** (0.5.0): one release,
  pinned in the code (4.1.4), fetched by `transmission install` from the
  official release (the Windows MSI unpacked, the Linux source built) and
  checked against its hash; started and stopped by `run`, with its own
  settings, ports and folder, under the same user. So the Transmission
  magnetifier talks to is the one it was tested with: no other version's
  changes to follow, none of the user's settings in the way (a random peer
  port, a queue of its own), no files owned by another user on Linux, and
  a Transmission the user already has is left alone. `own = false` still
  talks to any Transmission. This replaced the plan of a downloader of our
  own: Transmission's license lets us ship and even patch a release, which
  gives most of that control for a fraction of the work.
- **Fetched only when asked.** `transmission install` is the one command
  that downloads anything, and only the pinned file whose hash is in the
  code. `run` never fetches; without the program it stops and says which
  command to run.
- **The daemon lives as long as `run`.** `run` asks it to quit however it
  ends in order (Ctrl+C; Ctrl+Break on Windows; SIGTERM, or SIGHUP when the
  terminal closes, on Linux); on Windows a job object ends it with `run`'s
  process even when that is ended outright (a closed console window). A
  daemon of ours that outlived a killed `run` is replaced by the next one.
  Nothing restarts it inside magnetifier: if it dies, `run` stops with exit
  code 3 and a service manager starts both again. The commands that push
  from the command line hand their matches to `run` as `waiting` instead
  of starting a Transmission of their own.
- **GPL-3.0-or-later since 0.5.0** (MIT up to 0.4.1). Transmission is
  GPLv2 or GPLv3; with magnetifier under GPLv3, a patched Transmission
  could ship next to it under the same terms.
- **Everything seen is kept** (name, file list, decision, a tried flag), so
  a new rule can start from history, and a torrent tried under one rule is
  never taken again by another unless the flags are reset on purpose. The
  info dict itself is kept only for torrents a rule took; a late push
  fetches it again from the DHT, or falls back to a magnet.
- **A global blacklist runs before any rule**, and the shipped one is far
  too broad on purpose, so that a test run on random DHT traffic stays
  safe for work. Trim it once your rules are real.
- **Judgment is downstream.** magnetifier finds and downloads by rules; it
  does not know whether what it found is the right thing. Validation and
  rejection belong to programs outside it: the hooks.
- **Hooks answer with exit codes 0, 10 and 20** (yes, no, ask), not 0, 1
  and 2: a Python script that crashes exits with 1 and a usage error with
  2, and a crash must never read as a verdict. Anything else, a timeout or
  a program that does not start goes to `on_error`. A hook gets an argument
  list (no shell), JSON on stdin and a small environment (keys only through
  `pass_env`), and on a timeout it is stopped together with every process
  it started (its own process group on Linux, `taskkill /T` on Windows), so
  that a hook which started a model server does not leave it behind.
- **Hooks never hold up the engine.** A torrent waiting for its
  `before_download` hook is `judging`; a worker thread runs the hook and
  hands the result back under the lock, which re-checks the state first.
  A hook's "ask" puts the torrent in the queue for the user (`queued`), not
  in the line for a free slot (`waiting`, which is pushed by itself). A dry
  run runs no hooks; `[hooks] dry_run` is the way to watch verdicts without
  acting on them. After a download, "ask" keeps the files with the hook's
  note, since there is no queue to wait in at that point.
- **A model is just a hook.** The app never calls a model.
  `hooks/ask-model.py` keeps its settings (server, model, a brief per rule)
  in a file of its own, and `rules.toml` only names the hook. A model can
  only turn down what a rule took, never add to it. This replaced the
  `[agent]` section once planned for `rules.toml`.
- **Script first.** Every capability is a command over the store first
  (`find`, `label`, `score`, `hook`, `probe-plan`, `versions`); the page,
  the hooks and any agent use the same functions. Labels (relevant or
  irrelevant, per rule) are kept so that a rule or a hook is measured by
  `score` rather than guessed at.
- **A re-upload is recognised by its file sizes.** The info dict holds no
  hash of a whole file, but every torrent seen has its exact file sizes,
  so the store keeps a hash of those (padding left out) and a match whose
  sizes were taken already is `reupload`. Sizes that say too little
  (under 1 MiB, or one size only that is small or a whole number of MiB)
  are not compared: a wrong `reupload` would hide a find, a missed one
  only costs a second download. A re-upload stays untried, so it is the
  fallback when the copy that was taken fails.
- **A second chance needs a new sighting.** A torrent that failed for want
  of peers (`nometa`, `stalled`) is taken again only when our crawler
  meets its hash again, which means someone has it now, and then as a
  fresh match of its rule (hooks and "ask" decide again), at most `wake`
  times. Outside feeds and replays wake nothing: a replayed capture says
  nothing about today.
- **A rule's version is what decides its matches.** A hash of its
  matching keys as compiled, with `[defaults]` merged; renaming a rule or
  changing where its files go makes no new version. Each decision records
  the version that made it and the store keeps every version's
  definition, so "what did the old rule match" is a query (`versions`,
  `find --rule-version`), not a separate database of intents.
- **Post-processing never retries.** Extraction is one attempt per method
  with a timeout; a corrupt archive is left as it is and reported, never
  looped on.
- **Archives inside archives: two levels, fixed** (0.5.1). The archives an
  extracted archive wrote are extracted too, right after it, and no
  further: a pack of packs is common, deeper nesting is rare and is how
  decompression bombs are built. Only what that extraction wrote counts
  (the folder is listed before and after), so an archive that was already
  beside it is never touched, and nothing is tried twice. A depth per rule
  belongs to "archives as containers" (Planned, 2).
- **Backups are snapshots, and an update is a pull.** `backup` copies the
  store with SQLite's `VACUUM INTO`, which reads one consistent snapshot
  while `run` keeps writing, and checks the copy before older ones go.
  Everything of the user's (rules, hook settings, the store, logs,
  backups) stays out of Git, so an update is stop, back up, `git pull`,
  start; a newer version brings the store up to date when it first opens
  it.
- **The log rotates by size**: at 50 MB, keeping three old files, and only
  after the line that crossed the limit, so no line is split. A file
  another program holds open on Windows cannot be renamed; writing then
  goes on in it and the next try comes a MiB later. Under systemd,
  journald keeps stdout and `log` can stay empty.
- **It is a personal tool first.** No login on the page, the Transmission
  password in the settings file, no outside services. It is meant for a
  box on your own network. What the page does guard against is other web
  sites in your own browser: a write needs a custom header, which a
  cross-site request cannot carry without the server's permission (never
  given), a host name the server knows (against DNS rebinding) and no
  foreign origin, and the page refuses to be framed. On a box that others
  can reach, bind it to `127.0.0.1` and use an SSH tunnel.
- **The setups wrap the program; they do not change it** (0.6.0). The
  Windows setup, the tray, the Linux setup and its menu only call what
  exists: the commands, `config.load_config` and `save_config`,
  `install.sh`. The installed copy has the repository's layout, so
  everything that resolves "next to `magnetifier.py`" works there
  unchanged. `install.sh` and `install.ps1` stay for scripts.
- **Windows: a per-user setup that brings its own Python and
  Transmission** (0.6.0). Python's embeddable package (3.14, pinned; 3.13
  no longer gets Windows builds) and the pinned Transmission daemon go
  into the setup, so it works offline and asks nothing first. Per user,
  without administrator rights, because the store and `rules.toml` live
  in the program's folder, which must be writable; Program Files is out.
  Inno Setup builds it: free for this use, and its own installer has a
  portable mode, so the build installs nothing on the build machine. The
  launcher is a few lines of C# compiled with the compiler that comes with
  Windows (.NET Framework 4), so a build needs no SDK. An update knows
  which files to remove from the list of files each version ships
  (`.package-files`). Uninstalling keeps the user's data unless they say
  otherwise. The setup is not signed (a certificate costs money), so
  SmartScreen warns.
- **The tray stops `run` as a terminal would** (0.6.0). It has no console
  of its own, so for Ctrl+Break it attaches to its child's console for a
  moment (`AttachConsole`, `GenerateConsoleCtrlEvent`) and detaches; `run`
  then stops in order, its Transmission included. A kill comes only after
  90 seconds. Its window is a hidden top-level one, not a message-only
  one, because only those hear that Windows is signing out. ctypes and
  the standard library only, like the rest. No notifications when a
  download finishes; the page has the list.
- **Linux: whiptail through subprocess, plain questions without it**
  (0.6.0). whiptail is on Debian and Ubuntu by default, needs no Python
  package, and answers on stderr; the same questions work as plain
  prompts, which is also how CI answers them from a pipe. The service
  stays `install.sh`'s unit; the setup's choices (crawl only, the ordered
  stop, the limits of a server install) go into a drop-in, so either can
  change without the other. The page's address goes into `rules.toml`,
  not the unit, so `run` from a terminal behaves as the service does.

## Facts the design rests on

- DHT: BEP 5 (find_node, get_peers, announce_peer), BEP 51
  (`sample_infohashes`, served by enough of the network for a steady
  stream), BEP 10 + BEP 9 (`ut_metadata`) for the info dict. Sampling works
  from behind a home router; a forwarded UDP port only adds announces.
- Transmission RPC: `torrent-add` takes `metainfo` (base64), `filename` (a
  magnet), `download-dir`, `labels` (Transmission 4), `paused`;
  `files-unwanted` on `torrent-set` needs the metadata to exist, so a
  magnet is filtered after `metadataPercentComplete` reaches 1 and a
  metainfo add is paused, filtered, then started. An existing hash answers
  `torrent-duplicate`. `torrent-remove` with `delete-local-data` removes
  the data too. This is the protocol before 4.1; 4.1 added a JSON-RPC 2.0
  one and deprecated this one, which still works (`PLAN.md`, section 0).
- magnetico (optional feed): one JSON line per torrent on a ZeroMQ PUB
  socket, `{"infoHash","name","files":[{"size","path"}]}`, no info dict.

## Where it is going

The long goal, stated in `AGENTS.md`: a self-contained, agentic magnet
archaeologist. In order of distance: the most capable rule engine for the
DHT behind a friendly page, with an advanced mode where a rule is a script
in an ordinary language over a documented object; judgment downstream
through hooks; an optional agent of the user's own on local models or a
supplied key. Transmission stays the downloader, as magnetifier's own
pinned copy (0.5.0); a downloader of our own is no longer planned. The
steps below are the near part of that road.

## Planned

The order, the designs to start from and the traps of each step are in
`PLAN.md`; this list is the summary.

Hooks were the first item of this list; they are done (0.3.0) and their
decisions are above.

1. **Probe first.** A rule takes only the small files (covers, nfo,
   samples), the after-download hook judges them, and only then the big
   files are selected in the same torrent, which is still in Transmission.
   A probe costs pieces, not files; `probe.py` computes that (0.3.0) and
   is what will choose the probe's files.
2. **Archives as containers.** Per rule: archives are the goal (keep them
   closed) or containers (unpack, keep only the listed types, route the
   kept files by type, discard the rest); all parts of a wanted archive
   selected together; incomplete sets rejected before download; nested
   archives to a depth set per rule (two levels for every torrent since
   0.5.1).
3. The first run on a Linux box. The installers exist (0.2.2), and CI runs
   the tests, the e2e and `install.sh` on Ubuntu (0.3.0); a real
   Transmission on Linux has not been tried yet.
4. **Advanced rules as scripts.** A rule may be a Python function (or a
   file of them) over a documented object: the torrent's name, tokens,
   files with sizes and types, what the store knows about it, and what a
   hook answered. The form rules compile to the same calls, so both modes
   share one engine and one test suite.
5. **The agent.** Its first piece exists: `hooks/ask-model.py` asks the
   user's model (Ollama, or any server with the OpenAI chat API) about each
   find, with a brief per rule. Next: judging probes (the small files
   themselves), a summary of a night, and decisions within limits the user
   set. Off by default; the app never calls a model itself.

## Later, when wanted

A qBittorrent adapter, notifications, re-uploads recognised by content
(the size hash misses single files of a whole number of MiB), peer-count
rules, BitTorrent v2.

## What will bite (function, not security)

- Discovery is random sampling: a keyword turns up when the DHT reveals it,
  which can be minutes or days. Metadata fetching is the bottleneck (about
  twenty torrents a minute at the defaults on a home line); raise
  `fetch_concurrency` on a good line.
- Names come in every script; NFKC + casefold handles case, not
  transliteration. The shipped blacklist will block harmless torrents
  (anything with "model", "family", "young" or "trap" in the name).
- A magnet from an outside feed can still download a second of unwanted
  pieces before `files-unwanted` applies; metainfo adds have no window.
- Pieces, not files: taking only some files of a torrent still downloads
  whole pieces, and a small file that shares a piece with a big one pulls
  part of the big one along (`probe-plan` shows how much). Torrents with
  BEP 47 padding files avoid this.
- File sizes are not content: different files of exactly the same sizes
  pass for a re-upload (the note names the copy; Download takes it
  anyway), and a single ISO padded to whole MiB is never compared, so its
  re-uploads are downloaded again.
- Models say yes too easily, and a local model on a small box can take
  minutes per answer. `min_confidence` is the brake, and `[hooks] timeout`
  must be longer than the model hook's own `timeout`.
- Transmission numbers its torrents per session. The watch list is keyed
  by those numbers for the RPC calls, but every poll asks by infohash and
  re-keys the list when the numbers moved (`renumbered`); the page looks
  torrents up by hash as well. A torrent whose old number now belongs to
  another live torrent is `gone`.
- Transmission 4.1 and the network, learnt on the first real run: with a
  random peer port the Windows GUI left its DHT/uTP socket on another port
  than the peer port and found nothing through the DHT; and left unset,
  `bind-address-ipv6` makes it bind trackers and web seeds to the
  computer's global IPv6 address, which stalls them where IPv6 is
  advertised but does not route. Both are settings; `run` writes a fixed
  port and `"::"` for its own Transmission at every start (README,
  "Transmission").
- magnetifier's own Transmission is a 23 MB download on Windows and a
  build of a few minutes on Linux, which needs a compiler and the
  development packages of curl and OpenSSL. Without it `run` stops at once
  and names the command that installs it; `--dry-run` needs no
  Transmission at all.
- Relative folders in `rules.toml` are taken from its folder. Until 0.5.0
  `destination`, the route folders and `staging_dir_local` were taken from
  the folder `run` was started in, which the first run of the own
  Transmission (with a scratch `rules.toml` and `destination = "dest"`)
  showed: the files went next to `magnetifier.py`. Absolute paths, which
  the page and the earlier runs used, were never affected.
- Transmission has a download queue of its own, five by default. Past it,
  downloads that `max_active` allows wait in Transmission with the status
  "queued". Since 0.4.1 that wait is no stall (the stall timer used to
  remove them), but they start only when Transmission lets them. `run`
  turns both queues off in its own Transmission (0.5.0); a Transmission
  of the user's (`own = false`) needs that by hand.
- Transmission's DHT starts slowly from nothing: besides `dht.dat` (the
  nodes it kept when it last quit with its DHT going) and a
  `dht.bootstrap` file, it knows one bootstrap host, and it searches for a
  torrent's peers only once it has a few nodes that answered. On the test
  line, in two tries from an empty state, the pinned daemon's first peer
  through the DHT came after 141 seconds, and the other time not within
  five minutes; with the crawler's five bootstrap hosts in `dht.bootstrap`,
  after 30 and 90 seconds, and fifty peers half a minute later. Torrents
  the crawler finds come without trackers, so the DHT
  is how they find peers, and `run` writes the file from `[crawler]
  bootstrap` at every start: one list of bootstrap nodes for both.
- Transmission 4.1.4 drops what a torrent's trackers send once its tracker
  list has changed while it runs: `resetTorrent` in `announcer.cc` builds
  the torrent's new announcer without the callback that hands tracker
  replies to the torrent. A magnet gets there when its metadata arrives,
  any torrent when its trackers are edited. Nothing magnetifier sends is
  affected (its magnets carry no trackers, and it never edits them), and a
  restart of Transmission, which reloads the torrents, ends it. It looked
  at first like a daemon that never connects to the peers it is given.
