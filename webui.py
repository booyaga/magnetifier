"""magnetifier's web page and JSON API, served by `magnetifier.py run`.

Everything the page needs is under /api/...; the page itself is web/index.html.
No framework and no login: it is meant for a box on your own network, or for
127.0.0.1 and an SSH tunnel. Three checks keep other web pages out of it
anyway, since any page open in a browser on that network can send requests:

- every POST must carry the header X-Magnetifier (the page sends it). A
  browser sends such a header to another site only after asking that site
  first (a CORS preflight), and this server never says yes, so a foreign page
  cannot change anything;
- a POST that names its Origin must come from this server's own origin;
- the Host header must be an IP address, localhost, this machine's own name
  or a name in [magnetifier] web_hosts. That stops DNS rebinding, where a
  foreign name is made to point at this box so its page can read the API.
"""
from __future__ import annotations

import functools
import ipaddress
import json
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import magnetifier as mg
from config import SECTIONS
from matching import is_padding
from own_transmission import VERSION
from store import ALL_DECISIONS, IN_TRANSMISSION  # noqa: F401
from transmission import TransmissionError

WEB_DIR = Path(__file__).resolve().parent / "web"
MASK = "••••••••"

DOWNLOAD_FIELDS = ["id", "name", "hashString", "percentDone", "rateDownload", "rateUpload", "eta", "status",
                   "sizeWhenDone", "leftUntilDone", "errorString", "metadataPercentComplete", "downloadDir",
                   "isFinished", "uploadRatio"]


def host_name(host_header: str) -> str:
    """The name in a Host header: lower case, without the port, brackets or a trailing dot."""
    h = host_header.strip().lower()
    if h.startswith("["):                       # [::1]:5190
        return h[1:h.find("]")] if "]" in h else h[1:]
    if h.count(":") == 1:                       # name:port (a bare IPv6 address has several colons)
        h = h.split(":", 1)[0]
    return h.rstrip(".")


@functools.lru_cache(maxsize=1)
def own_names() -> frozenset[str]:
    """This machine's own names: its host name, that name with .local, and its full name."""
    names = set()
    for n in (socket.gethostname(), socket.getfqdn()):
        n = (n or "").strip().lower().rstrip(".")
        if n:
            names.update({n, n.split(".")[0], n.split(".")[0] + ".local"})
    return frozenset(names)


def host_allowed(host_header: str | None, extra: list[str] | None = None) -> bool:
    """The DNS-rebinding guard. An IP address cannot be rebound and localhost
    is not looked up in public DNS, so both always pass, as do this machine's
    own names; web_hosts adds names (a "*" turns the check off)."""
    if not host_header:
        return True                 # browsers always send Host; only old command-line tools leave it out
    extra = [x.strip().lower().rstrip(".") for x in extra or [] if x.strip()]
    if "*" in extra:
        return True
    h = host_name(host_header)
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    return h == "localhost" or h.endswith(".localhost") or h in own_names() or h in extra


def _redact(row: dict) -> dict:
    """Blocked torrents keep their names out of the page."""
    if row.get("decision") == "blocked":
        row = dict(row)
        row["name"] = ""
    return row


