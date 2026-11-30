"""Auto download source: routing by measured throughput (two local throttled servers)."""

import http.server
import json
import threading
import time

import pytest

import core

BODY = b"x" * (48 * 1024)


def make_server(delay, fail=False):
    """Serves BODY for any path, `delay` seconds per 16 KiB chunk; counts hits and
    the peak number of concurrent connections."""
    state = {"hits": [], "active": 0, "peak": 0, "fail": fail, "lock": threading.Lock()}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            with state["lock"]:
                state["hits"].append(self.path)
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            try:
                if state["fail"]:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(BODY)))
                self.end_headers()
                for i in range(0, len(BODY), 16384):
                    time.sleep(delay)
                    self.wfile.write(BODY[i:i + 16384])
            finally:
                with state["lock"]:
                    state["active"] -= 1

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["server"] = srv
    state["base"] = f"http://127.0.0.1:{srv.server_address[1]}/"
    return state


@pytest.fixture
def servers():
    made = []

    def factory(delay, fail=False):
        s = make_server(delay, fail)
        made.append(s)
        return s
    yield factory
    for s in made:
        s["server"].shutdown()
        s["server"].server_close()


@pytest.fixture(autouse=True)
def _no_sha_db(monkeypatch):
    monkeypatch.setattr(core, "load_sha_map", lambda *a, **k: {})
    monkeypatch.setattr(core, "DB_PATH", "nonexistent.db")


def files(n):
    return [({"song_name": "S"}, {"filename": f"{i}.tja", "file_path": f"c/{i}.tja",
                                  "download_url": ""}) for i in range(n)]


def run(tmp_path, bases, n, workers=1, **kw):
    logs = []
    job = core.Downloader(files(n), str(tmp_path / "dl"), workers, bases=bases, auto=True,
                          log=logs.append, rank_path=kw.pop("rank_path", None))
    return job, job.run(), logs


def test_routes_to_faster_host_and_probes_slower(servers, tmp_path):
    slow = servers(0.05)
    fast = servers(0.002)
    # slow listed first: it is measured first, then loses the ranking
    job, res, logs = run(tmp_path, [slow["base"], fast["base"]], 41)
    assert res == (41, 0, 0, 41)
    assert len(fast["hits"]) > len(slow["hits"]) * 3
    assert 2 <= len(slow["hits"]) <= 6            # initial measurement + periodic probes
    assert sum("log_mirror" in m for m in logs) == 1   # switched once, logged once
    assert job.router.speeds()[fast["base"]] > job.router.speeds()[slow["base"]]


def test_failing_host_falls_back_and_is_avoided(servers, tmp_path):
    bad = servers(0.0, fail=True)
    good = servers(0.002)
    job, res, _ = run(tmp_path, [bad["base"], good["base"]], 12)
    assert res == (12, 0, 0, 12)
    # one attempt to find out it fails, then it is only probed rarely
    assert len(bad["hits"]) <= 3
    assert len(good["hits"]) == 12


def test_all_hosts_failing_reports_failure(servers, tmp_path):
    a = servers(0.0, fail=True)
    b = servers(0.0, fail=True)
    job, res, _ = run(tmp_path, [a["base"], b["base"]], 2)
    assert res == (0, 0, 2, 2)
    assert len(a["hits"]) == 2 and len(b["hits"]) == 2   # each host tried once per file


def test_never_retries_host_that_failed_the_file():
    r = core.HostRouter(["a/", "b/"])
    first = r.pick("f")
    r.report(first, "f", False)
    second = r.pick("f", [first])
    assert second != first
    r.report(second, "f", False)
    assert r.pick("f", [first, second]) is None
    # a later pass over the same file offers the failed hosts last
    r2 = core.HostRouter(["a/", "b/"])
    x = r2.pick("g")
    r2.report(x, "g", False)
    assert r2.pick("g") != x


def test_concurrency_limit_per_host():
    r = core.HostRouter(["ese/", "mir/"], limits={"ese/": 3})
    # both unmeasured: ese would be preferred, but only 3 slots exist
    picks = [r.pick(f"f{i}") for i in range(8)]
    assert picks.count("ese/") == 3
    assert picks.count("mir/") == 5


def test_concurrency_limit_end_to_end(servers, tmp_path, monkeypatch):
    ese = servers(0.01)
    mirror = servers(0.01)
    monkeypatch.setattr(core, "ESE_RAW_BASE", ese["base"])
    job, res, _ = run(tmp_path, [ese["base"], mirror["base"]], 24, workers=8)
    assert res == (24, 0, 0, 24)
    assert ese["peak"] <= core.ESE_MAX_CONN
    assert mirror["hits"]


