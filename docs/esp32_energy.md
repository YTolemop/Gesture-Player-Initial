# ESP32 能量罐

測試用的總結頁（含協定模擬器與驗收清單）：用瀏覽器開啟 [`esp32_energy_summary.html`](esp32_energy_summary.html)。

ESP32 是外接的「能量罐」：辨識出技能手勢後，Python 端必須先詢問能量罐，獲准才把技能送到競技場；被拒絕時該通道改送 `NONE`。

氣量只由競技場計算。競技場在戰鬥中約每秒 20 次推送 `controller:energy`（本人氣量、失衡、無限氣，以及本局各技能槽實際耗氣），Python 轉成 `SYNC`／`COST` 送給 ESP32，ESP32 依同步來的氣量判斷。因此 ESP32、終端機與網頁氣條顯示同一個數字，扣氣、回氣、格擋耗氣、失衡、暫停與無限氣規則都以競技場為準。

```text
                         controller:energy（約 20Hz）
競技場 ─────────────────────────────────────────────┐
  ▲                                                 ▼
  │ input:state      鏡頭 → Pipeline.predict() → EnergyGate.filter()
  └───────────────── ArenaClient.send() ◀─────────  │  ▲
                                          SYNC/COST/REQ │  │ OK/NO
                                                    ▼  │
                                                ESP32 能量罐
```

需要支援 `controller:energy` 的競技場版本（Gesture-arena `feat/controller-energy`）。舊版競技場不推送氣量，ESP32 會一律回 `NO … STALE`，終端機顯示 `no arena qi update`。

## 判斷流程

- 預設需要能量的指令：`ATTACK_SKILL`、`DEFENSE_SKILL`、`CONTROL_SKILL`、`ULTIMATE`。可用 `--energy-labels` 調整。
- 獲准的按壓只詢問一次，維持期間沿用；離開至少 0.12 秒才算放開，對應競技場離開 6 tick 才能再觸發的規則，辨識閃爍不會重複詢問。
- 被拒絕的按壓在維持手勢期間每 0.1 秒重新詢問。競技場這段時間只收到 `NONE`，所以氣量一夠、獲准時仍是一次新的按下，技能會放出來。
- ESP32 核准後會先暫扣，避免下一次同步前連續核准；下一筆 `SYNC` 會換回競技場的實際氣量。競技場仍會檢查冷卻、硬直與解鎖，拒絕時氣量不變，下一筆同步就會修正暫扣。
- 超過 0.5 秒沒有同步（倒數、暫停、結算、準備區，或競技場太舊）一律拒絕。
- ESP32 沒有回應（逾時 0.15 秒、斷線）時預設擋下技能；加 `--energy-fail-open` 則改為放行。
- 比賽／階段／世代變更時，與 `Pipeline.reset()` 一起清除按壓狀態。

## 序列協定

USB 序列埠，115200 baud，ASCII 文字，每行以 `\n` 結尾（`\r` 會被忽略）。氣量與耗氣一律以「百分之一氣」的整數傳送，例如 2.5 氣寫成 `250`。`<id>` 是 Python 端遞增的整數，回覆以 id 對應請求；不認得的行（開機訊息、逾時請求的遲到回覆）一律忽略。

| PC → ESP32 | ESP32 → PC | 說明 |
| --- | --- | --- |
| `PING` | `PONG <qi> <max>` | 連線握手；開埠後 ESP32 可能重開機，Python 會在 3 秒內重試 |
| `COST <LABEL> <cost>` | （不回覆） | 該指令本局的耗氣；玩家換技能時才重送 |
| `SYNC <qi> <max> <imbalance> <infinite>` | （不回覆） | 競技場氣量快照；`imbalance`、`infinite` 為 `0` 或 `1` |
| `REQ <id> <LABEL>` | `OK <id> <qi>` 或 `NO <id> <qi> <reason>` | 申請施放；`OK` 時已暫扣 |

`NO` 的原因：`STALE`（0.5 秒內沒有同步）、`UNKNOWN`（還沒收到該指令的耗氣）、`IMBALANCE`（失衡中）、`QI`（氣量不足）。耗氣為 0 或無限氣時一律核准。開機時 ESP32 會送出 `READY <qi> <max>`，Python 不依賴此行。

## 韌體

`firmware/esp32_energy_can/esp32_energy_can.ino`，使用 Arduino IDE 或 PlatformIO 搭配 ESP32 Arduino core 燒錄。韌體不自行回氣，也沒有固定耗氣表。檔案開頭可調整：

| 設定 | 預設 | 說明 |
| --- | --- | --- |
| `STALE_MS` | 500 | 超過這段時間沒有 `SYNC` 就拒絕 |
| `LED_PIN` | 2 | 獲准時閃 150ms；同步中且滿氣時常亮 |

ESP32-S3／C3 使用原生 USB 時，請在 Arduino IDE 啟用 **USB CDC On Boot**，`Serial` 才會走 USB 埠；板上 LED 腳位依板子調整。

## 使用

```powershell
.\.venv\Scripts\python.exe main.py run --server "https://ga-game.codpy.org" --pair-code "012345" --energy-port COM5
```

終端機每秒顯示 `qi=<目前氣量>/6`，應與網頁氣條相同。Linux／macOS 的序列埠類似 `/dev/ttyUSB0`、`/dev/ttyACM0` 或 `/dev/cu.usbserial-*`；WSL 需先用 `usbipd` 轉接 USB 裝置。`--energy-port` 也接受 pyserial URL，例如 `socket://192.168.1.50:3333`，可接到自行加上 Wi-Fi TCP 轉接的 ESP32。

不加 `--energy-port` 時完全不使用能量罐，行為與原本相同。
