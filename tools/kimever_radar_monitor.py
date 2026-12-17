#!/usr/bin/env python3
"""
Watch what the radar side of openpilot sees, without the UI.

The OPKR style radar box needs the Qt UI sources, which this fork does not ship,
so this tool prints the same information the onroad screen would draw:

  * radarState.leadOne / leadTwo - status, distance, relative speed and whether
    the lead came from the radar (radar=True) or only from the vision model
  * how many radar points (liveTracks) the car is publishing

Run it on the device while driving with the car's SCC engaged:

  python3 tools/kimever_radar_monitor.py
"""

import time

import cereal.messaging as messaging


def describe(name: str, lead) -> str:
  if not lead.status:
    return f"{name}: -"
  source = "radar" if lead.radar else "vision"
  return (f"{name}: {source:6s} d={lead.dRel:6.1f} m  vRel={lead.vRel:+5.1f} m/s  "
          f"vLead={lead.vLead:5.1f} m/s  prob={lead.modelProb:.2f}")


def main() -> int:
  radar_sock = messaging.sub_sock("radarState", timeout=1000)
  tracks_sock = messaging.sub_sock("liveTracks", timeout=1000)
  cars_sock = messaging.sub_sock("carState", timeout=1000)

  print("waiting for radarState ... (Ctrl-C to stop)")
  next_print = time.monotonic()
  v_ego = 0.0
  cruise = "-"
  tracks = 0

  try:
    while True:
      for sock, name in ((radar_sock, "radarState"), (tracks_sock, "liveTracks"), (cars_sock, "carState")):
        msg = messaging.recv_one_or_none(sock)
        if msg is None:
          continue
        if name == "radarState":
          rs = msg.radarState
        elif name == "liveTracks":
          tracks = len(msg.liveTracks)
        else:
          cs = msg.carState
          v_ego = cs.vEgo * 3.6
          cruise = "on" if cs.cruiseState.enabled else "off"

      now = time.monotonic()
      if now >= next_print:
        next_print = now + 0.5
        print(f"\nvEgo={v_ego:5.1f} km/h  SCC={cruise}  radar points={tracks}")
        try:
          print(" ", describe("leadOne", rs.leadOne))
          print(" ", describe("leadTwo", rs.leadTwo))
        except NameError:
          print("  (no radarState yet)")
  except KeyboardInterrupt:
    print("\nstopped")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
