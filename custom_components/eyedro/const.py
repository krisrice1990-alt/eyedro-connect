"""Constants for the Eyedro integration."""

DOMAIN = "eyedro"

# Keep in step with manifest.json "version"; used to cache-bust the
# bundled dashboard card script after upgrades.
VERSION = "0.2.1"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_NAME = "name"
CONF_DEVICE_ID = "device_id"
CONF_CHANNEL_COUNT = "channel_count"

DEFAULT_NAME = "Eyedro"
# Matches the community YAML workaround's scan_interval: 10. That is one
# single GET every 10 s, which forum users ran without trouble; the
# reported device crash came from parallel requests, which this
# integration never makes. Users can raise it to 300 s in options.
DEFAULT_SCAN_INTERVAL = 10
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 300

# Gen6+ devices serve the local API on port 80 by default (8080 is kept
# backward-compatible). Gen5 / EYEFI-2 era devices typically use 8080.
DEFAULT_PORTS = (80, 8080)

REQUEST_TIMEOUT = 5  # seconds; one GET per poll, never parallel requests

# Energy integration: samples further apart than this are treated as an
# offline gap and are not counted as consumption/export.
# The coordinator raises this if the user picks a long poll interval.
MIN_ENERGY_GAP = 120  # seconds
