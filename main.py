import os
import signal
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

from atlantis_core import (
    AtlantisLogger,
    build,
    build_availability_offline,
    build_availability_online,
    build_availability_topic,
    build_telemetry_topic,
    effective_retain,
)
from atlantis_core.mqtt_auth import apply_auth

from ups_mqtt.adapters.mqtt.mqtt_publisher import MqttPublisher, Topics
from ups_mqtt.adapters.nut.nut_adapter import NutAdapter
from ups_mqtt.application.ups_service import poll_and_publish, publish_ups_availability
from ups_mqtt.config import get_settings

# Container/service subjects are always group=global/edge_node=infra
# (identity.md §5) — this is this BRIDGE PROCESS's own mission, a governed
# constant rather than a per-deployment choice, and is deliberately distinct
# from settings.mqtt_edge_node_id, which is the bridged UPS's own mission
# ("power"). See mqtt.md §3.2.8 for the two resulting availability topics.
BRIDGE_EDGE_NODE_ID = "infra"

# ---------------------------------------------------------------------------
# State shared between callbacks and main loop
# ---------------------------------------------------------------------------

_connected = False
_shutdown = threading.Event()
_logger = None  # set in main() after MQTT client is ready


# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------

def _get_network_info() -> tuple[str, str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        ip = "0.0.0.0"
    mac = hex(uuid.getnode())[2:].zfill(12)
    return ip, mac


# ---------------------------------------------------------------------------
# MQTT client
# ---------------------------------------------------------------------------

def build_client(settings, avail_topic: str, fw_version: str, client_factory=None):
    """Create the paho client: callbacks, LWT and broker credentials.

    Everything here must be set before the first ``connect()``. paho keeps the
    credentials and the Will for its own automatic reconnects. ``apply_auth``
    leaves the client anonymous when ATL_MQTT_USERNAME is unset (the brokers
    refuse that since PLAT-197 T6), and raises when a username comes without a
    password (PLAT-197).
    """
    factory = client_factory or (lambda: mqtt.Client(mqtt.CallbackAPIVersion.VERSION2))
    client = factory()
    client.on_connect = _make_on_connect(avail_topic, fw_version)
    client.on_disconnect = _make_on_disconnect()
    # qos=1 here is intentional (CORE-050): this is LWT registration, not a
    # runtime publish. paho-mqtt implements it correctly, and it costs nothing
    # extra — the broker delivers it once, on disconnect. See
    # docs/standards/mqtt.md §3.2.2.
    client.will_set(
        avail_topic, build_availability_offline(), qos=1,
        retain=effective_retain(avail_topic),
    )
    apply_auth(client, settings)
    return client


# ---------------------------------------------------------------------------
# MQTT callbacks
# ---------------------------------------------------------------------------

def _make_on_connect(avail_topic: str, fw_version: str):
    def on_connect(client, userdata, flags, reason_code, properties):
        global _connected
        if reason_code == 0:
            _connected = True
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            ip, mac = _get_network_info()
            birth = build_availability_online(ts, ip=ip, fw=fw_version, mac=mac, spec="1.31")
            info = client.publish(avail_topic, birth, qos=0, retain=effective_retain(avail_topic))
            if _logger:
                if info.rc == mqtt.MQTT_ERR_SUCCESS:
                    _logger.info("Connected to MQTT broker", extra={"subsystem": "mqtt"})
                else:
                    _logger.error(
                        f"Connected to MQTT broker but birth publish to {avail_topic} "
                        f"did not reach it (rc={info.rc!r})",
                        extra={"subsystem": "mqtt"},
                    )
        else:
            if _logger:
                _logger.error(
                    f"MQTT connection refused: reason_code={reason_code}",
                    extra={"subsystem": "mqtt"},
                )
    return on_connect


def _make_on_disconnect():
    def on_disconnect(client, userdata, flags, reason_code, properties):
        global _connected
        _connected = False
        if _logger and not _shutdown.is_set():
            _logger.warning("Disconnected from MQTT broker", extra={"subsystem": "mqtt"})
    return on_disconnect


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

def _handle_sigterm(signum, frame):
    _shutdown.set()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    global _connected, _logger

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    settings = get_settings()

    group = settings.atl_group_id
    edge_node = settings.mqtt_edge_node_id      # the bridged UPS's mission (e.g. "power")
    device = settings.atl_device_id             # this BRIDGE PROCESS's own identity (e.g. "ups-mqtt")
    ups_device = settings.ups_device_id         # the bridged UPS's own identity (e.g. "apc-smartups750")
    fw_version = settings.fw_version

    # Pre-build topics. battery/status/ups_availability describe the UPS
    # itself (identity.md §2.2); availability describes this bridge process
    # (PLAT-244) — note the different edge_node_id between the two.
    topics = Topics(
        battery=build_telemetry_topic(group, edge_node, ups_device, "battery"),
        status=build(group, "state", edge_node, ups_device, "ups", "status"),
        availability=build_availability_topic(group, BRIDGE_EDGE_NODE_ID, device),
        ups_availability=build_availability_topic(group, edge_node, ups_device),
    )

    avail_topic = topics.availability

    # ATLANTIS_EDGE_NODE_ID feeds AtlantisLogger's OTel resource.edge_node.id
    # attribute (identity.md §5). Log records describe this bridge process, so
    # they take the governed BRIDGE_EDGE_NODE_ID like the availability topic
    # above, not the deployment env, which wires in the UPS's mission ("power")
    # for this var. Mirrors atlantis-shelly-bridge (PLAT-245).
    os.environ["ATLANTIS_EDGE_NODE_ID"] = BRIDGE_EDGE_NODE_ID

    # Bootstrap logger — stdout only until broker is connected
    _logger = AtlantisLogger.configure(
        service_name=settings.atl_service_name,
        device_id=device,
        group_id=group,
    )
    _logger.info("Starting UPS to MQTT bridge", extra={"subsystem": "boot"})

    client = build_client(settings, avail_topic, fw_version)
    if settings.atl_mqtt_username:
        _logger.info(
            f"MQTT auth: connecting as user {settings.atl_mqtt_username!r}",
            extra={"subsystem": "mqtt"},
        )
    else:
        _logger.info("MQTT auth: none configured, connecting anonymously", extra={"subsystem": "mqtt"})

    # Initial broker connection with exponential backoff
    backoff = 1
    while not _shutdown.is_set():
        try:
            _logger.info(
                f"Connecting to MQTT broker at {settings.mqtt_host}:{settings.mqtt_port}",
                extra={"subsystem": "mqtt"},
            )
            client.connect(settings.mqtt_host, settings.mqtt_port, keepalive=60)
            client.loop_start()
            # Re-configure logger with MQTT handler now that client is available
            _logger = AtlantisLogger.configure(
                service_name=settings.atl_service_name,
                device_id=device,
                group_id=group,
                mqtt_client=client,
            )
            break
        except Exception as e:
            _logger.error(
                f"Could not connect to broker: {e} — retrying in {backoff}s",
                extra={"subsystem": "mqtt"},
            )
            _shutdown.wait(backoff)
            backoff = min(backoff * 2, 60)

    if _shutdown.is_set():
        sys.exit(0)

    # Instantiate adapters
    port = NutAdapter(settings.ups_name, settings.ups_host, settings.ups_port,
        timeout_s=settings.ups_upsc_timeout_s,
    )
    publisher = MqttPublisher(client, topics)

    # Main loop
    while not _shutdown.is_set():
        if not _connected:
            # Don't call client.reconnect() here (PLAT-257): loop_start() already
            # runs loop_forever(), which retries the connection itself on every
            # drop (reconnect_on_failure=True is the paho default). Calling
            # reconnect() again from this thread races that background thread on
            # the same Client's unsynchronized socket/queue state — reconnect()
            # closes and replaces self._sock and clears self._out_packet with no
            # lock — and can leave qos=0 publishes silently written to a socket
            # object the network thread has already superseded. Just wait for
            # on_connect to flip _connected back on its own.
            _logger.warning("Broker disconnected, waiting for automatic reconnect", extra={"subsystem": "mqtt"})
            _shutdown.wait(1)
            continue

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        reading = poll_and_publish(port, publisher, _logger, ts)

        # The UPS's own availability (PLAT-244) — not LWT-backed, so it must
        # be driven explicitly from each poll's outcome (mqtt.md §3.2.8).
        ip, mac = _get_network_info()
        publish_ups_availability(reading, publisher, ts, ip=ip, fw_version=fw_version, mac=mac)

        if reading is None:
            _shutdown.wait(settings.sample_rate_offline)
        else:
            sample_rate = settings.sample_rate_online if reading.is_online() else settings.sample_rate_offline
            _shutdown.wait(sample_rate)

    # Graceful shutdown
    _logger.info("Shutting down gracefully", extra={"subsystem": "shutdown"})
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    import json
    offline_payload = json.dumps({"status": "offline", "reason": "graceful_shutdown", "timestamp": ts})
    info = client.publish(avail_topic, offline_payload, qos=0, retain=effective_retain(avail_topic))
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        _logger.error(
            f"Graceful shutdown publish to {avail_topic} did not reach broker (rc={info.rc!r})",
            extra={"subsystem": "shutdown"},
        )
    time.sleep(0.5)
    client.loop_stop()
    client.disconnect()
    _logger.info("Service stopped", extra={"subsystem": "shutdown"})


if __name__ == "__main__":
    main()
