"""
Live end-to-end test for the adsbfi_watch modular input.

The real source is https://opendata.adsb.fi, a third-party community API. A
test pointed at it would be non-deterministic (the aircraft overhead change
every second), would fail on a runner with no egress, and would spend someone
else's rate limit on every CI run. So the same trick as test_live_data.py is
used: the compose mock-receiver serves a canned adsb.fi v3 response and the
input is pointed at it with api_base_url.

The mock is a plain `python -m http.server`, so the fixture has to sit at the
exact path the input requests. adsbfi_watch.build_url formats the coordinates
with six decimal places, hence the directory names:

    tests/fixtures/api/v3/lat/53.800000/lon/-1.550000/dist/50

What this asserts, all of which the input has to get right:

  * events land in index=main sourcetype=airspace:adsb:fi
  * the fields the radar visualisation reads are present and populated
  * `now` was read as MILLISECONDS (an event timestamped 1000x off would land
    in 2026-09-13 vs the year 58681, which _time proves)
  * an aircraft on the ground is altitude_ft=0 / on_ground=true, not its
    geometric altitude
  * an aircraft with no position fix is skipped rather than emitted with nulls
  * the dst radius check drops an out-of-radius aircraft
  * the adsb.fi registry fields (registration, operator) are carried through
  * a field with no value is absent, not the literal string "null"
  * the input logged none of its own fetch/parse/import errors
"""
from __future__ import annotations

import time

import pytest

APP = "TA-airspace-watch"
STANZA = "ci_probe_adsbfi"
INDEX = "main"
SOURCETYPE = "airspace:adsb:fi"

# Must match the mock service hostname in docker-compose.yml and the canned
# fixture path. Centre = Leeds, 50 nm radius.
MOCK_HOST = "mock-receiver"
MOCK_PORT = "8080"
API_BASE_URL = f"http://{MOCK_HOST}:{MOCK_PORT}/api/v3"
CENTER_LAT = "53.8"
CENTER_LON = "-1.55"
RADIUS_NM = "50"
# The path build_url composes from the values above, and so the fixture path.
FIXTURE_PATH = "/api/v3/lat/53.800000/lon/-1.550000/dist/50"

AIRBORNE_HEX = "4008f2"      # BAW117, 34000 ft
GROUND_HEX = "407a3c"        # EZY43QK, alt_baro "ground", alt_geom 420
NO_POSITION_HEX = "40631d"   # no lat/lon: must never be emitted
OUTSIDE_HEX = "cafef0"       # Madrid, dst 820 nm: must be dropped

CREATE_PATHS = (
    "/servicesNS/nobody/search/data/inputs/adsbfi_watch",
    f"/servicesNS/nobody/{APP}/data/inputs/adsbfi_watch",
)

POLL_SECONDS = 180
POLL_INTERVAL = 10


def _mock_reachable(splunk) -> bool:
    """True only when the mock API resolves from inside Splunk (docker backend)."""
    import shutil

    from conftest import docker_exec

    if not shutil.which("docker"):
        return False
    rc, _out, _err = docker_exec(
        "curl", "-fsS", f"http://{MOCK_HOST}:{MOCK_PORT}{FIXTURE_PATH}", timeout=30,
    )
    return rc == 0


@pytest.fixture(scope="module")
def adsbfi_input(splunk):
    """Create a short-interval input pointed at the mock API; remove on teardown."""
    if not _mock_reachable(splunk):
        pytest.skip(
            f"mock adsb.fi API {MOCK_HOST}:{MOCK_PORT}{FIXTURE_PATH} not reachable from "
            "Splunk (this live test needs the docker backend with the mock-receiver service)"
        )

    params = {
        "name": STANZA,
        "index": INDEX,
        "sourcetype": SOURCETYPE,
        "interval": "10",
        "api_base_url": API_BASE_URL,
        "center_lat": CENTER_LAT,
        "center_lon": CENTER_LON,
        "radius_nm": RADIUS_NM,
        "request_timeout": "4",
    }
    # As with airspace_watch, this create handler rejects a "disabled" arg on
    # POST; the stanza is enabled explicitly below instead.
    used, last = None, ""
    for path in CREATE_PATHS:
        status, body = splunk.request("POST", path, data=params)
        if status in (200, 201, 409):  # created, or already exists
            used = path
            break
        last = f"{status}: {body[:300]}"
    assert used, f"could not create adsbfi_watch input (last {last})"
    splunk.request("POST", f"{used}/{STANZA}/enable")

    yield used

    splunk.request("DELETE", f"{used}/{STANZA}", params={"output_mode": "json"})


def _input_error_logged(splunk):
    spl = (
        "search index=_internal (source=*ta_airspace_watch.log* OR source=*splunkd.log*) "
        '"adsbfi" ("fetch failed" OR "invalid configuration" OR "API reported" '
        'OR "ImportError" OR "ModuleNotFoundError" OR "Traceback") '
        "earliest=-15m"
    )
    return splunk.search(spl, earliest="-15m")


def _collect(splunk):
    # `| spath` parses the emitted JSON directly, so the assertions read exactly
    # what the input wrote regardless of whether search-time auto-kv is in scope
    # for this search context. Same rationale as test_live_data.py.
    deadline = time.time() + POLL_SECONDS
    hits = []
    while time.time() < deadline:
        hits = splunk.search(
            f"search index={INDEX} sourcetype={SOURCETYPE} | head 50 | spath",
            earliest="-15m",
        )
        if hits:
            break
        time.sleep(POLL_INTERVAL)
    return hits


