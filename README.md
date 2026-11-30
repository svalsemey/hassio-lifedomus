[![HACS Default](https://img.shields.io/badge/HACS-Default-blue?style=flat&logo=homeassistantcommunitystore&logoSize=auto)](https://my.home-assistant.io/redirect/hacs_repository/?owner=svalsemey&repository=hassio-lifedomus&category=plugin)
[![HACS Passing](https://github.com/svalsemey/hassio-lifedomus/actions/workflows/validate.yml/badge.svg)](https://github.com/svalsemey/hassio-lifedomus/actions/workflows/validate.yml)
[![Total Downloads](https://img.shields.io/github/downloads/svalsemey/hassio-lifedomus/total.svg)](https://github.com/svalsemey/hassio-lifedomus/releases)
[![Latest Release Downloads](https://img.shields.io/github/downloads/svalsemey/hassio-lifedomus/latest/total.svg)](https://github.com/svalsemey/hassio-lifedomus/releases/latest)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-orange?logo=buy-me-a-coffee)](https://www.buymeacoffee.com/sebastien_valsemey)

# Lifedomus for Home Assistant

Integration for the Delta Dore Lifedomus gateway.
It offers zero-configuration discovery, secure local communication, efficient coordinators, and an SSH-based push monitor for near real-time updates.

> Community project — not affiliated with or endorsed by Delta Dore S.A.

## Features

- Native config flow with automatic discovery (UDP multicast) and manual host fallback
- Automatic discovery (DHCP and periodic multicast probe): gateways are offered for setup, and entries follow the gateway when its IP address changes
- New devices added to the gateway are picked up automatically, without reloading the entry
- Per-site and per-user selection with authentication
- Optional 6-digit alarm access code management (with verification and reconfigure flow)
- Reauthentication flow when the gateway rejects the stored password, and reconfiguration flow to change the gateway host
- Diagnostics download (config entry and per device) including the raw XML returned by the gateway
- Manual removal of devices no longer reported by the gateway
- Local push (SSH tunnel + XML dispatcher) to minimize polling where possible
- Supported platforms:
  - Binary Sensor: detectors, heat demand indicators, alarm boolean states with fault attributes, and hub Internet access
  - Button: native push buttons and alarm action buttons (Full arming, Stop, Acknowledge events)
  - Climate: thermostats (direct setpoint, 6-position and heat mode presets, on/off regulation)
  - Cover: motors (shutters) with UP/DOWN/STOP and exact position
  - Light: RGBWW LED strips, dimmable and on/off devices
  - Sensor: raw measurement devices, heating manager energy consumption, alarm “Operating mode” sensors and hub system variables
  - Switch: alarm zones enable/disable
- Translations available (en, fr, and many others)
- iot_class: local_push (with a resilient SSH monitoring tunnel)

## Requirements

- Home Assistant 2026.11+
- Python 3.14+ (required by Home Assistant)
- Lifedomus gateway (reachable on your LAN for discovery)
- asyncssh >=2.14.2, <3.0.0 (installed automatically by Home Assistant)
- defusedxml >=0.7.1 (installed automatically by Home Assistant)

## Installation

### HACS

Use this link to directly go to the repository in HACS

[![Add this integration to Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=svalsemey&repository=hassio-lifedomus&category=integration)

or

1. In HACS, go to Integrations.
2. Search for **Lifedomus**.
3. Install the integration and restart Home Assistant.

### Manual
1. Copy the `custom_components/lifedomus` directory into your Home Assistant `config/custom_components` folder.
2. Restart Home Assistant.

No YAML configuration is required; everything is handled via the config flow.

## Configuration (Config Flow)

Step overview:
1. Discovery
   - The integration sends a UDP multicast probe and lists discovered gateways.
   - If none is found, you can enter a hostname or IP manually.
2. Site selection
   - The gateway UUID and version are validated.
   - Select a site available on the gateway.
3. User selection
   - Choose a user for the selected site (displayed by nickname).
4. Authentication
   - Enter the user’s password. The session is validated via the gateway.
5. Alarm code (optional)
   - If an alarm panel is detected on the site, you can provide a 6-digit access code:
     - Initial configuration: supplying a correct code enables alarm actions and faults.
     - Reconfigure flow: you can keep, update, or clear the stored code.

Errors are reported on the form so the input can be corrected; the flow only aborts when no action is possible (site already configured, no user on the site).

Automatic discovery:
- Home Assistant's DHCP discovery recognizes the network interface of the gateway hardware, including before any entry exists. Other devices built on the same hardware are checked through the gateway API and silently skipped.
- While at least one entry is configured, the integration also repeats the multicast probe at startup and every 15 minutes, which covers gateways with a static IP address.
- A gateway that is not configured yet is shown under *Discovered* in Settings → Devices & services; confirming it continues with the site selection. It can also be ignored.
- When a configured gateway is found at a new IP address, its entries are updated and reloaded automatically; no reconfiguration is needed. Entries configured with a hostname are left unchanged, since name resolution already follows the gateway.

Afterwards:
- **Reauthenticate**: offered automatically when the gateway rejects the stored password.
- **Reconfigure**: change the gateway host manually (e.g. when multicast is blocked) and keep, replace or clear the alarm code.
- **Download diagnostics**: available on the integration entry and on each device; secrets, the gateway IP address and its UUID are redacted, including inside the raw XML and error messages.
- **Delete device**: available for devices the gateway no longer reports.

## Data updates

- The push monitor (see below) delivers device changes in near real time.
- Each device category is additionally polled every 60 seconds as a fallback.
- Devices added to the gateway are detected by this polling and their entities are created automatically.
- Following Home Assistant guidelines, the polling interval is not configurable. To use a
  different rhythm, disable polling in the system options of the entry
  (Settings → Devices & services → Lifedomus → ⋮ → System options → *Enable polling for updates*)
  and create an automation calling `homeassistant.update_entity` on the entities of interest:

```yaml
automation:
  - alias: "Lifedomus refresh"
    triggers:
      - trigger: time_pattern
        minutes: "/5"
    actions:
      - action: homeassistant.update_entity
        target:
          entity_id: climate.living_room
```

## Entities and Capabilities

- Binary Sensor
  - Detectors (category CLSID-DEVC-S-DT) with robust boolean parsing
  - Heat demand indicators (CLSID-DEVC-A-CC15): read-only `heat` binary sensor fed by the shared climate coordinator
  - Alarm boolean states (mapping from CLSID states), with state-dependent icons and extra attributes (fault objects) when authorized
    - Warning states (battery, power, SIM card, tampering, unreachable products, …) are diagnostic entities
  - Hub Internet access (connectivity), diagnostic entity

- Button
  - Native push buttons (CLSID-DEVC-A-PC), action: `CLSID-ACTION-PUSH`
  - Alarm buttons per device (CLSID-DEVC-S-PR):
    - Full arming: `CLSID-ACTION-ALARM-FULL-ARMING`
    - Stop: `CLSID-ACTION-ALARM-STOP`
    - Acknowledge events: `CLSID-ACTION-ALARM-ACKNOWLEDGE-EVENTS`

- Climate (Thermostats)
  - Capabilities are detected per device from its actions:
    - Direct setpoint: `CLSID-ACTION-VALUE` on `…-VA-GENERALCONST`, limits read from the action descriptor (step: 0.5°C)
    - 6-position presets (`…-VA-SETPOINT-6POS`): Away / Comfort / Eco; STOP translates to HVAC OFF
    - Heat mode presets (`…-VA-HEATMODE`, KNX room thermostats): Away (frost) / Home (reduced) / Eco / Comfort; no off position
    - On/off switch (`CLSID-DEVC-PROP-THERMOSTAT-REGULATION-SW` on virtual thermostats, `…-ENVIRONMENTTHERMOSTAT-STOP` on direct setpoint devices)
  - HVAC OFF and `turn_on`/`turn_off` are only offered when the device can actually be switched off; otherwise the entity is heat-only
  - On preset-based devices the reported setpoint is the one of the active preset and changes when the preset changes
  - Heat demand indicators (CLSID-DEVC-A-CC15) are not climate entities; see Binary Sensor

- Cover (Shutters/Motors)
  - UP/DOWN/STOP and exact position
  - Position mapping inverted between HA and Lifedomus (HA 100% open = Lifedomus 0%)

- Light
  - RGBWW LED strips: switch on `CLSID-DEVC-PROP-LEDRGB-SW`, per-channel levels (R/G/B/CW/WW) via `CLSID-ACTION-VALUE` on `CLSID-DEVC-PROP-LEDRGB-VA-*`
    - The warm-white channel is never written at 0 (floored to 1): the gateway treats a zero warm-white level as a switch-off command, which saturated colours from the Home Assistant colour picker would otherwise trigger
  - Dimmable: value action on `CLSID-DEVC-PROP-DIMMER-VA-POS`
  - On/off: TOR switch on `CLSID-DEVC-PROP-TOR-SW`
  - When the gateway reports no power state, the light state is unknown and both turn on and turn off controls are offered

- Sensor
  - Raw measurement devices in category CLSID-DEVC-M-CS (value + unit)
  - Heating manager energy consumption (CLSID-DEVC-M-CP13): cumulative total in Wh from `Mobile/GetTotalDataValue`, usable in the Energy dashboard; the measurement date and the value and date of the last reset are exposed as attributes
  - Alarm Operating mode as an enumerated sensor (Disarmed, Partially armed, All zones armed, Maintenance mode) with a mode-dependent icon; an unrecognized mode is reported as unknown
  - Hub system variables as diagnostic entities: uptime, plus date, time, sun position and sun times (disabled by default)

- Switch
  - Alarm zone enable/disable with `CLSID-ACTION-ALARM-ZONE-ENABLE` / `…-DISABLE`

## Local Push Monitor

- Establishes an SSH connection using the gateway’s SecureConnect key for user `ld-remote` on port 51023.
- Opens a direct TCP channel to `ld-remote:8090` and consumes XML notifications.
- Validates and throttles notifications, then triggers targeted per-device coordinator refreshes.
- This reduces latency and polling overhead for supported states.

## Known limitations

- New alarm zones or alarm states reported by an existing alarm panel appear after a reload of the entry; new devices are added automatically.
- A device deleted from its device page while missing from the gateway reappears only after a reload of the entry if the gateway reports it again.
- The periodic multicast probe only runs while at least one entry is configured; DHCP discovery does not have this limitation.
- Alarm actions (arming, stop, acknowledge, zone switches) require the 6-digit access code to be stored; without it they fail with an error.
- Partial arming is not exposed.
- The push monitor needs TCP port 51023 of the gateway to be reachable; when it is not, updates rely on polling only.
- The gateway uses a self-signed TLS certificate; certificate verification is disabled.
- Audio/video, ventilation, water treatment, generic actuators and scene devices are not exposed.

## Removing the integration

1. Go to Settings → Devices & services → Lifedomus.
2. Open the ⋮ menu of the entry and select *Delete*.

All devices and entities of the entry are removed. Nothing is changed on the gateway; the session opened by Home Assistant simply expires.

## Security and Privacy

- Communication stays within your LAN; no third-party cloud involved.
- Sensitive data stored by Home Assistant:
  - Site key, user key, and password used to obtain a session key.
  - Optional alarm access code (6 digits) if you choose to store it.
- Do not expose your Lifedomus gateway or Home Assistant instance directly to the internet.
- The gateway identity is checked through its UUID before an entry follows a new IP address; as the gateway certificate is self-signed and not verified, keep the gateway on a trusted network.
- The SSH key for monitoring is fetched from the gateway SecureConnect endpoint and used only for the monitoring tunnel.

## Troubleshooting

- Discovery not finding gateways:
  - Ensure the DHCP discovery of Home Assistant is enabled (part of the default configuration) and that multicast traffic is not blocked on your network.
  - Use manual host entry as a fallback.
- Authentication failures:
  - Double-check user credentials and gateway reachability.
- Alarm code denied:
  - The gateway must grant USER-level access for the provided code.
- Logs:
  - Enable debug logging for the integration to assist diagnosis.
- Reporting a problem:
  - Download the diagnostics (Settings → Devices & services → Lifedomus → ⋮ → *Download diagnostics*, or from a device page) and attach the file to the issue; secrets, the gateway IP address and its UUID are redacted, including inside the raw XML and error messages.

Example logger configuration in Home Assistant:
```yaml
logger:
  default: info
  logs:
    custom_components.lifedomus: debug
```

## Translations

Includes English, French, and many additional locales. Key UI strings cover:
- Discovery flow (gateway, manual host)
- Site and user selection
- Authentication
- Alarm code with verification and reconfigure semantics
- Entity names and states (including alarm operating modes and booleans)

## Acknowledgments

- Delta Dore Lifedomus protocol and device categories
- Home Assistant community and reviewers

## License

MIT — see [LICENSE](./LICENSE).

## Issue Tracking

Please use GitHub Issues and fill in the provided templates for bug reports and feature requests.
