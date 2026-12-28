"""Constants for the Infuse Now Playing integration."""

DOMAIN = "infuse"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_NAME = "name"
CONF_DISCOVERY_NAME = "discovery_name"
# mDNS host name of the device, e.g. "living-room.local". Infuse names its
# service after the device type, so only this tells two iPhones apart.
CONF_SERVICE_HOSTNAME = "service_hostname"
CONF_POLL_INTERVAL = "poll_interval"
CONF_TMDB_TOKEN = "tmdb_token"
CONF_CLEAR_TMDB_TOKEN = "clear_tmdb_token"
CONF_LANGUAGE = "language"

DEFAULT_POLL_INTERVAL = 5
DEFAULT_LANGUAGE = "en-US"
LANGUAGES = (
    "da-DK", "de-DE", "en-US", "es-ES", "fi-FI", "fr-FR", "it-IT",
    "nb-NO", "nl-NL", "pl-PL", "pt-BR", "pt-PT", "sv-SE",
)


def default_language(configured: str) -> str:
    """Return the poster language matching Home Assistant's own language."""
    if configured in LANGUAGES:
        return configured
    prefix = configured.split("-")[0] + "-"
    return next((tag for tag in LANGUAGES if tag.startswith(prefix)), DEFAULT_LANGUAGE)

EVENT_STATE_CHANGED = "infuse_state_changed"
EVENT_MEDIA_CHANGED = "infuse_media_changed"
EVENT_PLAYBACK_STARTED = "infuse_playback_started"
EVENT_PLAYBACK_PAUSED = "infuse_playback_paused"
EVENT_PLAYBACK_RESUMED = "infuse_playback_resumed"
EVENT_PLAYBACK_IDLE = "infuse_playback_idle"
EVENT_PLAYBACK_FINISHED = "infuse_playback_finished"

# A title counts as finished when it ends after this progress; credits are skipped.
FINISHED_PERCENT = 90
# Older snapshots do not tell when a suspended app really stopped playing.
FINISHED_MAX_GAP_SECONDS = 300
