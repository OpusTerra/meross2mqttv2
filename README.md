# meross2mqtt v2

Meross MQTT bridge for OpenHAB 3 on Linux

Using excellent Python library MerossIot from albertogeniola
https://github.com/albertogeniola/MerossIot

and the original script code from daJoe Johannes R
Meross: python library with mqtt
https://community.openhab.org/t/meross-python-library-with-mqtt/83362

extensively inspired by excellent code from dmorlock Daniel Morlock
https://gitlab.awesome-it.de/daniel.morlock/meross-bridge

Here is an upgraded version of the script for Python3.9 using MerossIot V 0.4 Python3.9 with async fucntions
Please refer to sample_meross2mqttV2.service as an example on how to use this application as a service

## Changelog

#### 2.4

### Compatibility
- ** using latest MerossIot 0.4.10.4
- **paho-mqtt 2.x support**: `mqtt.Client` now passes the required `callback_api_version`. Uses `CallbackAPIVersion.VERSION2`, so there is no deprecation warning.
- **Callback signatures updated for VERSION2**:
  - `on_connect(client, userdata, flags, reason_code, properties)`
  - `on_disconnect(client, userdata, disconnect_flags, reason_code, properties)`
- **requirements.txt**:
  - `paho-mqtt>=2.0,<3.0`
  - `meross-iot>=0.4.7.3`
  - Removed the duplicate `requests` entry.
  - Removed the unused `timeloop`.

### Fixed
- **Constant "Unexpected MQTT disconnect" loop**:
  - The MQTT client ID is now `<mqtt-ident>-bridge`, which avoids a conflict with other clients using the same ID.
  - Removed the manual `reconnect()` that fought paho's automatic reconnection.
  - Added `reconnect_delay_set(1, 30)`.
- **Callback registration**: all callbacks, including `on_connect`, are set before connecting.
- **`stop()` crash after a failed startup**: `stop()` now checks that the client, manager and API objects exist before using them.
- **`handle_message`**:
  - Handles the list returned by `find_devices()`, including an empty list when the device is offline.
  - Channel lookup by name uses `channel.name` (MerossIot 0.4+) instead of the old `devName` dict key.
- **Hardcoded `meross/` topic prefix**: replaced by `--mqtt-ident` in subscriptions and published topics.
- **Invalid `log.error(..., sys.exc_info()[0])` calls**: replaced by `log.exception(...)`, so full tracebacks appear in the log.
- **Bare `except:` on Meross login**: now logs the real cause before exiting.
- **Control message handling**: topics with a single segment no longer raise an `IndexError`.

### Improved
- **MQTT reconnection**:
  - `on_connect` re-publishes the online state and re-subscribes to all topics on every (re)connection. Subscriptions are lost with `clean_session=True`.
  - Uses `connect_async` + `loop_start`, so the bridge retries if the broker is not yet available.
- **Shutdown**: waits (up to 2 s) for the offline message to be sent before disconnecting.
- **`subscribe_broker`**: a failing device (hub, sensor without `is_on()`, timeout) no longer prevents the other devices from being set up.
- **Latency**: the consumer loop polls every 0.1 s instead of 1 s, so OpenHAB commands are handled faster.
- **`event_handler`**: `manager` is now optional, so it works whether the library passes 2 or 3 arguments.

### Added
- `CONTROL_LIGHT` push notifications now re-publish the device state to MQTT. Changes made from the Meross app (on/off, colour) are reflected in OpenHAB.
- 
#### 2.3

- This version breaks backward compatibility with Meross LOGIN method. When upgrading to this version, 
make sure to pass the new api_base_url as a parameter --api_base_url
    - Asia-Pacific: "iotx-ap.meross.com"
    - Europe: "iotx-eu.meross.com"
    - US: "iotx-us.meross.com".


