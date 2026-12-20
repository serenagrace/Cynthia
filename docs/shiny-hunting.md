# Shiny hunting

Use a tested game-specific macro and verify the capture before leaving a hunt
unattended. Detection supports implemented workflows, not arbitrary games.

## Required stack

| Component | Role |
| --- | --- |
| [Cynthia](getting-started.md) | Linux/Python 3.11 host and Discord access |
| [CyNX](plugins/cynx.md) | Controller, macros, looping, stop handling |
| [CyCapture](plugins/cycapture.md) | Timestamped capture frames |
| [CyCV](plugins/cycv.md) | Scene matching, hunt state, detection |

FRLG sparkle detection requires CyCV 1.3.0+. Wired control additionally needs
[CyNX Wired](plugins/cynx-wired.md) on the Pi.
[CyStream](plugins/cystream.md) is optional for a browser viewer;
[Twitch](plugins/cynthia-twitch.md) adds authorized broadcast clips.

## Install

1. Install Cynthia and set owner/command permissions.
2. Install capture tools and CyNX's Bluetooth/build dependencies from their guides.
3. In the bot environment, install exactly one Paddle runtime. CPU:

   ```bash
   env/bin/python -m pip install "paddlepaddle==3.2.2"
   ```

   For CUDA 12.6-compatible NVIDIA hosts, use the
   [GPU runtime instead](plugins/cycv.md#install). Never install both.
4. Merge into `plugins.toml`, then restart:

   ```toml
   plugins = ["serenagrace/cynx", "serenagrace/cycapture", "serenagrace/cycv"]
   ```

## Start a hunt

Verify device access with `v4l2-ctl --list-devices`, then use `/show` to inspect
fresh capture and `/daemon status` to check services.
Open the target game, confirm its recognized title, and define the macro/helpers
using [macro syntax](switch-control.md#define-and-run-macros).

For the bundled BDSP Darkrai example:

```text
/connect
/set_hunt hunt:Darkrai
/queue_macro macro:darkrai
/unpause
```

`/set_hunt` enables looping and encounter logging. Substitute your tested hunt
and macro, starting from the state it expects. Use `/pause` or `/stop` for
intervention and `/clear_hunt` when finished.

## BDSP

Use the relevant bundled helpers and recommended text-box style 22.
Text-box/run/bag/route/roamer checks run only for verified BDSP, with a one-second
unknown-title grace. Timing-based shiny indications still require manual review.

## FireRed and LeafGreen

Use the calibrated 1920x1080 capture: the GBA viewport is 1560x1040 at `(180, 5)`.
A connected, unpaused automated hunt and empty battle text box arm the check.
New sparkles at distinct positions provide evidence; first text ends the window.
Cry duration and species palettes are not criteria.

Unknown game/status and brief scene hiccups preserve an armed window.
Confirmed stop/pause/disconnect, game/hunt changes, capture gaps, lost battle
boxes, or the ten-second limit cancel it rather than guessing a result.

Calibration covers shiny Deoxys, Lugia, Mewtwo, and normal references. It does not
prove every species/layout. A detected shiny requests stop and owner alert;
verify the capture before resuming.