def test_ranking_persisted_and_seeds_next_run(servers, tmp_path):
    slow = servers(0.05)
    fast = servers(0.002)
    rank = tmp_path / "rank.json"
    bases = [slow["base"], fast["base"]]
    run(tmp_path, bases, 6, rank_path=str(rank))
    data = json.loads(rank.read_text())
    assert data["hosts"][fast["base"]]["speed"] > data["hosts"][slow["base"]]["speed"]
    r = core.HostRouter(bases, path=str(rank))
    assert r.initial[0] == fast["base"]            # next run starts with the faster host
    assert r.pick("new") == fast["base"]


def test_auto_is_default_source():
    core.set_download_source(None)
    assert core._download_source == "auto"
    assert core.source_bases()[0] == core.ESE_RAW_BASE
    core.set_download_source("ese")
    job = core.Downloader([], "x", 1)          # fixed source: preferred, not measured
    assert not job.auto and job.router.prefer == core.ESE_RAW_BASE
    core.set_download_source(None)


@pytest.mark.parametrize("source", ["ese", "taiko.ac"])
def test_fixed_source_uses_both_hosts_with_ese_cap(servers, tmp_path, monkeypatch, source):
    """16 workers with a fixed source: the chosen host comes first and ESE never
    gets more than ESE_MAX_CONN connections, so with ESE chosen the extra
    workers download from the mirror at the same time."""
    ese = servers(0.02)
    mirror = servers(0.02)
    monkeypatch.setattr(core, "ESE_RAW_BASE", ese["base"])
    monkeypatch.setattr(core, "ESE_MIRROR_BASE", mirror["base"])
    monkeypatch.setattr(core, "_download_source", source)
    job = core.Downloader(files(40), str(tmp_path / "dl"), 16)
    assert job.router is not None and job.router.prefer == (
        ese["base"] if source == "ese" else mirror["base"])
    assert job.run() == (40, 0, 0, 40)
    assert ese["peak"] <= core.ESE_MAX_CONN
    if source == "ese":                      # ESE full at 3: the rest go to the mirror
        assert len(ese["hits"]) >= 3 and mirror["hits"]
    else:                                    # the mirror has no cap: it takes them all
        assert mirror["hits"] and not ese["hits"]


def test_preferred_host_yields_when_it_keeps_failing():
    r = core.HostRouter(["a/", "b/"], prefer="a/")
    for i in range(6):
        h = r.pick(f"f{i}")
        r.report(h, f"f{i}", False if h == "a/" else True, 100, 0.1)
    assert r._ranked()[0] == "b/"


def test_auto_spreads_over_three_hosts_by_speed(servers, tmp_path, monkeypatch):
    """Auto mode with three hosts: every host serves files at the same time, the
    fast mirror carries more than the slow one, and ESE stays capped."""
    ese = servers(0.02)
    fast = servers(0.005)
    slow = servers(0.04)
    monkeypatch.setattr(core, "ESE_RAW_BASE", ese["base"])
    job, res, _ = run(tmp_path, [ese["base"], fast["base"], slow["base"]], 60, workers=12)
    assert res == (60, 0, 0, 60)
    assert ese["hits"] and fast["hits"] and slow["hits"]
    assert ese["peak"] <= core.ESE_MAX_CONN
    assert fast["peak"] >= 2 and slow["peak"] >= 2          # really concurrent
    assert len(fast["hits"]) > len(slow["hits"])


def test_pick_spreads_connections_in_proportion_to_speed():
    r = core.HostRouter(["a/", "b/"])
    for h, spd in (("a/", 2000.0), ("b/", 1000.0)):       # a is twice as fast
        st = r._st[h]
        st["b"], st["t"], st["n"] = spd, 1.0, 1
    picks = [r.pick(f"f{i}") for i in range(9)]           # nothing finishes
    assert picks.count("a/") == 6 and picks.count("b/") == 3


def test_first_burst_spreads_over_unmeasured_hosts():
    r = core.HostRouter(["ese/", "m1/", "m2/"], limits={"ese/": 3})
    picks = [r.pick(f"f{i}") for i in range(15)]       # nothing measured or finished
    assert picks.count("ese/") == 3
    assert picks.count("m1/") == 6 and picks.count("m2/") == 6
