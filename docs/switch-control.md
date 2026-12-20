# Switch control and macros

[CyNX](plugins/cynx.md) owns both transports and macro playback.
For capture-assisted encounters, follow [shiny hunting](shiny-hunting.md).

## Choose a controller

Open Change Grip/Order before connecting.

| Command | Effect |
| --- | --- |
| `/connect`, `/disconnect` | Use/release the selected transport |
| `/nxbt connect` | Explicit Bluetooth |
| `/cynx connect` | Explicit wired Pi |
| `/switch` | Queue one input |
| `/stop`, `/pause`, `/unpause` | Cancel or control playback |

Generic connect prefers a Pi without replacing active Bluetooth.
Switching transports stops playback. Runtime permissions still apply.

## Define and run macros

Post a body in Discord and use **Define Macro**:

```text
$confirm
tap A
wait
tap A
```

`$!name` replaces an existing definition. `/get_macro` inspects it and
`/queue_macro` queues it. Names are normalized; avoid short names that collide
with button tokens.

Each line is a step; buttons on one line are simultaneous.
`tap` is 0.05 seconds, `hold`/`wait` are one second;
`(DOWN,UP)` specifies press/release seconds. Defaults are 0.15/0.15 seconds.
Saved macro names call helpers. `scene ? true_macro : false_macro` uses a bounded
scene wait. Wired execution remains serialized, including `noblock` steps.

## Scene-aware automation

Define helpers before their callers. The
[bundled examples](https://github.com/serenagrace/cynthia/tree/master/examples/macros)
cover specific BDSP workflows, not arbitrary game states.
`/set_hunt` configures logging and looping; `/clear_hunt` ends that configuration.
Detected shinies request controller stop and owner notification.

## Capture requirements

Scene conditions need CyCapture/CyCV and fresh frames. Selected-title OCR is
not universal game detection. Verify layout and starting state before automation.
Macros persist in `macros.json` only when the drive is enabled.
