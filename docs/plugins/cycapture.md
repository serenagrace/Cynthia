# CyCapture

Capture-card video/audio and shared media rings. Used by CV, OBS, and streaming.

## Install

Use compatible Cynthia 2.x and Python 3.11. Install `ffmpeg`, `v4l-utils`, and
`usbutils`, then add `serenagrace/cycapture` to `plugins.toml` and restart through
the non-root environment.

Verify `v4l2-ctl --list-devices`, cabling, and service-user device/group access.
Configure the plugin's `uvc` and `audio` settings.

## Device behavior

Capture mode follows active consumers; it is not always the card's maximum mode.
Shared frames carry capture timestamps. A changing timestamp does not prove
the image itself changed.

`ELGATO_USB_ID` enables startup USB reset; leave it unset to skip reset.
`AUDIO_DEVICE` optionally overrides automatic ALSA discovery. Both belong in
the private working-directory `.env`.

## Troubleshooting

Check the device independently before investigating downstream consumers.
Wrong mode, missing permissions, stale frames, and no-signal screens are
different failures. Review matching udev rules before installing them.

Add [CyCV](cycv.md) for detection, [CyStream](cystream.md) for a viewer, or
[OBS](cynthia-obs.md) for output. Capture alone provides none of those.

[Source](https://github.com/serenagrace/cycapture) · [Catalog](README.md)
