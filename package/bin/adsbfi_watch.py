#!/usr/bin/env python3
"""
adsbfi_watch.py — Splunk modular input for ADS-B observations from adsb.fi.

Sister input to ``airspace_watch.py``. Where that one polls a receiver you own
on the LAN, this one polls the community adsb.fi Open Data API, so it works
from anywhere and can be pointed at any location on earth:

    GET {api_base_url}/lat/{center_lat}/lon/{center_lon}/dist/{radius_nm}
    e.g. https://opendata.adsb.fi/api/v3/lat/39.739235/lon/-104.990250/dist/50

Emitted events are deliberately field-compatible with ``airspace:adsb`` (same
hex / callsign / lat / lon / altitude_ft / heading / speed_kts names), so the
AirspaceWatch radar visualisation renders them with no change beyond the
sourcetype. adsb.fi also returns registration, type description, operator and
build year, which the local receiver cannot, so those are carried as extra
fields.

Sourcetype: airspace:adsb:fi (see default/props.conf). Kept separate from
airspace:adsb on purpose, so a remote feed never mixes into the searches
driving the local radar.

Differences from airspace_watch.py worth knowing:
  * The API applies the radius filter server-side and returns each aircraft's
    distance from the query centre in ``dst``, so that value is used directly
    and haversine is only a fallback for a malformed response.
  * ``now`` in the v3 payload is epoch MILLISECONDS, not seconds.
  * Aircraft on the ground report ``alt_baro: "ground"``. Those are emitted as
    ``altitude_ft = 0`` with ``on_ground = true`` rather than falling back to
    alt_geom, which at a high-elevation airport (Denver is 1609 m) would put a
    parked aircraft at 5400 ft on the radar.
  * Fields with no value are omitted rather than emitted as JSON null. Splunk's
    json auto-kv extracts a null as the literal string "null", which would put
    "null" labels on the radar.
"""

# Path bootstrap — must be first.
import import_declare_test  # noqa: F401

import json
import logging
import logging.handlers
import math
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from splunklib.modularinput import Argument, Event, EventWriter, Scheme, Script

try:
    # Provided by the UCC framework, vendored into package/lib at build time.
    from solnlib import conf_manager
    _HAS_SOLNLIB = True
except Exception:  # pragma: no cover - solnlib only present in a built TA
    _HAS_SOLNLIB = False

APP_NAME = "TA-airspace-watch"
SETTINGS_CONF = "airspace_watch_settings"
EARTH_RADIUS_NM = 3440.065  # nautical miles

DEFAULT_API_BASE_URL = "https://opendata.adsb.fi/api/v3"
# adsb.fi Open Data asks for a descriptive User-Agent and caps the free tier at
# roughly one request per second. The shipped default interval is 15 s.
USER_AGENT = "TA-airspace-watch (+https://github.com/livehybrid/TA-airspace-watch)"
# The v3 API rejects a dist above 250 nm.
MAX_DIST_NM = 250


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _log_file() -> str:
    splunk_home = os.environ.get("SPLUNK_HOME", "/opt/splunk")
    return os.path.join(splunk_home, "var", "log", "splunk", "ta_adsbfi_watch.log")


