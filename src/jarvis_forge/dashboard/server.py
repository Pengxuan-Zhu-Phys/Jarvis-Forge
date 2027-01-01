"""Authenticated, loopback-only interface to a local playlist library."""

from __future__ import annotations

from collections import defaultdict
from http import HTTPStatus
from http.client import HTTPConnection
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
from importlib.resources import files
import json
import mimetypes
import os
from pathlib import Path
import platform
import secrets
import signal
import subprocess
import sys
from threading import Lock
import time
from urllib.parse import parse_qs, unquote, urlsplit

from .. import test_report_api, test_discovery, test_reports
from .. import playlist_collections as collections, playlist_jobs as jobs, playlist_library as library
from ..builds import file_lock
from ..storage import ForgeError, ForgeHome, identifier, read_json, write_json
from . import demo_reports, records


def static_assets():
    root = files(__package__).joinpath("static")
    manifest = json.loads(root.joinpath("asset-manifest.json").read_bytes())
    routes = {}
    for row in manifest["files"]:
        name = row["path"]
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if name.endswith(".webp"):
            kind = "image/webp"
        routes["/" + name] = (root.joinpath(name), kind)
    routes["/"] = routes["/index.html"]
    schemas = files("jarvis_forge").joinpath("schemas")
    for name in manifest["contract"]["schemas"]:
        routes["/contracts/v1/" + name] = (schemas.joinpath(name), "application/json")
    return routes


STATIC = None

COOKIE = "jforge_dashboard"


