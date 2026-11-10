"""Parse, serialize, persist, and play Nintendo Switch controller macros."""

import asyncio
import json
import logging
import re
import time

import nxbt

from cynthia.utils.ipc import IPCError
from cynthia.utils.strings import shift, unshift

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

JSON_PATH = "macros.json"

CHAR_MAP = {
    "a": nxbt.Buttons.A,
    "b": nxbt.Buttons.B,
    "x": nxbt.Buttons.X,
    "y": nxbt.Buttons.Y,
    "l": nxbt.Buttons.L,
    "r": nxbt.Buttons.R,
    "zl": nxbt.Buttons.ZL,
    "zr": nxbt.Buttons.ZR,
    "ls": nxbt.Buttons.L_STICK_PRESS,
    "rs": nxbt.Buttons.R_STICK_PRESS,
    "6": nxbt.Buttons.DPAD_UP,
    "v": nxbt.Buttons.DPAD_DOWN,
    ",": nxbt.Buttons.DPAD_LEFT,
    ".": nxbt.Buttons.DPAD_RIGHT,
    "=": nxbt.Buttons.PLUS,
    "-": nxbt.Buttons.MINUS,
    "h": nxbt.Buttons.HOME,
    "c": nxbt.Buttons.CAPTURE,
    "lsl": nxbt.Buttons.JCL_SL,
    "lsr": nxbt.Buttons.JCL_SR,
    "rsl": nxbt.Buttons.JCR_SL,
    "rsr": nxbt.Buttons.JCR_SR,
}
CHAR_UNMAP = {value: key for key, value in CHAR_MAP.items()}

DURATIONS = {
    "default": (0.15, 0.15),
    "hold": (1.0, 0.15),
    "tap": (0.05, 0),
    "wait": (1.0, 1.0),
}


# A tap that gets stretched by Bluetooth lag opens the quick settings menu with
# "Sleep Mode" selected, so taps of HOME are checked for it afterwards.
QUICK_SETTINGS_WINDOW = 1.0
QUICK_SETTINGS_POLL = 0.1
QUICK_SETTINGS_RETRIES = 3
HOME_TAP_MAX_DOWN = 0.5
CYNX_CONNECT_CV_TIMEOUT = 10


class Input:
    """Represent one or more controller buttons with timing settings."""

    _press_token = 0

    def __init__(
        self,
        input_list=None,
        down_duration=DURATIONS["default"][0],
        up_duration=DURATIONS["default"][1],
        block=True,
    ):
        """Normalize controller inputs and store press timing options."""
        if input_list is None:
            self.input_list = list()
        elif not isinstance(input_list, list):
            input_list = [input_list]
        self.input_list = input_list
        self.down_duration = down_duration
        self.up_duration = up_duration
        self.block = block

    async def play(self, nx, controller, uns=None, peer=None):
        """Press the configured buttons on a controller."""
        if hasattr(nx, "play_input"):
            self._publish_pressed(uns)
            await nx.play_input(self)
            return None
        if not self.input_list:
            await asyncio.sleep(self.down_duration + self.up_duration)
            return None
        self._publish_pressed(uns)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    nx.press_buttons,
                    controller,
                    self.input_list,
                    down=self.down_duration,
                    up=self.up_duration,
                    block=self.block,
                ),
                timeout=self.down_duration + self.up_duration + 1,
            )
        except TimeoutError:
            pass
        if (
            uns is not None
            and nxbt.Buttons.HOME in self.input_list
            and self.down_duration < HOME_TAP_MAX_DOWN
        ):
            await self._recover_from_quick_settings(nx, controller, uns, peer)
        return None

    def _publish_pressed(self, uns):
        """Expose the held buttons to the web API until the press releases."""
        if uns is None:
            return
        Input._press_token += 1
        token = Input._press_token
        uns.pressed_buttons = [str(button) for button in self.input_list]

        def release():
            """Clear this press only if no newer press has replaced it."""
            if Input._press_token == token:
                uns.pressed_buttons = []

        asyncio.get_running_loop().call_later(self.down_duration, release)

    async def _quick_settings_open(self, uns, peer):
        """Watch CVDaemon frames briefly and report whether quick settings is open."""
        if peer is None:
            return {"open": False}
        result = await peer.request(
            "CVDaemon",
            "quick_settings_watch",
            wait=QUICK_SETTINGS_WINDOW,
            timeout=QUICK_SETTINGS_WINDOW + 2,
        )
        return result

    async def _recover_from_quick_settings(self, nx, controller, uns, peer):
        """Close the quick settings menu with B and repeat the HOME tap."""
        for _ in range(QUICK_SETTINGS_RETRIES):
            watch = await self._quick_settings_open(uns, peer)
            if not watch["open"]:
                return
            logger.warning("Quick settings menu opened, closing it and retrying HOME.")
            for buttons in ([nxbt.Buttons.B], self.input_list):
                await asyncio.to_thread(
                    nx.press_buttons,
                    controller,
                    buttons,
                    down=self.down_duration,
                    up=0.5,
                    block=True,
                )
            try:
                await peer.request(
                    "CVDaemon",
                    "quick_settings_recovered",
                    session=watch["session"],
                    frame=watch["frame"],
                    timeout=2,
                )
            except (IPCError, TimeoutError, OSError):
                logger.warning("Could not report quick settings recovery.")
        if (await self._quick_settings_open(uns, peer))["open"]:
            # Never let a later A press land on Sleep Mode
            logger.error("Quick settings menu still open after retries.")
            await asyncio.to_thread(
                nx.press_buttons,
                controller,
                [nxbt.Buttons.B],
                down=self.down_duration,
                up=0.5,
                block=True,
            )

    def __str__(self):
        """Serialize this input as macro text."""
        input_str, duration_str = self.input_str(), self.duration_str()
        if input_str is None:
            return duration_str
        if duration_str is None:
            return input_str
        return duration_str + " " + input_str

    def input_str(self):
        """Return the encoded button names, or None when no input is set."""
        if self.input_list is None:
            return None
        return shift(
            " ".join(CHAR_UNMAP[_input] for _input in self.input_list),
            exclude=["-", "v"],
        )

    def duration_str(self):
        """Return the timing and blocking options as macro text."""
        duration_str = f"({self.down_duration},{self.up_duration})"
        for key, durations in DURATIONS.items():
            if (self.down_duration, self.up_duration) == durations:
                if key == "default":
                    return None
                duration_str = key
        if not self.block:
            duration_str += " noblock"
        return duration_str


