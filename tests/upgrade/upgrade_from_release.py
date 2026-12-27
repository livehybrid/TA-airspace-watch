"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_): CI runs it
on its own, last, because it swaps the add-on under Splunk and restarts it twice.

  1. Install the release tarball over the app directory (local/ and metadata/local.meta
     kept, as an upgrade keeps them) and restart.
  2. With the released code: save the Receiver, Geofence and Logging tabs through the
     release's own settings handler (receiver = the compose network's mock receiver, radius
     10 nm so only the nearest of the mock's aircraft is in range), and create three
     inputs through its own input handler: one that uses the Configuration page for
     everything, one that overrides host, port and radius, and one that is disabled. Let
     the first two poll: that indexes events the way the release does.
  3. Install this build the same way and restart.

The new code must then use what the release left: the saved settings (read through the
new settings handler and as raw conf), the same three inputs with the same fields and the
disabled one still disabled, and the first two inputs must keep polling under the SAVED
settings, which shows in what they index after the upgrade (a loss of the Receiver tab
leaves them polling the unreachable default receiver and indexing nothing; a loss of the
Geofence tab lets all three in-range aircraft through the first input). The oracles are
outside the add-on: raw `configs/conf-*` endpoints, and the index by `_indextime`.
There is no account, secret or checkpoint in this add-on, so nothing of that kind to carry.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN (the
latest release's tarball is downloaded); NEW_BUILD (an unpacked copy of the app to install,
separate from the directory bind-mounted into the container, which this test overwrites).
"""
from __future__ import annotations

import json
import os
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

import pytest

import release_skip

from conftest import CONTAINER

APP = "TA-airspace-watch"
NS = f"/servicesNS/nobody/{APP}"
INPUTS_NS = f"{NS}/data/inputs/airspace_watch"
SETTINGS = f"{NS}/TA_airspace_watch_settings"
SETTINGS_CONF = f"{NS}/configs/conf-ta_airspace_watch_settings"
APP_DIR = f"/opt/splunk/etc/apps/{APP}"
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", "new-build/" + APP))
INDEX = "main"

# Saved on the Configuration page by the release. Not the defaults, so a lost value shows.
SAVED = {
    "receiver": {"adsb_host": "mock-receiver", "adsb_port": "8080", "adsb_path": "/data/aircraft.json",
                 "request_timeout": "3"},
    "geofence": {"center_lat": "53.8", "center_lon": "-1.55", "radius_nm": "10"},
    "logging": {"loglevel": "DEBUG"},
}
USE_PAGE, OVERRIDE, OFF = "up_page", "up_override", "up_off"
INPUTS = {
    USE_PAGE: {"interval": "10", "index": INDEX, "sourcetype": "airspace:adsb"},
    OVERRIDE: {"interval": "10", "index": INDEX, "sourcetype": "airspace:adsb", "adsb_host": "mock-receiver",
               "adsb_port": "8080", "radius_nm": "60"},
    OFF: {"interval": "10", "index": INDEX, "sourcetype": "airspace:adsb"},
}
# The mock's aircraft (tests/fixtures/data/aircraft.json) by distance from the centre:
# 4008f2 about 1 nm, 407a3c and 4ca7b5 about 20 nm, cafef0 (Madrid) far out, 3c6da8 no position.
NEAREST = {"4008f2"}
WITHIN_60 = {"4008f2", "407a3c", "4ca7b5"}
CONF_KEYS = ("index", "interval", "disabled", "sourcetype", "adsb_host", "adsb_port", "radius_nm")


def _docker(*args, user="root", timeout=600):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ta-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError:
        # A job token without contents scope; a public repo's releases need none.
        headers.pop("Authorization", None)
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])

    # The asset API answers with a redirect to a signed download URL, which must be
    # fetched without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=600):
    """Three management API answers in a row. (The KV store is not waited for: this add-on
    does not use it, and Splunk 10.4's KV store does not start on every runner.)"""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"


def install(splunk, app_dir):
    """Replace the add-on with app_dir as an upgrade does (local/ and metadata/local.meta
    kept), restart Splunk and wait for it. Returns the version the running app reports."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def events(splunk, name, since=0):
    """Events of one input, parsed, indexed after `since` (epoch s)."""
    rows = splunk.search(
        f'search index={INDEX} source="airspace_watch://{name}" | where _indextime>{int(since)} | table _raw',
        earliest="-2h", latest="+1h", count=0)
    return [json.loads(r["_raw"]) for r in rows]


def input_conf(splunk):
    """The three inputs as splunkd's raw conf holds them."""
    entries = {e["name"]: e["content"] for e in splunk.entries(f"{NS}/configs/conf-inputs", count=0)}
    out = {}
    for name in INPUTS:
        content = entries.get(f"airspace_watch://{name}")
        assert content is not None, f"no [airspace_watch://{name}] in conf-inputs (have {sorted(entries)})"
        out[name] = {k: str(content.get(k)) for k in CONF_KEYS}
    return out


def settings_conf(splunk):
    """The saved settings as splunkd's raw conf holds them, only the keys this test saved."""
    entries = {e["name"]: e["content"] for e in splunk.entries(SETTINGS_CONF, count=0)}
    return {stanza: {k: str(entries.get(stanza, {}).get(k)) for k in values} for stanza, values in SAVED.items()}


def settings_via_handler(splunk):
    """The same, read through the settings handler the Configuration page uses."""
    out = {}
    for stanza, values in SAVED.items():
        content = splunk.get_json(f"{SETTINGS}/{stanza}")["entry"][0]["content"]
        out[stanza] = {k: str(content.get(k)) for k in values}
    return out


def _wait(cond, timeout, step=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


@pytest.fixture(scope="module")
def upgrade(splunk):
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    release_dir = _extract(_release_tarball(work), work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD)}
    try:
        # 1-2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        for stanza, values in SAVED.items():
            st, body = splunk.request("POST", f"{SETTINGS}/{stanza}", params={"output_mode": "json"}, data=values)
            assert st in (200, 201), f"save the {stanza} tab with the release -> {st}: {body[:400]}"
        for name, data in INPUTS.items():
            st, body = splunk.request("POST", INPUTS_NS, data={"name": name, **data})
            assert st in (200, 201), f"create input {name} with the release -> {st}: {body[:300]}"
        st, body = splunk.request("POST", f"{INPUTS_NS}/{OFF}/disable")
        assert st == 200, f"disable {OFF} with the release -> {st}: {body[:300]}"

        _wait(lambda: events(splunk, USE_PAGE) and events(splunk, OVERRIDE), 240)
        out["release_events"] = {n: events(splunk, n) for n in INPUTS}
        out["release_conf"] = input_conf(splunk)
        out["release_settings"] = settings_conf(splunk)

        # 3: this build over it. The inputs run again when splunkd starts.
        out["before_upgrade"] = time.time()
        out["installed_new"] = install(splunk, NEW_BUILD)
        _wait(lambda: events(splunk, USE_PAGE, out["before_upgrade"]) and events(splunk, OVERRIDE, out["before_upgrade"]), 240)
        out["new_events"] = {n: events(splunk, n, out["before_upgrade"]) for n in INPUTS}
        out["old_events_after"] = {n: events(splunk, n) for n in INPUTS}
        out["new_conf"] = input_conf(splunk)
        out["new_settings"] = settings_conf(splunk)
        out["new_settings_handler"] = settings_via_handler(splunk)
        out["new_input_handler"] = {n: splunk.get_json(f"{INPUTS_NS}/{n}")["entry"][0]["content"] for n in INPUTS}
        out["errors"] = splunk.search(
            'search index=_internal (source=*ta_airspace_watch.log* OR source=*splunkd.log*) airspace_watch '
            '("Traceback" OR "ImportError" OR "ModuleNotFoundError" OR "fetch failed") '
            f'| where _indextime>{int(out["before_upgrade"])} | table _raw',
            earliest="-2h", latest="+1h")
        yield out
    finally:
        for name in INPUTS:
            splunk.request("POST", f"{INPUTS_NS}/{name}/disable")
            splunk.request("DELETE", f"{INPUTS_NS}/{name}")
        for stanza, values in SAVED.items():
            splunk.request("POST", f"{SETTINGS}/{stanza}", data={k: "" for k in values})
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _hexes(rows):
    return {r["hex"] for r in rows}


def _diag(u):
    return (f"\nrelease {u['release_version']} -> build {u['new_version']}"
            f"\nhexes before: { {n: sorted(_hexes(r)) for n, r in u.get('release_events', {}).items()} }"
            f"\nhexes after:  { {n: sorted(_hexes(r)) for n, r in u.get('new_events', {}).items()} }")


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_collected_under_the_saved_settings(upgrade):
    # Precondition for everything below: the release really used what was saved.
    assert _hexes(upgrade["release_events"][USE_PAGE]) == NEAREST, (
        "the release did not poll the saved receiver with the saved 10 nm radius" + _diag(upgrade))
    assert _hexes(upgrade["release_events"][OVERRIDE]) == WITHIN_60, (
        "the release did not poll with the input's own host, port and 60 nm radius" + _diag(upgrade))


def test_settings_survived_through_the_new_handlers(upgrade):
    assert upgrade["release_settings"] == SAVED, "the release did not store what was saved (precondition)"
    assert upgrade["new_settings"] == SAVED, f"conf-ta_airspace_watch_settings after the upgrade: {upgrade['new_settings']}"
    assert upgrade["new_settings_handler"] == SAVED, (
        f"the new settings handler reads {upgrade['new_settings_handler']}")


def test_inputs_kept_their_names_and_fields(upgrade):
    assert upgrade["new_conf"] == upgrade["release_conf"], (
        f"conf-inputs changed:\n{upgrade['release_conf']}\n->\n{upgrade['new_conf']}")
    for name, data in INPUTS.items():
        got = upgrade["new_input_handler"][name]
        for key, value in data.items():
            assert str(got.get(key)) == value, f"{name}: {key}={got.get(key)!r}, was {value!r}"
    assert str(upgrade["new_input_handler"][OFF].get("disabled")) in ("1", "True", "true"), (
        "the disabled input was enabled by the upgrade")
    for name in (USE_PAGE, OVERRIDE):
        assert str(upgrade["new_input_handler"][name].get("disabled")) in ("0", "False", "false"), (
            f"{name} was disabled by the upgrade")


def test_inputs_keep_polling_under_the_saved_settings(upgrade):
    # Indexed after the swap, so these are the new code's own polls.
    assert upgrade["new_events"][USE_PAGE], "the upgraded input indexed nothing" + _diag(upgrade)
    assert _hexes(upgrade["new_events"][USE_PAGE]) == NEAREST, (
        "the upgraded input is not using the saved receiver and 10 nm radius" + _diag(upgrade))
    assert _hexes(upgrade["new_events"][OVERRIDE]) == WITHIN_60, (
        "the upgraded input is not using its own overrides" + _diag(upgrade))


def test_disabled_input_stayed_silent(upgrade):
    assert not upgrade["new_events"][OFF], f"the disabled input indexed {len(upgrade['new_events'][OFF])} events"


def test_nothing_indexed_before_the_upgrade_was_lost(upgrade):
    for name in (USE_PAGE, OVERRIDE):
        before, after = len(upgrade["release_events"][name]), len(upgrade["old_events_after"][name])
        assert after >= before, f"{name}: {before} events before the upgrade, {after} after"


def test_no_errors_after_the_upgrade(upgrade):
    # Not "settings fallback": the inputs launch while splunkd is still starting, cannot reach
    # it for their settings and read the conf files instead (logged as an ERROR, and correct:
    # test_inputs_keep_polling_under_the_saved_settings proves the saved values were used).
    assert not upgrade["errors"], f"errors after the upgrade: {[r.get('_raw', '')[:200] for r in upgrade['errors'][:3]]}"