def test_adsbfi_events_indexed(splunk, adsbfi_input):
    hits = _collect(splunk)
    if not hits:
        errs = _input_error_logged(splunk)
        detail = [h.get("_raw", "")[:200] for h in errs[:3]] if errs else "none"
        pytest.fail(
            f"no {SOURCETYPE} events indexed within {POLL_SECONDS}s. "
            f"input error signatures in _internal: {detail}"
        )

    row = hits[0]
    missing = [
        f for f in ("hex", "lat", "lon", "altitude_ft", "distance_nm", "feed")
        if row.get(f) in (None, "")
    ]
    assert not missing, f"indexed event missing expected fields {missing}: {sorted(row)}"
    assert row.get("feed") == "adsbfi", f"wrong feed marker: {row.get('feed')!r}"


def test_millisecond_now_converted(splunk, adsbfi_input):
    """The fixture's `now` is in ms; read as seconds it would time-stamp year 58681."""
    hits = _collect(splunk)
    assert hits, "no events to assert the timestamp against"
    # _time is epoch seconds as a string. The fixture is 1789288802000 ms.
    times = [float(h["_time"]) for h in hits if h.get("_time")]
    assert times, f"no _time on indexed events: {sorted(hits[0])}"
    assert all(1.7e9 < t < 2.1e9 for t in times), (
        f"event _time outside a sane epoch-seconds range, `now` was probably not "
        f"divided by 1000: {times[:3]}"
    )


def test_ground_aircraft_is_zero_feet(splunk, adsbfi_input):
    hits = _collect(splunk)
    assert hits, "no events to assert ground handling against"
    ground = [h for h in hits if h.get("hex") == GROUND_HEX]
    assert ground, f"ground aircraft {GROUND_HEX} not indexed; got {sorted({h.get('hex') for h in hits})}"
    row = ground[0]
    assert str(row.get("on_ground")).lower() == "true", f"on_ground not set: {row.get('on_ground')!r}"
    assert int(float(row["altitude_ft"])) == 0, (
        f"ground aircraft reported {row['altitude_ft']} ft — the alt_geom fallback "
        "would put it at its airfield elevation instead of 0"
    )


def test_radius_and_position_filters(splunk, adsbfi_input):
    hits = _collect(splunk)
    assert hits, "no events to assert the filters against"
    seen = {h.get("hex") for h in hits}

    assert OUTSIDE_HEX not in seen, f"out-of-radius aircraft {OUTSIDE_HEX} leaked: {sorted(seen)}"
    assert NO_POSITION_HEX not in seen, (
        f"aircraft with no position fix {NO_POSITION_HEX} was emitted: {sorted(seen)}"
    )
    assert AIRBORNE_HEX in seen, f"in-radius aircraft {AIRBORNE_HEX} missing: {sorted(seen)}"

    over = [
        (h.get("hex"), h.get("distance_nm"))
        for h in hits
        if h.get("distance_nm") not in (None, "") and float(h["distance_nm"]) > float(RADIUS_NM)
    ]
    assert not over, f"events emitted beyond radius {RADIUS_NM}nm: {over}"


def test_registry_fields_carried(splunk, adsbfi_input):
    """registration/operator/type_description are the reason to use this feed."""
    hits = _collect(splunk)
    assert hits, "no events to assert registry fields against"
    airborne = [h for h in hits if h.get("hex") == AIRBORNE_HEX]
    assert airborne, f"{AIRBORNE_HEX} not indexed"
    row = airborne[0]
    assert row.get("registration") == "G-ZBKF", f"registration: {row.get('registration')!r}"
    assert row.get("operator") == "BRITISH AIRWAYS", f"operator: {row.get('operator')!r}"
    assert row.get("type_description") == "BOEING 787-9", f"type_description: {row.get('type_description')!r}"
    # adsb.fi pads callsigns to a fixed width; they must be stripped.
    assert row.get("callsign") == "BAW117", f"callsign not stripped: {row.get('callsign')!r}"


def test_absent_fields_are_omitted_not_null(splunk, adsbfi_input):
    """A JSON null would extract as the STRING "null" and label the radar with it."""
    hits = _collect(splunk)
    assert hits, "no events to assert null handling against"
    # RYR8142 in the fixture has no `desc`, so type_description must be absent.
    ryr = [h for h in hits if h.get("hex") == "4ca7b5"]
    assert ryr, f"4ca7b5 not indexed; got {sorted({h.get('hex') for h in hits})}"
    row = ryr[0]
    assert row.get("type_description") is None, (
        f"absent field emitted as {row.get('type_description')!r} instead of being omitted"
    )
    # And nothing anywhere should have come through as the string "null".
    nulls = {k: v for h in hits for k, v in h.items() if v == "null"}
    assert not nulls, f"fields extracted as the literal string 'null': {nulls}"


def test_input_logged_no_error(splunk, adsbfi_input):
    _collect(splunk)  # ensure at least one poll cycle has run
    errs = _input_error_logged(splunk)
    assert not errs, f"adsbfi_watch logged errors: {[h.get('_raw', '')[:200] for h in errs[:3]]}"
