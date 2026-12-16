"""Configuration management with persistent config.json + env var overrides."""

import json
import logging
import os
import secrets
import stat
import threading
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from werkzeug.security import generate_password_hash

log = logging.getLogger("docsis.config")

POLL_MIN = 60
POLL_MAX = 14400

SECRET_KEYS = {
    "modem_password",
    "mqtt_password",
    "speedtest_tracker_token",
    "notify_webhook_token",
    "notify_apprise_key",
    "notify_apprise_token",
    "notify_pwa_push_vapid_private_key",
}
PRIVATE_KEYS = set()
DEMO_HIDE_KEYS = {"bqm_url", "speedtest_tracker_url",
                  "notify_webhook_url", "notify_apprise_url", "notify_apprise_key",
                  "notify_apprise_token", "notify_apprise_tag", "notify_pwa_push_vapid_private_key",
                  "mqtt_host", "mqtt_user",
                  "mqtt_topic_prefix", "mqtt_discovery_prefix"}
HASH_KEYS = {"admin_password"}
HASH_PREFIXES = ("scrypt:", "pbkdf2:")
PASSWORD_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022"
MODULE_SECRET_KEYS: set[str] = set()
MODULE_SECRET_OWNERS: dict[str, str] = {}


class ConfigValueError(ValueError):
    """An invalid setting, described in words that are safe to show in the form."""


