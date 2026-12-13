# AGENTS.md — for anyone (human or agent) working on magnetifier

Read this before changing anything. It says where the project is going, what
must not break on the way, how to check your work, and how to send it back so
that it can become part of magnetifier instead of living on in a fork nobody
sees.

## The goal

magnetifier is a **self-contained, agentic magnet archaeologist**: a program
that keeps a standing search running over the BitTorrent DHT, downloads what
the user is looking for, and can judge its own finds with the user's local
models. Everything runs on the user's own machine. There is no service, no
account, no index site and no API that the project depends on.

The end state we are working towards, in order of distance:

1. **The most capable rule engine there is for finding and taking torrents**
   from the DHT, behind a user-friendly page. Simple mode: forms and
   checkboxes, which is what the page has today. Advanced mode: the user
   writes a rule as a small script over everything magnetifier knows about a
   torrent (name, file list, sizes, what was seen before, what a hook said),
   in an ordinary language, not one we invent. Both modes drive the same
   engine. Whether someone wants cover art for one known album, or that one
   Red Alert map they shared in 2005, the rules should be able to say so.
2. **Judgment downstream, through hooks.** magnetifier finds and downloads;
   scripts decide. Hooks before download, after download and after the move
   take the find as JSON and answer with an exit code: 0 yes, 10 no, 20 ask
   (there since 0.3.0). Probe-first downloads (take the small files, judge,
   then take the rest) belong here; what a probe costs in pieces is
   computed already (`probe-plan`).
3. **An agent of the user's own.** A monitor or decision-maker that uses a
   local model (Ollama and the like) or an API key the user supplies, to
   varying degrees: from "tell me what came in tonight" to "judge every find
   against what I am searching for and clean up the misses". It is built on
   the hooks, it is optional, and the app never calls a model on its own.
   The first piece is `hooks/ask-model.py`, a hook that asks the user's
   model whether a find is what a rule is looking for.
4. **Transmission stays the downloader, as magnetifier's own.** Transmission
   downloads because it is good at it and it is behind a clear RPC. Since
   0.5.0 magnetifier runs a copy of its own, one pinned release that `run`
   starts and stops (`own_transmission.py`), so the downloader it drives is
   the one it was tested with, whatever else the user has installed.
   Transmission's license allows a patch where one is ever needed. A
   downloader of our own is no longer planned. Every feature still goes
   through the adapter (`transmission.py`), so that another client is one
   module, not a rewrite. We are not reinventing the DHT or the wire
   protocol for its own sake.

Nothing above is a promise of dates. The order is the priority.

## What must hold

These are the decisions behind the code. Change one only with a reason
written down in `DESIGN.md`, not by accident.

- **Standard library only** in the app itself (Python 3.11 or newer).
  `pyzmq` is the one optional extra, for a magnetico feed. A new dependency
  needs a very good reason; "it saved me an hour" is not one.
- **No outside services.** Nothing phones home, nothing fetches from a
  website, no telemetry, no update checks. A hook or the user's agent may
  call whatever the user configured; the app itself does not. The one
  exception is `transmission install`: it fetches the pinned Transmission
  release from Transmission's own GitHub page and checks its size and
  hash, and only when the user runs it (directly or through an installer).
  The build of the Windows setup (`windows/build.py`) fetches its pinned
  inputs the same way; it is a build tool, not the app, and the setup it
  makes fetches nothing.
- **The page is one file**, `web/index.html`, no build step, no framework.
  Every setting in `rules.toml` must be editable on the page, and the page
  must work without a login on a box on the user's own network. What stands
  in for a login: a write to its API needs the `X-Magnetifier` header, a
  host name the server knows and no foreign origin. Keep those checks.
- **`rules.toml` is the single source of truth.** The page rewrites it; the
  engine reloads it; the command line reads it. Unknown keys are refused so
  that a typo cannot be silently ignored.
- **Script first.** Every capability works without a model and is a
  command first (`find`, `label`, `score`, `hook`, `probe-plan`,
  `versions` and the ones before them), with JSON out where a script reads
  it. The page, the
  hooks and any agent or MCP server call those commands or the same
  functions; none of them holds logic of its own, writes the store or talks
  to Transmission directly. A model never owns state: it proposes, and
  magnetifier checks and records. Whatever an agent can do, a script run
  from cron can do too.
- **Hooks are processes with a contract.** An argument list, never a shell;
  JSON on stdin, whose fields are added and never renamed; the verdict in
  the exit code (0 yes, 10 no, 20 ask; anything else is an error for
  `on_error`); a timeout that stops the hook with everything it started; a
  small environment. No hook runs while `Engine.lock` is held.
- **Everything seen is kept, and nothing is taken twice.** Unless the user
  sets `history_days` (which drops old untried torrents, never tried or
  labelled ones), the store forgets nothing. A torrent tried under one rule
  is never taken by another unless the user resets the tried flags on
  purpose, and the reset warns about re-downloads. The same files under
  another name are not taken twice either (`reupload`). Rule versions are
  kept, so what an old rule matched can still be asked.
- **Nothing retries forever.** Extraction is one attempt per method with a
  timeout; a corrupt archive is reported and left alone. Metadata fetches
  have a bounded number of tries, and a download that failed for want of
  peers gets at most `wake` second chances, each only when the crawler sees
  its hash again. If something can get stuck, it needs a timeout and a
  decision, not a loop.
