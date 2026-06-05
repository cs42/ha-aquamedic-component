#!/usr/bin/env python3
"""Sync Home Assistant translation files (labels.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_COMPONENT = _REPO / "custom_components" / "aquamedic"

_spec = importlib.util.spec_from_file_location(
    "aquamedic_labels", _COMPONENT / "labels.py"
)
_labels = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_labels)
build_ha_entity_translations = _labels.build_ha_entity_translations

_LOCALES = ("en", "de", "es", "fr", "it", "nl", "pl", "pt")


def _load_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sync_locale(locale: str) -> None:
    translations_dir = _COMPONENT / "translations"
    path = translations_dir / f"{locale}.json"
    current = _load_json(path)
    current["entity"] = build_ha_entity_translations(locale)
    _write_json(path, current)

    if locale == "en":
        strings = _load_json(_COMPONENT / "strings.json")
        strings["entity"] = current["entity"]
        _write_json(_COMPONENT / "strings.json", strings)


def main() -> int:
    for locale in _LOCALES:
        sync_locale(locale)
        print(f"Synced entity translations -> {locale}.json")
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
