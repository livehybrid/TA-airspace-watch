"""
airspace_watch against a receiver that logs every request it is sent, in a real Splunk.

The receiver is docker/mock/mock_receiver.py (compose service mock-receiver): a tar1090
that serves tests/fixtures/data/aircraft.json at both paths real receivers use, on ports
8080 and 8081, can be told to fail (HTTP 500, not JSON, too slow, wrong JSON shape), and
keeps a log of every request. The oracles are that log and the index, never the add-on's
own log: what the add-on asked for (host, port, path, Accept header, how often) and
what ended up indexed (which aircraft, how many times, with which values).

Fixture (tests/fixtures/data/aircraft.json), centre 53.8 N 1.55 W:
  4008f2  about 0.7 nm from the centre   (BAW123, 35000 ft, A320)
  407a3c  about 21 nm
  4ca7b5  about 22 nm                    (climb rate given as geom_rate only)
  cafef0  Madrid, hundreds of nm away
  3c6da8  no position at all

Needs the docker backend (the mock's log is read from the runner on MOCK_URL, default
http://127.0.0.1:18080); skips elsewhere. The module cleans up after itself: inputs are
deleted, the Configuration page's values and the mock's mode are put back.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.request
import uuid

import pytest

APP = "TA-airspace-watch"
NS = f"/servicesNS/nobody/{APP}"
INPUTS_NS = f"{NS}/data/inputs/airspace_watch"
SETTINGS = f"{NS}/TA_airspace_watch_settings"
MOCK_URL = os.environ.get("MOCK_URL", "http://127.0.0.1:18080").rstrip("/")
HOST = "mock-receiver"
INDEX = "main"
INTERVAL = 5
IN_RANGE = {"4008f2", "407a3c", "4ca7b5"}  # inside the default 50 nm radius


def _mock(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(MOCK_URL + path, data=data, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def mock_up():
    try:
        _mock("GET", "/__mock/requests")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not shutil.which("docker") or not mock_up(),
    reason=f"mock receiver not reachable on {MOCK_URL} (these tests need the docker backend)")


def polls():
    """The requests the add-on made (it sends Accept: application/json; the mock's own
    healthcheck and curl smoke tests do not)."""
    return [r for r in _mock("GET", "/__mock/requests") if r["accept"] == "application/json"]


def until(cond, timeout, step=3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


@pytest.fixture(autouse=True)
def clean_mock():
    _mock("POST", "/__mock/reset")
    yield
    _mock("POST", "/__mock/reset")


@pytest.fixture
def make_input(splunk):
    """Create inputs through the add-on's REST handler; delete them afterwards."""
    made = []

    def make(**params):
        name = "mk_" + uuid.uuid4().hex[:8]
        data = {"name": name, "index": INDEX, "sourcetype": "airspace:adsb", "interval": str(INTERVAL),
                "adsb_host": HOST, "adsb_port": "8080", **params}
        status, body = splunk.request("POST", INPUTS_NS, data=data)
        assert status in (200, 201), f"create input -> {status}: {body[:400]}"
        made.append(name)
        return name

    yield make
    for name in made:
        splunk.request("POST", f"{INPUTS_NS}/{name}/disable")
        splunk.request("DELETE", f"{INPUTS_NS}/{name}")


@pytest.fixture
def saved_settings(splunk):
    """Save Configuration page values through the settings handler; put the old ones back."""
    before = {}

    def save(stanza, **values):
        if stanza not in before:
            got = splunk.get_json(f"{SETTINGS}/{stanza}")["entry"][0]["content"]
            before[stanza] = {k: got.get(k) or "" for k in values}
        status, body = splunk.request("POST", f"{SETTINGS}/{stanza}", data=values, params={"output_mode": "json"})
        assert status in (200, 201), f"save {stanza} -> {status}: {body[:300]}"

    yield save
    for stanza, values in before.items():
        splunk.request("POST", f"{SETTINGS}/{stanza}", data=values, params={"output_mode": "json"})


def events(splunk, name, since):
    rows = splunk.search(
        f'search index={INDEX} source="airspace_watch://{name}" | where _indextime>={int(since)} | table _raw',
        earliest="-1h", latest="+1h", count=0)
    return [json.loads(r["_raw"]) for r in rows]


