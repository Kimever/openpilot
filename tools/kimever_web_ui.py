#!/usr/bin/env python3
"""
Kimever web toggle UI - a touch friendly page for the phone, served by the device.

Why this exists
---------------
This fork ships a *prebuilt* Qt UI binary (selfdrive/ui/ui, aarch64, no sources in
the tree), so the on-device settings screen cannot grow a checkbox for the Kimever
patches. Instead of poking at /data/kimever/features.json over SSH, this starts a
tiny HTTP server on the comma 3 lite itself and serves a page with big switches:

  * NDA - Ioniq 5 navigation based deceleration (uses the stock SCC)
  * panda patched - the NDA firmware that lets SET_DECEL reach the car
  * speed offset for NDA
  * a live status card (car speed, SCC set speed, recognised speed limit,
    NDA state, lead vehicle) when openpilot is running

Standard library only (http.server + json): the AGNOS image needs no extra
packages, and nothing here is imported by the driving path.

Usage
  python3 tools/kimever_web_ui.py                 # http://<device-ip>:8099
  python3 tools/kimever_web_ui.py --port 8123
  tools/start_kimever_ui.sh                       # detached, logs to /data/kimever

Environment
  KIMEVER_FEATURES    feature file            (default /data/kimever/features.json)
  KIMEVER_NDA_STATUS  NDA status file         (default /data/kimever/nda_status.json)
  KIMEVER_UI_PORT     port                    (default 8099)
  KIMEVER_UI_HOST     bind address            (default 0.0.0.0)

Settings written here are picked up by openpilot the next time the car interface
is created: turn the car off and on again (or reboot) after changing them.
"""

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:  # started by the process manager (python -m tools.kimever_web_ui)
  from tools.kimever_features import DEFAULTS, load as load_features, save as save_features, path as features_path
except ImportError:  # started directly: python3 tools/kimever_web_ui.py
  from kimever_features import DEFAULTS, load as load_features, save as save_features, path as features_path  # type: ignore[no-redef]

DEFAULT_STATUS_PATH = "/data/kimever/nda_status.json"
DEFAULT_PORT = 8099
DEFAULT_HOST = "0.0.0.0"

# Only the keys the switches drive may be written from the web page.
TOGGLE_KEYS = {
  "nda": "nda_enabled",
  "panda_patched": "nda_panda_patched",
  "nda_enabled": "nda_enabled",
  "nda_panda_patched": "nda_panda_patched",
}
# Numeric settings the page may change, with the same limits nda.load_config() applies.
NUMBER_LIMITS = {
  "nda_speed_offset_kmh": (-10.0, 20.0),
  "nda_press_interval_s": (0.3, 2.0),
  "nda_driver_cooldown_s": (5.0, 300.0),
  "nda_max_reduction_kmh": (0.0, 50.0),
}

MAX_BODY_BYTES = 4096
STATUS_FRESH_S = 5.0


# --------------------------------------------------------------------------- features


def read_features() -> dict:
  """Current settings, with defaults filled in for anything missing."""
  data = dict(DEFAULTS)
  data.update(load_features())
  return data


