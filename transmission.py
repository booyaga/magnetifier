"""Transmission's RPC, with urllib only."""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from typing import Iterable


class TransmissionError(Exception):
    pass


class Transmission:
    def __init__(self, url: str, user: str = "", password: str = "", timeout: float = 30.0):
        self.url = url
        self.timeout = timeout
        self.session_id: str | None = None
        self.auth = None
        if user:
            self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def call(self, method: str, arguments: dict | None = None) -> dict:
        body = json.dumps({"method": method, "arguments": arguments or {}}).encode()
        for attempt in range(2):
            req = urllib.request.Request(self.url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            if self.session_id:
                req.add_header("X-Transmission-Session-Id", self.session_id)
            if self.auth:
                req.add_header("Authorization", self.auth)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    payload = json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                e.close()       # its connection; left open, it is a ResourceWarning when collected
                if e.code == 409 and attempt == 0:
                    self.session_id = e.headers.get("X-Transmission-Session-Id")
                    continue
                raise TransmissionError(f"HTTP {e.code} {e.reason}") from None
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise TransmissionError(str(e)) from None
            if payload.get("result") != "success":
                raise TransmissionError(str(payload.get("result")))
            return payload.get("arguments", {})
        raise TransmissionError("session id handshake failed")

    def add(self, *, magnet: str | None = None, metainfo_b64: str | None = None, download_dir: str = "",
            labels: Iterable[str] = (), paused: bool = False) -> tuple[int, bool]:
        """Returns (id, duplicate)."""
        args: dict = {"paused": paused}
        if magnet:
            args["filename"] = magnet
        elif metainfo_b64:
            args["metainfo"] = metainfo_b64
        else:
            raise TransmissionError("nothing to add")
        if download_dir:
            args["download-dir"] = download_dir
        labels = list(labels)
        if labels:
            args["labels"] = labels
        res = self.call("torrent-add", args)
        if "torrent-added" in res:
            return int(res["torrent-added"]["id"]), False
        if "torrent-duplicate" in res:
            return int(res["torrent-duplicate"]["id"]), True
        raise TransmissionError("unexpected torrent-add reply")

    def get(self, ids: list[int | str] | None, fields: list[str]) -> list[dict]:
        """ids may be Transmission's per-session numbers or infohashes (hex); None means every torrent."""
        args: dict = {"fields": fields}
        if ids is not None:
            args["ids"] = ids
        return self.call("torrent-get", args).get("torrents", [])

    def set(self, ids: list[int], **kw) -> None:
        self.call("torrent-set", {"ids": ids, **kw})

    def start(self, ids: list[int]) -> None:
        self.call("torrent-start", {"ids": ids})

    def stop(self, ids: list[int]) -> None:
        self.call("torrent-stop", {"ids": ids})

    def remove(self, ids: list[int], delete_data: bool = False) -> None:
        self.call("torrent-remove", {"ids": ids, "delete-local-data": bool(delete_data)})

    def session(self) -> dict:
        return self.call("session-get")
