"""The editor's local HTTP server: serves page.html and a small JSON API over the cache, the scorer and the file.
Binds 127.0.0.1 only. Downloads run in one background thread; the page polls /api/progress."""
import json
import threading
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bot import progpoints as pp
from bot import fflogs_api, progscore
from bot.fflogs_api import FFLogsError

from . import analysis, files, logs

PAGE = Path(__file__).with_name("page.html")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class App:
    def __init__(self, short, points_path, cache, client, budget, downloader=logs.download_pull,
                 finder=logs.find_pulls, now=lambda: datetime.now(timezone.utc)):
        self.short, self.points_path, self.cache = short, Path(points_path), cache
        self.client, self.budget, self.downloader, self.finder, self.now = client, budget, downloader, finder, now
        self.pulls = {p["key"]: p for p in cache.all()}
        self.metas = {}
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.job = {"running": False, "done": 0, "total": 0, "current": None, "error": None}

    # ------------------------------------------------------------ helpers
    def raw(self):
        return files.load_raw(self.points_path) if self.points_path.is_file() else {"points": []}

    def ordered(self):
        """The pulls the editor counts: all cached ones but those FFLogs has no phase data for."""
        return analysis.order([p for p in self.pulls.values() if not analysis.phases_missing(p)])

    def _doc(self, edited):
        """Validated, normalized doc for the edited points (idx = list order)."""
        return pp.load_points(files.build(self.raw(), edited))

    def _groups(self, doc, pulls, by):
        scores = analysis.score(doc, self.raw(), pulls) if doc else {}
        return scores, analysis.groups(pulls, scores, None if by in (None, "") else int(by))

    # ------------------------------------------------------------ endpoints
    def state(self, q, body):
        raw = self.raw()
        try:
            doc = pp.load_points(raw)
        except pp.ProgPointError:
            doc = {**raw, "points": raw.get("points") or []}
        summary = [{k: p.get(k) for k in ("key", "kill", "lastPhase", "fightPercentage", "duration", "url", "label",
                                          "encounterID")} | {"phases": p.get("phases") or [],
                                                             "ignored": analysis.phases_missing(p)}
                   for p in analysis.order(list(self.pulls.values()))]
        seen = {}
        for p in self.pulls.values():
            for sr in p.get("hp") or []:
                if not sr.get("add"):
                    seen[sr["name"]] = seen.get(sr["name"], 0) + 1
        return {"short": self.short, "doc": doc, "display_name": raw.get("display_name") or "",
                "encounters": [e for e, _ in logs.targets_of(raw)], "pulls": summary,
                "enemies": sorted(seen, key=lambda n: (-seen[n], n)),
                "vague_casters": sorted(analysis.vague_casters(self.pulls.values())),
                "budget": self.budget.as_dict(), "job": dict(self.job)}

    def evaluate(self, q, body):
        try:
            doc = self._doc(body.get("doc") or {})
        except (pp.ProgPointError, ValueError, TypeError, KeyError) as e:
            return {"error": str(e)}
        pulls = self.ordered()
        scores, grps = self._groups(doc, pulls, body.get("by"))
        enemy = body.get("enemy")
        hp = {}
        if enemy is not None:
            for p in pulls:
                hp[p["key"]] = {i: analysis.hp_at(p, enemy or None, t) for i, t in scores[p["key"]].items()}
        unsolved = analysis.unsolved(doc, self.raw(), pulls, scores)
        return {"scores": scores, "groups": grps, "summary": analysis.point_summary(doc, pulls, scores, grps, unsolved),
                "hp": hp, "order": [p["key"] for p in pulls], "unsolved": unsolved}

    def casts(self, q, body):
        pulls = self.ordered()
        doc = None
        if body.get("doc"):
            try:
                doc = self._doc(body["doc"])
            except (pp.ProgPointError, ValueError, TypeError, KeyError):
                doc = None
        by = body.get("by") if doc else None
        _, grps = self._groups(doc, pulls, by)
        table = analysis.aura_table if body.get("kind") == "auras" else analysis.cast_table
        return {"rows": table(pulls, grps, body.get("text") or "", merge=bool(body.get("merge"))), "groups": grps,
                "no_party": sum(1 for p in pulls if "party_auras" not in p)}     # cached before party debuffs existed

    def locate(self, q, body):
        """When one condition (e.g. the one waiting in the page's builder) fires in each pull: {key: t}."""
        try:
            cond = pp.normalize_condition(body.get("cond") or {})
        except (pp.ProgPointError, ValueError, TypeError, KeyError) as e:
            raise ApiError(400, str(e))
        times = {}
        for p in self.ordered():
            t = pp.condition_time(cond, p)
            if t is not None:
                times[p["key"]] = t
        return {"times": times}

    def pull(self, q, body):
        key = (q.get("key") or [""])[0]
        if key not in self.pulls:
            raise ApiError(404, f"No cached pull {key}.")
        return self.pulls[key]

    def find(self, q, body):
        fields = logs.FindSpec.__dataclass_fields__
        spec = logs.FindSpec(**{k: v for k, v in (body.get("spec") or {}).items() if k in fields and v not in ("", None)})
        try:
            return {"found": self.finder(self.client, self.raw(), spec, set(self.pulls)), "budget": self.budget.as_dict()}
        except (logs.BudgetExceeded, FFLogsError) as e:
            raise ApiError(429 if isinstance(e, logs.BudgetExceeded) else 502, str(e))

    def download(self, q, body):
        with self.lock:
            if self.job["running"]:
                raise ApiError(409, "A download is already running.")
            self.job = {"running": True, "done": 0, "total": 0, "current": None, "error": None, "skipped": []}
        try:
            targets = self._targets(body)
        except Exception as e:
            with self.lock:
                self.job.update(running=False, error=str(e))
            raise ApiError(400, str(e))
        with self.lock:
            self.job["total"] = len(targets)
        self.cancel.clear()
        threading.Thread(target=self._run, args=(targets,), daemon=True).start()
        return dict(self.job)

    def _targets(self, body):
        if body.get("url"):
            code, fight = logs.parse_report_url(body["url"])
            if fight is None:
                meta = self.metas.get(code) or fflogs_api.fetch_meta(self.client, code)
                self.metas[code] = meta
                fights = logs.pulls_in_report(meta, self.raw())
            else:
                fights = [fight]
            keys = [logs.pull_key(code, f) for f in fights]
        else:
            keys = list(body.get("keys") or [])
        keys = list(dict.fromkeys(keys))
        return keys if body.get("refresh") else [k for k in keys if k not in self.pulls]   # refresh: download again

    def _run(self, targets):
        try:
            for key in targets:
                if self.cancel.is_set():
                    raise ApiError(499, "Cancelled.")
                with self.lock:
                    self.job["current"] = key
                code, fight = key.rsplit("#", 1)
                try:
                    p = self.downloader(self.client, code, int(fight), self.metas)
                except FFLogsError as e:            # archived (subscribers only): skip that pull, go on
                    if not progscore.is_unreadable_report(e):
                        raise
                    p = None
                    with self.lock:
                        self.job["skipped"].append(key)
                if p:
                    self.cache.put(p)
                    self.pulls[p["key"]] = p
                with self.lock:
                    self.job["done"] += 1
        except Exception as e:                       # budget, FFLogs, cancel: stop and say why
            if not isinstance(e, (ApiError, logs.BudgetExceeded, FFLogsError)):
                traceback.print_exc()
            with self.lock:
                self.job["error"] = str(e)
        finally:
            with self.lock:
                self.job.update(running=False, current=None)

    def progress(self, q, body):
        with self.lock:
            return {**self.job, "budget": self.budget.as_dict()}

    def cancel_job(self, q, body):
        self.cancel.set()
        return {"ok": True}

    def drop(self, q, body):
        for key in body.get("keys") or []:
            self.cache.drop(key)
            self.pulls.pop(key, None)
        return {"ok": True}

    def save(self, q, body):
        try:
            doc = files.save_points(self.points_path, body.get("doc") or {}, self.cache.backup_dir, self.now())
        except (pp.ProgPointError, ValueError, TypeError, KeyError) as e:
            raise ApiError(400, str(e))
        return {"ok": True, "path": str(self.points_path), "points": len(doc["points"])}


