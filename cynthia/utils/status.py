"""Generic, process-local authority for status fields and Discord activities."""

import asyncio
import copy
import inspect
import json
import logging
import os
import re
import tempfile
import time

logger = logging.getLogger(__name__)


def map_status_fields(snapshot, capabilities, defaults=None, overrides=None):
    """Map shared fields to consumer-supported names, applying user overrides."""
    if not isinstance(snapshot, dict):
        raise ValueError("Status snapshot must be a mapping.")
    if any(
        value is not None and not isinstance(value, dict)
        for value in (defaults, overrides)
    ):
        raise ValueError("Status mappings must be mappings.")
    mappings = dict(defaults or {})
    mappings.update(overrides or {})
    if any(not isinstance(key, str) or not key for key in mappings):
        raise ValueError("Consumer status field names must be nonempty strings.")
    unsupported = set(mappings) - set(capabilities)
    if unsupported:
        raise ValueError(
            f"Unsupported consumer status fields: {', '.join(sorted(unsupported))}"
        )
    if any(
        value is not None and (not isinstance(value, str) or not value)
        for value in mappings.values()
    ):
        raise ValueError("Status mappings must name a shared field or be null.")
    return {
        target: copy.deepcopy(snapshot[source])
        for target, source in mappings.items()
        if source is not None and source in snapshot
    }


class StatusAuthority:
    """Keep last-writer status values and expose isolated snapshots."""

    def __init__(self, drive=None):
        self.__values = {}
        self.__last_updates = {}
        self.__activities = {}
        self.__fields = {}
        self.__manual = {"text": None, "start": None}
        self.__drive = drive

    def set_manual(self, text, start=None):
        """Set the owner's manual status and its optional start time."""
        self.__manual = {"text": text, "start": start}
        self.update("cynthia", {"manual_status": text})

    def manual(self):
        """Return the owner's current manual status."""
        return dict(self.__manual)

    def declare(self, source, fields):
        """Declare field descriptions supplied by a source."""
        if not isinstance(source, str) or not source or not isinstance(fields, dict):
            raise ValueError("A source and field descriptions are required.")
        for name, description in fields.items():
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(description, dict)
            ):
                raise ValueError("Invalid status field description.")
        try:
            json.dumps(fields, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(
                "Status field descriptions must be JSON-compatible."
            ) from error
        for name, description in fields.items():
            self.__fields.setdefault(name, {})[source] = copy.deepcopy(description)

    def fields(self):
        """Return field descriptions without exposing the internal registry."""
        return {
            name: copy.deepcopy(next(iter(descriptions.values())))
            for name, descriptions in self.__fields.items()
        }

    def update(self, source, values):
        """Update supplied fields; callbacks are resolved when read."""
        if not isinstance(source, str) or not source or not isinstance(values, dict):
            raise ValueError("A source and a mapping of status fields are required.")
        if not all(isinstance(name, str) and name for name in values):
            raise ValueError("Status field names must be nonempty strings.")
        prepared = {
            name: value if callable(value) else copy.deepcopy(value)
            for name, value in values.items()
        }
        now = time.monotonic()
        conflicts = {}
        for name in prepared:
            recent = {
                previous: updated
                for previous, updated in self.__last_updates.get(name, {}).items()
                if now - updated <= 30
            }
            for previous in recent:
                if previous != source:
                    conflicts.setdefault(previous, []).append(name)
            recent[source] = now
            self.__last_updates[name] = recent
        for previous, names in conflicts.items():
            logger.warning(
                "Status fields %s were updated by both %s and %s within 30 seconds.",
                ", ".join(sorted(names)),
                previous,
                source,
            )
        for name, value in prepared.items():
            self.__values[name] = (source, value)

    def set_activities(self, source, activities):
        """Replace the activities a source contributes to Discord presence."""
        if (
            not isinstance(source, str)
            or not source
            or not isinstance(activities, (list, tuple))
        ):
            raise ValueError("A source and an activity list are required.")
        self.__activities[source] = list(activities)

    def remove(self, source):
        """Remove a source's fields, activities, and declarations."""
        self.__values = {
            name: item for name, item in self.__values.items() if item[0] != source
        }
        self.__activities.pop(source, None)
        for name, descriptions in list(self.__fields.items()):
            descriptions.pop(source, None)
            if not descriptions:
                del self.__fields[name]

    async def __resolve(self, value):
        if callable(value):
            value = value()
        if inspect.isawaitable(value):
            async with asyncio.timeout(2):
                value = await value
        return value

    async def snapshot(self):
        """Resolve values, omitting empty fields and isolating failed callbacks."""
        result = {}
        for name, (source, value) in tuple(self.__values.items()):
            try:
                value = await self.__resolve(value)
                if value is not None and value != "" and value != [] and value != {}:
                    json.dumps(value, allow_nan=False)
                    result[name] = copy.deepcopy(value)
            except Exception:
                logger.exception(
                    "Could not resolve status field %s from %s.", name, source
                )
        return result

    def __storage_path(self, source):
        if not isinstance(source, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", source
        ):
            raise ValueError("A safe plugin source name is required for persistence.")
        if self.__drive is None or not self.__drive.enabled:
            raise RuntimeError("Status persistence requires an enabled drive.")
        return self.__drive.path(f"status.{source}.json")

    async def persist(self, source):
        """Explicitly save a source's currently owned, resolved fields."""
        path = self.__storage_path(source)
        values = {}
        for name, (owner, value) in tuple(self.__values.items()):
            if owner == source:
                values[name] = await self.__resolve(value)
        data = json.dumps(values, allow_nan=False, indent=4)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as output:
                temporary = output.name
                output.write(data)
            os.replace(temporary, path)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    def restore(self, source):
        """Explicitly restore a source's saved fields, if present."""
        path = self.__storage_path(source)
        try:
            with path.open(encoding="utf-8") as stream:
                values = json.load(stream)
        except FileNotFoundError:
            return False
        if not isinstance(values, dict):
            raise ValueError("Persisted status must be a mapping.")
        try:
            json.dumps(values, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("Persisted status must contain JSON values.") from error
        self.update(source, values)
        return True

    async def activities(self):
        """Resolve source activities in registration order."""
        result = []
        for source, activities in tuple(self.__activities.items()):
            for activity in activities:
                try:
                    activity = await self.__resolve(activity)
                    if activity is not None and activity != "":
                        result.append(activity)
                except Exception:
                    logger.exception(
                        "Could not resolve status activity from %s.", source
                    )
        return result