def _read_raw_features() -> dict:
  try:
    with open(features_path(), encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return {}
  return data if isinstance(data, dict) else {}


def update_features(changes: dict) -> dict:
  """
  Merge changes into the file and store it atomically.

  Unknown keys already in the file are kept: this page only owns its own keys.
  """
  merged = dict(DEFAULTS)
  merged.update(_read_raw_features())
  merged.update(changes)
  save_features(merged)
  return read_features()


# --------------------------------------------------------------------------- live status


def read_nda_status(path: str) -> dict | None:
  """The NDA state published by tools (see nda.py: NdaStatusWriter), if recent."""
  try:
    stat = os.stat(path)
    with open(path, encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return None
  if not isinstance(data, dict):
    return None

  age = max(0.0, time.time() - stat.st_mtime)
  data["age_s"] = round(age, 1)
  data["fresh"] = age <= STATUS_FRESH_S
  return data


class StatusSampler(threading.Thread):
  """
  Polls openpilot's messages for the status card.

  cereal.messaging is a prebuilt aarch64 library, so on a PC (or if the device's
  messaging stack is not up yet) the import fails; that is reported instead of
  crashing - the switches must keep working without it.
  """

  def __init__(self, status_path: str):
    super().__init__(daemon=True, name="kimever-status")
    self.status_path = status_path
    self.lock = threading.Lock()
    self._snapshot = {
      "available": False,
      "reason": "starting",
      "nda": None,
      "car": None,
      "lead": None,
    }

  # ---- public
  def snapshot(self) -> dict:
    with self.lock:
      snap = dict(self._snapshot)
    snap["nda"] = read_nda_status(self.status_path)
    return snap

  def _set(self, **fields) -> None:
    with self.lock:
      self._snapshot.update(fields)

  # ---- thread
  def run(self) -> None:
    try:
      import cereal.messaging as messaging
    except Exception as e:  # noqa: BLE001 - any import failure means "no live data"
      self._set(available=False, reason=f"cereal messaging unavailable ({type(e).__name__})")
      return

    try:
      # conflate: only the newest message of each service is kept, so the sampler
      # can sleep between reads without falling behind at 100 Hz.
      car_sock = messaging.sub_sock("carState", timeout=1000, conflate=True)
      radar_sock = messaging.sub_sock("radarState", timeout=1000, conflate=True)
    except Exception as e:  # noqa: BLE001
      self._set(available=False, reason=f"subscriber failed ({type(e).__name__})")
      return

    car = None
    lead = None
    self._set(available=True, reason="ok")

    while True:
      try:
        for sock in (car_sock, radar_sock):
          while True:
            msg = messaging.recv_one_or_none(sock)
            if msg is None:
              break
            which = msg.which()
            if which == "carState":
              cs = msg.carState
              car = {
                "v_ego_kmh": round(float(cs.vEgo) * 3.6, 1),
                "cruise_enabled": bool(cs.cruiseState.enabled),
                "cruise_available": bool(cs.cruiseState.available),
                "set_speed_kmh": round(float(cs.cruiseState.speed) * 3.6, 1),
                "gas": bool(cs.gasPressed),
                "brake": bool(cs.brakePressed),
                "standstill": bool(cs.standstill),
              }
            elif which == "radarState":
              rs = msg.radarState
              lead_one = rs.leadOne
              lead = {
                "present": bool(lead_one.status),
                "source": "radar" if lead_one.radar else "vision",
                "d_rel": round(float(lead_one.dRel), 1),
                "v_rel": round(float(lead_one.vRel), 1),
                "v_lead": round(float(lead_one.vLead), 1),
              }

        self._set(available=True, reason="ok", car=car, lead=lead)
        time.sleep(0.2)
      except Exception as e:  # noqa: BLE001 - keep the sampler alive whatever happens
        self._set(available=False, reason=f"message read failed ({type(e).__name__})")
        time.sleep(1.0)


# --------------------------------------------------------------------------- html

INDEX_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0f14">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Kimever · NDA</title>
<style>
  :root {
    --bg: #0b0f14; --card: #151c25; --card2: #1b2430; --line: #26303c;
    --text: #eaf1f8; --dim: #93a3b5; --on: #2fd07a; --off: #38424f; --warn: #ffb84d; --bad: #ff6a6a;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Apple SD Gothic Neo", "Noto Sans KR", Roboto, sans-serif; }
  body { padding: max(16px, env(safe-area-inset-top)) 16px calc(24px + env(safe-area-inset-bottom)); }
  .wrap { max-width: 560px; margin: 0 auto; }
  header { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 4px 0 16px; }
  h1 { font-size: 20px; margin: 0; font-weight: 700; letter-spacing: -0.2px; }
  .sub { font-size: 12px; color: var(--dim); }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: var(--bad); margin-right: 6px; vertical-align: 1px; }
  .dot.ok { background: var(--on); }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 16px; margin-bottom: 12px; }
  .row { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .title { font-size: 17px; font-weight: 650; }
  .desc { font-size: 12.5px; color: var(--dim); margin-top: 4px; line-height: 1.45; }
  .switch { flex: 0 0 auto; width: 92px; height: 52px; border-radius: 28px; border: 0; padding: 0; position: relative;
    background: var(--off); transition: background .18s ease; cursor: pointer; touch-action: manipulation; }
  .switch span { position: absolute; top: 5px; left: 5px; width: 42px; height: 42px; border-radius: 50%;
    background: #e9eef4; transition: transform .18s ease; box-shadow: 0 2px 6px rgba(0,0,0,.35); }
  .switch[aria-checked="true"] { background: var(--on); }
  .switch[aria-checked="true"] span { transform: translateX(40px); }
  .switch.busy { opacity: .55; }
  .hint { font-size: 12px; color: var(--dim); margin-top: 12px; line-height: 1.5; }
  .hint.warn { color: var(--warn); }
  .sectitle { font-size: 13px; color: var(--dim); text-transform: uppercase; letter-spacing: .6px; margin-bottom: 12px; }
  .stepper { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .stepper button { width: 68px; height: 52px; border-radius: 14px; border: 1px solid var(--line); background: var(--card2);
    color: var(--text); font-size: 24px; font-weight: 600; cursor: pointer; touch-action: manipulation; }
  .stepper button:disabled { opacity: .35; }
  .value { font-size: 30px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .value small { font-size: 13px; color: var(--dim); font-weight: 500; margin-left: 4px; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .cell { background: var(--card2); border-radius: 12px; padding: 12px; }
  .cell .k { font-size: 11.5px; color: var(--dim); letter-spacing: .3px; }
  .cell .v { font-size: 19px; font-weight: 650; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .cell .v small { font-size: 12px; color: var(--dim); font-weight: 500; margin-left: 3px; }
  .cell.wide { grid-column: span 2; }
  .badge { display: inline-block; font-size: 12px; padding: 2px 8px; border-radius: 8px; background: var(--off); color: var(--text); }
  .badge.on { background: rgba(47,208,122,.18); color: var(--on); }
  .badge.warn { background: rgba(255,184,77,.16); color: var(--warn); }
  .note { font-size: 12px; color: var(--dim); line-height: 1.55; margin-top: 4px; }
  .toast { position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%) translateY(20px); background: #23303d;
    color: var(--text); padding: 12px 18px; border-radius: 12px; font-size: 13.5px; opacity: 0; transition: all .2s ease;
    pointer-events: none; max-width: 90vw; text-align: center; }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .toast.bad { background: #4a2326; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>아이오닉 5 · Kimever</h1>
    <div class="sub"><span class="dot" id="dot"></span><span id="conn">연결 중…</span></div>
  </header>

  <section class="card">
    <div class="row">
      <div>
        <div class="title">NDA 자동 감속</div>
        <div class="desc">인식한 제한속도에 맞춰 순정 SCC 설정속도를 낮추고, 구간을 지나면 되돌립니다.</div>
      </div>
      <button class="switch" id="sw-nda" role="switch" aria-checked="false" aria-label="NDA 자동 감속"><span></span></button>
    </div>
    <div class="hint" id="hint-nda"></div>
  </section>

  <section class="card">
    <div class="row">
      <div>
        <div class="title">판다 펌웨어 패치</div>
        <div class="desc">SET_DECEL(감속 버튼)을 허용하는 panda 펌웨어를 올린 뒤 켜세요. 켜지 않으면 NDA는 스스로 멈춥니다.</div>
      </div>
      <button class="switch" id="sw-panda" role="switch" aria-checked="false" aria-label="판다 펌웨어 패치"><span></span></button>
    </div>
    <div class="hint" id="hint-panda"></div>
  </section>

  <section class="card">
    <div class="sectitle">제한속도 오프셋</div>
    <div class="stepper">
      <button id="off-minus" aria-label="오프셋 줄이기">−</button>
      <div class="value"><span id="off-value">0</span><small>km/h</small></div>
      <button id="off-plus" aria-label="오프셋 늘리기">+</button>
    </div>
    <div class="hint">목표 속도 = 인식 제한속도 + 오프셋 (−10 ~ +20)</div>
  </section>

  <section class="card">
    <div class="sectitle">실시간 상태</div>
    <div class="grid">
      <div class="cell"><div class="k">차량 속도</div><div class="v" id="v-speed">–</div></div>
      <div class="cell"><div class="k">SCC</div><div class="v" id="v-cruise">–</div></div>
      <div class="cell"><div class="k">설정 속도</div><div class="v" id="v-set">–</div></div>
      <div class="cell"><div class="k">인식 제한속도</div><div class="v" id="v-limit">–</div></div>
      <div class="cell wide"><div class="k">NDA 상태</div><div class="v" id="v-nda">–</div></div>
      <div class="cell wide"><div class="k">전방차량 (leadOne)</div><div class="v" id="v-lead">–</div></div>
    </div>
    <div class="hint" id="live-note"></div>
  </section>

  <div class="note">
    설정은 누르는 즉시 기기에 저장되지만, 차량 동작에는 <b>시동 OFF → ON</b>(또는 재부팅) 후에 적용됩니다.<br>
    이 페이지는 같은 와이파이에 연결된 폰에서만 열 수 있습니다.
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
"use strict";
const state = { features: null, status: null, pending: false };

function el(id) { return document.getElementById(id); }

function toast(msg, bad) {
  const t = el("toast");
  t.textContent = msg;
  t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => { t.className = "toast"; }, 2200);
}

function fmt(v, unit, digits) {
  if (v === null || v === undefined) return '<span style="color:#6d7b8a">–</span>';
  const n = Number(v);
  const s = Number.isFinite(n) ? (digits === undefined ? String(Math.round(n)) : n.toFixed(digits)) : "–";
  return s + (unit ? "<small>" + unit + "</small>" : "");
}

function renderFeatures(f) {
  state.features = f;
  const nda = !!f.nda_enabled;
  const panda = !!f.nda_panda_patched;
  el("sw-nda").setAttribute("aria-checked", nda ? "true" : "false");
  el("sw-panda").setAttribute("aria-checked", panda ? "true" : "false");

  const hintNda = el("hint-nda");
  const hintPanda = el("hint-panda");
  if (nda && !panda) {
    hintNda.className = "hint warn";
    hintNda.textContent = "NDA는 켜져 있지만 판다 패치가 꺼져 있습니다. 순정 panda가 감속 버튼을 막아 NDA가 곧 스스로 멈춥니다.";
  } else if (nda) {
    hintNda.className = "hint";
    hintNda.textContent = "켜짐 · 30km/h 이상, 순정 SCC 사용 중일 때만 동작합니다.";
  } else {
    hintNda.className = "hint";
    hintNda.textContent = "꺼짐 · 차량 동작은 전혀 바뀌지 않습니다.";
  }
  hintPanda.className = panda ? "hint" : "hint";
  hintPanda.textContent = panda
    ? "패치된 panda 펌웨어로 표시됨 · NDA 감속 버튼이 차량까지 전달됩니다."
    : "아직 순정 펌웨어입니다. NDA를 쓰려면 panda 펌웨어를 먼저 올려야 합니다.";

  const off = Math.round(Number(f.nda_speed_offset_kmh || 0));
  el("off-value").textContent = (off > 0 ? "+" : "") + off;
  el("off-minus").disabled = off <= -10;
  el("off-plus").disabled = off >= 20;
}

function renderStatus(s, meta) {
  state.status = s;
  const live = s && s.available && s.car;
  const nda = s ? s.nda : null;
  const ndaFresh = nda && nda.fresh;

  if (live) {
    el("v-speed").innerHTML = fmt(s.car.v_ego_kmh, "km/h");
    el("v-set").innerHTML = fmt(s.car.set_speed_kmh, "km/h");
    el("v-cruise").innerHTML = s.car.cruise_enabled
      ? '<span class="badge on">작동 중</span>'
      : (s.car.cruise_available ? '<span class="badge">대기</span>' : '<span class="badge">꺼짐</span>');
  } else {
    el("v-speed").innerHTML = '<span style="color:#6d7b8a">–</span>';
    el("v-set").innerHTML = '<span style="color:#6d7b8a">–</span>';
    el("v-cruise").innerHTML = '<span class="badge">정보 없음</span>';
  }

  if (ndaFresh && nda.limit_valid) {
    el("v-limit").innerHTML = fmt(nda.limit_kmh, "km/h");
  } else {
    el("v-limit").innerHTML = '<span style="color:#6d7b8a">없음</span>';
  }

  if (ndaFresh) {
    const names = {
      DISABLED: "꺼짐", IDLE: "대기", LOWERING: "감속 중", HOLDING: "유지",
      RESTORING: "복귀 중", COOLDOWN: "운전자 우선(대기)", UNAVAILABLE: "버튼 무효로 중단"
    };
    const name = names[nda.state] || nda.state;
    let extra = "";
    if (nda.state === "HOLDING" || nda.state === "LOWERING" || nda.state === "RESTORING") {
      extra = " · 목표 " + fmt(nda.target_kmh, "km/h");
    }
    if (nda.state === "COOLDOWN") extra = " · " + (nda.status || "");
    el("v-nda").innerHTML = '<span class="badge ' + (nda.active ? "on" : (nda.state === "UNAVAILABLE" ? "warn" : "")) + '">' +
      name + "</span><small>" + extra + "</small>";
  } else if (nda) {
    el("v-nda").innerHTML = '<span class="badge">마지막 ' + Math.round(nda.age_s) + '초 전</span>';
  } else {
    el("v-nda").innerHTML = '<span class="badge">주행 중 아님</span>';
  }

  if (live && s.lead && s.lead.present) {
    el("v-lead").innerHTML = fmt(s.lead.d_rel, "m") + ' <small>' + s.lead.source + " · Δv " +
      (s.lead.v_rel > 0 ? "+" : "") + s.lead.v_rel.toFixed(1) + " m/s</small>";
  } else {
    el("v-lead").innerHTML = '<span style="color:#6d7b8a">없음</span>';
  }

  const note = el("live-note");
  if (live) {
    note.className = "hint";
    note.textContent = "openpilot에서 1초마다 갱신합니다." + (s.car && s.car.brake ? " 브레이크 입력 중" : "") +
      (s.car && s.car.gas ? " 가속페달 입력 중" : "");
  } else {
    note.className = "hint warn";
    note.textContent = (s && s.reason ? s.reason : "실시간 데이터 없음") +
      " · 시동이 꺼져 있거나 openpilot이 실행 중이 아닐 수 있습니다.";
  }

  const dot = el("dot");
  dot.className = "dot ok";
  el("conn").textContent = meta && meta.messaging === "ok" ? "실시간 연결" : "기기 연결됨";
}

async function getState() {
  const r = await fetch("/api/state", { cache: "no-store" });
  if (!r.ok) throw new Error("HTTP " + r.status);
  return await r.json();
}

async function postJSON(path, body) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Kimever-UI": "1" },
    body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok || !data.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

async function refresh() {
  try {
    const s = await getState();
    renderFeatures(s.features);
    renderStatus(s.status, s.meta);
  } catch (e) {
    el("dot").className = "dot";
    el("conn").textContent = "연결 끊김";
  }
}

async function toggle(key) {
  if (state.pending || !state.features) return;
  const current = key === "nda" ? !!state.features.nda_enabled : !!state.features.nda_panda_patched;
  const next = !current;
  state.pending = true;
  const btn = el(key === "nda" ? "sw-nda" : "sw-panda");
  btn.classList.add("busy");
  try {
    const data = await postJSON("/api/toggle", { key: key, value: next });
    renderFeatures(data.features);
    toast(next ? "켜짐 · 시동을 껐다 켜면 적용됩니다" : "꺼짐 · 시동을 껐다 켜면 적용됩니다");
  } catch (e) {
    toast("저장 실패: " + e.message, true);
    refresh();
  } finally {
    state.pending = false;
    btn.classList.remove("busy");
  }
}

async function changeOffset(delta) {
  if (state.pending || !state.features) return;
  const current = Math.round(Number(state.features.nda_speed_offset_kmh || 0));
  const next = Math.min(20, Math.max(-10, current + delta));
  if (next === current) return;
  state.pending = true;
  el("off-minus").disabled = true;
  el("off-plus").disabled = true;
  try {
    const data = await postJSON("/api/set", { key: "nda_speed_offset_kmh", value: next });
    renderFeatures(data.features);
    toast("오프셋 " + (next > 0 ? "+" : "") + next + " km/h");
  } catch (e) {
    toast("저장 실패: " + e.message, true);
    refresh();
  } finally {
    state.pending = false;
  }
}

el("sw-nda").addEventListener("click", () => toggle("nda"));
el("sw-panda").addEventListener("click", () => toggle("panda_patched"));
el("off-minus").addEventListener("click", () => changeOffset(-1));
el("off-plus").addEventListener("click", () => changeOffset(1));

refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- http


class KimeverHandler(BaseHTTPRequestHandler):
  server_version = "KimeverUI/1.0"
  protocol_version = "HTTP/1.1"

  # ---- plumbing
  def log_message(self, fmt, *args):  # keep the device log clean
    pass

  def _send(self, code: int, body: bytes, content_type: str) -> None:
    self.send_response(code)
    self.send_header("Content-Type", content_type)
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.send_header("X-Content-Type-Options", "nosniff")
    self.end_headers()
    try:
      self.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
      pass

  def _json(self, code: int, payload: dict) -> None:
    self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

  def _error(self, code: int, message: str) -> None:
    self._json(code, {"ok": False, "error": message})

  def _read_json_body(self) -> dict | None:
    try:
      length = int(self.headers.get("Content-Length") or 0)
    except ValueError:
      return None
    if length <= 0 or length > MAX_BODY_BYTES:
      return None
    raw = self.rfile.read(length)
    try:
      data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
      return None
    return data if isinstance(data, dict) else None

  def _same_page_post(self) -> bool:
    """
    Refuse form posts from other sites: only our own page sends this header
    with a JSON body, so a random web page the phone visits cannot flip NDA.
    """
    content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    return content_type == "application/json" and self.headers.get("X-Kimever-UI") == "1"

  def _state_payload(self) -> dict:
    sampler = getattr(self.server, "sampler", None)
    status = sampler.snapshot() if sampler is not None else {"available": False, "reason": "no sampler"}
    return {
      "ok": True,
      "features": read_features(),
      "status": status,
      "meta": {
        "features_path": features_path(),
        "status_path": getattr(self.server, "status_path", DEFAULT_STATUS_PATH),
        "messaging": "ok" if status.get("available") else "unavailable",
        "server_time": round(time.time(), 2),
      },
    }

  # ---- GET
  def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
    try:
      path = self.path.split("?", 1)[0]
      if path in ("/", "/index.html"):
        self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
      elif path == "/api/state":
        self._json(200, self._state_payload())
      elif path == "/api/features":
        self._json(200, {"ok": True, "features": read_features()})
      elif path == "/health":
        self._json(200, {"ok": True, "service": "kimever_web_ui"})
      elif path == "/favicon.ico":
        self._send(204, b"", "image/x-icon")
      else:
        self._error(404, "not found")
    except Exception as e:  # noqa: BLE001 - a bad request must not kill the server
      self._error(500, f"{type(e).__name__}: {e}")

  # ---- POST
  def do_POST(self) -> None:  # noqa: N802
    self.close_connection = True  # a refused POST must not desync a kept-alive connection
    try:
      if not self._same_page_post():
        self._error(403, "forbidden")
        return

      body = self._read_json_body()
      if body is None:
        self._error(400, "expected a small JSON body")
        return

      path = self.path.split("?", 1)[0]
      if path == "/api/toggle":
        key = str(body.get("key", ""))
        if key not in TOGGLE_KEYS:
          self._error(400, f"unknown key: {key}")
          return
        value = body.get("value")
        if not isinstance(value, bool):
          self._error(400, "value must be true or false")
          return
        features = update_features({TOGGLE_KEYS[key]: value})
        self._json(200, {"ok": True, "features": features, "applies": "next drive (car off/on or reboot)"})
        return

      if path == "/api/set":
        key = str(body.get("key", ""))
        if key not in NUMBER_LIMITS:
          self._error(400, f"unknown key: {key}")
          return
        try:
          value = float(body.get("value"))
        except (TypeError, ValueError):
          self._error(400, "value must be a number")
          return
        low, high = NUMBER_LIMITS[key]
        features = update_features({key: max(low, min(high, value))})
        self._json(200, {"ok": True, "features": features, "applies": "next drive (car off/on or reboot)"})
        return

      self._error(404, "not found")
    except Exception as e:  # noqa: BLE001
      self._error(500, f"{type(e).__name__}: {e}")


class KimeverServer(ThreadingHTTPServer):
  daemon_threads = True
  allow_reuse_address = True

  def __init__(self, address, handler, status_path: str, sampler: StatusSampler | None):
    self.status_path = status_path
    self.sampler = sampler
    super().__init__(address, handler)


def build_server(host: str, port: int, status_path: str, with_sampler: bool = True) -> KimeverServer:
  sampler = None
  if with_sampler:
    sampler = StatusSampler(status_path)
    sampler.start()
  return KimeverServer((host, port), KimeverHandler, status_path, sampler)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Kimever web toggle UI (NDA / panda patch)")
  parser.add_argument("--host", default=os.environ.get("KIMEVER_UI_HOST", DEFAULT_HOST))
  parser.add_argument("--port", type=int, default=int(os.environ.get("KIMEVER_UI_PORT", DEFAULT_PORT)))
  parser.add_argument("--status", default=os.environ.get("KIMEVER_NDA_STATUS", DEFAULT_STATUS_PATH),
                      help="NDA status file written by openpilot")
  parser.add_argument("--no-sampler", action="store_true", help="do not subscribe to openpilot messages")
  args = parser.parse_args(argv)

  try:
    server = build_server(args.host, args.port, args.status, not args.no_sampler)
  except OSError as e:
    print(f"cannot listen on {args.host}:{args.port}: {e}", file=sys.stderr)
    return 1

  print(f"kimever web ui: http://{args.host}:{args.port}  (features {features_path()})", flush=True)
  try:
    server.serve_forever(poll_interval=0.5)
  except KeyboardInterrupt:
    pass
  finally:
    server.shutdown()
    server.server_close()
  return 0


if __name__ == "__main__":
  sys.exit(main())
