#!/usr/bin/env python3
"""
Turn the Kimever patch features on and off.

This fork ships without a build system and without the Qt UI sources, so the
settings screen cannot grow a new checkbox. Instead the features read a small
JSON file that this tool edits; the values are picked up the next time the car
interface is created (switch the car off and on, or reboot).

Usage
  python3 tools/kimever_features.py                       # show the current settings
  python3 tools/kimever_features.py nda on                # NDA on
  python3 tools/kimever_features.py nda off               # NDA off
  python3 tools/kimever_features.py panda-patched on      # after flashing the NDA panda firmware
  python3 tools/kimever_features.py set nda_speed_offset_kmh 3
  python3 tools/kimever_features.py reset

The file is /data/kimever/features.json. Set KIMEVER_FEATURES to use another path.
"""

import json
import os
import sys

DEFAULT_PATH = "/data/kimever/features.json"

DEFAULTS = {
  "nda_enabled": False,
  "nda_panda_patched": False,
  "nda_speed_offset_kmh": 0.0,
  "nda_press_interval_s": 0.45,
  "nda_driver_cooldown_s": 30.0,
  "nda_max_reduction_kmh": 50.0,
}

BOOL_KEYS = {
  "nda": "nda_enabled",
  "panda-patched": "nda_panda_patched",
}

FLOAT_KEYS = {
  "nda_speed_offset_kmh",
  "nda_press_interval_s",
  "nda_driver_cooldown_s",
  "nda_max_reduction_kmh",
}


def path() -> str:
  return os.environ.get("KIMEVER_FEATURES", DEFAULT_PATH)


def load() -> dict:
  data = dict(DEFAULTS)
  try:
    with open(path(), encoding="utf-8") as f:
      stored = json.load(f)
    if isinstance(stored, dict):
      data.update({k: v for k, v in stored.items() if k in DEFAULTS or k.startswith("nda_")})
  except (OSError, ValueError):
    pass
  return data


def save(data: dict) -> None:
  target = path()
  os.makedirs(os.path.dirname(target), exist_ok=True)
  tmp = target + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
    f.write("\n")
  os.replace(tmp, target)


def print_status(data: dict) -> None:
  print(f"settings file: {path()} ({'found' if os.path.exists(path()) else 'missing, using defaults'})")
  print(f"  NDA enabled            : {'yes' if data['nda_enabled'] else 'no'}")
  print(f"  panda firmware patched : {'yes' if data['nda_panda_patched'] else 'no'}")
  print(f"  speed offset (km/h)    : {data['nda_speed_offset_kmh']}")
  print(f"  press interval (s)     : {data['nda_press_interval_s']}")
  print(f"  driver cooldown (s)    : {data['nda_driver_cooldown_s']}")
  print(f"  max reduction (km/h)   : {data['nda_max_reduction_kmh']}")

  if data["nda_enabled"] and not data["nda_panda_patched"]:
    print("\nnote: NDA is on but the panda firmware is not marked as patched.")
    print("      The stock panda drops SET_DECEL, so NDA will detect that the set")
    print("      speed does not change and switch itself off. Flash the patched panda")
    print("      firmware, then run: python3 tools/kimever_features.py panda-patched on")


def main(argv: list[str]) -> int:
  data = load()

  if len(argv) == 1:
    print_status(data)
    return 0

  command = argv[1]

  if command == "reset":
    save(dict(DEFAULTS))
    print("reset to defaults")
    return 0

  if command == "set" and len(argv) == 4:
    key, value = argv[2], argv[3]
    if key not in FLOAT_KEYS:
      print(f"unknown key: {key} (one of {', '.join(sorted(FLOAT_KEYS))})")
      return 1
    data[key] = float(value)
    save(data)
    print(f"{key} = {data[key]}")
    return 0

  if len(argv) == 3 and command in BOOL_KEYS:
    value = argv[2].lower()
    if value not in ("on", "off", "true", "false", "1", "0"):
      print("expected on/off")
      return 1
    data[BOOL_KEYS[command]] = value in ("on", "true", "1")
    save(data)
    print_status(data)
    return 0

  print(__doc__)
  return 1


if __name__ == "__main__":
  sys.exit(main(sys.argv))
