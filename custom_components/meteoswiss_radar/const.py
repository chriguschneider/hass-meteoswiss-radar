"""Constants for the MeteoSwiss Radar integration."""

DOMAIN = "meteoswiss_radar"
DATA_NOWCAST = f"{DOMAIN}_nowcast_data"

# Opt-in for the local nowcast entities (#197). Off by default: someone who
# installed this for the card should not also get five entities and a 5-minute
# poller -- the same reasoning that keeps the radar and weather integrations
# apart (weather ADR-0003: "users who want only the map should not get a
# weather entity, and vice versa").
OPT_NOWCAST_ENABLED = "nowcast_enabled"

# Radar intensity is banded; 0 includes the weakest precipitation contour.
OPT_RAIN_THRESHOLD = "rain_threshold_mm_h"

# Minimum minutes the rain-protection signal stays on once raised (#212).
# Whatever it drives is usually a motor, and a shower clipping the location
# otherwise cycles it within minutes.
OPT_PROTECTION_MIN_HOLD = "protection_min_hold_minutes"

# Weather entity whose hourly forecast answers "next rain" beyond the radar's
# own horizon. Empty means radar only (ADR-0010).
OPT_WEATHER_ENTITY = "weather_entity_id"

# `person` / `device_tracker` entities that get their own radar-only rain
# sensors, evaluated where they are (#273, ADR-0013). Empty means none.
OPT_TRACKED_ENTITIES = "tracked_location_entities"

# Keep in sync with manifest.json and the card's CARD_VERSION.
VERSION = "0.19.0-beta.1"

UPSTREAM_BASE = "https://www.meteoschweiz.admin.ch"

FRONTEND_URL_BASE = "/meteoswiss_radar/frontend"
CARD_FILENAME = "meteoswiss-radar-card.js"

PROXY_URL = "/api/meteoswiss_radar/proxy/{tail:.+}"