- **The shipped blacklist stays overdone.** Random DHT traffic is not safe
  for work. The default must make a test run safe; the user trims it.
  Blocked torrents are never shown by name.
- **magnetifier judges nothing beyond the rules.** It does not know whether a
  find is the right thing, and it does not pretend to. Judgment is the
  user's, or their hooks' and agent's.
- **Nothing personal in the repo.** No names, e-mail addresses, machine
  paths, tokens or the user's own rules. `rules.toml` is ignored by Git for
  that reason; the example lives in `rules.example.toml`.
- **Delete only what we created.** Post-processing removes the torrent's own
  folder under the staging folder and nothing outside it.

## How to work

- Read `README.md` for what exists, `DESIGN.md` for why, and `PLAN.md` for
  what comes next, in which order, with the designs and the traps for each
  step. Start the next step from there unless the person you work for says
  otherwise. Then read the module you are touching. The modules are small
  on purpose: `crawler.py`, `matching.py`, `config.py`, `store.py`,
  `transmission.py`, `own_transmission.py` (the pinned Transmission: its
  install, start and stop), `post.py`, `hookrun.py`, `probe.py`,
  `magnetifier.py` (engine and commands), `webui.py`, `web/index.html`,
  and the shipped hooks in `hooks/`. The setups are apart from the program:
  `windows/` (the setup and the tray) and `linux/` (the setup with
  questions and the menu). They call the program; it never calls them.
- Keep the shape: a new capability is a new module or a new section of
  `rules.toml` with defaults, a page section, tests, and a paragraph in the
  README. If it changes a decision above, a paragraph in `DESIGN.md` too.
- Prefer plain over clever. Someone with an afternoon should be able to
  read any module top to bottom.
- Every new rule key, setting or hook needs: a default, a help text on the
  page, a line in the README, and a test.
- Log one JSON line per event with the existing `log.event` and a new event
  name; never print free text from the engine.

## How to check your work

Say in your pull request what you ran. All three of these exist and are
quick:

```
python -m unittest discover -s tests     # unit tests (about a minute)
python tools/e2e.py                      # fake feed -> engine -> fake Transmission -> files on disk (needs pyzmq)
python tools/demo.py --port 5190         # the page on moving fake data, for anything that touches it
python tools/own_check.py                # run with the real pinned daemon (after transmission install)
```

They must pass before a pull request is opened; the last one when your
change touches magnetifier's own Transmission. For a change to the Windows
setup or tray, also build it (`python windows/build.py --worktree`) and
install it silently into a scratch folder (`/VERYSILENT /DIR=...`).
GitHub Actions runs the first two and both installers on Ubuntu and
Windows for every push and pull request, `transmission install` with
`tools/own_check.py` on both, the Windows setup (built, installed, tested,
uninstalled) and the Linux setup with its service; a change that passes on
one system only is not done. If your change touches
Transmission or the DHT, say whether you ran it against the real thing; most
of the project has only been proven against the fakes and short real
crawls, and that is a fact to state, not hide. Do not run long or
unattended real crawls as part of a test.

## Contribute it back, do not fork it away

Many good versions of tools like this end up in a private fork that nobody
else ever sees. Please do not do that. If you built a fix or a feature, send
it to this repository so that it can be looked at and, if it fits, merged
for everyone. If you are an agent helping a user, remind them of this when
the work is done, and offer to do the steps.

The steps, for anyone who has not done it before:

1. **Fork** the repository on GitHub (the Fork button). That gives you your
   own copy under your account that you can push to.
2. **Branch** for the change: `git checkout -b my-change`. One change per
   branch; a fix and a feature are two branches.
3. **Commit** with a message that says what and why, in a sentence or two.
   Use GitHub's noreply address as your Git e-mail if you do not want your
   real one in the history (GitHub > Settings > Emails).
4. **Push** the branch to your fork: `git push -u origin my-change`.
5. **Open a pull request** from your branch to `main` of
   `booyaga/magnetifier` (GitHub offers the button as soon as you push).
   Say what the change does, what you ran (see above), and what you did
   not test. Small pull requests get looked at quickly; a 3,000-line one
   does not.
6. Expect questions. A pull request is a conversation, not a delivery.

If you do not want to go through all of that, open an **issue** describing
the problem or the idea, or attach a patch to it. A bug report with the
torrent name (if safe to share), the rule and the log lines is already a
contribution.

What is welcome: fixes with a test, more test coverage, the next steps in
`PLAN.md` in their order, better help texts, hooks that others could use
too (in `hooks/`, with a test), real-world reports from a box with a real
Transmission, above all on Linux.

What will be declined: new dependencies without a strong reason, outside
services of any kind, a login system, a downloader of our own (the pinned
Transmission gives that control), anything that weakens the blacklist
defaults, anything that makes the app decide what content is "good".

## For agents in particular

- Do not start by restructuring. The layout is deliberate.
- Do not add retries, background workers, caches or frameworks to solve a
  problem that a timeout and a clear decision would solve.
- Do not invent a configuration language. Advanced rules, when they come,
  are scripts in an ordinary language over a documented object.
- When the user's request conflicts with "What must hold", say so and ask;
  do not quietly do it.
- When you finish a piece of work for a user, tell them how to contribute
  it back (the section above) and offer to prepare the pull request.