class Api:
    def __init__(self, engine: mg.Engine, bind: str):
        self.e = engine
        self.bind = bind
        self._tr_cache: tuple[float, dict] = (0.0, {})
        self._dl_cache: tuple[float, dict] = (0.0, {})

    # -- status ---------------------------------------------------------------

    def transmission_status(self) -> dict:
        now = time.monotonic()
        if now - self._tr_cache[0] < 10:
            return self._tr_cache[1]
        e = self.e
        url = e.cfg.transmission.get("url", "")
        if e.pusher is None:
            out = {"url": url, "ok": False, "version": None, "error": "dry run", "download_dir": None}
        else:
            try:
                with e.lock:
                    s = e.pusher.tr.session()
                out = {"url": url, "ok": True, "version": s.get("version"), "error": None,
                       "download_dir": s.get("download-dir")}
            except TransmissionError as ex:
                out = {"url": url, "ok": False, "version": None, "error": str(ex), "download_dir": None}
        # own: magnetifier's own Transmission, which run started; pinned: the version it should be
        out.update(own=bool(e.cfg.transmission.get("own")), pinned=VERSION)
        self._tr_cache = (now, out)
        return out

    def status(self) -> dict:
        e = self.e
        with e.lock:
            counts = dict(e.all_counts())
            active = e.pusher.active if e.pusher else 0
            pending_meta = sum(1 for w in e.pusher.watched.values() if w.phase == "pending") if e.pusher else 0
            store = e.store.stats()
            waiting = e.store.count("waiting")
            queued = e.store.count("queued")
            judging = e.store.count("judging")
            rules_total = len(e.rules)
            rules_enabled = sum(1 for r in e.rules if r.enabled)
            rules_error = e.rules_error
            post_pending = e.post.pending() if e.post else 0
            last_error = e.pusher.last_error if e.pusher else ""
            max_active = int(e.cfg.downloads.get("max_active") or 0)
        crawler = e.crawler.snapshot() if e.crawler else None
        return {
            "version": mg.__version__, "uptime": int(time.time() - e.started), "source": e.source,
            "config": str(e.cfg.path), "db": e.store.path, "web": self.bind, "dry": e.dry,
            "rules": {"total": rules_total, "enabled": rules_enabled, "error": rules_error},
            "counts": counts, "active": active, "max_active": max_active, "pending_metadata": pending_meta,
            "waiting": waiting, "queued": queued, "post_pending": post_pending, "last_error": last_error,
            "judging": judging, "hooks_pending": e.hooks.pending(),
            "rates": {"seen_per_min": round(e.rate_per_min(1)), "matched_per_min": round(e.rate_per_min(2), 1)},
            "store": store, "transmission": self.transmission_status(), "crawler": crawler,
            "blacklist": {"enabled": e.cfg.blacklist.get("enabled", True), "terms": len(e.cfg.blacklist.get("words", []))
                          + len(e.cfg.blacklist.get("substrings", [])) + len(e.cfg.blacklist.get("regex", []))},
        }

    # -- rules ----------------------------------------------------------------

    def rules(self) -> dict:
        e = self.e
        with e.lock:
            counts = e.store.rule_counts()
            rules = []
            for raw, rule in zip(e.cfg.raw_rules, e.cfg.rules):
                r = dict(raw)
                r.setdefault("enabled", True)
                r.setdefault("action", rule.action)
                r.setdefault("ask", False)
                r["_matched"] = counts.get(rule.name, 0)
                rules.append(r)
            return {"rules": rules, "defaults": dict(e.cfg.defaults), "error": e.rules_error,
                    "downloads": dict(e.cfg.downloads)}

    def put_rules(self, body: dict) -> dict:
        rules = body.get("rules")
        if not isinstance(rules, list):
            raise ValueError("body must be {\"rules\": [...]}")
        self.e.replace_rules(rules)
        return self.rules()

    def test_rule(self, body: dict) -> dict:
        raw = mg.clean_rule(body.get("rule") or {})
        rule = mg.compile_rules([raw], self.e.cfg.defaults)[0]
        scan = int(body.get("scan") or 20000)
        limit = int(body.get("limit") or 100)
        matches, count, scanned, tried, blocked = [], 0, 0, 0, 0
        with self.e.lock:
            rows = list(self.e.store.iter_recent(scan))
            bl = self.e.cfg.bl
        for stored in rows:
            scanned += 1
            t = stored.torrent
            if stored.decision == "blocked" or bl.check(t):
                blocked += 1
                continue
            m, _ = mg.evaluate(rule, t, bl)
            if not m:
                continue
            if stored.tried:
                tried += 1
            count += 1
            if len(matches) < limit:
                fc = m.files
                matches.append({"hash": t.infohash, "name": t.name, "size": t.total_size(),
                                "files": fc.nfiles if fc else None, "wanted": len(fc.wanted) if fc else None,
                                "wanted_bytes": fc.wanted_bytes if fc else None,
                                "decision": stored.decision, "rule": stored.rule, "tried": stored.tried})
        with self.e.lock:
            score = mg.score_rule(rule, self.e.store, bl)       # the labels given for a rule of this name
        score["missed"], score["wrongly_taken"] = score["missed"][:20], score["wrongly_taken"][:20]
        return {"scanned": scanned, "count": count, "tried": tried, "blocked": blocked, "matches": matches,
                "labels": score}

    # -- settings -------------------------------------------------------------

    def settings(self) -> dict:
        e = self.e
        with e.lock:
            out = {name: dict(e.cfg.section(name)) for name in SECTIONS}
        if out["transmission"].get("password"):
            out["transmission"]["password"] = MASK
        out["_crawler_running"] = bool(e.crawler and e.crawler.running)
        out["_tools"] = self._tools()
        return out

    @staticmethod
    def _tools() -> dict:
        from post import find_tool
        return {"7z": find_tool("7z", "7zz", "7za"), "unrar": find_tool("unrar")}

    def put_settings(self, body: dict) -> dict:
        section = str(body.get("section") or "")
        values = body.get("values")
        if section not in SECTIONS or not isinstance(values, dict):
            raise ValueError("body must be {\"section\": name, \"values\": {...}}")
        if section == "transmission" and values.get("password") == MASK:
            values = dict(values)
            values["password"] = self.e.cfg.transmission.get("password", "")
        self.e.update_settings(section, values)
        return self.settings()

    # -- history ----------------------------------------------------------------

    def history(self, body: dict, action: str) -> dict:
        if action == "preview":
            return self.e.apply_history(push=False)
        if action == "apply":
            if self.e.dry:
                raise RuntimeError("dry run: nothing is sent to Transmission")
            return self.e.apply_history(push=True)
        if action == "reset":
            if str(body.get("confirm") or "") != "reset":
                raise ValueError("send {\"confirm\": \"reset\"}")
            return self.e.reset_tried(apply=bool(body.get("apply")) and not self.e.dry)
        if action == "prune":
            days = int(body.get("days") or 0)
            if days <= 0:
                raise ValueError("days must be above 0")
            with self.e.lock:
                n = self.e.store.prune(days)
                self.e.store.maybe_commit(force=True)
            return {"pruned": n}
        raise KeyError("unknown history action")

    # -- torrents -------------------------------------------------------------

    def matches(self, query: dict) -> dict:
        limit = int(query.get("limit", 200))
        decision = query.get("decision")
        with self.e.lock:
            items = self.e.store.recent(limit, decisions=[decision] if decision else None,
                                        exclude=() if decision else ("none",))
        return {"items": [_redact(i) for i in items], "decisions": ALL_DECISIONS}

    def queue(self) -> dict:
        with self.e.lock:
            return {"items": self.e.store.recent(500, decisions=["queued"], exclude=()),
                    "waiting": self.e.store.waiting(100)}

    def torrent(self, infohash: str) -> dict:
        e = self.e
        with e.lock:
            stored = e.store.get(infohash)
            if stored is None:
                raise KeyError("unknown torrent")
            torrent = stored.torrent
            rule = e.cfg.rules_by_name.get(stored.rule or "") or mg.MANUAL_RULE
            fc = mg.check_files(rule, torrent.files, e.cfg.bl) if torrent.files_known else None
            wanted = set(fc.wanted) if fc else set()
            labels = [{k: x[k] for k in ("rule", "label", "note")} for x in e.store.labels(infohash)]
        blocked = stored.decision == "blocked"
        return {"hash": torrent.infohash, "name": "" if blocked else torrent.name, "size": torrent.total_size(),
                "decision": stored.decision, "rule": stored.rule, "seen_at": stored.seen_at, "tr_id": stored.tr_id,
                "pushed_at": stored.pushed_at, "done_at": stored.done_at, "tried": stored.tried, "note": stored.note,
                "post": stored.post, "has_metainfo": stored.info is not None, "labels": labels,
                "magnet": mg.make_magnet(torrent.infohash, "" if blocked else torrent.name),
                "files": [] if blocked else [{"path": p, "size": s, "wanted": i in wanted, "padding": is_padding(p)}
                                             for i, (p, s) in enumerate(torrent.files)]}

    def label(self, infohash: str, body: dict) -> dict:
        """Marks a torrent relevant or irrelevant to a rule (default: the rule that took it)."""
        e = self.e
        note = str(body.get("note") or "").strip() or None
        with e.lock:
            stored = e.store.get(infohash)
            if stored is None:
                raise KeyError("unknown torrent")
            rule = body.get("rule")
            rule = (stored.rule or "") if rule is None else str(rule)
            e.store.set_label(infohash, body.get("label"), rule, note)
            e.store.maybe_commit(force=True)
            labels = [{k: x[k] for k in ("rule", "label", "note")} for x in e.store.labels(infohash)]
        e.log.event("labelled", hash=infohash, rule=rule, label=body.get("label"), note=note)
        return {"labels": labels}

    def feed(self) -> dict:
        with self.e.lock:
            return {"items": list(reversed(self.e.feed))}

    def downloads(self) -> dict:
        now = time.monotonic()
        if now - self._dl_cache[0] < 2:
            return self._dl_cache[1]
        e = self.e
        with e.lock:
            rows = e.store.active(100)
            finished = e.store.finished(30)
            waiting = e.store.waiting(50)
        if e.pusher is None:
            out = {"ok": False, "error": "dry run", "items": [], "finished": finished, "waiting": waiting}
        else:
            items = []
            error = None
            by_hash = {}
            if rows:
                try:
                    with e.lock:    # by infohash: Transmission's numbers change when it restarts
                        ts = e.pusher.tr.get([r["infohash"] for r in rows], DOWNLOAD_FIELDS)
                    by_hash = {str(t.get("hashString") or "").lower(): t for t in ts}
                except TransmissionError as ex:
                    error = str(ex)
            for r in rows:
                t = by_hash.get(str(r["infohash"]).lower())
                item = {"hash": r["infohash"], "name": r["name"], "rule": r["rule"], "decision": r["decision"],
                        "tr_id": int(t["id"]) if t else r["tr_id"], "pushed_at": r["pushed_at"],
                        "gone": t is None and error is None,
                        "post_busy": bool(e.post and e.post.busy == r["infohash"])}
                if t:
                    item.update({k: t.get(k) for k in DOWNLOAD_FIELDS if k not in ("id", "hashString")})
                items.append(item)
            out = {"ok": error is None, "error": error, "items": items, "finished": finished, "waiting": waiting}
        self._dl_cache = (now, out)
        return out

    def try_torrent(self, body: dict) -> dict:
        text = str(body.get("text") or "").strip()
        if not text:
            raise ValueError("paste a magnet link, an infohash or a JSON line")
        push = body.get("push")
        if push not in (None, "", "rule", "all"):
            raise ValueError("push must be rule, all or empty")
        return self.e.try_torrent(text, push or None, fetch=bool(body.get("fetch")))