tap_home = Input(nxbt.Buttons.HOME, down_duration=0.1, up_duration=0.05)


class Macro:
    """Parse, store, serialize, and play a sequence of controller inputs."""

    _macro_tree = None

    @classmethod
    def get(cls, name):
        """Return a macro loaded from the bound macro tree."""
        macro_text = cls._macro_tree.get(name.lower(), "")
        if not macro_text:
            logger.warning(
                f"Macro '{name}' looked up but not found in macro tree-- falling back to empty macro."
            )
        return Macro(macro_text, name=name)

    @classmethod
    def bind_macro_tree(cls, macro_tree):
        """Set the shared macro mapping and register built-in macros."""
        cls._macro_tree = macro_tree

        # Tree dependent setup
        zoom = Macro("tap home\ntap home", name="zoom")
        cleanup = Macro(
            "H\nwait\nV\n>\n>\n>\n>\n>\n>\nhold A\nnoblock A",
            name="cleanup",
        )
        cls._macro_tree["zoom"] = str(zoom)
        cls._macro_tree["cleanup"] = str(cleanup)

    def __init__(self, inputs=None, *_, name: str = None, force=False):
        """Initialize a named macro and optionally parse its input definition."""
        self.name = name
        if inputs is not None:
            self.parse_inputs(inputs, force)

    def parse_inputs(self, inputs, force=False):
        """Replace the macro's inputs and optionally save its named definition."""
        self.clear()
        if isinstance(inputs, str):
            force = self.from_str(inputs) or force
        else:
            if not hasattr(inputs, "__iter__"):
                inputs = [inputs]
            self.input_list = [
                _input if isinstance(_input, Input) else Input(_input)
                for _input in inputs
            ]

        if self.name:
            if force or self.name.lower() not in Macro._macro_tree.keys():
                Macro._macro_tree[self.name.lower()] = str(self)

    def from_str(self, inputs: str):
        """Parse macro text into inputs and return whether it forces replacement."""
        force = False
        self.original_str = inputs
        if inputs.startswith("$"):
            lines = inputs.split("\n")
            if len(lines) > 1:
                macro_name = lines[0].strip().replace(" ", "_").replace("$", "").lower()
                if macro_name.startswith("!"):
                    force = True
                    macro_name = macro_name.replace("!", "")
                inputs = "\n".join(lines[1:])
                if self.name is None:
                    self.name = macro_name

        content = unshift(inputs.strip(), exclude="$?:()").split("\n")
        for line in content:

            # Ternary parsing: scene_id ? true_macro : false_macro
            result = re.search(
                r"\s*([a-z0-9-]+)\s*\?\s*([a-z-]+)\s*\:\s*([a-z-]+)", line
            )
            if result:
                scene_id, true_macro, false_macro = result.groups()
                self.input_list.append(Ternary(scene_id, true_macro, false_macro))
                continue
            block = True

            def detect_and_remove(line: str, match: str):
                """Remove a shifted token from a line when the token is present."""
                if unshift(match) in unshift(line):
                    modified = line.replace(unshift(match), "")
                    return modified, True
                return line, False

            down_duration, up_duration = None, None

            result = re.search(r"\(([0-9]*(?:.[0-9]+)?),([0-9]*(?:.[0-9]+)?)\)", line)
            if result:
                down_duration, up_duration = result.groups()
                line = re.sub(
                    r"\(([0-9]*(?:.[0-9]+)?),([0-9]*(?:.[0-9]+)?)\)", "", line
                )
                if down_duration.isspace() or not down_duration:
                    down_duration = None
                if up_duration.isspace() or not up_duration:
                    up_duration = None

            for key, value in DURATIONS.items():
                if key == "default":
                    continue
                line, matched = detect_and_remove(line, key)
                if matched:
                    down_duration, up_duration = value

            line, matched = detect_and_remove(line, "noblock")
            if matched:
                block = False

            down_duration = (
                down_duration if down_duration is not None else DURATIONS["default"][0]
            )
            up_duration = (
                up_duration if up_duration is not None else DURATIONS["default"][1]
            )

            for macro, _input in sorted(
                Macro._macro_tree.items(), key=lambda x: -len(x[0])
            ):
                line, matched = detect_and_remove(line, macro)
                if matched:
                    self.input_list.append(Macro(_input))

            _inputs = []
            for char in sorted(CHAR_MAP.keys(), key=lambda x: -len(x)):
                if char in line:
                    line = line.replace(char, "")
                    _inputs.append(CHAR_MAP[char])
            self.input_list.append(
                Input(
                    _inputs,
                    down_duration=float(down_duration),
                    up_duration=float(up_duration),
                    block=block,
                )
            )
        return force

    def redefine(self):
        """Reparse the original definition and overwrite its stored macro."""
        if self.original_str is not None:
            self.parse_inputs(self.original_str, force=True)

    def clear(self):
        """Remove every input from the macro."""
        self.input_list = list()

    async def play(self, nx, controller, *, uns=None, peer=None):
        """Play each input when the controller is connected."""
        if nx is None or controller is None:
            return
        if nx.state[controller]["state"] != "connected":
            return
        for _input in self.input_list:
            await _input.play(nx, controller, uns=uns, peer=peer)

    def walk(self):
        """Yield macro inputs in playback order."""
        for _input in self.input_list:
            if isinstance(_input, Macro):
                yield from _input.walk()
            else:
                yield _input

    def __str__(self):
        """Serialize the macro as one input per line."""
        return "\n".join(str(_input) for _input in self.input_list)