ROUTES = {"state": ("GET", App.state), "evaluate": ("POST", App.evaluate), "casts": ("POST", App.casts), "locate": ("POST", App.locate),
          "pull": ("GET", App.pull), "find": ("POST", App.find), "download": ("POST", App.download),
          "progress": ("GET", App.progress), "cancel": ("POST", App.cancel_job), "drop": ("POST", App.drop),
          "save": ("POST", App.save)}


def make_server(app, port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload, ctype="application/json"):
            data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method):
            # Only this page may talk to us: the Host must be our own address (no DNS rebinding), and POSTs must be
            # JSON, which a page on another site cannot send without a CORS preflight that we never answer.
            port = self.server.server_address[1]
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self._send(403, {"error": "Requests must come from this editor's own page."})
            if method == "POST" and (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                return self._send(415, {"error": "POST bodies must be application/json."})
            url = urlparse(self.path)
            if method == "GET" and url.path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html")
            name = url.path.removeprefix("/api/")
            route = ROUTES.get(name) if url.path.startswith("/api/") else None
            if route is None or route[0] != method:
                return self._send(404, {"error": f"No such endpoint: {method} {url.path}"})
            try:
                body = {}
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}")
                self._send(200, route[1](app, parse_qs(url.query), body))
            except ApiError as e:
                self._send(e.status, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
