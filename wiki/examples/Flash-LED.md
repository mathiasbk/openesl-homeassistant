# Flash a tag's LED

A Bluetooth (Gicisky) tag has an RGB status LED, and the action `openesl.led` flashes it. The tag keeps its picture. Use it to find a tag on a shelf, or to draw the eye to a tag when something happens: green when a print is done, red when it fails. Needs openESL AP firmware 1.0.1 or newer, and a tag with an LED: the 802.15.4 tags have none.

## Find a tag

From **Developer tools** → **Actions**, or a button on a dashboard:

```yaml
action: openesl.led
data:
  device_id: 4f0c6a...        # pick the tag
  duration_s: 30
```

Left out, it flashes white every 500 ms for 10 s. White looks light blue on some tags.

## Print done or failed

```yaml
alias: Printer status on the tag's LED
triggers:
  - trigger: state
    entity_id: sensor.prusa_mk4_status     # your printer's status sensor
    to: finished
    id: done
  - trigger: state
    entity_id: sensor.prusa_mk4_status
    to: error
    id: error
actions:
  - action: openesl.led
    data:
      device_id: 4f0c6a...                 # the printer's tag
      color: "{{ 'green' if trigger.id == 'done' else 'red' }}"
      interval_ms: 500
      duration_s: 60
```

The status sensor and its states depend on the printer's integration (PrusaLink, OctoPrint, Bambu Lab ...): check them in **Developer tools** → **States** and change `to:` to match.

## Good to know

- `color` is white, red, green, blue, yellow, cyan or magenta. Each colour is fully on or off: there is no orange or dim light.
- `interval_ms` is 100 to 10,000 and `duration_s` 1 to 600.
- The AP connects to the tag on its own for each flash, a few seconds after the call. Each one costs the tag a Bluetooth connection, so flash on events, not on a timer.
- When the AP cannot reach the tag, the flash does not arrive either: use the tag's **Problem** sensor ([Low battery alerts](Low-battery-alerts)) to hear about a silent tag.