class Ternary:
    """A macro that performs one of two actions based on an SSIM match."""

    def __init__(self, scene_id, true_macro, false_macro):
        """Store the macros to play for each case."""
        self.scene_id = scene_id.replace("-", "_")
        self.true_macro = true_macro.replace("-", "_")
        self.false_macro = false_macro.replace("-", "_")

    async def play(self, nx, controller, uns=None, peer=None):
        """Play the true or false macro based on the SSIM match."""
        branch = (
            self.true_macro
            if await self._evaluate(uns=uns, peer=peer)
            else self.false_macro
        )
        if uns is not None and branch in (getattr(peer, "failsafe_macros", None) or ()):
            uns.failsafe_count = getattr(uns, "failsafe_count", 0) + 1
            uns.failsafe_at = time.time()
            uns.failsafe_macro = branch
        return Macro.get(branch)

    def __str__(self):
        """Serialize the ternary as a macro definition."""
        return f"{self.scene_id} ? {self.true_macro} : {self.false_macro}"

    CV_MAX_AGE = 2
    CV_WAIT_TIMEOUT = 120

    @staticmethod
    def _cv_stale(uns):
        """Return whether CVDaemon has not published a frame recently."""
        frame_time = getattr(uns, "cv_frame_time", None)
        return frame_time is not None and time.time() - frame_time > Ternary.CV_MAX_AGE

    async def _evaluate(self, uns=None, peer=None):
        """Return whether ssim match succeeds on CVDaemon within one second.

        Never answers from stale CV data: waits for the daemon to recover and
        raises TimeoutError instead of falling through to the false branch.
        """
        if uns is None:
            return False
        deadline = time.monotonic() + Ternary.CV_WAIT_TIMEOUT
        while True:
            while self._cv_stale(uns):
                if time.monotonic() > deadline:
                    raise TimeoutError("CV data stale; ternary not evaluated.")
                logger.warning("CV data is stale; waiting to evaluate ternary.")
                await asyncio.sleep(1)
            if peer is None:
                return False
            try:
                result = await peer.request(
                    "CVDaemon",
                    "scene_request",
                    scene_id=self.scene_id,
                    wait=2,
                    timeout=4,
                )
            except (IPCError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("CV unavailable; ternary not evaluated.")
                await asyncio.sleep(1)
                continue
            if result["matched"]:
                return True
            if not self._cv_stale(uns):
                return False


def load_macros(drive):
    """Load saved macros without replacing macros already in memory."""
    if drive.enabled and drive.exists(JSON_PATH, is_file=True):
        with drive.open(JSON_PATH, "r") as f:
            _macros = json.load(f)
            for key, value in _macros.items():
                if key not in Macro._macro_tree.keys():
                    Macro._macro_tree[key] = value


def save_macros(drive):
    """Write all macros from the shared macro tree to drive storage."""
    if drive.enabled:
        with drive.open(JSON_PATH, "w") as f:
            dump = {key: str(val) for key, val in Macro._macro_tree.items()}
            json.dump(dump, f)


async def submit_macro(dman, text, *, force=False):
    """Commit parsed definitions locally only after the child persists them."""
    tree = Macro._macro_tree
    staged = dict(tree)
    Macro._macro_tree = staged
    try:
        macro = Macro(text, force=force)
    finally:
        Macro._macro_tree = tree
    if macro.name and staged.get(macro.name.lower()) != tree.get(macro.name.lower()):
        definition = staged[macro.name.lower()]
        await dman.request(
            "NXBTDaemon", "define_macro", name=macro.name, macro=definition
        )
        tree[macro.name.lower()] = definition
    return macro


async def nxbt_connect(nx, timeout=30):
    """Create a controller, wait for connection, and run setup inputs."""
    controller = nx.create_controller(nxbt.PRO_CONTROLLER, colour_body=[215, 0, 255])

    try:
        await asyncio.wait_for(
            asyncio.to_thread(nx.wait_for_connection, controller), timeout=30
        )
    except TimeoutError:
        nx.remove_controller(controller)
        return False, None

    await asyncio.sleep(2)

    await Macro("A\nwait\nB\nwait\nh").play(nx, controller)

    return (nx.state[controller]["state"] == "connected"), controller


def shows_change_grip_order(uns):
    """Require a fresh, confident CV match before skipping menu navigation."""
    frame_time = getattr(uns, "cv_frame_time", 0)
    if not frame_time or not 0 <= time.time() - frame_time <= 2:
        return False
    scores = dict(getattr(uns, "ssim_scores", None) or [])
    return (
        max(scores.get("change_grip_order", 0), scores.get("afk_change_grip_order", 0))
        > 0.98
    )


async def cynx_connect_setup(nx, controller, uns):
    """Leave Change Grip/Order only when fresh CV data identifies that screen."""
    await asyncio.sleep(2)
    deadline = time.monotonic() + CYNX_CONNECT_CV_TIMEOUT
    while True:
        scores = dict(getattr(uns, "ssim_scores", None) or [])
        frame_time = getattr(uns, "cv_frame_time", 0)
        if scores and frame_time and 0 <= time.time() - frame_time <= 2:
            if shows_change_grip_order(uns):
                logger.info(
                    "CyNX Change Grip/Order detected; running connection setup."
                )
                await Macro("A\nwait\nA\nwait\nB\nwait\nh").play(
                    nx, controller, uns=uns
                )
                return True
            logger.info("CyNX setup skipped: CV is not on Change Grip/Order.")
            return False
        if time.monotonic() >= deadline:
            logger.warning("CV unavailable; skipping CyNX connection inputs.")
            return False
        await asyncio.sleep(0.1)


async def nxbt_disconnect(nx, controller, *, uns=None):
    """Play cleanup inputs and remove a controller, if present."""
    if controller is not None:
        if not shows_change_grip_order(uns):
            try:
                await asyncio.wait_for(
                    Macro.get("cleanup").play(nx, controller), timeout=15
                )
            except TimeoutError:
                pass
        await asyncio.sleep(1)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(nx.remove_controller, controller), timeout=10
            )
        except TimeoutError:
            return False
    return True