def input_errors(splunk, since):
    """What splunkd logged as an ERROR from this add-on's script since `since`."""
    return splunk.search(
        "search index=_internal source=*splunkd.log* log_level=ERROR component=ExecProcessor airspace_watch "
        f"| where _indextime>={int(since)} | table _raw",
        earliest="-1h", latest="+1h")


def by_poll(rows):
    """Events grouped by the poll that produced them (the `time` the add-on stamps)."""
    groups = {}
    for r in rows:
        groups.setdefault(r["time"], []).append(r)
    return groups


# --- every aircraft, once per poll, with the right values ---------------------------

def test_each_poll_indexes_every_aircraft_in_range_once(splunk, make_input):
    start = time.time()
    name = make_input()
    assert until(lambda: len(polls()) >= 4, 90), f"the add-on polled the mock {len(polls())} times in 90 s"
    got = until(lambda: len(by_poll(events(splunk, name, start))) >= 3 and events(splunk, name, start), 90)
    groups = by_poll(got)
    assert len(groups) >= 3, f"only {len(groups)} polls indexed"
    newest = max(groups)  # may still be mid-ingest when searched
    for stamp, rows in groups.items():
        if stamp == newest:
            continue
        hexes = [r["hex"] for r in rows]
        assert sorted(hexes) == sorted(IN_RANGE), f"poll {stamp} indexed {sorted(hexes)} (want each of {sorted(IN_RANGE)} once)"
    # Never more polls indexed than the mock saw: nothing is invented or indexed twice.
    assert len(groups) <= len(polls()), f"{len(groups)} polls indexed, the mock served {len(polls())}"
    # What the add-on asked for.
    assert {(p["path"], p["host"]) for p in polls()} == {("/data/aircraft.json", "mock-receiver:8080")}
    assert not input_errors(splunk, start), "splunkd logged an error from the input"


def test_event_values_match_the_receiver_data(splunk, make_input):
    start = time.time()
    name = make_input()
    rows = until(lambda: {r["hex"]: r for r in events(splunk, name, start)} if len(events(splunk, name, start)) >= 3 else None, 90)
    assert rows, "nothing indexed"
    ba, ez, ry = rows["4008f2"], rows["407a3c"], rows["4ca7b5"]
    # Values come from the fixture file; distances are worked out by hand from the centre, not by the add-on's formula.
    assert (ba["callsign"], ba["altitude_ft"], ba["speed_kts"], ba["heading"], ba["vertical_rate_fpm"]) == ("BAW123", 35000, 452, 187, -64)
    assert (ba["squawk"], ba["aircraft_type"], ba["category"], ba["rssi"]) == ("1234", "A320", "A3", -11.5)
    assert (ba["lat"], ba["lon"]) == (53.81, -1.54)
    assert ba["distance_nm"] == pytest.approx(0.70, abs=0.05)
    assert ry["distance_nm"] == pytest.approx(21.8, abs=0.3)
    assert ez["distance_nm"] == pytest.approx(21.2, abs=0.8)
    assert ry["vertical_rate_fpm"] == 832, "geom_rate is the fallback when baro_rate is absent"
    assert ba["receiver_seen_s"] == pytest.approx(0.3)
    assert "cafef0" not in rows and "3c6da8" not in rows, "an out-of-range or position-less aircraft was indexed"


@pytest.mark.parametrize("radius,expected", [("1", {"4008f2"}), ("0.5", set())])
def test_the_radius_is_applied_at_its_edge(splunk, make_input, radius, expected):
    start = time.time()
    name = make_input(radius_nm=radius)
    assert until(lambda: len(polls()) >= 3, 60), "the input did not poll"
    if expected:
        got = until(lambda: events(splunk, name, start), 60)
        assert {r["hex"] for r in got} == expected
    else:
        time.sleep(INTERVAL * 2)
        assert not events(splunk, name, start), "an aircraft 0.7 nm out was indexed with a 0.5 nm radius"
    assert len(polls()) >= 3, "an empty result must not stop the polling"


# --- where it polls: Configuration page, input overrides ---------------------------

@pytest.mark.parametrize("page_port,override_port", [("8081", None), ("9", "8081")])
def test_receiver_comes_from_the_configuration_page_and_input_overrides_win(
        splunk, make_input, saved_settings, page_port, override_port):
    saved_settings("receiver", adsb_host=HOST, adsb_port=page_port, adsb_path="/dump1090-fa/data/aircraft.json")
    start = time.time()
    params = {"adsb_port": override_port} if override_port else {"adsb_port": ""}
    name = make_input(**params)
    assert until(lambda: len(polls()) >= 3, 60), "the input never reached the mock"
    seen = {(p["host"], p["path"]) for p in polls()}
    # The path was never overridden on the input, so it can only have come from the page.
    assert seen == {("mock-receiver:8081", "/dump1090-fa/data/aircraft.json")}, seen
    assert until(lambda: events(splunk, name, start), 60), "nothing indexed from the receiver on port 8081"