# -----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    api: Api = None  # type: ignore[assignment]
    server_version = "magnetifier/" + mg.__version__

    def log_message(self, fmt, *args):  # only errors, see below
        pass

    def _common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")                 # no framing: no clickjacking
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _refusal(self, method: str) -> str:
        """Why a request is refused, or "" (see the module's docstring)."""
        if not host_allowed(self.headers.get("Host"), self.api.e.cfg.magnetifier.get("web_hosts")):
            return ("unknown host name: add it to [magnetifier] web_hosts if it is yours "
                    "(IP addresses, localhost and this machine's own name always work)")
        if method != "POST":
            return ""
        if not self.headers.get("X-Magnetifier"):
            return "a POST needs the header X-Magnetifier: 1 (the page sends it; add it to scripts)"
        origin = self.headers.get("Origin")
        if origin is not None:
            o = origin.strip().lower()
            if o == "null" or urllib.parse.urlsplit(o).netloc != (self.headers.get("Host") or "").strip().lower():
                return "a POST from another site is refused"
        return ""

    def _drain(self) -> None:
        """Reads the body of a refused request (up to 1 MiB) before the reply:
        Windows resets a socket closed with unread data, and the client would
        get "connection reset" instead of the reason."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < n <= 1 << 20:
            self.rfile.read(n)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        data = self.rfile.read(n)
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("body is not JSON") from None
        return obj if isinstance(obj, dict) else {}

    def _route(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        parts = [p for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        api = self.api
        refusal = self._refusal(method)
        if refusal:
            self._drain()
            return self._json(403, {"error": refusal})
        try:
            if method == "GET" and not parts:
                return self._static("index.html")
            if not parts or parts[0] != "api":
                return self._json(404, {"error": "not found"})
            p = parts[1:]
            if method == "GET":
                if p == ["status"]:
                    return self._json(200, api.status())
                if p == ["rules"]:
                    return self._json(200, api.rules())
                if p == ["settings"]:
                    return self._json(200, api.settings())
                if p == ["matches"]:
                    return self._json(200, api.matches(query))
                if p == ["queue"]:
                    return self._json(200, api.queue())
                if p == ["feed"]:
                    return self._json(200, api.feed())
                if p == ["downloads"]:
                    return self._json(200, api.downloads())
                if p == ["history", "preview"]:
                    return self._json(200, api.history({}, "preview"))
                if len(p) == 2 and p[0] == "torrent":
                    return self._json(200, api.torrent(p[1].lower()))
            elif method == "POST":
                body = self._body()
                if p == ["rules"]:
                    return self._json(200, api.put_rules(body))
                if p == ["rules", "test"]:
                    return self._json(200, api.test_rule(body))
                if p == ["settings"]:
                    return self._json(200, api.put_settings(body))
                if len(p) == 2 and p[0] == "history":
                    return self._json(200, api.history(body, p[1]))
                if len(p) == 3 and p[0] == "queue" and p[2] == "approve":
                    return self._json(200, {"decision": api.e.push_stored(p[1].lower())})
                if len(p) == 3 and p[0] == "queue" and p[2] == "dismiss":
                    api.e.dismiss(p[1].lower())
                    return self._json(200, {"decision": "dismissed"})
                if len(p) == 3 and p[0] == "torrent" and p[2] == "download":
                    return self._json(200, {"decision": api.e.push_stored(p[1].lower(), body.get("rule") or None)})
                if len(p) == 3 and p[0] == "torrent" and p[2] == "label":
                    return self._json(200, api.label(p[1].lower(), body))
                if p == ["try"]:
                    return self._json(200, api.try_torrent(body))
            return self._json(404, {"error": "not found"})
        except KeyError as e:
            return self._json(404, {"error": str(e).strip("'")})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except RuntimeError as e:
            return self._json(409, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            print(f"[webui] {method} {self.path}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def _static(self, name: str) -> None:
        path = WEB_DIR / name
        if not path.is_file():
            return self._json(404, {"error": f"{name} missing"})
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


def start(engine: mg.Engine, bind: str) -> ThreadingHTTPServer:
    """Serves the page on bind ("host:port") in a daemon thread."""
    host, _, port = bind.rpartition(":")
    host = host or "0.0.0.0"
    handler = type("MagnetifierHandler", (Handler,), {"api": Api(engine, bind)})
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="webui", daemon=True).start()
    print(f"[magnetifier] page on http://{host}:{server.server_address[1]}/", file=sys.stderr, flush=True)
    return server
