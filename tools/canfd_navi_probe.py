#!/usr/bin/env python3
"""
Check whether this car actually broadcasts the CAN-FD speed limit messages.

The Kimever NDA patch reads two optional messages:

  0x1FA  CLUSTER_SPEED_LIMIT   - the limit shown on the instrument cluster
  0x380  CANFD_NAVI_STATUS_380 - the 5W navigation status (limit, camera zone)

They are not present on every trim, and the bus they sit on differs between
platforms, so run this on the car (parked, ignition on, preferably while the
navigation is showing a speed limit) before trusting NDA:

  python3 tools/canfd_navi_probe.py              # 10 Hz summary of every bus
  python3 tools/canfd_navi_probe.py --raw        # also dump the raw bytes

Stop with Ctrl-C.
"""

import argparse
import math
import time
from collections import defaultdict

import cereal.messaging as messaging
from opendbc.can.parser import CANParser
from opendbc.car import Bus
from opendbc.car.hyundai.values import DBC
from opendbc.sunnypilot.car.hyundai.speed_limit import (
  CLUSTER_SPEED_LIMIT_MSG,
  NAVI_STATUS_MSG,
  decode_cluster_speed_limit,
  decode_navi_status,
)
from openpilot.common.params import Params

PROBE_MESSAGES = [(CLUSTER_SPEED_LIMIT_MSG, math.nan), (NAVI_STATUS_MSG, math.nan)]


def get_car_params():
  raw = Params().get("CarParams")
  if raw is None:
    return None
  from cereal import car
  return messaging.log_from_bytes(raw, car.CarParams)


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--raw", action="store_true", help="also print the raw CAN data")
  args = parser.parse_args()

  CP = get_car_params()
  if CP is None:
    print("CarParams not found - start openpilot once so it fingerprints the car.")
    return 1

  dbc_name = DBC[CP.carFingerprint][Bus.pt]
  print(f"car: {CP.carFingerprint}, dbc: {dbc_name}")

  parsers = {bus: CANParser(dbc_name, PROBE_MESSAGES, bus) for bus in range(4)}
  last_seen = defaultdict(float)
  raw_last = {}

  can_sock = messaging.sub_sock("can", timeout=1000)

  print("waiting for CAN ... (Ctrl-C to stop)")
  try:
    while True:
      msg = messaging.recv_one(can_sock)
      if msg is None:
        continue

      now = time.monotonic()
      strings = [(msg.logMonoTime, [(c.address, c.dat, c.src) for c in msg.can])]
      for bus, cp in parsers.items():
        cp.update_strings(strings)

      for c in msg.can:
        if c.address in (0x1FA, 0x380):
          last_seen[(c.address, c.src)] = now
          if args.raw:
            raw_last[(c.address, c.src)] = bytes(c.dat).hex()

      if int(now * 10) % 10 != 0:
        pass

      if not hasattr(main, "_next_print"):
        main._next_print = now
      if now >= main._next_print:
        main._next_print = now + 1.0
        print(f"\n--- t={now:.1f}s")
        for bus, cp in parsers.items():
          if CLUSTER_SPEED_LIMIT_MSG in cp.vl:
            values = cp.vl[CLUSTER_SPEED_LIMIT_MSG]
            limit, school_zone, change = decode_cluster_speed_limit(values)
            seen = last_seen.get((0x1FA, bus), 0)
            age = f"{now - seen:.1f}s ago" if seen else "never"
            print(f"  bus{bus} 0x1FA cluster : limit={limit:5.1f} km/h school={school_zone} change={change} ({age})")
          if NAVI_STATUS_MSG in cp.vl:
            values = cp.vl[NAVI_STATUS_MSG]
            limit, camera_zone, section_zone = decode_navi_status(values)
            seen = last_seen.get((0x380, bus), 0)
            age = f"{now - seen:.1f}s ago" if seen else "never"
            print(f"  bus{bus} 0x380 navi    : limit={limit:5.1f} km/h camera={camera_zone} section={section_zone} ({age})")
        if args.raw:
          for key, data in sorted(raw_last.items()):
            print(f"  raw 0x{key[0]:03X} bus{key[1]} {data}")
  except KeyboardInterrupt:
    print("\nstopped")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
