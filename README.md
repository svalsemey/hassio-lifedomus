[![Marketplace Default](https://img.shields.io/badge/Marketplace-Default-blue?style=flat&logo=homeassistant&logoSize=auto)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=svalsemey&repository=hassio-lifedomus&category=integration)
[![Validate](https://github.com/svalsemey/hassio-lifedomus/actions/workflows/validate.yml/badge.svg)](https://github.com/svalsemey/hassio-lifedomus/actions/workflows/validate.yml)
[![Total Downloads](https://img.shields.io/github/downloads/svalsemey/hassio-lifedomus/total.svg)](https://github.com/svalsemey/hassio-lifedomus/releases)
[![Latest Release Downloads](https://img.shields.io/github/downloads/svalsemey/hassio-lifedomus/latest/total.svg)](https://github.com/svalsemey/hassio-lifedomus/releases/latest)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-orange?logo=buy-me-a-coffee)](https://www.buymeacoffee.com/sebastien_valsemey)

# Lifedomus for Home Assistant

Integration for the Delta Dore Lifedomus gateway.
It offers zero-configuration discovery, secure local communication, efficient coordinators, and an SSH-based push monitor for near real-time updates.

> Community project — not affiliated with or endorsed by Delta Dore S.A.

## Use cases

The Lifedomus gateway drives the Delta Dore devices of the home: heating, shutters, lights and alarm. With this integration, Home Assistant can:

- Control heating, shutters and lights from the same dashboards and voice assistants as the rest of the home, including devices of other brands.
- Combine Delta Dore devices with other integrations: close the shutters when the weather forecast announces strong wind, or lower the heating when a window sensor of another brand reports an open window.
- Follow the energy consumed by the heating, as measured by a heating manager, in the energy dashboard next to electricity and gas.
- Send a notification when the alarm goes off, when an entrance is still open as everybody leaves, or when an alarm product reports a low battery or a power failure.
- Arm the alarm based on the presence of the household, and adapt heating and shutters to its operating mode.
- Keep an eye on the gateway itself: its Internet access and uptime are exposed as diagnostic entities.

Ready-to-use automations are given in [Examples](#examples).

## Features

- Native config flow with automatic discovery (UDP multicast) and manual host fallback
- Automatic discovery (DHCP and periodic multicast probe): gateways are offered for setup, and entries follow their gateway, recognized by its certificate, when its IP address changes
- New devices added to the gateway are picked up automatically, without reloading the entry
- Per-site and per-user selection with authentication
- Optional 6-digit alarm access code management (with verification and reconfigure flow)
- Reauthentication flow when the gateway rejects the stored password, and reconfiguration flow to change the gateway host
- Diagnostics download (config entry and per device) including the raw XML returned by the gateway, the push notifications received, and a report of the devices not supported yet
- Gateway identity pinning: the TLS certificate and SSH host key of the gateway are recorded on first contact and required afterwards, with a repair flow to accept the new identity of a reset or replaced gateway
- Gateway replacement: once the backup is restored on another gateway, the entry follows it with its devices, entities and history
- Manual removal of devices no longer reported by the gateway
- Local push (SSH tunnel + XML dispatcher) for near real-time updates, with polling as a fallback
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
- asyncssh >=2.24.0, <3.0.0 (installed automatically by Home Assistant)
- defusedxml >=0.7.1 (installed automatically by Home Assistant)

## Installation

### Marketplace

1. Go to **Settings → Marketplace** and search for **Lifedomus**.
2. Install the integration and restart Home Assistant.

You can also open the integration in the Marketplace directly:

[![Open your Home Assistant instance and open the repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=svalsemey&repository=hassio-lifedomus&category=integration)

### Manual
1. Copy the `custom_components/lifedomus` directory into your Home Assistant `config/custom_components` folder.
2. Restart Home Assistant.

No YAML configuration is required; everything is handled via the config flow.

## Configuration (Config Flow)

Step overview:
1. Discovery
   - The integration sends a UDP multicast probe and lists discovered gateways.
   - If your gateway is not found, enter its address: an IP address or a hostname. You can also paste its URL: only the host is kept.
2. Site selection
   - The gateway UUID and version are validated, and its certificate is recorded (see [Security and Privacy](#security-and-privacy)).
   - Select a site available on the gateway.
3. User selection
   - Choose a user for the selected site (displayed by nickname).
4. Authentication
   - Enter the user’s password. The session is validated via the gateway.
5. Alarm code (optional)
   - If an alarm panel is detected on the site, or if the gateway does not say whether there is one, you can provide a 6-digit access code, checked by the gateway:
     - Initial configuration: supplying a correct code enables alarm actions and faults.
     - Without code, the alarm buttons and the zone switches are unavailable: they cannot be pressed or toggled, and calling them from an automation or a script has no effect. The alarm warnings still report their state, without listing the products concerned.
     - Reconfigure flow: you can keep, update, or clear the stored code; the alarm buttons and zone switches follow once the entry is reloaded.

Errors are reported on the form so the input can be corrected; the flow only aborts when nothing can be corrected, for example when the site is already configured or has no user.

Automatic discovery:
- Home Assistant's DHCP discovery recognizes the network interface of the gateway hardware, including before any entry exists. Other devices built on the same hardware are checked through the gateway API and silently skipped.
- While at least one entry is configured, the integration also repeats the multicast probe at startup and every 15 minutes, which covers gateways with a static IP address. The probe leaves through every network adapter enabled in Settings → System → Network.
- A gateway that is not configured yet is shown under *Discovered* in Settings → Devices & services; confirming it continues with the site selection. It can also be ignored.
- When a configured gateway is found at a new IP address with its recorded certificate, its entries are updated and reloaded automatically; no reconfiguration is needed. Entries configured with a hostname are left unchanged, since name resolution already follows the gateway.
- A gateway both moved and reset or replaced must be reconfigured, so that the password is never sent to an unknown device.

Afterwards:
- **Reauthenticate**: offered automatically when the gateway rejects the stored password. The user concerned is named.
- **Reconfigure**: change the gateway host manually (e.g. when multicast is blocked) and keep, replace or clear the alarm code.
  - When the gateway presents another certificate, it is shown with its SSH key, and the password is only sent to it once you confirm them.
  - When the gateway refuses the stored password, the new one is asked for.
- **Download diagnostics**: available on the integration entry and on each device; secrets, the gateway IP address, its UUID and its identity (certificate fingerprint and SSH host key) are redacted, including inside the raw XML and error messages.
- **Delete device**: available for devices the gateway no longer reports, while every device category can be read.

### Replacing the gateway

1. Restore the backup of the previous gateway on the new one.
2. If the new gateway keeps the address of the previous one, accept its identity from the repair shown in Settings → System → Repairs. Otherwise, use Settings → Devices & services → Lifedomus → ⋮ → *Reconfigure* with its new address.

The entry then follows the new gateway: the entities keep their identifiers, names, areas and history. This requires a gateway holding the site, the user and the devices of the previous one; a gateway without this site or this user is refused. If the backup holds another password, Home Assistant asks for it.

Do not add the new gateway as another entry: its site is already configured. If you did so with a version before 0.4.7, delete that other entry first.

## Entities and Capabilities

- Binary Sensor
  - Detectors (category CLSID-DEVC-S-DT) with robust boolean parsing
  - Heat demand indicators (CLSID-DEVC-A-CC15): read-only `heat` binary sensor fed by the shared climate coordinator
  - Alarm boolean states (mapping from CLSID states), with state-dependent icons and extra attributes (fault objects) when authorized
    - When the alarm access code is stored, active warnings list the products concerned in an `items` attribute, with the keys `product_id`, `product_name`, `product_type` and `zone`; *Unacknowledged events* lists the events instead, with the non-empty fields among `date`, `label`, `product_name` and `comment`
    - Warning states (battery, power, SIM card, tampering, unreachable products, …) are diagnostic entities
  - Hub Internet access (connectivity), diagnostic entity

- Button
  - Native push buttons (CLSID-DEVC-A-PC), action: `CLSID-ACTION-PUSH`
  - Alarm buttons per device (CLSID-DEVC-S-PR), sent with the stored alarm code and unavailable without it:
    - Full arming: `CLSID-ACTION-ALARM-FULL-ARMING`
    - Stop: `CLSID-ACTION-ALARM-STOP`
    - Acknowledge events: `CLSID-ACTION-ALARM-ACKNOWLEDGE-EVENTS`

- Climate (Thermostats)
  - Capabilities are detected per device from its actions:
    - Direct setpoint: `CLSID-ACTION-VALUE` on `…-VA-GENERALCONST`, limits read from the action descriptor (step: 0.5°C)
    - 6-position presets (`…-VA-SETPOINT-6POS`): Away / Comfort / Eco; STOP translates to HVAC OFF
    - Heat mode presets (`…-VA-HEATMODE`, KNX room thermostats): Away (frost) / Home (reduced) / Eco / Comfort; no off position
    - On/off switch (`CLSID-DEVC-PROP-THERMOSTAT-REGULATION-SW`) on virtual thermostats, or off action only (`…-ENVIRONMENTTHERMOSTAT-STOP`) on direct setpoint devices
  - HVAC OFF, `turn_on`/`turn_off` and the presets are only offered when the device gives the matching actions; a device that cannot be switched off is heat-only
  - The state is unknown when a thermostat that can be switched off does not report whether it is on
  - `climate.set_temperature` also applies its `hvac_mode`, if any
  - A thermostat with neither an on action nor presets is turned on by sending its last temperature again. If this temperature is unknown, an error asks you to set one
  - A stopped thermostat that only resumes heating with a temperature does not show its last one: otherwise, a scene created while it is stopped would turn it on again
  - On preset-based devices the reported setpoint is the one of the active preset and changes when the preset changes
  - Heat demand indicators (CLSID-DEVC-A-CC15) are not climate entities; see Binary Sensor

- Cover (Shutters/Motors)
  - UP/DOWN/STOP and exact position
  - Position mapping inverted between HA and Lifedomus (HA 100% open = Lifedomus 0%)

- Light
  - RGBWW LED strips: switch on `CLSID-DEVC-PROP-LEDRGB-SW`, per-channel levels (R/G/B/CW/WW) via `CLSID-ACTION-VALUE` on `CLSID-DEVC-PROP-LEDRGB-VA-*`
    - The warm-white channel is never written at 0 (floored to 1): the gateway treats a zero warm-white level as a switch-off command, which saturated colours from the Home Assistant colour picker would otherwise trigger
    - A strip that is off keeps its last known colour, and setting only a brightness lights it with this colour. If Home Assistant restarts while the strip is off, the warm white of this colour is lost
  - Dimmable: value action on `CLSID-DEVC-PROP-DIMMER-VA-POS`
  - On/off: TOR switch on `CLSID-DEVC-PROP-TOR-SW`, including the generic toggle devices (CLSID-DEVC-A-EC10)
  - When the gateway reports no power state, the light state is unknown and both turn on and turn off controls are offered

- Sensor
  - Raw measurement devices in category CLSID-DEVC-M-CS (value + unit)
  - Heating manager energy consumption (CLSID-DEVC-M-CP13): cumulative total in Wh from `Mobile/GetTotalDataValue`, usable in the Energy dashboard; the measurement date and the value and date of the last reset are exposed as attributes
  - Alarm Operating mode as an enumerated sensor (Disarmed, Partially armed, All zones armed, Maintenance mode) with a mode-dependent icon; an unrecognized mode is reported as unknown
  - Hub system variables as diagnostic entities: uptime, plus date, time, sun position and sun times (disabled by default)

- Switch
  - Alarm zone enable/disable with `CLSID-ACTION-ALARM-ZONE-ENABLE` / `…-DISABLE`, sent with the stored alarm code and unavailable without it

## Examples

The examples use the entity IDs created for devices named *Alarm system*, *Living room* and *Living room shutter*, and a phone registered with the Home Assistant Companion app as *My phone*; replace them with your own, listed in Settings → Devices & services → Entities.

Each example is a complete automation: create a new automation, open the ⋮ menu, select *Edit in YAML* and paste it.

### Notify when the alarm goes off

Get a notification on your phone as soon as the alarm is triggered, wherever you are.

- **Trigger**: *Alarm system Alarm triggered* turns on
- **Action**: Notifications: Send a notification via mobile_app_my_phone

<details>
<summary>Example YAML configuration</summary>

```yaml
alias: "Notify when the alarm goes off"
triggers:
  - trigger: state
    entity_id: binary_sensor.alarm_system_alarm_triggered
    to: "on"
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Alarm"
      message: "The alarm has been triggered."
```

</details>

### Arm the alarm when everybody leaves

Arm the alarm when the last person of the household leaves home. If an entrance is still open, the alarm stays disarmed and a notification lists the open entrances instead. Arming requires the alarm access code to be stored; otherwise the *Full arming* button is unavailable and the automation arms nothing (see [Configuration](#configuration-config-flow)).

- **Trigger**: the *Home* zone changes to 0 persons
- **Condition**: *Alarm system Operating mode* is *Disarmed*
- **Action**: if *Alarm system Open entrances* is *Closed*, press *Alarm system Full arming*; otherwise, send a notification

<details>
<summary>Example YAML configuration</summary>

```yaml
alias: "Arm the alarm when everybody leaves"
triggers:
  - trigger: state
    entity_id: zone.home
    to: "0"
conditions:
  - condition: state
    entity_id: sensor.alarm_system_operating_mode
    state: "stop"
actions:
  - if:
      - condition: state
        entity_id: binary_sensor.alarm_system_open_entrances
        state: "off"
    then:
      - action: button.press
        target:
          entity_id: button.alarm_system_full_arming
    else:
      - action: notify.mobile_app_my_phone
        data:
          title: "Alarm not armed"
          message: >-
            Open entrances:
            {{ (state_attr('binary_sensor.alarm_system_open_entrances', 'items') or [])
               | map(attribute='product_name') | join(', ') }}
```

</details>

### Lower the heating while the alarm is armed

Switch a thermostat to the *Eco* preset when all zones of the alarm are armed, and back to *Comfort* when the alarm is disarmed. This applies to thermostats exposing presets (see [Entities and Capabilities](#entities-and-capabilities)).

- **Triggers**: *Alarm system Operating mode* changes to *All zones armed*, or from *All zones armed* to *Disarmed*
- **Action**: Climate: Set preset mode on *Living room*, *Eco* or *Comfort* depending on the trigger

<details>
<summary>Example YAML configuration</summary>

```yaml
alias: "Lower the heating while the alarm is armed"
triggers:
  - trigger: state
    entity_id: sensor.alarm_system_operating_mode
    to: "full_arming"
    id: "eco"
  - trigger: state
    entity_id: sensor.alarm_system_operating_mode
    from: "full_arming"
    to: "stop"
    id: "comfort"
actions:
  - action: climate.set_preset_mode
    target:
      entity_id: climate.living_room
    data:
      preset_mode: "{{ trigger.id }}"
```

</details>

### Close the shutters at sunset

Close the shutters every evening, 15 minutes after sunset, using the [Sun](https://www.home-assistant.io/integrations/sun/) integration.

- **Trigger**: Sun: sunset, with an offset of 15 minutes
- **Action**: Cover: Close on *Living room shutter*

<details>
<summary>Example YAML configuration</summary>

```yaml
alias: "Close the shutters at sunset"
triggers:
  - trigger: sun
    event: sunset
    offset: "00:15:00"
actions:
  - action: cover.close_cover
    target:
      entity_id: cover.living_room_shutter
```

</details>

### Notify when an alarm product needs attention

Get a notification when an alarm product reports a low battery, a power failure or a technical fault, with the products concerned. The products are listed only when the alarm access code is stored (see [Configuration](#configuration-config-flow)).

- **Trigger**: *Alarm system Battery status*, *Alarm system Power* or *Alarm system Technical fault* turns on
- **Action**: Notifications: Send a notification via mobile_app_my_phone, with the name of the warning and the products concerned

<details>
<summary>Example YAML configuration</summary>

```yaml
alias: "Notify when an alarm product needs attention"
triggers:
  - trigger: state
    entity_id:
      - binary_sensor.alarm_system_battery_status
      - binary_sensor.alarm_system_power
      - binary_sensor.alarm_system_technical_fault
    to: "on"
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Alarm warning"
      message: >-
        {{ trigger.to_state.name }}:
        {{ trigger.to_state.attributes.get('items', [])
           | map(attribute='product_name') | join(', ') }}
```

</details>

## Data updates

- The push monitor (see below) delivers device changes in near real time.
- Each device category and each enabled system variable is additionally polled every 60 seconds as a fallback.
- A device category that the gateway cannot give at startup does not keep the others from loading: its devices come with its first successful poll. When polling is disabled, the setup is retried until every category loads.
- Devices added to the gateway are detected by this polling and their entities are created automatically.
- Following Home Assistant guidelines, the polling interval is not configurable. To use a
  different rhythm, disable polling in the system options of the entry
  (Settings → Devices & services → Lifedomus → ⋮ → System options → *Enable polling for updates*)
  and create an automation calling `homeassistant.update_entity` on the entities of interest:

```yaml
alias: "Lifedomus refresh"
triggers:
  - trigger: time_pattern
    minutes: "/5"
actions:
  - action: homeassistant.update_entity
    target:
      entity_id: climate.living_room
```

## Local Push Monitor

- Establishes an SSH connection using the gateway’s SecureConnect key for user `ld-remote` on port 51023. The host key presented on the first connection is recorded and required afterwards; another key is refused, and the connection is retried until the recorded key is back or the new one is accepted.
- Opens a direct TCP channel to `ld-remote:8090` and consumes XML notifications.
- Refreshes the device or system variable named by each notification, whatever the state that changed.
- A device is refreshed at its first notification, or after the command Home Assistant is sending to it; the notifications that follow within 0.4 seconds, or while the gateway answers, are merged into a single later refresh, so the final state of a burst is always read.

## Known limitations

- New alarm zones or alarm states reported by an existing alarm panel appear after a reload of the entry; new devices are added automatically.
- A device deleted from its device page while missing from the gateway reappears only after a reload of the entry if the gateway reports it again.
- The periodic multicast probe only runs while at least one entry is configured; DHCP discovery does not have this limitation.
- Alarm actions (arming, stop, acknowledge, zone switches) require the 6-digit access code to be stored: without it, the alarm buttons and zone switches are unavailable and have no effect. Store the code with Settings → Devices & services → Lifedomus → ⋮ → *Reconfigure*.
- Partial arming is not exposed.
- The push monitor needs TCP port 51023 of the gateway to be reachable; when it is not, updates rely on polling only.
- The gateway uses a self-signed TLS certificate, so its identity is trusted on first contact: the certificate and SSH host key presented when the entry is created, or at the first start of version 0.3.7 for existing entries, are recorded without being checked by an authority.
- A replaced gateway is only followed with the site, the user and the devices of the previous one, as restored from its backup; the devices that come back with another key are created again.
- Audio/video, ventilation, water treatment, generic actuators and scene devices are not exposed.

## Security and Privacy

- Communication stays within your LAN; no third-party cloud involved.
- Sensitive data stored by Home Assistant:
  - Site key, user key, and password used to obtain a session key.
  - Optional alarm access code (6 digits) if you choose to store it. A stored code lets anyone with access to Home Assistant arm and disarm the alarm and switch its zones; leave it empty to keep these actions out of Home Assistant.
- Do not expose your Lifedomus gateway or Home Assistant instance directly to the internet.
- The identity of the gateway is pinned: the fingerprint of its self-signed TLS certificate and its SSH host key are recorded on first contact, and every later connection requires them. Another device impersonating the gateway on the network, even at its IP address, receives neither the password, nor the alarm code, nor the monitoring key.
- When the gateway presents another certificate, communication stops; when it presents another SSH host key, only the push updates stop. A repair issue appears in both cases (see [Troubleshooting](#troubleshooting)), and the connection resumes by itself if the recorded identity comes back.
- A device announcing the UUID of the gateway at another address is not followed without the recorded certificate.
- The SSH key for monitoring is fetched from the gateway SecureConnect endpoint and used only for the monitoring tunnel.

## Troubleshooting

- Discovery not finding gateways:
  - Ensure the DHCP discovery of Home Assistant is enabled (part of the default configuration) and that multicast traffic is not blocked on your network.
  - Ensure the network adapter leading to the gateway is enabled in Settings → System → Network.
  - When Home Assistant runs in a virtual machine, give it a bridged network adapter: behind a NAT adapter, the discovery cannot reach the gateway.
  - Use manual host entry as a fallback.
- Setup failing at the gateway step: the error tells which step failed.
  - *The gateway cannot be reached*: nothing answers on TCP port 8443; check the address of the gateway and the network between it and Home Assistant.
  - *The gateway did not answer within … seconds*: the gateway is reachable, but left the request named at the end of the message unanswered.
  - *The gateway sent an answer that Home Assistant cannot use*: the gateway returned an HTTP error or an unexpected content to the request named at the end of the message.
  - The requests of the gateway step can be tried by hand from any computer of the network, replacing `GATEWAY_IP`; each command prints the response, then its HTTP status and duration:

    ```shell
    curl -k --max-time 120 -w '\nHTTP %{http_code} in %{time_total} s\n' https://GATEWAY_IP:8443/DomoBox/CoreServices/GetVersion
    curl -k --max-time 120 -w '\nHTTP %{http_code} in %{time_total} s\n' https://GATEWAY_IP:8443/DomoBox/Account/GetUUID
    ```
- Authentication failures:
  - Double-check user credentials and gateway reachability.
- Failed action or setup: the message tells the cause (gateway unreachable, no answer, unusable answer or refused password). The debug log below has the details.
- Alarm code denied:
  - The gateway must grant USER-level access for the provided code.
- Repair "Identity of the Lifedomus gateway changed":
  - The gateway no longer presents the certificate recorded for the entry, and Home Assistant stopped communicating with it.
  - After a reset, a firmware update or a replacement of the gateway, open the repair in Settings → System → Repairs, check the identity shown and confirm it; the entry is reloaded with the new identity.
  - Otherwise, do not confirm: another device may be impersonating the gateway on your network.
- Repair "Real-time updates of the Lifedomus gateway stopped":
  - The gateway no longer presents the SSH host key recorded for the entry. The devices still work, with states read every minute.
  - Confirm the new key from the repair in the same cases as above.
- *This gateway does not hold the site and user of this entry*: if the gateway was replaced, restore the backup of the previous one on it, then try again (see [Replacing the gateway](#replacing-the-gateway)). Otherwise, another gateway has taken its address: leave it unchanged and reconfigure the entry with the right address.
- Logs:
  - Enable debug logging for the integration to assist diagnosis.
  - Before the integration is configured, enable it from Developer tools → Actions, with the `logger.set_level` action and the data `custom_components.lifedomus: debug`, then retry the setup and download the log from Settings → System → Logs → ⋮ → *Download full log*. Each request to the gateway is logged with its HTTP status and duration, never with its content.
- Reporting a problem:
  - Download the diagnostics (Settings → Devices & services → Lifedomus → ⋮ → *Download diagnostics*, or from a device page) and attach the file to the issue; secrets, the gateway IP address, its UUID and its identity (certificate fingerprint and SSH host key) are redacted, including inside the raw XML and error messages.
- Requesting support for a device or a state:
  - The config entry diagnostics show what the integration does not handle yet:
    - `unsupported_device_types`: the gateway devices that have no device in Home Assistant, grouped by type, with the model name when known, the device keys, and the states and actions of these devices;
    - `monitor_notifications`: every push notification received since the last start, grouped per outcome (`handled`, or the reason why it was ignored: malformed frame, other root element, unknown system variable, invalid device key, unknown device) and per kind (state, system variable or device concerned), each with its count and its last 5 raw frames; `discarded` holds the received data that was not part of a notification, or that a lost connection cut short;
    - `raw_unknown_device_states`: the raw state of each notified device unknown to the integration, which describes devices of categories the integration does not query.
  - Restart Home Assistant if needed, use each device concerned (press every button, trigger every detector), then download the diagnostics without restarting in between: notifications are only kept since the last start.
  - Open a feature request and attach the diagnostics, telling which device was used when. The diagnostics contain the device and room names configured on the gateway: review the file before posting it publicly.

Example logger configuration in Home Assistant:
```yaml
logger:
  default: info
  logs:
    custom_components.lifedomus: debug
```

## Removing the integration

1. Go to Settings → Devices & services → Lifedomus.
2. Open the ⋮ menu of the entry and select *Delete*.

All devices and entities of the entry are removed. Nothing is changed on the gateway; the session opened by Home Assistant simply expires.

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
