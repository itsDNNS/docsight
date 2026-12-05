"""MQTT publishing with Home Assistant Auto-Discovery."""

import json
import logging
import re
import ssl
import time

import paho.mqtt.client as mqtt

log = logging.getLogger("docsis.mqtt")

# Human-readable labels for the analyzer's summary health issues.
_ISSUE_LABELS = {
    "ds_power_critical": "DS power critical",
    "ds_power_marginal": "DS power marginal",
    "ds_power_tolerated": "DS power tolerated deviation",
    "us_power_critical_low": "US power critically low",
    "us_power_critical_high": "US power critically high",
    "us_power_marginal_low": "US power below ideal",
    "us_power_marginal_high": "US power elevated",
    "us_power_tolerated_low": "US power slightly low",
    "us_power_tolerated_high": "US power slightly high",
    "snr_critical": "SNR critical",
    "snr_marginal": "SNR marginal",
    "snr_tolerated": "SNR tolerated deviation",
    "us_modulation_critical": "US modulation critically degraded",
    "us_modulation_marginal": "US modulation degraded",
    "us_modulation_tolerated": "US modulation slightly reduced",
    "ds_modulation_critical": "DS modulation critically degraded",
    "ds_modulation_marginal": "DS modulation degraded",
    "ds_modulation_tolerated": "DS modulation slightly reduced",
    "uncorr_errors_high": "High uncorrectable errors",
    "uncorr_errors_critical": "Uncorrectable error rate critical",
}

_MQTT_UNSAFE_RE = re.compile(r"[#+\x00]")


def _sanitize_topic(topic, default):
    """Remove MQTT wildcard characters and normalize slashes; ``default`` when nothing is left."""
    topic = _MQTT_UNSAFE_RE.sub("", topic or "")
    topic = re.sub(r"/+", "/", topic).strip("/")
    return topic[:200].strip("/") or default


def create_client(client_id, port, user=None, password=None, tls_insecure=False):
    """An MQTT client with credentials, using TLS on the secure port 8883."""
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    if port == 8883:
        # Insecure mode skips the certificate check entirely, so self-signed brokers work.
        client.tls_set(cert_reqs=ssl.CERT_NONE if tls_insecure else None)
        if tls_insecure:
            client.tls_insecure_set(True)
            log.warning("MQTT TLS certificate verification disabled (insecure mode)")
    if user:
        client.username_pw_set(user, password)
    return client


