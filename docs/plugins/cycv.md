# CyCV

Scene matching, hunt status, game lookups, and supported shiny detection.
Requires CyCapture; CyAPI enables the optional SSIM API and pane.

## Install

Use Cynthia 2.1+ and Python 3.11. Install exactly one runtime in the bot environment:

```bash
env/bin/python -m pip install "paddlepaddle==3.2.2"
```

For a compatible NVIDIA CUDA 12.6 host, use this instead:

```bash
env/bin/python -m pip install "paddlepaddle-gpu==3.2.2" \
  --extra-index-url https://www.paddlepaddle.org.cn/packages/stable/cu126/
```

Add `serenagrace/cycv` to `plugins.toml`; Cynthia resolves CyCapture.
Configure capture and restart through the non-root environment.

## Hunts and controls

`/show` inspects capture. `/set_hunt` configures logging/looping;
`/clear_hunt` clears it. Follow [shiny hunting](../shiny-hunting.md) for the
required controller and game-specific macros.

`/cv_process` releases resources only when no active/still-playing hunt blocks
the pause. Starting a hunt resumes CV and waits for a fresh frame.
Use compatible CyNX/CyLibrarian releases for coordinated pause/resume.

## Detection limits

BDSP-specific comparisons are game-gated. FRLG 1.3.0+ uses temporal five-point
sparkles between empty-box and first-text boundaries, not species palettes or
cry duration. Its 1080p viewport and ten-second window are fixed calibration.
Unknown game/status or scene hiccups preserve armed evidence; confirmed stops,
game/hunt changes, and capture/box loss cancel it.

Reference footage covers
[Deoxys](https://www.youtube.com/watch?v=Sq6T-2C-Se8),
[Lugia](https://www.youtube.com/watch?v=oH8imzi9008), and
[Mewtwo](https://www.youtube.com/watch?v=NuMPfux0Er0), plus normal captures.
This is not proof for every species or layout.

## Other features

`/pokemon` and `/ev` require `pokemonDB_dataset.csv` on the drive.
`cycv.api_enabled`, `cycv.overlay_enabled`, and `cycv.allow_cv_update_status` independently
control their corresponding outputs. Manual status remains in core.

[Source](https://github.com/serenagrace/cycv) · [Catalog](README.md)
