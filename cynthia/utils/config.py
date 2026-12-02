"""Canonical configuration with compatibility aliases for older readers."""

from collections.abc import Mapping
from copy import deepcopy

from cynthia.utils.namespace import Namespace
from cynthia.utils.snowflake import UserFlake
from cynthia.utils.types import force_obj_is_list

CORE_SECTIONS = ("main", "bot")
CORE_ALIASES = {
    "debug": "main.debug",
    "silent": "bot.silent",
    "owner": "bot.owner",
    "drive_path": "bot.drive_path",
    "status_services": "bot.status_services",
}


def canonical_key(key, registry=None):
    """Translate declared legacy spellings into dotted configuration paths."""
    if not isinstance(key, str):
        return key
    registry = registry or {}
    aliases = {**CORE_ALIASES, **registry.get("aliases", {})}
    if key in aliases:
        return aliases[key]
    prefixes = {"main_": "main.", "bot_": "bot.", **registry.get("prefixes", {})}
    for prefix in sorted(prefixes, key=len, reverse=True):
        if key.startswith(prefix):
            return prefixes[prefix] + key[len(prefix) :]
    return key


def merge_config(base, updates):
    """Recursively merge mappings without sharing mutable input values."""
    result = deepcopy(base)
    for key, value in updates.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = merge_config(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _put(mapping, path, value):
    parts = path.split(".") if isinstance(path, str) else [path]
    for part in parts[:-1]:
        if part not in mapping:
            mapping[part] = {}
        if not isinstance(mapping[part], dict):
            raise ValueError(f"Configuration parent `{part}` is not a mapping.")
        mapping = mapping[part]
    mapping[parts[-1]] = deepcopy(value)


def normalize_config(values, registry=None):
    """Migrate aliases; explicit nested values override their flat equivalents."""
    if isinstance(values, Namespace):
        values = values.dict()
    if not isinstance(values, Mapping):
        raise ValueError("Configuration must be a YAML mapping.")
    legacy, explicit = {}, {}
    for key, value in values.items():
        path = canonical_key(key, registry)
        if key in (
            *CORE_SECTIONS,
            *((registry or {}).get("sections", ())),
        ) and isinstance(value, Mapping):
            path = key
        target = legacy if path != key else explicit
        _put(target, path, value)
    result = merge_config(legacy, explicit)
    for section in (*CORE_SECTIONS, *((registry or {}).get("sections", ()))):
        if section in result and not isinstance(result[section], Mapping):
            raise ValueError(f"Configuration section `{section}` must be a mapping.")
    bot = result.get("bot")
    if isinstance(bot, dict) and "owner" in bot:
        bot["owner"] = UserFlake(uid=str(bot["owner"])).uid if bot["owner"] else None
    return result


def validate_config(values, registry=None):
    """Validate declared fields while leaving unknown keys untouched."""
    types = {
        "string": lambda value: isinstance(value, str),
        "integer": lambda value: type(value) is int,
        "number": lambda value: type(value) in (int, float),
        "boolean": lambda value: type(value) is bool,
        "object": lambda value: isinstance(value, Mapping),
        "array": lambda value: isinstance(value, list),
    }
    for path, kind in (registry or {}).get("schemas", {}).items():
        value = values
        for part in path.split("."):
            if not isinstance(value, Mapping) or part not in value:
                break
            value = value[part]
        else:
            if kind not in types or not types[kind](value):
                raise ValueError(f"Configuration `{path}` must have type {kind}.")


class Config(Namespace):
    """Namespace-compatible canonical mapping with mutation notifications.

    ``dict()`` is an isolated canonical snapshot. Mutations must use ``set``,
    ``update``, attribute/item assignment or the other mapping helpers.
    Change callbacks receive ``(canonical_path, new_value)``; deletions use None.
    """

    def __init__(self, values=None, registry=None):
        object.__setattr__(self, "_registry", deepcopy(registry or {}))
        normalized = normalize_config({} if values is None else values, self._registry)
        validate_config(normalized, self._registry)
        object.__setattr__(self, "_nspace_dict", normalized)
        object.__setattr__(self, "_change_callback", None)

    def __getattribute__(self, name):
        if name.startswith("_") or any(name in cls.__dict__ for cls in Config.__mro__):
            return object.__getattribute__(self, name)
        return self[name]

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            self.set(name, value)

    @property
    def registry(self):
        """Return the serializable plugin configuration declarations."""
        return deepcopy(self._registry)

    def set_change_callback(self, callback):
        """Register a synchronous callback; callers schedule async work themselves."""
        object.__setattr__(self, "_change_callback", callback)

    def _notify(self, key, value):
        if self._change_callback is not None:
            self._change_callback(key, deepcopy(value))

    def _path(self, key):
        return canonical_key(key, self._registry)

    def __getitem__(self, key):
        return self._lookup(self._path(key))

    def _lookup(self, path):
        value = self._nspace_dict
        for part in path.split(".") if isinstance(path, str) else [path]:
            if not isinstance(value, dict) or part not in value:
                raise KeyError(f"Specified key `{path}` not found in config.")
            value = value[part]
        return deepcopy(value)

    def __contains__(self, key):
        try:
            self[key]
            return True
        except KeyError:
            return False

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def set(self, key, value):
        """Replace a selected value, resolving aliases and dotted paths."""
        path = (
            key
            if key in (*CORE_SECTIONS, *self._registry.get("sections", ()))
            and isinstance(value, Mapping)
            else canonical_key(key, self._registry)
        )
        updates = {}
        _put(updates, path, value)
        normalized = normalize_config(updates, self._registry)
        replacement = normalized
        for part in path.split(".") if isinstance(path, str) else [path]:
            replacement = replacement[part]
        updated = deepcopy(self._nspace_dict)
        _put(updated, path, replacement)
        validate_config(updated, self._registry)
        self._nspace_dict = updated
        self._notify(path, self._lookup(path))

    def __setitem__(self, key, value):
        self.set(key, value)

    def update(self, values):
        """Recursively merge a patch, retaining keys the patch does not mention."""
        normalized = normalize_config(values, self._registry)
        updated = merge_config(self._nspace_dict, normalized)
        validate_config(updated, self._registry)
        self._nspace_dict = updated
        for key in normalized:
            self._notify(key, self._lookup(key))

    def replace(self, snapshot):
        """Replace all settings without changing this Config object's identity.

        Snapshots are normalized without adding defaults. Callbacks receive only
        changed top-level sections/keys; removed keys are reported with None.
        """
        previous = self._nspace_dict
        normalized = normalize_config(snapshot, self._registry)
        validate_config(normalized, self._registry)
        self._nspace_dict = normalized
        for key in dict.fromkeys((*previous, *normalized)):
            if (
                key not in previous
                or key not in normalized
                or previous[key] != normalized[key]
            ):
                self._notify(key, normalized.get(key))

    def append(self, key, value):
        items = force_obj_is_list(self.get(key))
        items.append(value)
        self.set(key, items)

    def __delitem__(self, key):
        path = self._path(key)
        parts = path.split(".") if isinstance(path, str) else [path]
        mapping = self._nspace_dict
        for part in parts[:-1]:
            mapping = mapping[part]
        del mapping[parts[-1]]
        self._notify(path, None)

    def pop(self, key, default=None):
        if key not in self:
            return default
        value = self[key]
        del self[key]
        return value

    def popitem(self):
        key = next(reversed(self._nspace_dict))
        value = self._nspace_dict.pop(key)
        self._notify(key, None)
        return key, value

    def clear(self):
        for key in tuple(self._nspace_dict):
            del self._nspace_dict[key]
            self._notify(key, None)

    def dict(self):
        return deepcopy(self._nspace_dict)

    def copy(self):
        return Config(self.dict(), registry=self._registry)

    def items(self):
        return self.dict().items()

    def values(self):
        return self.dict().values()