class MQTTPublisher:
    def __init__(self, host, port=1883, user=None, password=None,
                 topic_prefix="fritzbox/docsis", ha_prefix="homeassistant",
                 tls_insecure=False, web_port=8765, public_url=""):
        self.host = host
        self.port = port
        self.topic_prefix = _sanitize_topic(topic_prefix, "fritzbox/docsis")
        self.ha_prefix = _sanitize_topic(ha_prefix, "homeassistant")
        self.public_url = public_url.rstrip("/") if public_url else f"http://docsight:{web_port}"

        self.client = create_client("docsight", port, user, password, tls_insecure)
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        # Reconnect attempts back off from 1 s up to 60 s while the broker is down.
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self._connected = False
        self._connection_count = 0
        self._connect_fail_logged = False

    @property
    def is_connected(self):
        return self._connected

    @property
    def connection_count(self):
        """Number of successful connections, so callers can tell when to send discovery again."""
        return self._connection_count

    def _on_connect(self, client, _userdata, _flags, rc, _properties=None):
        if rc == 0:
            log.info("MQTT connected to %s:%d", self.host, self.port)
            # Birth message on every connection: after a reconnect the broker
            # still holds the "offline" will from the lost connection.
            client.publish(self._status_topic, "online", retain=True)
            self._connected = True
            self._connect_fail_logged = False
            self._connection_count += 1
        else:
            log.error("MQTT connect failed: rc=%s", rc)

    def _on_connect_fail(self, _client, _userdata):
        # paho retries in the background; log once per outage, not every attempt.
        if not self._connect_fail_logged:
            log.warning(
                "MQTT broker %s:%d not reachable, retrying in the background",
                self.host, self.port,
            )
            self._connect_fail_logged = True

    def _on_disconnect(self, client, _userdata, _flags, rc, _properties=None):
        log.warning("MQTT disconnected (rc=%s)", rc)
        self._connected = False

    @property
    def _status_topic(self):
        return f"{self.topic_prefix}/status"

    def connect(self):
        """Start connecting in the background.

        Does not wait for the broker: when it is down at startup, the network
        loop keeps retrying and connects once it is reachable.
        """
        # LWT: broker publishes "offline" if we disconnect unexpectedly
        self.client.will_set(self._status_topic, "offline", retain=True)
        self.client.connect_async(self.host, self.port, 60)
        self.client.loop_start()

    def disconnect(self):
        if self._connected:
            info = self.client.publish(self._status_topic, "offline", retain=True)
            try:
                info.wait_for_publish(timeout=2)
            except (RuntimeError, ValueError):
                log.debug("MQTT offline status was not confirmed before disconnecting")
        self.client.disconnect()
        self.client.loop_stop()

    def _build_device(self, device_info=None):
        """Build HA device object from device_info."""
        info = device_info or {}
        device = {
            "identifiers": ["docsight"],
            "name": "DOCSight",
            "manufacturer": info.get("manufacturer", "Unknown"),
            "model": info.get("model", "Cable Modem"),
            "configuration_url": self.public_url,
        }
        sw = info.get("sw_version", "")
        if sw:
            device["sw_version"] = sw
        return device

    def _availability(self):
        """Return HA availability config block."""
        return {
            "availability_topic": self._status_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
        }

    def publish_discovery(self, device_info=None):
        """Publish HA MQTT Auto-Discovery for all sensors."""
        device = self._build_device(device_info)
        avail = self._availability()

        # --- Summary sensors (key, name, unit, icon, enabled_by_default) ---
        summary_sensors = [
            ("ds_total", "Downstream Channels", None, "mdi:arrow-down-bold", False),
            ("ds_power_min", "DS Power Min", "dBmV", "mdi:signal", False),
            ("ds_power_max", "DS Power Max", "dBmV", "mdi:signal", False),
            ("ds_power_avg", "DS Power Avg", "dBmV", "mdi:signal", True),
            ("ds_snr_min", "DS SNR Min", "dB", "mdi:ear-hearing", True),
            ("ds_snr_max", "DS SNR Max", "dB", "mdi:ear-hearing", True),
            ("ds_snr_avg", "DS SNR Avg", "dB", "mdi:ear-hearing", True),
            ("ds_correctable_errors", "DS Correctable Errors", None, "mdi:alert-circle-check", True),
            ("ds_uncorrectable_errors", "DS Uncorrectable Errors", None, "mdi:alert-circle", True),
            ("us_total", "Upstream Channels", None, "mdi:arrow-up-bold", False),
            ("us_power_min", "US Power Min", "dBmV", "mdi:signal", False),
            ("us_power_max", "US Power Max", "dBmV", "mdi:signal", False),
            ("us_power_avg", "US Power Avg", "dBmV", "mdi:signal", True),
            ("health_details", "DOCSIS Details", None, "mdi:information", True),
        ]

        count = 0
        for key, name, unit, icon, enabled in summary_sensors:
            topic = f"{self.ha_prefix}/sensor/docsight/{key}/config"
            config = {
                "name": name,
                "unique_id": f"docsight_{key}",
                "state_topic": f"{self.topic_prefix}/{key}",
                "icon": icon,
                "device": device,
                "entity_category": "diagnostic",
                "enabled_by_default": enabled,
                **avail,
            }
            if unit:
                config["unit_of_measurement"] = unit
                config["state_class"] = "measurement"
            self.client.publish(topic, json.dumps(config), retain=True)
            count += 1

        # --- Health as binary_sensor with device_class=problem ---
        health_topic = f"{self.ha_prefix}/binary_sensor/docsight/health/config"
        health_config = {
            "name": "DOCSIS Health",
            "unique_id": "docsight_health",
            "state_topic": f"{self.topic_prefix}/health",
            "value_template": "{{ 'ON' if value not in ['Good', 'good'] else 'OFF' }}",
            "device_class": "problem",
            "icon": "mdi:heart-pulse",
            "device": device,
            "entity_category": "diagnostic",
            "json_attributes_topic": f"{self.topic_prefix}/health/attributes",
            **avail,
        }
        self.client.publish(health_topic, json.dumps(health_config), retain=True)
        count += 1

        # --- DOCSight Status as binary_sensor with device_class=running ---
        status_topic = f"{self.ha_prefix}/binary_sensor/docsight/status/config"
        status_config = {
            "name": "Status",
            "unique_id": "docsight_status",
            "state_topic": self._status_topic,
            "payload_on": "online",
            "payload_off": "offline",
            "device_class": "running",
            "icon": "mdi:monitor-eye",
            "device": device,
            "entity_category": "diagnostic",
        }
        self.client.publish(status_topic, json.dumps(status_config), retain=True)
        count += 1

        # --- Gaming Quality sensors ---
        gaming_sensors = [
            ("gaming_quality_score", "Gaming Quality Score", "%", "mdi:gamepad-variant", "measurement"),
            ("gaming_quality_grade", "Gaming Quality Grade", None, "mdi:gamepad-variant", None),
        ]
        for key, name, unit, icon, state_class in gaming_sensors:
            topic = f"{self.ha_prefix}/sensor/docsight/{key}/config"
            config = {
                "name": name,
                "unique_id": f"docsight_{key}",
                "state_topic": f"{self.topic_prefix}/{key}",
                "icon": icon,
                "device": device,
                "entity_category": "diagnostic",
                **avail,
            }
            if unit:
                config["unit_of_measurement"] = unit
            if state_class:
                config["state_class"] = state_class
            self.client.publish(topic, json.dumps(config), retain=True)
            count += 1

        log.info("Published HA discovery for %d sensors", count)

    def publish_channel_discovery(self, ds_channels, us_channels, device_info=None):
        """Publish HA MQTT Auto-Discovery for per-channel sensors."""
        device = self._build_device(device_info)
        avail = self._availability()

        count = 0
        for ch in ds_channels:
            ch_id = ch["channel_id"]
            obj_id = f"ds_ch{ch_id}"
            topic = f"{self.ha_prefix}/sensor/docsight/{obj_id}/config"
            config = {
                "name": f"DS Channel {ch_id}",
                "unique_id": f"docsight_{obj_id}",
                "state_topic": f"{self.topic_prefix}/channel/{obj_id}",
                "value_template": "{{ value_json.power }}",
                "json_attributes_topic": f"{self.topic_prefix}/channel/{obj_id}",
                "json_attributes_template": "{{ value_json | tojson }}",
                "unit_of_measurement": "dBmV",
                "state_class": "measurement",
                "icon": "mdi:arrow-down-bold",
                "device": device,
                "entity_category": "diagnostic",
                "enabled_by_default": False,
                **avail,
            }
            self.client.publish(topic, json.dumps(config), retain=True)
            count += 1

            # SNR sensor for this channel
            snr_obj_id = f"ds_ch{ch_id}_snr"
            snr_topic = f"{self.ha_prefix}/sensor/docsight/{snr_obj_id}/config"
            snr_config = {
                "name": f"DS Channel {ch_id} SNR",
                "unique_id": f"docsight_{snr_obj_id}",
                "state_topic": f"{self.topic_prefix}/channel/ds_ch{ch_id}",
                "value_template": "{{ value_json.snr }}",
                "unit_of_measurement": "dB",
                "state_class": "measurement",
                "icon": "mdi:ear-hearing",
                "device": device,
                "entity_category": "diagnostic",
                "enabled_by_default": False,
                **avail,
            }
            self.client.publish(snr_topic, json.dumps(snr_config), retain=True)
            count += 1

        for ch in us_channels:
            ch_id = ch["channel_id"]
            obj_id = f"us_ch{ch_id}"
            topic = f"{self.ha_prefix}/sensor/docsight/{obj_id}/config"
            config = {
                "name": f"US Channel {ch_id}",
                "unique_id": f"docsight_{obj_id}",
                "state_topic": f"{self.topic_prefix}/channel/{obj_id}",
                "value_template": "{{ value_json.power }}",
                "json_attributes_topic": f"{self.topic_prefix}/channel/{obj_id}",
                "json_attributes_template": "{{ value_json | tojson }}",
                "unit_of_measurement": "dBmV",
                "state_class": "measurement",
                "icon": "mdi:arrow-up-bold",
                "device": device,
                "entity_category": "diagnostic",
                "enabled_by_default": False,
                **avail,
            }
            self.client.publish(topic, json.dumps(config), retain=True)
            count += 1

        log.info("Published HA discovery for %d per-channel sensors", count)

    def publish_data(self, analysis, gaming_index=None):
        """Publish all DOCSIS data via MQTT."""
        summary = analysis["summary"]
        ds_channels = analysis["ds_channels"]
        us_channels = analysis["us_channels"]

        # Summary sensors
        health_issues = summary.get("health_issues", [])
        for key, value in summary.items():
            if key == "health_issues":
                continue
            self.client.publish(
                f"{self.topic_prefix}/{key}", str(value), retain=True
            )

        # Health details (human-readable summary of issues)
        details = ", ".join(_ISSUE_LABELS.get(i, i) for i in health_issues)
        self.client.publish(
            f"{self.topic_prefix}/health_details",
            details or "No issues",
            retain=True,
        )

        # Health attributes
        attrs = {"last_update": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.client.publish(
            f"{self.topic_prefix}/health/attributes",
            json.dumps(attrs),
            retain=True,
        )

        # Per-channel data
        for ch in ds_channels:
            ch_id = ch["channel_id"]
            payload = {
                "power": ch["power"],
                "frequency": ch["frequency"],
                "modulation": ch["modulation"],
                "snr": ch["snr"],
                "correctable_errors": ch["correctable_errors"],
                "uncorrectable_errors": ch["uncorrectable_errors"],
                "docsis_version": ch["docsis_version"],
                "health": ch["health"],
            }
            self.client.publish(
                f"{self.topic_prefix}/channel/ds_ch{ch_id}",
                json.dumps(payload),
                retain=True,
            )

        for ch in us_channels:
            ch_id = ch["channel_id"]
            payload = {
                "power": ch["power"],
                "frequency": ch["frequency"],
                "modulation": ch["modulation"],
                "multiplex": ch.get("multiplex", ""),
                "docsis_version": ch["docsis_version"],
                "health": ch["health"],
            }
            self.client.publish(
                f"{self.topic_prefix}/channel/us_ch{ch_id}",
                json.dumps(payload),
                retain=True,
            )

        # Gaming Quality Index
        for field in ("score", "grade"):
            self.client.publish(
                f"{self.topic_prefix}/gaming_quality_{field}",
                str(gaming_index[field]) if gaming_index else "",
                retain=True,
            )

        log.info(
            "Published data: DS=%d US=%d Health=%s",
            len(ds_channels), len(us_channels), summary.get("health", "?"),
        )