# --- the receiver misbehaves -------------------------------------------------------

@pytest.mark.parametrize("mode,extra", [
    ("http500", {}),
    ("garbage", {}),
    ("slow", {"request_timeout": "1"}),
])
def test_a_failing_receiver_is_survived_and_the_next_good_poll_is_indexed(splunk, make_input, mode, extra):
    start = time.time()
    _mock("POST", "/__mock/mode", {"mode": mode})
    name = make_input(**extra)
    assert until(lambda: len(polls()) >= 3, 90), f"the input stopped polling a receiver answering {mode}"
    assert not events(splunk, name, start), f"events were indexed from a receiver answering {mode}"
    assert not input_errors(splunk, start), f"the script crashed on a receiver answering {mode}"
    seen = len(polls())
    _mock("POST", "/__mock/mode", {"mode": "ok"})
    got = until(lambda: events(splunk, name, start), 90)
    assert got, "no events after the receiver came back"
    assert len(polls()) > seen
    assert {r["hex"] for r in got} == IN_RANGE


def _fetch_failed_warnings(splunk, since):
    return splunk.search(
        'search index=_internal source=*ta_airspace_watch.log* "fetch failed" '
        f"| where _indextime>={int(since)} | table _raw",
        earliest="-1h", latest="+1h")


@pytest.mark.parametrize("mode", ["list", "badaircraft"])
def test_a_receiver_answering_the_wrong_shape_is_skipped_with_a_warning_and_polling_goes_on(splunk, make_input, mode):
    # Valid JSON that is not an object ("list"), or an "aircraft" that is not a list: the
    # same "fetch failed" warning as any other bad answer, no crash, the next good poll indexed.
    start = time.time()
    _mock("POST", "/__mock/mode", {"mode": mode})
    name = make_input()
    assert until(lambda: len(polls()) >= 3, 60), "the input stopped polling"
    assert until(lambda: _fetch_failed_warnings(splunk, start), 60), f"no 'fetch failed' warning for a receiver answering {mode}"
    assert not input_errors(splunk, start), f"splunkd logged an error from the script on a receiver answering {mode}"
    assert not events(splunk, name, start)
    _mock("POST", "/__mock/mode", {"mode": "ok"})
    got = until(lambda: events(splunk, name, start), 90)
    assert {r["hex"] for r in got} == IN_RANGE, "no events after the receiver came back"


def test_one_bad_aircraft_entry_does_not_stop_the_others(splunk, make_input):
    start = time.time()
    _mock("POST", "/__mock/mode", {"mode": "badentry"})
    name = make_input()
    got = until(lambda: events(splunk, name, start), 90)
    assert {r["hex"] for r in got} == IN_RANGE, "the good aircraft were not indexed next to a string entry"
    assert not input_errors(splunk, start), "splunkd logged an error from the script on a string aircraft entry"


# --- validation -------------------------------------------------------------------

@pytest.mark.parametrize("bad", [{"radius_nm": "0"}, {"radius_nm": "501"}, {"adsb_port": "70000"}, {"interval": "0"}])
def test_bad_values_are_refused_and_nothing_is_created(splunk, make_input, bad):
    name = "mk_bad" + uuid.uuid4().hex[:6]
    data = {"name": name, "index": INDEX, "sourcetype": "airspace:adsb", "interval": "30", "adsb_host": HOST,
            "adsb_port": "8080", **bad}
    status, body = splunk.request("POST", INPUTS_NS, data=data)
    try:
        assert status == 400, f"{bad} was accepted: {status} {body[:300]}"
        status, _ = splunk.request("GET", f"{INPUTS_NS}/{name}", params={"output_mode": "json"})
        assert status == 404, "a refused input exists anyway"
    finally:
        splunk.request("DELETE", f"{INPUTS_NS}/{name}")


def test_valid_values_are_accepted(splunk, make_input):
    """Positive control for the refusals above: the same request with good values is created."""
    make_input(radius_nm="50", interval="30")
