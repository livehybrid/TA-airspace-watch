# TA-airspace-watch

Splunk modular inputs that emit one Splunk event per aircraft on every poll
cycle. It is the production data source for the **AirspaceWatch** dashboard,
our entry in the Splunk Dashboard Contest 2026.

Two inputs ship in the add-on:

| Input | Source | Use it when |
|-------|--------|-------------|
| **ADS-B Receiver** (`airspace_watch`) | A tar1090 / dump1090-fa receiver you own | You have a receiver on the network. Highest fidelity, includes `rssi` for your own aerial. |
| **adsb.fi Feed** (`adsbfi_watch`) | The [adsb.fi](https://adsb.fi) Open Data API | You want a location you have no receiver at. Adds registration, operator and aircraft type description, which a bare receiver cannot supply. |

Both emit the same core field names (`hex`, `callsign`, `lat`, `lon`,
`altitude_ft`, `heading`, `speed_kts`), so the AirspaceWatch radar
visualisation renders either with no change beyond the sourcetype.

### ADS-B Receiver input

- **Receiver default:** `http://192.168.0.58:8080/data/aircraft.json`
- **Default geofence:** 50 nautical miles around Leeds (53.8 N, -1.55 E)
- **Default sourcetype:** `airspace:adsb` (see `package/default/props.conf`)
- **Default poll interval:** 5 seconds

### adsb.fi Feed input

- **Endpoint:** `{api_base_url}/lat/{center_lat}/lon/{center_lon}/dist/{radius_nm}`,
  default base `https://opendata.adsb.fi/api/v3`
- **Default sourcetype:** `airspace:adsb:fi` — deliberately separate from
  `airspace:adsb` so a remote feed never mixes into the searches driving the
  local radar
- **Default poll interval:** 15 seconds. The Open Data tier is rate limited to
  roughly one request per second and shared by everyone, so do not go below 5
- **Radius limit:** 250 nm, enforced by the API
- **Log file:** `$SPLUNK_HOME/var/log/splunk/ta_adsbfi_watch.log`, separate from the
  receiver input's `ta_airspace_watch.log`
- **Extra fields:** `registration`, `operator`, `type_description`,
  `year_built`, `bearing_deg`, `on_ground`, `emergency`, `adsb_source`,
  `messages`, and `feed="adsbfi"`

The `api_base_url` override also works against the other mirrors of the same
feeder pool (for example `https://api.adsb.lol/v2`), which share the response
schema. They also share the feeders, so they return the same aircraft: treat
them as a failover, not as extra coverage.

Two behavioural differences from the receiver input, both deliberate:

- `now` in the adsb.fi payload is epoch **milliseconds**, and is converted.
- An aircraft reporting `alt_baro: "ground"` is emitted as `altitude_ft = 0`
  with `on_ground = true`, rather than falling back to `alt_geom`. At a
  high-elevation airport (Denver is 1609 m) the geometric fallback would put a
  parked aircraft at 5400 ft on the radar.
- Fields with no value are omitted rather than emitted as JSON null. Splunk's
  json auto-kv extracts a null as the literal string `"null"`, which would put
  `null` labels on the radar.

## Compatibility

| Attribute | Value |
|-----------|-------|
| **Add-on version** | 1.1.0 |
| **Tested against** | Splunk Enterprise 10.0, Python 3.9 (real Splunk in Docker, on every CI run) |
| **Python runtime** | 3.9, Splunk's long-term-support runtime |
| **Expected compatible** | Splunk Enterprise and Cloud 9.3+ and 10.x (any release on the Python 3.9 runtime) |
| **Deployment roles** | Standalone, Distributed, Search Head Clustering |
| **AppInspect** | Passes the `cloud`, `future` and `private_victoria` tag sets |

Splunk 9.3 through 10.1 default to Python 3.9, and 3.9 stays the LTS runtime on
10.2 and later, so an add-on that is clean on 3.9 runs unchanged across that
whole range. This add-on is validated on 3.9 and pins its vendored libraries to
versions that stay 3.9-clean. It is not yet validated on the opt-in Python 3.13
runtime introduced in Splunk 10.2.

## Repository layout

```
TA-airspace-watch/
├── globalConfig.json                  UCC UI definition (Configuration + Inputs tabs)
├── requirements.txt                   Top-level build/test deps
├── README.md
└── package/
    ├── app.manifest                   App identity + version
    ├── app.conf                       Mirror of manifest for splunkd
    ├── bin/
    │   ├── import_declare_test.py     sys.path bootstrap
    │   ├── airspace_watch.py          Receiver input (Splunk SDK Script subclass)
    │   └── adsbfi_watch.py            adsb.fi Open Data API input
    ├── default/
    │   ├── app.conf                   Default app config
    │   ├── inputs.conf                Default input stanza
    │   ├── props.conf                 Sourcetypes airspace:adsb and airspace:adsb:fi
    │   └── server.conf                Conf-replication includes for SHC
    ├── lib/
    │   └── requirements.txt           Vendored runtime deps (ucc-gen --pip)
    └── README/
        ├── inputs.conf.spec
        └── airspace_watch_settings.conf.spec
```

## Build

The add-on is built with the Splunk UCC framework. ucc-gen reads
`globalConfig.json` + `package/`, vendors the Python deps in
`package/lib/requirements.txt` into `output/TA-airspace-watch/lib/`, and
generates the REST handlers and UI assets.

```bash
# One-off, from the repo root
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build
ucc-gen build --source package --ta-version 0.1.0

# Package into a .spl tarball ready for SplunkBase
ucc-gen package --path output/TA-airspace-watch
```

The result lands in `output/TA-airspace-watch-*.spl`.

## App Inspect (required before SplunkBase upload)

```bash
splunk-appinspect inspect output/TA-airspace-watch-0.1.0.spl \
  --mode test \
  --included-tags cloud --included-tags splunk_appinspect \
  --output-file appinspect-report.html
```

Fix every failure. Warnings on the `cloud` tag (binaries in `lib/`, Python
version pins, etc.) must also be addressed before a Cloud-vetted release.

## Install locally for development

```bash
# After ucc-gen build
ln -s "$(pwd)/output/TA-airspace-watch" "$SPLUNK_HOME/etc/apps/TA-airspace-watch"
$SPLUNK_HOME/bin/splunk restart
```

Then in Splunk Web go to **Apps → AirspaceWatch → Configuration** to set
the receiver host/port and geofence, and **Apps → AirspaceWatch → Inputs**
to enable a polling stanza.

## Verify

After enabling the input, run:

```spl
index=main sourcetype=airspace:adsb* earliest=-1m
| stats count by sourcetype callsign hex
| sort - count
```

You should see one row per aircraft heard in the last minute. Each event
contains: `callsign`, `hex`, `lat`, `lon`, `altitude_ft`, `speed_kts`,
`heading`, `vertical_rate_fpm`, `distance_nm`, `squawk`, `aircraft_type`,
`category`, `rssi`, `last_seen`. adsb.fi events add `registration`,
`operator`, `type_description`, `year_built`, `bearing_deg`, `on_ground`,
`emergency`, `adsb_source`, `messages` and `feed`.

Feeding the radar visualisation from either source is a one-token change:

```spl
index=main sourcetype=airspace:adsb:fi
| stats latest(lat) as lat latest(lon) as lon latest(altitude_ft) as altitude_ft
        latest(heading) as heading latest(speed_kts) as speed_kts
        latest(callsign) as callsign by hex
| where isnotnull(lat) AND isnotnull(lon)
| table hex callsign lat lon altitude_ft heading speed_kts
```

Coverage from adsb.fi depends entirely on where its volunteers have
receivers, and on the local time of day at the point you query. Check the
aircraft count before building a demo around a location.

## SplunkBase submission

1. `ucc-gen build` then `ucc-gen package` — keep the `.spl` exactly as
   produced.
2. Run App Inspect with the `cloud` tag and attach the HTML report to
   the SplunkBase submission.
3. Tag the repo to match the manifest version (`git tag v0.1.0`).
4. Upload to <https://splunkbase.splunk.com/>.

## License

Apache 2.0 — see `LICENSES/LICENSE.txt`.