def _build_logger(level: str = "INFO") -> logging.Logger:
    """Rotating file logger, on its OWN file rather than the receiver input's.

    Both inputs run as separate short-lived processes, each building its own
    RotatingFileHandler. Pointing two of those at one path means that when the
    file crosses maxBytes, both can try to roll it, and whichever loses keeps
    writing to the renamed inode. Separate files, no interaction.
    """
    logger = logging.getLogger(APP_NAME + ".adsbfi")
    if logger.handlers:
        logger.setLevel(getattr(logging, level.upper(), logging.INFO))
        return logger

    handler = logging.handlers.RotatingFileHandler(
        _log_file(), maxBytes=25 * 1024 * 1024, backupCount=5
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    logger.addHandler(handler)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    return logger


# ---------------------------------------------------------------------------
# Geo helpers
# ---------------------------------------------------------------------------

def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two lat/lon pairs."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return EARTH_RADIUS_NM * c


# ---------------------------------------------------------------------------
# Fetch + normalise
# ---------------------------------------------------------------------------

def build_url(api_base_url: str, lat: float, lon: float, dist_nm: float) -> str:
    """Compose the adsb.fi v3 point-radius URL.

    Latitude and longitude are path segments, so they are formatted rather than
    query-encoded. Six decimal places is ~0.1 m, far beyond what the feed needs.
    """
    base = api_base_url.rstrip("/")
    return "{base}/lat/{lat:.6f}/lon/{lon:.6f}/dist/{dist:g}".format(
        base=base, lat=lat, lon=lon, dist=dist_nm
    )


def fetch_adsbfi(url: str, timeout: float) -> Dict[str, Any]:
    """Fetch one adsb.fi v3 response. Raises on any network or HTTP error.

    Uses the standard library rather than ``requests`` for the same reason
    airspace_watch.py does: the input runs under Splunk's bundled Python 3.9,
    and modern requests releases use PEP 604 annotations that fail to import
    there, which breaks scheme introspection and blocks registration.
    """
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-configured endpoint
        charset = resp.headers.get_content_charset() or "utf-8"
        return json.loads(resp.read().decode(charset))


def _coerce_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_int(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _clean_str(value: Any) -> Optional[str]:
    """adsb.fi space-pads callsigns and registrations to a fixed width."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _iso(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z"
    )


def poll_time_from_payload(payload: Dict[str, Any]) -> float:
    """Epoch SECONDS for the payload. adsb.fi reports ``now`` in milliseconds."""
    now_ms = _coerce_float(payload.get("now"))
    if now_ms is None:
        return time.time()
    # Defensive: accept seconds too, in case a proxy or a future API version
    # normalises it. Anything below ~1e11 cannot be a millisecond timestamp
    # this century.
    return now_ms / 1000.0 if now_ms > 1e11 else now_ms


def normalise_aircraft(
    ac: Dict[str, Any],
    poll_time: float,
    center_lat: float,
    center_lon: float,
    radius_nm: float,
) -> Optional[Dict[str, Any]]:
    """
    Convert one adsb.fi ``ac`` entry into a normalised dict, or return None if
    the aircraft has no usable position fix or falls outside the radius.
    """
    lat = _coerce_float(ac.get("lat"))
    lon = _coerce_float(ac.get("lon"))
    if lat is None or lon is None:
        return None

    # The API filters by radius and returns the distance itself; haversine is
    # only a fallback for a response missing dst.
    distance = _coerce_float(ac.get("dst"))
    if distance is None:
        distance = haversine_nm(center_lat, center_lon, lat, lon)
    if distance > radius_nm:
        return None

    raw_alt = ac.get("alt_baro")
    on_ground = raw_alt == "ground"
    if on_ground:
        altitude_ft: Optional[int] = 0
    else:
        altitude_ft = _coerce_int(raw_alt)
        if altitude_ft is None:
            altitude_ft = _coerce_int(ac.get("alt_geom"))

    heading = ac.get("track")
    if heading is None:
        heading = ac.get("true_heading")
    if heading is None:
        heading = ac.get("nav_heading")

    # "seen" is seconds since the feed last heard from the aircraft.
    seen_seconds = _coerce_float(ac.get("seen"))
    last_seen_epoch = poll_time - seen_seconds if seen_seconds is not None else poll_time

    record: Dict[str, Any] = {
        "time": _iso(poll_time),
        "last_seen": _iso(last_seen_epoch),
        "feed": "adsbfi",
        "hex": (ac.get("hex") or "").lower() or None,
        "callsign": _clean_str(ac.get("flight")),
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "altitude_ft": altitude_ft,
        "on_ground": on_ground,
        "speed_kts": _coerce_int(ac.get("gs")),
        "heading": _coerce_int(heading) if heading is not None else None,
        "vertical_rate_fpm": _coerce_int(ac.get("baro_rate") or ac.get("geom_rate")),
        "squawk": _clean_str(ac.get("squawk")),
        "aircraft_type": _clean_str(ac.get("t")),
        "category": _clean_str(ac.get("category")),
        "rssi": _coerce_float(ac.get("rssi")),
        "distance_nm": round(distance, 2),
        "bearing_deg": _coerce_float(ac.get("dir")),
        "receiver_seen_s": seen_seconds,
        # Fields the local receiver cannot supply — adsb.fi joins an aircraft
        # registry onto the live feed.
        "registration": _clean_str(ac.get("r")),
        "type_description": _clean_str(ac.get("desc")),
        "operator": _clean_str(ac.get("ownOp")),
        "year_built": _clean_str(ac.get("year")),
        "emergency": _clean_str(ac.get("emergency")),
        "adsb_source": _clean_str(ac.get("type")),
        "messages": _coerce_int(ac.get("messages")),
    }
    # Drop absent fields rather than emitting JSON null. Splunk's json auto-kv
    # extracts a null as the literal STRING "null", which would put "null"
    # labels and headings on the radar; an absent field is simply absent, so
    # latest(callsign) returns nothing and the viz draws no label.
    return {key: value for key, value in record.items() if value is not None}


# ---------------------------------------------------------------------------
# Settings loader (uses solnlib conf_manager when available)
# ---------------------------------------------------------------------------

def _settings_from_conf_manager(session_key: str) -> Dict[str, Dict[str, Any]]:
    """Read the configuration tab values via the UCC conf_manager helper."""
    cfm = conf_manager.ConfManager(
        session_key,
        APP_NAME,
        realm="__REST_CREDENTIAL__#{}#configs/conf-{}".format(APP_NAME, SETTINGS_CONF),
    )
    conf = cfm.get_conf(SETTINGS_CONF)
    return {stanza: conf.get(stanza) for stanza in conf.get_all().keys()}


def _settings_from_conf_files() -> Dict[str, Dict[str, Any]]:
    """Fallback: read airspace_watch_settings.conf directly."""
    splunk_home = os.environ.get("SPLUNK_HOME", "/opt/splunk")
    candidates = [
        os.path.join(splunk_home, "etc", "apps", APP_NAME, "local", SETTINGS_CONF + ".conf"),
        os.path.join(splunk_home, "etc", "apps", APP_NAME, "default", SETTINGS_CONF + ".conf"),
    ]
    settings: Dict[str, Dict[str, Any]] = {}
    for path in candidates:
        if not os.path.isfile(path):
            continue
        current = None
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    current = line[1:-1]
                    settings.setdefault(current, {})
                elif "=" in line and current is not None:
                    k, _, v = line.partition("=")
                    settings[current][k.strip()] = v.strip()
    return settings


def load_settings(session_key: Optional[str]) -> Dict[str, Dict[str, Any]]:
    if session_key and _HAS_SOLNLIB:
        try:
            return _settings_from_conf_manager(session_key)
        except Exception:
            # Fall through to file-based read.
            pass
    return _settings_from_conf_files()


# ---------------------------------------------------------------------------
# Modular input
# ---------------------------------------------------------------------------

class AdsbFiWatch(Script):

    def get_scheme(self) -> Scheme:
        scheme = Scheme("AirspaceWatch adsb.fi Feed")
        scheme.description = (
            "Polls the adsb.fi Open Data API for aircraft within a radius of a "
            "lat/lon point and emits one Splunk event per aircraft per cycle."
        )
        scheme.use_external_validation = True
        scheme.use_single_instance = False

        for arg in self._scheme_arguments():
            scheme.add_argument(arg)
        return scheme

    @staticmethod
    def _scheme_arguments() -> Iterable[Argument]:
        defs: List[Tuple[str, str, str, str]] = [
            # interval, index, sourcetype are Splunk system parameters; declaring
            # them as scheme arguments causes "internal argument" startup errors.
            ("center_lat", "Centre latitude",
             "Query centre latitude (degrees).", Argument.data_type_number),
            ("center_lon", "Centre longitude",
             "Query centre longitude (degrees).", Argument.data_type_number),
            ("radius_nm", "Radius (nm)",
             "Search radius from the centre, in nautical miles (max 250).",
             Argument.data_type_number),
            ("api_base_url", "API base URL",
             "adsb.fi API base, e.g. https://opendata.adsb.fi/api/v3.",
             Argument.data_type_string),
            ("request_timeout", "Request timeout (s)",
             "HTTP request timeout, in seconds.", Argument.data_type_number),
        ]
        for name, title, desc, dtype in defs:
            arg = Argument(name)
            arg.title = title
            arg.description = desc
            arg.data_type = dtype
            arg.required_on_create = False
            arg.required_on_edit = False
            yield arg

    # ---- helpers -----------------------------------------------------------

    @staticmethod
    def _get(stanza: Dict[str, Any], key: str, default: Any) -> Any:
        """Pull a value from the input stanza, falling back to default."""
        value = stanza.get(key)
        if value in (None, ""):
            return default
        return value

    def _merged_config(
        self,
        input_stanza: Dict[str, Any],
        settings: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Per-input values override the Configuration-tab defaults."""
        adsbfi = settings.get("adsbfi", {})
        geofence = settings.get("geofence", {})
        return {
            "interval": float(self._get(input_stanza, "interval", 15)),
            "index": str(self._get(input_stanza, "index", "main")),
            "sourcetype": str(self._get(input_stanza, "sourcetype", "airspace:adsb:fi")),
            "api_base_url": str(self._get(
                input_stanza, "api_base_url",
                adsbfi.get("api_base_url", DEFAULT_API_BASE_URL),
            )),
            "center_lat": float(self._get(input_stanza, "center_lat", geofence.get("center_lat", 53.8))),
            "center_lon": float(self._get(input_stanza, "center_lon", geofence.get("center_lon", -1.55))),
            "radius_nm": float(self._get(input_stanza, "radius_nm", geofence.get("radius_nm", 50))),
            "request_timeout": float(self._get(
                input_stanza, "request_timeout", adsbfi.get("request_timeout", 10),
            )),
        }

    # ---- main loop ---------------------------------------------------------

    def stream_events(self, inputs, ew: EventWriter) -> None:  # type: ignore[override]
        session_key = getattr(self, "_input_definition", None)
        session_key = getattr(session_key, "metadata", {}).get("session_key") if session_key else None

        settings = load_settings(session_key)
        log_level = (settings.get("logging", {}) or {}).get("loglevel", "INFO")
        logger = _build_logger(log_level)

        for input_name, input_item in inputs.inputs.items():
            try:
                cfg = self._merged_config(input_item, settings)
            except (TypeError, ValueError) as exc:
                logger.error(
                    "[%s] invalid configuration: %s — input disabled for this cycle.",
                    input_name, exc,
                )
                continue

            url = build_url(
                cfg["api_base_url"], cfg["center_lat"], cfg["center_lon"], cfg["radius_nm"],
            )
            logger.info(
                "[%s] poll url=%s index=%s sourcetype=%s",
                input_name, url, cfg["index"], cfg["sourcetype"],
            )

            try:
                payload = fetch_adsbfi(url, cfg["request_timeout"])
            except Exception as exc:
                logger.warning(
                    "[%s] fetch failed: %s — skipping this cycle.", input_name, exc,
                )
                continue

            # v3 reports its own status in "msg"; anything but "No error" means
            # the feed refused the query (bad radius, rate limit, outage).
            api_msg = payload.get("msg")
            if api_msg not in (None, "No error"):
                logger.warning("[%s] API reported: %s", input_name, api_msg)

            poll_time = poll_time_from_payload(payload)
            aircraft = payload.get("ac") or []
            emitted = 0
            for ac in aircraft:
                try:
                    record = normalise_aircraft(
                        ac, poll_time, cfg["center_lat"], cfg["center_lon"], cfg["radius_nm"],
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug(
                        "[%s] skipping aircraft %s: %s", input_name, ac.get("hex"), exc,
                    )
                    continue
                if record is None:
                    continue
                event = Event()
                event.stanza = input_name
                event.sourcetype = cfg["sourcetype"]
                event.index = cfg["index"]
                event.host = urllib.parse.urlsplit(cfg["api_base_url"]).hostname or "adsb.fi"
                event.source = "adsbfi_watch://{}".format(input_name.split("://", 1)[-1])
                event.time = "{:.3f}".format(poll_time)
                event.data = json.dumps(record, separators=(",", ":"))
                ew.write_event(event)
                emitted += 1

            logger.info(
                "[%s] emitted=%d total_seen=%d", input_name, emitted, len(aircraft),
            )

    def validate_input(self, validation_definition) -> None:  # type: ignore[override]
        """App Inspect / Splunk Web calls this on create+edit."""
        params = validation_definition.parameters
        errors: List[str] = []

        try:
            interval = float(params.get("interval", 15))
            if interval < 1:
                errors.append("interval must be >= 1 second.")
        except (TypeError, ValueError):
            errors.append("interval must be numeric.")

        if "center_lat" in params:
            try:
                lat = float(params["center_lat"])
                if not -90 <= lat <= 90:
                    errors.append("center_lat must be between -90 and 90.")
            except (TypeError, ValueError):
                errors.append("center_lat must be numeric.")

        if "center_lon" in params:
            try:
                lon = float(params["center_lon"])
                if not -180 <= lon <= 180:
                    errors.append("center_lon must be between -180 and 180.")
            except (TypeError, ValueError):
                errors.append("center_lon must be numeric.")

        if "radius_nm" in params:
            try:
                r = float(params["radius_nm"])
                if r <= 0 or r > MAX_DIST_NM:
                    errors.append(
                        "radius_nm must be between 1 and {} (adsb.fi API limit).".format(MAX_DIST_NM)
                    )
            except (TypeError, ValueError):
                errors.append("radius_nm must be numeric.")

        base = params.get("api_base_url")
        if base:
            parts = urllib.parse.urlsplit(str(base))
            if parts.scheme not in ("http", "https") or not parts.netloc:
                errors.append("api_base_url must be an http(s) URL.")

        if errors:
            raise ValueError("; ".join(errors))


if __name__ == "__main__":
    try:
        sys.exit(AdsbFiWatch().run(sys.argv))
    except Exception:  # pragma: no cover - last-chance traceback to splunkd.log
        sys.stderr.write(traceback.format_exc())
        sys.exit(1)
