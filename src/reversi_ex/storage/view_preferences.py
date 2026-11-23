"""Persist the user's display, motion, audio and keyboard preferences."""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from .json_files import read_json, write_json


class MotionMode(StrEnum):
    NORMAL = "normal"
    FAST = "fast"
    REDUCED = "reduced"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ViewPreferences:
    language: str = "ja"
    volume: float = 0.55
    motion: MotionMode = MotionMode.NORMAL
    reduce_motion: bool = False
    text_scale: float = 1.0
    show_match_analysis: bool = False
    show_study_analysis: bool = True
    key_bindings: Mapping[str, str] = field(default_factory=dict)
    show_info_panel: bool | None = None  # None keeps the viewport's adaptive default.

    def __post_init__(self) -> None:
        if self.language not in ("ja", "en"):
            raise ValueError("language must be ja or en.")
        if type(self.volume) not in (int, float) or not 0 <= self.volume <= 1:
            raise ValueError("volume must be between 0 and 1.")
        if type(self.text_scale) not in (int, float) or not 1 <= self.text_scale <= 1.5:
            raise ValueError("text_scale must be between 1 and 1.5.")
        if not all(type(value) is bool for value in (
            self.reduce_motion, self.show_match_analysis, self.show_study_analysis,
        )):
            raise ValueError("Motion reduction and panel visibility must be boolean.")
        if self.show_info_panel is not None and type(self.show_info_panel) is not bool:
            raise ValueError("show_info_panel must be boolean or null.")
        if not isinstance(self.key_bindings, Mapping):
            raise ValueError("key_bindings must map action IDs to key names.")
        bindings = dict(self.key_bindings)
        if any(not isinstance(value, str) or not value.strip() for value in (*bindings, *bindings.values())):
            raise ValueError("Key bindings require nonempty action IDs and key names.")
        object.__setattr__(self, "motion", MotionMode(self.motion))
        object.__setattr__(self, "key_bindings", MappingProxyType(bindings))


_SCHEMA_VERSION = 1
_DOCUMENT_TYPE = "view_preferences"
_PREFERENCE_FIELDS = tuple(item.name for item in fields(ViewPreferences))


def load_view_preferences(path: Path | str) -> ViewPreferences:
    """Use defaults on first run. Report invalid existing files to the caller."""
    try:
        data = read_json(path)
    except FileNotFoundError:
        return ViewPreferences()
    if not isinstance(data, dict) or data.get("type") != _DOCUMENT_TYPE:
        raise ValueError("Expected a view preferences document.")
    version = data.get("schema_version")
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise ValueError(f"Unsupported view preferences schema version: {version!r}.")
    values = {key: value for key, value in data.items() if key not in ("type", "schema_version")}
    if values.keys() - _PREFERENCE_FIELDS:
        raise ValueError("Unknown view preferences fields.")
    return ViewPreferences(**values)


def save_view_preferences(path: Path | str, prefs: ViewPreferences) -> None:
    """Atomically replace the settings file with a validated snapshot."""
    if not isinstance(prefs, ViewPreferences):
        raise TypeError("Expected ViewPreferences.")
    values = {name: getattr(prefs, name) for name in _PREFERENCE_FIELDS}
    values["key_bindings"] = dict(prefs.key_bindings)
    write_json(path, {"type": _DOCUMENT_TYPE, "schema_version": _SCHEMA_VERSION, **values})