class Dashboard:
    def __init__(self, home, directory, token):
        self.home = home
        self.directory = directory
        self.token = token
        self.lock = Lock()
        self.inventory = None
        self.expires = 0

    def selected(self):
        return library.load(self.directory)

    def invalidate(self):
        self.expires = 0

    def artifact_token(self, job, index):
        # Sandboxed HTML has an opaque origin and cannot send the session cookie
        # for its resources. A capability is restricted to one job step's output.
        return hmac.digest(self.token.encode(), f"artifact:{job}:{index}".encode(), "sha256").hex()

    def artifacts(self, selected, job):
        rows = jobs.artifacts(self.home, selected, job)
        for row in rows:
            parts = row["url"].split("/")
            parts.insert(6, self.artifact_token(job, parts[5]))
            row["url"] = "/".join(parts)
        return rows

    def catalog(self, selected):
        if self.expires <= time.monotonic():
            self.inventory = library.inventory(self.home, selected, discover=False)
            self.expires = time.monotonic() + 3
        inventory = self.inventory
        playlists, errors = collections.catalog(self.home, selected, inventory=inventory)
        recent = jobs.list_jobs(self.home, selected, 100)
        values = defaultdict(dict)
        for job in reversed(recent):
            for row in job["cases"]:
                values[row["id"]] = {"status": row["status"], "seconds": row.get("seconds"),
                                     "job": job["id"]}
        return {"library": {key: selected[key] for key in ("id", "title")},
                "host": {"system": platform.system(), "machine": platform.machine()},
                "shelves": selected["shelves"], "projects": inventory["projects"],
                "cases": [{**row, "last": values.get(row["id"])} for row in inventory["cases"]],
                "playlists": playlists, "jobs": recent,
                "messages": inventory["errors"] + errors + inventory["warnings"]}

    def report_token(self, job, instance):
        return hmac.digest(self.token.encode(), f"report:{job}:{instance}".encode(), "sha256").hex()

    def dispatch(self, method, path, query, body):
        if path == "/api/service" and method == "GET":
            return {"pid": os.getpid()}
        with self.lock:
            selected = self.selected()
            parts = path.split("/")
            report_data = records.dispatch(self, selected, method, path, query, body)
            if report_data is None:
                report_data = test_report_api.dispatch(self.home, selected, method, path, query, body)
            if report_data is not None:
                if isinstance(report_data.get("report"), dict) and report_data["report"].get("html_href"):
                    base = report_data["report"]["html_href"].removesuffix("report.html")
                    target = base.split("/")
                    token = self.report_token(target[3], target[5])
                    report_data["report"]["html_href"] = base + "report-view/" + token + "/report.html"
                    if report_data["report"].get("reused_from"):
                        report_data["report"]["original_html_href"] = base + "report-view/" + token + "/original/report.html"
                return report_data
            if method == "GET":
                if path == "/api/catalog":
                    return records.editor_catalog(self.catalog(selected), self.home, selected)
                if path == "/api/jobs":
                    return {"jobs": jobs.list_jobs(self.home, selected, 100)}
                if parts[:3] == ["", "api", "jobs"] and len(parts) in (4, 5):
                    if len(parts) == 4:
                        return {"job": jobs.get(self.home, selected, parts[3])}
                    if parts[4] == "log":
                        case = query.get("case", [""])[0]
                        return {"text": jobs.tail(self.home, selected, parts[3], case)}
                    if parts[4] == "artifacts":
                        return {"artifacts": self.artifacts(selected, parts[3])}
            elif method == "POST" and path == "/api/sync":
                if not selected.get("standalone"):
                    library.sync(self.home, selected)
                self.invalidate()
                return records.editor_catalog(self.catalog(selected), self.home, selected)
            elif method == "POST" and path == "/api/jobs":
                library._fields(body, "Job", (), ("playlist", "cases", "jobs", "env", "fresh"))
                name = library._text(body["playlist"], "Playlist ID") if "playlist" in body else None
                cases = library._strings(body.get("cases", []), "Case IDs")
                job = jobs.submit(self.home, selected, name=name, cases=cases, jobs=body.get("jobs", 1),
                                  environment=body.get("env"), fresh=body.get("fresh", False))
                return {"job": job}
            elif method == "POST" and parts[:3] == ["", "api", "jobs"] and len(parts) == 5 and parts[4] == "cancel":
                library._fields(body, "Cancel", (), ("only_if_queued",))
                if "only_if_queued" in body and type(body["only_if_queued"]) is not bool:
                    raise ForgeError("only_if_queued must be a boolean.")
                return {"job": jobs.cancel(self.home, selected, parts[3],
                                          only_if_queued=body.get("only_if_queued", False))}
            elif method == "PUT" and path.startswith("/api/playlists/") and "/" in path.removeprefix("/api/playlists/"):
                from ..verification import playlists
                name = path.removeprefix("/api/playlists/")
                found = playlists.select(self.home, selected, name)
                if not found:
                    raise ForgeError("Unknown verification playlist.", code=404)
                library._fields(body, "Playlist edit", ("op", "entries", "digest"))
                entries = body["entries"]
                if not isinstance(entries, list) or len(entries) != 1:
                    raise ForgeError("Select one complete record at a time.")
                library._fields(entries[0], "Record", ("case",))
                card = library._text(entries[0]["case"], "Record").removeprefix(name + "/")
                playlists.edit(found[2], body["op"], card,
                               expected=library._text(body["digest"], "Playlist digest"))
                self.invalidate()
                return {"playlist": playlists.inventory(*found[:2])[0]}
            elif selected.get("standalone") and path.startswith("/api/playlists"):
                raise ForgeError("Edit Forge playlists through the record API.", code=409)
            elif path == "/api/playlists" and method == "POST":
                library._fields(body, "Playlist", ("id", "title", "entries"), ("goal", "shelf", "environment"))
                self._idle(selected)
                name = library._text(body.pop("id"), "Playlist ID")
                return {"playlist": collections.create(self.home, selected, name, **body)}
            elif parts[:3] == ["", "api", "playlists"] and len(parts) == 4 and method == "PUT":
                library._fields(body, "Playlist edit", ("op", "entries", "digest"), ("reason",))
                self._idle(selected)
                if not isinstance(body["entries"], list):
                    raise ForgeError("Playlist entries must be a list.")
                expected = library._text(body["digest"], "Playlist digest")
                return {"playlist": collections.edit(self.home, selected, parts[3], body["op"], body["entries"],
                                                     reason=body.get("reason"), expected=expected)}
        raise ForgeError("Unknown dashboard endpoint.", code=404)

    def _idle(self, selected):
        if any(job["status"] in jobs.ACTIVE for job in jobs.list_jobs(self.home, selected)):
            raise ForgeError("Wait until scheduled jobs finish before editing playlists.", code=409)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Initial URLs contain a session token.
        return

    def _headers(self, status, *, content_type=None, length=0, extra=(), artifact=False, report=False):
        self.send_response(status)
        for name, value in (("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                            ("X-Content-Type-Options", "nosniff"),
                            ("Content-Security-Policy",
                             "sandbox allow-scripts; default-src 'none'; img-src 'self' data:; "
                             "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "base-uri 'none'; form-action 'none'" if artifact else
                             "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
                             "frame-ancestors 'self'; base-uri 'none'; form-action 'none'" if report else
                             "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
                            ("Content-Length", str(length)), *extra):
            self.send_header(name, value)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.end_headers()

    def _write(self, status, payload, kind="application/json"):
        if kind == "application/json" and not isinstance(payload, bytes):
            payload = json.dumps(payload, allow_nan=False).encode("utf-8")
        self._headers(status, content_type=kind, length=len(payload))
        self.wfile.write(payload)

    def _error(self, exc):
        self._write(exc.code if 400 <= exc.code < 600 else 400,
                    {"ok": False, "api_version": 2 if self.path.startswith("/api/v2/") else 1, "error": {"type": type(exc).__name__, "message": str(exc), "hint": exc.hint}})

    def _cookie(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        name = f"{COOKIE}_{self.server.server_port}"
        return cookie[name].value if name in cookie else ""

    def _authorized(self, value):
        return hmac.compare_digest(value.encode("utf-8"), self.server.dashboard.token.encode("ascii"))

    def _body(self):
        if self.headers.get_content_type() != "application/json":
            raise ForgeError("Expected application/json.", code=415)
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if size < 0 or size > 1_048_576:
            raise ForgeError("JSON request must be at most 1 MB.", code=413)
        try:
            body = json.loads(self.rfile.read(size))
        except (UnicodeError, ValueError, OSError) as exc:
            raise ForgeError("Invalid JSON.") from exc
        if not isinstance(body, dict):
            raise ForgeError("Request body must be a JSON object.")
        return body

    def _request(self, method):
        try:
            host = self.headers.get("Host", "")
            if host not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
                raise ForgeError("Invalid Host.", code=403)
            try:
                url = urlsplit(self.path)
            except ValueError as exc:
                raise ForgeError("Invalid dashboard URL.") from exc
            query = parse_qs(url.query)
            parts = unquote(url.path).split("/")
            artifact_request = (method == "GET" and parts[:3] == ["", "api", "jobs"]
                                and len(parts) >= 8 and parts[4] == "artifacts")
            report_request = (method == "GET" and parts[:3] == ["", "api", "jobs"] and len(parts) >= 9
                              and parts[4] == "test-cases" and parts[6] == "report-view")
            report_authorized = (report_request and hmac.compare_digest(
                parts[7], self.server.dashboard.report_token(parts[3], parts[5])))
            artifact_authorized = (artifact_request and hmac.compare_digest(
                parts[6], self.server.dashboard.artifact_token(parts[3], parts[5])))
            if method == "GET" and url.path == "/" and self._authorized(query.get("token", [""])[0]):
                self._headers(303, extra=(("Location", "/"), ("Set-Cookie",
                              f"{COOKIE}_{self.server.server_port}={self.server.dashboard.token}; Path=/; HttpOnly; SameSite=Strict")))
                return
            if not artifact_authorized and not report_authorized and not any(self._authorized(value) for value in (self._cookie(), self.headers.get("X-Jforge-Token", ""))):
                if url.path == "/":
                    content = (b"<!doctype html><html lang='en'><title>Forge Playlists</title>"
                               b"<h1>Open the dashboard link from jforge dashboard start.</h1></html>")
                    self._write(401, content, "text/html")
                    return
                raise ForgeError("Dashboard session required.", code=401)
            if method != "GET" and self.headers.get("Origin") not in {None, f"http://{host}"}:
                raise ForgeError("Invalid Origin.", code=403)
            archive_pdf = url.path == "/api/v2/archives/report.pdf"
            if method == "POST" and (archive_pdf or (len(parts) == 6 and parts[:4] == ["", "api", "v2", "jobs"]
                    and parts[5] == "report.pdf" and parts[4].endswith("-play"))):
                # Rendering must not hold the catalog lock or block queue progress.
                dashboard = self.server.dashboard
                pdf = records.export_pdf(dashboard.home, dashboard.selected(), None if archive_pdf else parts[4], self._body())
                with pdf.open("rb") as stream:
                    self._headers(200, content_type="application/pdf", length=os.fstat(stream.fileno()).st_size,
                                  extra=(("Content-Disposition", 'attachment; filename="verification.pdf"'),))
                    import shutil
                    shutil.copyfileobj(stream, self.wfile)
                return
            global STATIC
            if STATIC is None: STATIC = static_assets()
            if method == "GET" and url.path.startswith("/fixtures/") and url.path.endswith(".html"):
                # Only authenticated, known demo pages may be embedded by the report reader.
                data = demo_reports.report(url.path)
                if data is None and url.path in STATIC:
                    data = STATIC[url.path][0].read_bytes()
                if data is None:
                    raise ForgeError("Demo report not found.", code=404)
                self._headers(200, content_type="text/html; charset=utf-8", length=len(data), report=True)
                self.wfile.write(data)
                return
            if method == "GET" and url.path in STATIC:
                asset, kind = STATIC[url.path]
                self._write(200, asset.read_bytes(), kind)
                return
            if method == "GET" and parts[:3] == ["", "api", "jobs"] and len(parts) == 7 and parts[4] == "test-cases" and parts[6] == "report.html":
                if not parts[3].endswith("-play"):
                    test_report_api.find(self.server.dashboard.home, self.server.dashboard.selected(), parts[3], parts[5])
                target = "/".join(parts[:6])+"/report-view/"+self.server.dashboard.report_token(parts[3], parts[5])+"/report.html"
                self._headers(303, extra=(("Location", target),))
                return
            if report_request:
                if not report_authorized: raise ForgeError("Invalid report capability.", code=403)
                dashboard = self.server.dashboard
                if parts[3].endswith("-play"):
                    selected = dashboard.selected()
                    job = jobs.get(dashboard.home, selected, parts[3])
                    report, root = records.details(jobs._directory(dashboard.home, selected, parts[3]), job, parts[5])
                    if parts[8:] == ["report.html"]:
                        data = records.html(report)
                        self._headers(200, content_type="text/html; charset=utf-8", length=len(data), report=True)
                    elif len(parts) == 10 and parts[8] == "attachments":
                        path = records.attachment(report, root, parts[9])
                        data = path.read_bytes()
                        self._headers(200, content_type="application/octet-stream", length=len(data),
                                      extra=(("Content-Disposition", "attachment"),), artifact=True)
                    else:
                        raise ForgeError("Unknown report asset.", code=404)
                    self.wfile.write(data)
                    return
                row, directory = test_report_api.find(dashboard.home, dashboard.selected(), parts[3], parts[5])
                relative = "/".join(parts[8:])
                if relative.startswith("original/"):
                    origin = row.get("reused_from")
                    if not origin: raise ForgeError("No reused evidence reference.", code=404)
                    root = test_reports.directory(dashboard.home, identifier(origin["run_id"]), identifier(origin["step_id"]))
                    try: row, directory = test_reports.get_case(root, origin["instance_id"])
                    except ForgeError as exc: raise ForgeError("Original report evidence is unavailable.", code=410) from exc
                    relative = relative.removeprefix("original/")
                if relative == "report.html":
                    path = directory / "report.html"
                    if not path.is_file(): raise ForgeError("Report evidence is unavailable.", code=410)
                    if read_json(directory / "report.json").get("status") == "failed":
                        raise ForgeError("Report generation failed; rebuild from its raw facts.", code=503)
                    data = path.read_bytes()
                    self._headers(200, content_type="text/html; charset=utf-8", length=len(data), report=True)
                else:
                    registered = {"artifacts/"+item["id"]+"/"+name for item in row.get("artifacts", []) for name in item.get("files", [])}
                    path = directory / relative
                    if relative not in registered or not path.resolve().is_relative_to(directory.resolve()) or not path.is_file():
                        raise ForgeError("Evidence is outside this test or unavailable.", code=404)
                    data = path.read_bytes()
                    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    self._headers(200, content_type=kind, length=len(data), artifact=True)
                self.wfile.write(data)
                return
            if method == "GET" and parts[:3] == ["", "api", "jobs"] and len(parts) == 7 and parts[4] == "steps" and parts[6] == "report.html":
                dashboard = self.server.dashboard
                job, entries = test_report_api.roots(dashboard.home, dashboard.selected(), parts[3])
                if not parts[5].isdecimal() or int(parts[5]) >= len(entries): raise ForgeError("Unknown execution step.", code=404)
                root = entries[int(parts[5])][1]
                if root is None or not (root / "step-report.html").is_file(): raise ForgeError("Step report unavailable.", code=404)
                data = (root / "step-report.html").read_bytes()
                self._headers(200, content_type="text/html; charset=utf-8", length=len(data), report=True)
                self.wfile.write(data)
                return
            if artifact_request:
                if not artifact_authorized:
                    raise ForgeError("Invalid artifact capability.", code=403)
                dashboard = self.server.dashboard
                artifact = jobs.artifact_path(dashboard.home, dashboard.selected(), parts[3], parts[5], "/".join(parts[7:]))
                kind = mimetypes.guess_type(artifact.name)[0] or "application/octet-stream"
                with artifact.open("rb") as stream:
                    self._headers(200, content_type=kind, length=os.fstat(stream.fileno()).st_size, artifact=True)
                    import shutil
                    shutil.copyfileobj(stream, self.wfile)
                return
            data = self.server.dashboard.dispatch(method, unquote(url.path), query,
                                                  self._body() if method in {"POST", "PUT"} else {})
            self._write(200, {"ok": True, **data})
        except ForgeError as exc:
            self._error(exc)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, TypeError, OSError) as exc:
            self._error(ForgeError(str(exc), code=400))

    def do_GET(self):
        self._request("GET")

    def do_POST(self):
        self._request("POST")

    def do_PUT(self):
        self._request("PUT")


def _root(home):
    return home.root / "dashboard"


def make_server(home, directory, port, token):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.dashboard = Dashboard(home, directory, token)
    return server


def serve(home, directory, port, *, announce=False):
    root = _root(home)
    state_file = root / "service.json"
    with file_lock(root / "server.lock", message="A dashboard service is already running."):
        token = secrets.token_hex(32)
        try:
            server = make_server(home, directory, port, token)
        except OSError as exc:
            raise ForgeError(f"Cannot listen on loopback port {port}: {exc}") from exc
        with server:
            record = {"pid": os.getpid(), "port": server.server_port, "token": token, "library_path": str(directory)}
            write_json(state_file, record)
            signal.signal(signal.SIGTERM, _interrupt)
            try:
                if announce:
                    print(_public(record)["url"], flush=True)
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                state_file.unlink(missing_ok=True)


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def _live(home):
    path = _root(home) / "service.json"
    if not path.is_file():
        return None
    record = read_json(path)
    http = HTTPConnection("127.0.0.1", record["port"], timeout=0.75)
    try:
        http.request("GET", "/api/service", headers={"X-Jforge-Token": record["token"]})
        response = http.getresponse()
        if response.status == HTTPStatus.OK and json.loads(response.read()).get("pid") == record["pid"]:
            return record
    except (OSError, ValueError):
        pass
    finally:
        http.close()
    return None


def _public(record):
    return {"pid": record["pid"], "port": record["port"], "library_path": record["library_path"],
            "url": f"http://127.0.0.1:{record['port']}/?token={record['token']}"}


def status(home):
    record = _live(home)
    if not record:
        raise ForgeError("Dashboard is stopped.", code=1, hint="jforge dashboard start")
    return _public(record)


def start(home, directory, port, *, foreground=False):
    home.require_initialized()
    root = _root(home)
    with file_lock(root / "start.lock", blocking=True):
        record = _live(home)
        if record:
            if record["library_path"] != str(directory):
                raise ForgeError("Dashboard is already serving a different library.", hint="jforge dashboard stop")
            return _public(record)
        if not foreground:
            with (root / "server.log").open("wb") as log:
                child = subprocess.Popen([sys.executable, "-m", "jarvis_forge.dashboard.server",
                                          str(home.root), str(directory), str(port)],
                                         stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
            for _ in range(60):
                record = _live(home)
                if record and record["pid"] == child.pid:
                    return _public(record)
                if child.poll() is not None:
                    break
                time.sleep(0.08)
            if child.poll() is None:
                child.terminate()
                child.wait()
            detail = (root / "server.log").read_text(errors="replace").strip()
            raise ForgeError(detail or "Dashboard did not start.")
    serve(home, directory, port, announce=True)
    return None


def stop(home):
    record = _live(home)
    if not record:
        return {"stopped": True}
    try:
        os.kill(record["pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass
    for _ in range(60):
        if _live(home) is None:
            return {"stopped": True}
        time.sleep(0.05)
    raise ForgeError("Dashboard is still stopping.", code=1)


if __name__ == "__main__":
    try:
        serve(ForgeHome(Path(sys.argv[1])), Path(sys.argv[2]), int(sys.argv[3]))
    except ForgeError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(exc.code)
