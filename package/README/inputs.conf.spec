[airspace_watch://<name>]
* Modular input that polls a local ADS-B receiver (tar1090 / dump1090-fa
*   JSON API) and emits one Splunk event per aircraft within the configured
*   radius of the configured centre point.
* interval, index, sourcetype are handled by Splunk natively — do not
*   redeclare them here as that triggers "internal argument" startup errors.

adsb_host = <string>
* Hostname or IP address of the ADS-B receiver running tar1090/dump1090.
* Default: 192.168.0.58

adsb_port = <integer>
* TCP port for the ADS-B receiver HTTP API.
* Default: 8080

adsb_path = <string>
* HTTP path for the aircraft JSON endpoint (tar1090 default is
*   /data/aircraft.json, dump1090-fa is /dump1090-fa/data/aircraft.json).
* Default: /data/aircraft.json

center_lat = <decimal>
* Centre latitude (degrees, WGS84) for the radius filter.
* Default: 53.8

center_lon = <decimal>
* Centre longitude (degrees, WGS84) for the radius filter.
* Default: -1.55

radius_nm = <decimal>
* Radius (nautical miles) around (center_lat, center_lon). Aircraft
*   outside the radius are not emitted.
* Default: 50

request_timeout = <integer>
* HTTP request timeout for each poll, in seconds.
* Default: 4

[adsbfi_watch://<name>]
* Modular input that polls the adsb.fi Open Data API for aircraft within a
*   radius of a lat/lon point and emits one Splunk event per aircraft.
* Needs no local receiver, so it can watch any location on earth.
* interval, index, sourcetype are handled by Splunk natively — do not
*   redeclare them here as that triggers "internal argument" startup errors.

api_base_url = <string>
* Base URL of the adsb.fi API. The request path appended to it is
*   /lat/<center_lat>/lon/<center_lon>/dist/<radius_nm>.
* Default: https://opendata.adsb.fi/api/v3

center_lat = <decimal>
* Query centre latitude (degrees, WGS84).
* Default: 53.8

center_lon = <decimal>
* Query centre longitude (degrees, WGS84).
* Default: -1.55

radius_nm = <decimal>
* Search radius (nautical miles) around (center_lat, center_lon). The
*   adsb.fi API rejects a radius above 250.
* Default: 50

request_timeout = <integer>
* HTTP request timeout for each poll, in seconds.
* Default: 10
