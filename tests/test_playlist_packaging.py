"""Exercise the offline package boundary and authenticated Demo report reader."""

from base64 import b64encode
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from threading import Thread
import zipfile

from jarvis_forge.dashboard.server import make_server
from jarvis_forge.storage import ForgeHome


def test_demo_report_routes(tmp_path):
    server = make_server(ForgeHome(tmp_path / "home"), tmp_path, 0, "demo-test")
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def get(path, status=200, *, authenticated=True):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            headers = {"X-Jforge-Token": "demo-test"} if authenticated else {}
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read()
            assert response.status == status, (path, response.status, body[:100])
            if path.endswith(".html") and status == 200:
                assert response.headers.get_content_type() == "text/html"
                policy = response.headers["Content-Security-Policy"]
                assert "frame-ancestors 'self'" in policy and "sandbox;" in policy
            return body
        finally:
            connection.close()

    try:
        cases = json.loads(get("/fixtures/v1/test-cases.json"))["items"]
        assert cases
        for case in cases:
            assert case["case_id"].encode() in get(case["report_href"])
        plot = get("/fixtures/v1/example-plot.svg")
        assert b"<svg" in plot
        for report in ("/fixtures/v1/fixture-03-1.html", "/fixtures/v2/states-15-attempt-1.html",
                       "/fixtures/v2/states-16-attempt-1.html"):
            assert b"data:image/svg+xml;base64," + b64encode(plot) in get(report)
        assert b"Provisional report" in get("/fixtures/v1/provisional.html")
        assert b"Test not executed" in get("/fixtures/v1/not-run.html")
        assert b"queued" in get("/fixtures/v2/large-635-attempt-1.html")
        assert b"supplies failed" in get("/fixtures/v2/states-14-attempt-1.html")
        assert b"supplies passed" in get("/fixtures/v2/states-14-attempt-2.html")
        assert b"geometry::mesh_convergence" in get("/fixtures/v2/states-15-attempt-1.html")
        assert b"fixture/repository" in get("/fixtures/v2/states-16-attempt-1.html")
        assert json.loads(get("/contracts/v1/test-report.openapi.json"))["openapi"] == "3.1.0"
        get("/fixtures/v2/states-1-attempt-1.html", 401, authenticated=False)
        for name in ("large-636-attempt-1", "states-12-attempt-1", "states-13-attempt-1",
                     "states-14-attempt-3", "../../index", "%2e%2e%2findex"):
            get(f"/fixtures/v2/{name}.html", 404)
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_sdist_and_wheel_resources(tmp_path):
    # Build from a disposable input tree, without relying on git or release scripts.
    source = Path(__file__).resolve().parents[1]
    root = tmp_path / "package"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info", ".DS_Store", ".env*")
    for folder in ("src", "tests", "tools", "examples", "recipes", "builds", "envs"):
        shutil.copytree(source / folder, root / folder, ignore=ignore)
    for name in ("pyproject.toml", "MANIFEST.in", "LICENSE", "README.md", "CHANGELOG.md", "jfrecipes"):
        shutil.copyfile(source / name, root / name)
    dashboard = "jarvis_forge/dashboard/"
    static = dashboard + "static/"
    probes = {"jfrel", ".pypirc", ".env", "tests/metadata/.env.local.yaml",
              "envs/local.env", "builds/build.log", "builds/work/settings.yaml", "recipes/cache.json",
              "src/" + static + "scratch.js", "src/" + static + "tmp/scratch.json",
              "src/" + static + "fixtures/v2/large-9-attempt-1.html",
              "src/" + static + "contracts/v1/fixtures/cases.json",
              "src/jarvis_forge/bench_projects/cbs-test-atlas/1/data/tmp.log"}
    for name in probes:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("local-only")
    built = subprocess.run([sys.executable, "-m", "build", "--no-isolation"], cwd=root,
                           capture_output=True, text=True, timeout=120)
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr
    with tarfile.open(next((root / "dist").glob("*.tar.gz"))) as archive:
        sources = {member.name.split("/", 1)[1] for member in archive if member.isfile()}
        archive.extractall(tmp_path / "unpacked", filter="data")
    assert not probes & sources
    assert {"tests/fixtures/test_reports/v1/fixtures.json", "tests/checker.yaml",
            "src/" + static + "test-contract.d.ts"} <= sources
    unpacked, = (tmp_path / "unpacked").iterdir()

    # Regenerate from the archive itself, including native patches and data files.
    def catalogs(directory, output):
        subprocess.run([sys.executable, "jfrecipes", "package-check", "--dry", "--output", str(output)],
                       cwd=directory, check=True, timeout=120)
        return {p.relative_to(output): p.read_bytes() for p in output.glob("*/*")}

    assert catalogs(unpacked, tmp_path / "from-archive") == catalogs(root, tmp_path / "from-source")
    with zipfile.ZipFile(next((root / "dist").glob("*.whl"))) as wheel:
        packaged = set(wheel.namelist())
        assert all(path.startswith("jarvis_forge/") or ".dist-info/" in path for path in packaged)
        manifest = json.loads(wheel.read(static + "asset-manifest.json"))
        expected = {static + item["path"] for item in manifest["files"]}
        assert {p for p in packaged if p.startswith(static)} == expected | {static + "asset-manifest.json"}
        assert {dashboard + "demo/v1.html", dashboard + "demo/v2.html"} <= packaged
        assert "jarvis_forge/verification/plot_layout.yaml" in packaged
        for name, digest in manifest["contract"]["schemas"].items():
            assert hashlib.sha256(wheel.read("jarvis_forge/schemas/" + name)).hexdigest() == digest
        for item in manifest["files"]:
            assert hashlib.sha256(wheel.read(static + item["path"])).hexdigest() == item["sha256"]
        projects = "jarvis_forge/bench_projects/"
        for name, record in json.loads(wheel.read(projects + "catalog.json")).items():
            base = f'{projects}{name}/{record["version"]}/'
            project = json.loads(wheel.read(base + ".jarvis-pack/manifest.json"))
            for path, digest in project["files"].items():
                assert hashlib.sha256(wheel.read(base + path)).hexdigest() == digest