def write_private_file(path: str, value: bytes) -> None:
    """Atomically replace a private state file with mode 0600."""
    data_dir = os.path.dirname(path)
    os.makedirs(data_dir, exist_ok=True)
    temp_path = f"{path}.tmp-{os.getpid()}-{secrets.token_hex(8)}"
    fd = None
    try:
        fd = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            stat.S_IRUSR | stat.S_IWUSR,
        )
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            directory_fd = os.open(data_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass


def parse_config_bool(value) -> bool:
    """Parse a boolean value supplied by config, JSON, or form input."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def parse_disabled_modules(value) -> set[str]:
    """The module ids in a disabled_modules value: comma-separated text, or a list."""
    items = value if isinstance(value, list) else str(value or "").split(",")
    return {module_id for item in items if (module_id := str(item).strip())}


def parse_stored_bool(value) -> bool:
    """Read a stored on/off setting: text through parse_config_bool, anything else by truthiness."""
    return parse_config_bool(value) if isinstance(value, str) else bool(value)


def parse_config_int(value) -> int:
    """Parse a whole number supplied by config, JSON, or form input.

    Raises ValueError or TypeError for anything else, including fractional
    numbers, which int() would silently truncate.
    """
    if isinstance(value, bool):
        raise TypeError("not a whole number: bool")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"not a whole number: {value!r}")
        return int(value)
    if isinstance(value, (int, str)):
        return int(value.strip() if isinstance(value, str) else value)
    raise TypeError(f"not a whole number: {type(value).__name__}")


# Integer keys (stored values) and env var names whose value was unreadable;
# each is logged only once.
_INVALID_INT_WARNED: set[str] = set()


def set_module_secret_registry(keys: set[str], owners: dict[str, str]) -> None:
    """Replace module-secret reservations while retaining shared set objects."""
    MODULE_SECRET_KEYS.clear()
    MODULE_SECRET_KEYS.update(keys)
    MODULE_SECRET_OWNERS.clear()
    MODULE_SECRET_OWNERS.update(owners)
    # A key may change from normal scalar config to secret config after a module
    # update within the same process. Secret encryption must always take
    # precedence over stale bool/int coercion metadata from an earlier load.
    BOOL_KEYS.difference_update(keys)
    INT_KEYS.difference_update(keys)


def is_secret_key(key: str) -> bool:
    """Return whether a config key uses write-only secret semantics."""
    return key in SECRET_KEYS or key in MODULE_SECRET_KEYS


DEFAULTS = {
    "modem_type": "fritzbox",
    "modem_url": "http://192.168.178.1",
    "modem_user": "",
    "modem_password": "",
    "poll_interval": 900,
    "web_port": 8765,
    "public_url": "",
    "history_days": 0,
    "snapshot_time": "06:00",
    "theme": "dark",
    "font_family": "outfit",
    "language": "en",
    "temperature_unit": "celsius",
    "isp_name": "",
    "admin_password": "",
    "metrics_require_token": False,
    "dismissed_notice_ids": [],
    "update_check_enabled": False,
    "demo_mode": False,
    "gaming_quality_enabled": True,
    "segment_utilization_enabled": True,
    "speedtest_tls_insecure": False,
    "booked_download": 0,
    "booked_upload": 0,
    "notify_webhook_url": "",
    "notify_webhook_token": "",
    "notify_apprise_enabled": False,
    "notify_apprise_url": "",
    "notify_apprise_key": "",
    "notify_apprise_token": "",
    "notify_apprise_tag": "",
    "notify_pwa_push_enabled": False,
    "notify_pwa_push_vapid_public_key": "",
    "notify_pwa_push_vapid_private_key": "",
    "notify_pwa_push_vapid_subject": "mailto:admin@example.com",
    "notify_min_severity": "warning",
    "notify_cooldown": 3600,
    "notify_cooldowns": "{}",
    "timezone": "",
    "disabled_modules": "docsight.smokeping",  # comma-separated list of module IDs to disable
    "active_theme": "",  # Module ID of active theme (empty = first available)
    "theme_registry_url": "https://raw.githubusercontent.com/itsDNNS/docsight-themes/main/registry.json",
    "module_registry_url": "https://raw.githubusercontent.com/itsDNNS/docsight-modules/main/registry.json",
    "health_hysteresis": 0,
    "sc_enabled": False,
    "sc_global_cooldown": 300,
    "sc_trigger_cooldown": 900,
    "sc_max_actions_per_hour": 4,
    "sc_speedtest_min_interval": 14400,
    "sc_speedtest_max_actions_per_day": 4,
    "sc_speedtest_match_window": 900,
    "sc_flapping_window": 3600,
    "sc_flapping_threshold": 3,
    "sc_trigger_modulation": True,
    "sc_trigger_modulation_direction": "both",
    "sc_trigger_modulation_min_qam": "",
    "sc_trigger_snr": False,
    "sc_trigger_error_spike": False,
    "sc_trigger_error_spike_min_delta": 0,
    "sc_trigger_health": False,
    "sc_trigger_health_level": "any_degradation",
    "sc_trigger_packet_loss": False,
    "sc_trigger_packet_loss_min_pct": "5.0",
}
CORE_CONFIG_KEYS = frozenset(DEFAULTS)

ENV_MAP = {
    "modem_type": "MODEM_TYPE",
    "modem_url": "MODEM_URL",
    "modem_user": "MODEM_USER",
    "modem_password": "MODEM_PASSWORD",
    "mqtt_host": "MQTT_HOST",
    "mqtt_port": "MQTT_PORT",
    "mqtt_user": "MQTT_USER",
    "mqtt_password": "MQTT_PASSWORD",
    "mqtt_tls_insecure": "MQTT_TLS_INSECURE",
    "mqtt_topic_prefix": "MQTT_TOPIC_PREFIX",
    "mqtt_discovery_prefix": "MQTT_DISCOVERY_PREFIX",
    "poll_interval": "POLL_INTERVAL",
    "web_port": "WEB_PORT",
    "public_url": "PUBLIC_URL",
    "history_days": "HISTORY_DAYS",
    "data_dir": "DATA_DIR",
    "admin_password": "ADMIN_PASSWORD",
    "metrics_require_token": "METRICS_REQUIRE_TOKEN",
    "bqm_url": "BQM_URL",
    "speedtest_tracker_url": "SPEEDTEST_TRACKER_URL",
    "speedtest_tracker_token": "SPEEDTEST_TRACKER_TOKEN",
    "speedtest_tls_insecure": "SPEEDTEST_TLS_INSECURE",
    "booked_download": "BOOKED_DOWNLOAD",
    "booked_upload": "BOOKED_UPLOAD",
    "demo_mode": "DEMO_MODE",
    "update_check_enabled": "UPDATE_CHECK_ENABLED",
    "gaming_quality_enabled": "GAMING_QUALITY_ENABLED",
    "segment_utilization_enabled": "SEGMENT_UTILIZATION_ENABLED",
    "bnetz_enabled": "BNETZ_ENABLED",
    "notify_webhook_url": "NOTIFY_WEBHOOK_URL",
    "notify_webhook_token": "NOTIFY_WEBHOOK_TOKEN",
    "notify_apprise_enabled": "NOTIFY_APPRISE_ENABLED",
    "notify_apprise_url": "NOTIFY_APPRISE_URL",
    "notify_apprise_key": "NOTIFY_APPRISE_KEY",
    "notify_apprise_token": "NOTIFY_APPRISE_TOKEN",
    "notify_apprise_tag": "NOTIFY_APPRISE_TAG",
    "notify_pwa_push_enabled": "NOTIFY_PWA_PUSH_ENABLED",
    "notify_pwa_push_vapid_public_key": "NOTIFY_PWA_PUSH_VAPID_PUBLIC_KEY",
    "notify_pwa_push_vapid_private_key": "NOTIFY_PWA_PUSH_VAPID_PRIVATE_KEY",
    "notify_pwa_push_vapid_subject": "NOTIFY_PWA_PUSH_VAPID_SUBJECT",
    "notify_min_severity": "NOTIFY_MIN_SEVERITY",
    "notify_cooldown": "NOTIFY_COOLDOWN",
    "notify_cooldowns": "NOTIFY_COOLDOWNS",
    "bnetz_watch_enabled": "BNETZ_WATCH_ENABLED",
    "bnetz_watch_dir": "BNETZ_WATCH_DIR",
    "weather_enabled": "WEATHER_ENABLED",
    "weather_latitude": "WEATHER_LATITUDE",
    "weather_longitude": "WEATHER_LONGITUDE",
    "health_hysteresis": "HEALTH_HYSTERESIS",
    "module_registry_url": "MODULE_REGISTRY_URL",
    "sc_enabled": "SC_ENABLED",
    "sc_global_cooldown": "SC_GLOBAL_COOLDOWN",
    "sc_trigger_cooldown": "SC_TRIGGER_COOLDOWN",
    "sc_max_actions_per_hour": "SC_MAX_ACTIONS_PER_HOUR",
    "sc_speedtest_min_interval": "SC_SPEEDTEST_MIN_INTERVAL",
    "sc_speedtest_max_actions_per_day": "SC_SPEEDTEST_MAX_ACTIONS_PER_DAY",
    "sc_speedtest_match_window": "SC_SPEEDTEST_MATCH_WINDOW",
    "sc_flapping_window": "SC_FLAPPING_WINDOW",
    "sc_flapping_threshold": "SC_FLAPPING_THRESHOLD",
    "sc_trigger_modulation": "SC_TRIGGER_MODULATION",
    "sc_trigger_modulation_direction": "SC_TRIGGER_MODULATION_DIRECTION",
    "sc_trigger_modulation_min_qam": "SC_TRIGGER_MODULATION_MIN_QAM",
    "sc_trigger_snr": "SC_TRIGGER_SNR",
    "sc_trigger_error_spike": "SC_TRIGGER_ERROR_SPIKE",
    "sc_trigger_error_spike_min_delta": "SC_TRIGGER_ERROR_SPIKE_MIN_DELTA",
    "sc_trigger_health": "SC_TRIGGER_HEALTH",
    "sc_trigger_health_level": "SC_TRIGGER_HEALTH_LEVEL",
    "sc_trigger_packet_loss": "SC_TRIGGER_PACKET_LOSS",
    "sc_trigger_packet_loss_min_pct": "SC_TRIGGER_PACKET_LOSS_MIN_PCT",
}

# Deprecated env vars (FRITZ_* -> MODEM_*) - checked as fallback
_LEGACY_ENV_MAP = {
    "modem_url": "FRITZ_URL",
    "modem_user": "FRITZ_USER",
    "modem_password": "FRITZ_PASSWORD",
}

# Deprecated config keys (fritz_* -> modem_*) - migrated on load
_LEGACY_KEY_MAP = {
    "fritz_url": "modem_url",
    "fritz_user": "modem_user",
    "fritz_password": "modem_password",
}

INT_KEYS = {"poll_interval", "web_port", "history_days", "booked_download", "booked_upload", "notify_cooldown", "health_hysteresis",
            "sc_global_cooldown", "sc_trigger_cooldown", "sc_max_actions_per_hour",
            "sc_speedtest_min_interval", "sc_speedtest_max_actions_per_day", "sc_speedtest_match_window",
            "sc_flapping_window", "sc_flapping_threshold",
            "sc_trigger_error_spike_min_delta"}
BOOL_KEYS = {"demo_mode", "update_check_enabled", "gaming_quality_enabled", "segment_utilization_enabled", "notify_apprise_enabled",
             "notify_pwa_push_enabled", "metrics_require_token",
             "speedtest_tls_insecure", "sc_enabled", "sc_trigger_modulation", "sc_trigger_snr",
             "sc_trigger_error_spike", "sc_trigger_health", "sc_trigger_packet_loss"}

_MODULE_EXTENSIBLE_SCHEMA = (DEFAULTS, SECRET_KEYS, PRIVATE_KEYS, INT_KEYS, BOOL_KEYS)
_CORE_SCHEMA = tuple(registry.copy() for registry in _MODULE_EXTENSIBLE_SCHEMA)


def reset_module_config_schema() -> None:
    """Drop config schema registered by modules, so a new app starts from the core schema."""
    for registry, core in zip(_MODULE_EXTENSIBLE_SCHEMA, _CORE_SCHEMA):
        registry.clear()
        registry.update(core)
    set_module_secret_registry(set(), {})


URL_KEYS = {"modem_url", "bqm_url", "speedtest_tracker_url", "notify_webhook_url", "notify_apprise_url"}
_ALLOWED_URL_SCHEMES = {"http", "https"}

class ConfigManager:
    """Loads config from config.json, env vars override file values.
    Passwords are encrypted at rest using Fernet (AES-128-CBC)."""

    def __init__(self, data_dir="/data"):
        self.data_dir = data_dir
        self.config_path = os.path.join(data_dir, "config.json")
        self._key_path = os.path.join(data_dir, ".config_key")
        self._file_config = {}
        self._lock = threading.RLock()
        self._fernet = self._init_fernet()
        self._load()

    def locked(self):
        """Hold while reading values that must come from the same saved state."""
        return self._lock

    def _init_fernet(self):
        """Load or generate encryption key."""
        os.makedirs(self.data_dir, exist_ok=True)
        if os.path.exists(self._key_path):
            with open(self._key_path, "rb") as f:
                key = f.read().strip()
        else:
            key = Fernet.generate_key()
            write_private_file(self._key_path, key)
            log.info("Generated new encryption key")
        return Fernet(key)

    def _encrypt(self, value):
        """Encrypt a string value."""
        if not value:
            return ""
        return self._fernet.encrypt(value.encode()).decode()

    def _decrypt(self, value):
        """Decrypt a string value. Returns plaintext on failure (migration)."""
        if not value:
            return ""
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except Exception:
            # Value is likely plaintext (pre-encryption migration)
            return value

    def reload(self):
        """Re-read the encryption key and config.json, for example after a restore."""
        with self._lock:
            self._fernet = self._init_fernet()
            self._load()

    def _load(self):
        """Load config.json if it exists. Migrates legacy fritz_* keys to modem_*."""
        with self._lock:
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r") as f:
                        self._file_config = json.load(f)
                    log.info("Loaded config from %s", self.config_path)
                    self._migrate_legacy_keys()
                except Exception as e:
                    log.warning("Failed to load config.json: %s", e)
                    self._file_config = {}
            else:
                log.info("No config.json found, using defaults/env")

    def _migrate_legacy_keys(self):
        """Migrate fritz_* config keys to modem_* (backwards compatibility)."""
        migrated = False
        for old_key, new_key in _LEGACY_KEY_MAP.items():
            if old_key in self._file_config and new_key not in self._file_config:
                self._file_config[new_key] = self._file_config.pop(old_key)
                migrated = True
            elif old_key in self._file_config:
                del self._file_config[old_key]
                migrated = True
        if migrated:
            try:
                write_private_file(self.config_path, json.dumps(self._file_config, indent=2).encode())
                log.info("Migrated legacy fritz_* keys to modem_*")
            except Exception as e:
                log.warning("Failed to save migrated config: %s", e)

    def _get_default_disabled_modules(self):
        """Keep existing Smokeping setups active while new installs default it off."""
        if self._file_config.get("smokeping_url") and self._file_config.get("smokeping_targets"):
            return ""
        return DEFAULTS["disabled_modules"]

    def get_disabled_modules(self) -> set[str]:
        return parse_disabled_modules(self.get("disabled_modules"))

    def save_disabled_modules(self, module_ids, **updates):
        """Save the disabled module ids, together with any other updates."""
        self.save({"disabled_modules": ",".join(sorted(module_ids)), **updates})

    def get(self, key, default=None):
        """Get config value: env var > legacy env var > config.json > default.
        Secret keys from config.json are decrypted transparently."""
        # Env vars are never encrypted
        env_name = ENV_MAP.get(key)
        if env_name:
            env_val = os.environ.get(env_name)
            if env_val is not None and env_val != "":
                if key in INT_KEYS:
                    try:
                        return int(env_val)
                    except ValueError:
                        if env_name not in _INVALID_INT_WARNED:
                            _INVALID_INT_WARNED.add(env_name)
                            log.warning("Ignoring an invalid integer environment variable; using the stored value or default")
                elif key in BOOL_KEYS:
                    return parse_config_bool(env_val)
                else:
                    return env_val
        # Check deprecated FRITZ_* env vars as fallback
        legacy_env = _LEGACY_ENV_MAP.get(key)
        if legacy_env:
            env_val = os.environ.get(legacy_env)
            if env_val is not None and env_val != "":
                return env_val

        with self._lock:
            if key in self._file_config:
                val = self._file_config[key]
                # Other types stay as stored: TLS readers parse them strictly, the rest by truthiness.
                if key in BOOL_KEYS and isinstance(val, str):
                    return parse_config_bool(val)
                if key in INT_KEYS and (isinstance(val, bool) or not isinstance(val, int)):
                    if val == "" or val is None:
                        if default is not None:
                            return default
                        return DEFAULTS[key] if key == "notify_cooldown" else 0
                    # Unreadable values (hand edits, older versions) use the key's default.
                    try:
                        return parse_config_int(val)
                    except (ValueError, TypeError, OverflowError):
                        if key not in _INVALID_INT_WARNED:
                            _INVALID_INT_WARNED.add(key)
                            # Key names stay out of logs, like elsewhere in config handling.
                            log.warning("Ignoring an invalid stored integer setting; using its default")
                        return default if default is not None else DEFAULTS.get(key, 0)
                if key in HASH_KEYS:
                    # Return werkzeug hash as-is; legacy Fernet-encrypted values get decrypted
                    if val and val.startswith(HASH_PREFIXES):
                        return val
                    return self._decrypt(val)
                if is_secret_key(key) or key in PRIVATE_KEYS:
                    return self._decrypt(val)
                return val

            if key == "disabled_modules":
                return self._get_default_disabled_modules()

        if default is not None:
            return default
        return DEFAULTS.get(key)

    def has_stored_value(self, key):
        """Return whether config.json contains this key, excluding defaults/env."""
        with self._lock:
            return key in self._file_config

    @staticmethod
    def _url_error(key, value):
        """Why a URL value is invalid, or None. Only http and https are allowed."""
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            return f"{key} is not a valid URL"
        try:
            scheme = urlparse(value).scheme
        except ValueError:
            return f"{key} is not a valid URL"
        if scheme not in _ALLOWED_URL_SCHEMES:
            return f"Invalid URL scheme '{scheme}' for {key}. Only http and https are allowed."
        return None

    def validation_error(self, data):
        """The form message for the first invalid value in data, or None."""
        for key in URL_KEYS:
            if key in data and (error := self._url_error(key, data[key])):
                return error
        for key in MODULE_SECRET_KEYS | SECRET_KEYS | HASH_KEYS | PRIVATE_KEYS:
            if key in data and data[key] not in (None, "") and not isinstance(data[key], str):
                return f"{key} must be text"
        for key in INT_KEYS:
            if key in data and data[key] not in ("", None):
                try:
                    parse_config_int(data[key])
                except (ValueError, TypeError, OverflowError):
                    return f"{key} must be a whole number"
        modules = data.get("disabled_modules")
        if isinstance(modules, list) and any("," in str(item) for item in modules):
            return "disabled_modules entries must not contain a comma"
        return None

    def save(self, data):
        """Save config values to config.json. Passwords are encrypted.

        Invalid values raise ConfigValueError with a message meant for the form.
        """
        with self._lock:
            self._save(dict(data))

    def _save(self, data):
        if error := self.validation_error(data):
            raise ConfigValueError(error)
        for key in INT_KEYS:  # an empty value still means unset
            if key in data and data[key] not in ("", None):
                data[key] = parse_config_int(data[key])

        # Don't overwrite passwords with the mask placeholder
        for key in MODULE_SECRET_KEYS | SECRET_KEYS | HASH_KEYS:
            if key in data and data[key] == PASSWORD_MASK:
                del data[key]

        # In demo mode, don't overwrite hidden private values with empty strings
        if self.is_demo_mode():
            for key in DEMO_HIDE_KEYS | PRIVATE_KEYS:
                if key in data and not data[key]:
                    del data[key]

        # Hash password keys (admin_password) before storing
        for key in HASH_KEYS:
            if key in data and data[key]:
                if not data[key].startswith(HASH_PREFIXES):
                    data[key] = generate_password_hash(data[key])

        # Encrypt secret and private values before storing. Private values stay
        # displayable in normal Settings and report forms, unlike password-style secrets.
        for key in MODULE_SECRET_KEYS | SECRET_KEYS | PRIVATE_KEYS:
            if key in data and data[key]:
                data[key] = self._encrypt(data[key])

        new_config = dict(self._file_config)
        new_config.update(data)

        for key in INT_KEYS:
            if key in new_config:
                try:
                    new_config[key] = parse_config_int(new_config[key])
                except (ValueError, TypeError, OverflowError):
                    pass

        for key in BOOL_KEYS:
            if key in new_config and isinstance(new_config[key], str):
                new_config[key] = parse_config_bool(new_config[key])

        write_private_file(self.config_path, json.dumps(new_config, indent=2).encode())
        self._file_config = new_config
        log.info("Config saved to %s", self.config_path)

    def is_configured(self):
        """True if modem type was explicitly saved (setup completed) or demo mode."""
        with self._lock:
            return self.is_demo_mode() or "modem_type" in self._file_config

    def is_demo_mode(self):
        """True if DEMO_MODE is enabled."""
        return bool(self.get("demo_mode"))

    def is_demo_mode_forced(self):
        """True when the environment, rather than config.json, enables demo mode."""
        return parse_config_bool(os.environ.get(ENV_MAP["demo_mode"]))

    def is_update_check_enabled(self):
        """True if release update checks against GitHub are enabled."""
        return self._get_bool("update_check_enabled")

    def is_mqtt_configured(self):
        """True if mqtt_host is set (MQTT is optional)."""
        return bool(self.get("mqtt_host"))

    def is_smokeping_configured(self):
        """True if smokeping_url and smokeping_targets are set, or demo mode is active."""
        return bool(self.get("smokeping_url") and self.get("smokeping_targets")) or self.is_demo_mode()

    def is_bqm_configured(self):
        """True if bqm_url is set or demo mode is active (BQM is optional)."""
        return bool(self.get("bqm_url")) or self.is_demo_mode()

    def _get_bool(self, key):
        """Get a config value as bool, also for keys of modules that are not loaded."""
        return parse_stored_bool(self.get(key))

    def is_gaming_quality_enabled(self):
        """True if gaming quality index is enabled, or demo mode is active."""
        return self._get_bool("gaming_quality_enabled") or self.is_demo_mode()

    def is_segment_utilization_enabled(self):
        """True if FRITZ!Box segment utilization is enabled."""
        return self._get_bool("segment_utilization_enabled")

    def is_bnetz_enabled(self):
        """True if BNetzA broadband measurement feature is enabled."""
        return self._get_bool("bnetz_enabled")

    def is_bnetz_watch_configured(self):
        """True if BNetzA file watcher is enabled and BNetzA feature is enabled."""
        return self._get_bool("bnetz_watch_enabled") and self.is_bnetz_enabled()

    def is_notify_configured(self):
        """True if any notification channel is configured."""
        pwa_push_configured = (
            self._get_bool("notify_pwa_push_enabled")
            and bool(self.get("notify_pwa_push_vapid_public_key"))
            and bool(self.get("notify_pwa_push_vapid_private_key"))
        )
        return bool(self.get("notify_webhook_url")) or (
            self._get_bool("notify_apprise_enabled") and bool(self.get("notify_apprise_url"))
        ) or pwa_push_configured

    def is_speedtest_configured(self):
        """True if speedtest_tracker_url and token are set, or demo mode is active."""
        return bool(self.get("speedtest_tracker_url") and self.get("speedtest_tracker_token")) or self.is_demo_mode()

    def is_weather_configured(self):
        """True if weather is enabled and latitude/longitude are set, or demo mode is active."""
        lat = self.get("weather_latitude")
        lon = self.get("weather_longitude")
        return (self._get_bool("weather_enabled") and bool(lat) and bool(lon)) or self.is_demo_mode()

    def is_backup_configured(self):
        """True if automatic backups are enabled and a backup path is set."""
        return self._get_bool("backup_enabled") and bool(self.get("backup_path"))

    def get_theme(self):
        """Return 'dark' or 'light'."""
        theme = self.get("theme", "dark")
        return theme if theme in ("dark", "light") else "dark"

    def get_all(self, mask_secrets=False):
        """Return all config values as dict.
        If mask_secrets=True, password fields show a mask instead of real values.
        In demo mode, private integration URLs/hosts are hidden."""
        result = {}
        with self._lock:
            demo = self.is_demo_mode()
            for key in DEFAULTS:
                val = self.get(key)
                if mask_secrets and demo and key in PRIVATE_KEYS:
                    result[key] = ""
                elif mask_secrets and (
                    key in SECRET_KEYS or key in MODULE_SECRET_KEYS or key in HASH_KEYS
                ) and val:
                    result[key] = PASSWORD_MASK
                elif mask_secrets and demo and key in DEMO_HIDE_KEYS:
                    result[key] = ""
                else:
                    result[key] = val
        result["data_dir"] = os.environ.get("DATA_DIR", self.data_dir)
        return result
