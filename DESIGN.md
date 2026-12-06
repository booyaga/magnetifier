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
  rejection belong to scripts outside it (planned: hooks, below).
- **Post-processing never retries.** Extraction is one attempt per method
  with a timeout; a corrupt archive is left as it is and reported, never
  looped on.
- **It is a personal tool first.** No login on the page, the Transmission
  password in the settings file, no outside services. It is meant for a
  box on your own network.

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
  the data too.
- magnetico (optional feed): one JSON line per torrent on a ZeroMQ PUB
  socket, `{"infoHash","name","files":[{"size","path"}]}`, no info dict.

## Where it is going

The long goal, stated in `AGENTS.md`: a self-contained, agentic magnet
archaeologist. In order of distance: the most capable rule engine for the
DHT behind a friendly page, with an advanced mode where a rule is a script
in an ordinary language over a documented object; judgment downstream
through hooks; an optional agent of the user's own on local models or a
supplied key; and, last, a downloader of our own so that Transmission
becomes one adapter among possible others. The steps below are the near
part of that road.

## Planned

The order, the designs to start from and the traps of each step are in
`PLAN.md`; this list is the summary.

1. **Hooks.** Three points where a script of yours is run with JSON on
   stdin and answers with its exit code, one attempt, with a timeout:
   *before download* (the torrent's name, file list and rule: allow or
   skip), *after download, before the move* (the finished files: keep or
   reject; reject removes files and torrent and marks it rejected by the
   hook, with the script's note on the page), *after the move* (the final
   paths, for whatever comes next). Per rule or global. An example script
   that asks an LLM whether the find is the thing being searched for; the
   app itself never talks to anything.
2. **Probe first.** A rule takes only the small files (covers, nfo,
   samples), the after-download hook judges them, and only then the big
   files are selected in the same torrent, which is still in Transmission.
3. **Archives as containers.** Per rule: archives are the goal (keep them
   closed) or containers (unpack, keep only the listed types, route the
   kept files by type, discard the rest); all parts of a wanted archive
   selected together; incomplete sets rejected before download; nested
   archives to a set depth.
4. An install script for a Linux box and for Windows: done in 0.2.2
   (`install.sh`, `install.ps1`; a clone plus the script is the pack). What
   is left of this step is the first run on a Linux box.
5. **Advanced rules as scripts.** A rule may be a Python function (or a
   file of them) over a documented object: the torrent's name, tokens,
   files with sizes and types, what the store knows about it, and what a
   hook answered. The form rules compile to the same calls, so both modes
   share one engine and one test suite.
6. **The agent.** A hook implementation that talks to a local model
   (Ollama's API first) or a user-supplied key, with the user's search
   intent as its brief: judge a find, summarise a night, decide within
   limits the user set. Off by default; the app never calls a model
   itself.

## Later, when wanted

A downloader of our own (so Transmission becomes one adapter), a
qBittorrent adapter, notifications, search over the store, a re-upload
fingerprint, peer-count rules, BitTorrent v2.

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
  advertised but does not route. Both are settings; the installer writes a
  fixed port and `"::"` (README, "Transmission").
