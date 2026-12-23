# Computer-vision daemon

Owned by [CyCV](../../plugins/cycv.md): `cycv/cv.py` and `cycv/frlg.py`.

## Responsibility

`CVDaemon` consumes timestamped capture, scores reference scenes, and publishes
game/hunt state. OCR initializes in the child. It is not universal game detection.

## State and interactions

Controller operations request fresh scene/preview data over private IPC.
Hunt selection and declared state survive manager restarts.
Encounter events use deduplicated stop/notice delivery.

BDSP comparisons are game-gated. FRLG uses `SparkleEncounter` between blank-box
and first-text boundaries; uncertain status/game hiccups preserve armed evidence,
while confirmed stops, capture loss, or timeout cancel it.
`GameGate` provides bounded unknown-title grace. See
[shiny hunting](../../shiny-hunting.md).

## Extension and tests

Calibrate reference crops and execution gates with positive/negative footage.
Do not infer reliable encounter detection from title OCR alone.
CyCV tests cover scenes, title handling, sparkle fixtures, and real IPC boundaries.
