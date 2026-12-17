# Kimever web toggle UI (폰에서 켜고 끄는 화면)

이 포크의 `selfdrive/ui/ui`는 소스가 없는 aarch64 프리빌트 바이너리라 설정 화면에
체크박스를 새로 넣을 수 없습니다. 대신 기기 안에서 작은 HTTP 서버를 띄우고, 같은
와이파이에 연결된 폰 브라우저에서 큰 스위치로 기능을 켜고 끕니다.

```
폰 브라우저  →  http://<C3 IP>:8099
```

* Python 표준 라이브러리(`http.server`, `json`)만 사용합니다. 추가 설치 필요 없음.
* 쓰는 설정은 기존 CLI(`tools/kimever_features.py`)와 같은 파일입니다:
  `/data/kimever/features.json`

## 화면에 있는 것

| 항목 | 하는 일 | 저장되는 키 |
|---|---|---|
| **NDA 자동 감속** | 제한속도를 인식하면 순정 SCC 설정속도를 낮추고, 구간이 끝나면 복귀 | `nda_enabled` |
| **판다 펌웨어 패치** | SET_DECEL을 허용하는 panda 펌웨어를 올렸는지 표시 (켜야 safety 플래그가 panda로 전달) | `nda_panda_patched` |
| **제한속도 오프셋** | 목표 속도 = 제한속도 + 오프셋 (−10 ~ +20 km/h) | `nda_speed_offset_kmh` |
| **실시간 상태** | 차량 속도, SCC 상태, 설정 속도, 인식 제한속도, NDA 상태, 전방차량(leadOne) | – |

설정은 누르는 즉시 기기에 저장되지만, **차량 동작에는 시동 OFF → ON(또는 재부팅) 후**에
적용됩니다. 차량 인터페이스가 만들어질 때 `features.json`을 읽기 때문입니다.

## 실행

```bash
# 보통은 아무것도 할 필요 없습니다: 프로세스 매니저가 부팅 때 자동 실행합니다.
# (system/manager/process_config.py 의 kimever_web_ui)

tools/start_kimever_ui.sh          # 지금 바로 띄우고 싶을 때 (포트 8099)
tools/start_kimever_ui.sh stop     # 끄기
python3 tools/kimever_web_ui.py --port 8123   # 포그라운드로 직접 실행
```

기기 IP는 `ip addr show wlan0` 또는 같은 공유기에 붙은 폰의 공유기 관리 화면에서 확인합니다.

## 실시간 상태가 어디서 오는가

| 값 | 출처 |
|---|---|
| 차량 속도 / SCC / 설정 속도 / 페달 | `carState` (cereal messaging) |
| 전방차량 거리·상대속도 | `radarState.leadOne` |
| NDA 상태·목표속도·인식 제한속도 | `carcontroller`가 1초에 한 번 `/data/kimever/nda_status.json`에 기록 |

`cereal.messaging`은 aarch64 프리빌트라 PC에서는 import되지 않습니다. 그때는 상태 카드가
"cereal messaging unavailable"로 표시되고, 스위치 자체는 정상 동작합니다.

## 안전 / 보안

* 서버는 기기의 모든 인터페이스(`0.0.0.0`)에 열립니다. 같은 와이파이(차량 핫스팟)에
  붙은 기기만 접근할 수 있다는 뜻이므로, 핫스팟 비밀번호를 공유하지 마세요.
* `POST /api/toggle`, `POST /api/set`은 JSON 본문과 `X-Kimever-UI: 1` 헤더를 요구합니다.
  다른 사이트의 폼 전송(CSRF)으로 NDA를 바꿀 수 없게 하기 위한 것입니다.
* 이 프로세스는 주행에 관여하지 않습니다. 파일을 읽지 못하거나 서버가 죽어도 openpilot은
  그대로 동작하며, 매니저가 다시 띄웁니다. import 단계에서 문제가 생기면 그 프로세스만
  꺼지고 매니저는 계속 부팅합니다 (`KimeverStatusUIProcess`).

## API (스크립트에서 쓸 때)

```bash
curl -s http://127.0.0.1:8099/api/state

curl -s -X POST http://127.0.0.1:8099/api/toggle \
  -H 'Content-Type: application/json' -H 'X-Kimever-UI: 1' \
  -d '{"key":"nda","value":true}'

curl -s -X POST http://127.0.0.1:8099/api/set \
  -H 'Content-Type: application/json' -H 'X-Kimever-UI: 1' \
  -d '{"key":"nda_speed_offset_kmh","value":3}'
```
