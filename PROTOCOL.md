# 可靠傳輸協定參考手冊

本文件詳細說明 `com_tool.py` / `com_tool_web.html` 共用的自訂可靠傳輸協定，
供日後在其他平台（Android App、Termux、新的實作等）參考實作時快速查閱。

兩個版本的協定邏輯完全一致，只是語言不同（Python `_process_reliable_data` /
JavaScript `processReliableData`）。只要遵守本文件的格式，兩端就能互通。

---

## 1. 控制碼一覽

每種封包以開頭的第一個 byte（控制碼）區分類型。

| 名稱 | 數值 (hex) | 數值 (dec) | 用途 |
|---|---|---|---|
| SOH | `0x01` | 1  | 檔案資訊封包（檔名） |
| STX | `0x02` | 2  | 資料封包（檔案內容分塊） |
| ETX | `0x03` | 3  | 封包結束標記（出現在封包尾端，不是獨立封包） |
| EOT | `0x04` | 4  | 傳輸結束標記（獨立的單一 byte，無封包結構） |
| ENQ | `0x05` | 5  | 測試封包（顯示到畫面但不寫入檔案） |
| ACK | `0x06` | 6  | 確認收到（回應用） |
| NAK | `0x15`| 21 | 要求重傳（回應用） |

---

## 2. 封包格式

### 2.1 一般封包格式（SOH / STX / ENQ 共用）

```
[控制碼][SEQ][LEN][DATA...][CHECKSUM][ETX]
  1B     1B   1B   LEN bytes   1B      1B
```

| 欄位 | 大小 | 說明 |
|---|---|---|
| 控制碼 | 1 byte | `SOH`(0x01) / `STX`(0x02) / `ENQ`(0x05) 其中之一，決定封包用途 |
| SEQ | 1 byte | 封包序號，範圍 0~255，超過後歸零循環（`(seq + 1) % 256`） |
| LEN | 1 byte | `DATA` 欄位的長度，單位 byte。**因為只有 1 byte，最大值是 255** |
| DATA | LEN bytes | 實際承載的資料內容（檔名字串 / 檔案內容分塊 / 測試文字） |
| CHECKSUM | 1 byte | 對 `[SEQ][LEN][DATA...]` 三者連接後的 bytes 做 XOR 校驗（見第 4 節） |
| ETX | 1 byte | 固定值 `0x03`，標記封包結束 |

封包總長度 = `3 + LEN + 2` bytes（控制碼+SEQ+LEN 共 3 bytes，加上 DATA，加上
CHECKSUM+ETX 共 2 bytes）。

**三種控制碼在這個共用格式下的語意差異：**

| 控制碼 | DATA 內容 | 接收端行為 |
|---|---|---|
| `SOH` (0x01) | 檔名字串（UTF-8 編碼） | 收到後自動在指定目錄開啟新檔案準備寫入，`SEQ` 固定為 `0` |
| `STX` (0x02) | 檔案內容的一個分塊（原始 bytes，不限編碼） | 依 `SEQ` 檢查是否為新封包，寫入檔案；`SEQ` 從 0 開始遞增，每個檔案傳輸開始時重置為 0 |
| `ENQ` (0x05) | 測試用文字（UTF-8 編碼） | 僅顯示到畫面，不寫入任何檔案；`SEQ` 固定為 `0`（目前實作恆為 0，不遞增） |

### 2.2 ACK / NAK 格式（回應封包）

```
[ACK 或 NAK][SEQ]
     1B       1B
```

固定 2 bytes，沒有 LEN/DATA/CHECKSUM/ETX。`SEQ` 是「正在確認/要求重傳的那個
封包的序號」，讓發送端可以比對是不是自己在等的那個封包的回應。

| 控制碼 | 說明 |
|---|---|
| `ACK` (0x06) + SEQ | 校驗成功，確認收到序號為 SEQ 的封包 |
| `NAK` (0x15) + SEQ | 校驗失敗（checksum 不符或 ETX 不對），要求重傳序號為 SEQ 的封包 |

### 2.3 EOT 格式（傳輸結束標記）

```
[EOT]
 1B
```

固定且僅有 1 byte，沒有任何附加欄位。發送端傳完整個檔案的所有 STX 分塊後，
送出這個單一 byte 作為結束信號。接收端收到後：
1. 強制清空顯示用的暫存緩衝區（即使內容還沒湊成完整可解碼的字元也會輸出）
2. 關閉正在寫入的檔案（若有）
3. 顯示「接收完成」訊息

---

## 3. 完整傳輸流程（檔案傳送）

```
發送端                                    接收端
  |                                          |
  |-- SOH, seq=0, data=檔名 ---------------->| 自動以此檔名開啟新檔案
  |<------------- ACK, seq=0 ----------------|   （若 ETX/checksum 正確才回 ACK，
  |                                          |    否則回 NAK，發送端依 NAK 重傳）
  |                                          |
  |-- STX, seq=0, data=分塊#0 -------------->| 檢查 seq 是否為期望序號，寫入檔案
  |<------------- ACK, seq=0 ----------------|
  |                                          |
  |-- STX, seq=1, data=分塊#1 -------------->|
  |<------------- ACK, seq=1 ----------------|
  |            ...（依檔案大小重複，每塊最大 CHUNK_SIZE bytes）...
  |                                          |
  |-- STX, seq=N, data=分塊#N -------------->|
  |<------------- ACK, seq=N ----------------|
  |                                          |
  |-- EOT ---------------------------------->| 關閉檔案，顯示「接收完成」
  |                                          |
```

**測試封包（ENQ）流程**（用於「發送資料」欄位，非檔案傳輸）：
```
發送端                                    接收端
  |-- ENQ, seq=0, data=文字內容 ------------>| 顯示到畫面（不寫入檔案）
  |<------------- ACK, seq=0 ----------------|
```

---

## 4. Checksum 計算方式

**演算法：對 `[SEQ, LEN] + DATA` 這段 bytes 做逐位元組 XOR**

```python
def calculate_checksum(data: bytes) -> int:
    checksum = 0
    for b in data:
        checksum ^= b
    return checksum

# 呼叫方式（建構封包時）：
checksum = calculate_checksum(bytes([seq, length]) + data)
```

```javascript
function calculateChecksum(bytes) {
  let c = 0;
  for (const b of bytes) c ^= b;
  return c;
}

// 呼叫方式：
const checksum = calculateChecksum(concatBytes(new Uint8Array([seq, length]), data));
```

**注意**：checksum 只涵蓋 `SEQ + LEN + DATA`，**不包含控制碼本身，也不包含
ETX**。驗證時用同樣方式重新計算一次，和封包裡收到的 `CHECKSUM` 欄位比對。

---

## 5. 關鍵參數（兩版本需保持一致才能互通）

| 參數 | 數值 | 說明 |
|---|---|---|
| `CHUNK_SIZE` | 128 bytes | 每個 STX 封包攜帶的資料分塊大小上限。**理論上限是 255**（因為 LEN 欄位只有 1 byte），但目前統一用 128 以降低封包數量和逾時風險 |
| `MAX_RETRIES` | 5 次 | 單一封包（含 SOH 檔名封包）逾時或收到 NAK 時，最多重傳的次數。超過仍失敗則中止整個傳輸並顯示錯誤 |
| `ACK_TIMEOUT` | 0.2 秒 (200ms) | 發送端送出封包後，等待對應 ACK/NAK 回應的逾時時間。超過此時間沒收到任何回應，視為逾時並重傳 |

這三個數字如果要調整，**發送端跟接收端都要用一致的理解**（尤其 `CHUNK_SIZE`
會影響接收端的 `length > CHUNK_SIZE` 的異常檢查邏輯），但协议本身允許兩端用
不同的 `ACK_TIMEOUT`/`MAX_RETRIES`（這兩個只影響「發送端」自己的重傳行為，
不是雙方要協商一致的欄位）。

---

## 6. 序號 (SEQ) 規則

- **STX 資料封包**：從 `0` 開始，每成功傳送一個封包（收到正確 ACK）就
  `(seq + 1) % 256`，循環使用（超過 255 回到 0）。接收端用 `expected_seq`
  追蹤「期望收到的下一個序號」：
  - 若收到的 `seq == expected_seq`：視為新封包，寫入資料，`expected_seq` 遞增
  - 若收到的 `seq != expected_seq`（通常是重複的舊封包，因 ACK 在路上遺失
    導致發送端誤判逾時重傳）：**只回 ACK，不重複寫入資料**，避免檔案內容
    重複
- **SOH 檔名封包**：固定 `seq = 0`
- **ENQ 測試封包**：固定 `seq = 0`（目前實作沒有讓它遞增，每次發送測試資料
  都是獨立的 `seq=0`，不是連續流的一部分）
- 每次開始接收新檔案（收到新的 SOH）時，接收端的 `expected_seq` 會重置為 `0`

---

## 7. 封包解析時的邊界檢查（接收端防呆邏輯）

依序檢查緩衝區（逐 byte 累積、可能分批到達）：

1. 若緩衝區開頭是 `EOT`，不需等待後續 byte，立即處理並移除這 1 byte
2. 若緩衝區不足 2 bytes，等待更多資料（因為最短的合法封包起碼要 2 bytes，
   即 ACK/NAK）
3. 若開頭是 `ACK`/`NAK`，讀取接下來 1 byte 當作 SEQ，共消耗 2 bytes
4. 若開頭是 `SOH`/`ENQ`，至少需要 5 bytes 才能知道完整封包長度
   （控制碼+SEQ+LEN+CHECKSUM+ETX，DATA 若為空則剛好 5 bytes）；算出
   `packet_size = 3 + LEN + 2` 後，若緩衝區還不夠長就繼續等待
5. 若開頭是 `STX`，邏輯同上，另外多一層檢查：**若 `LEN > CHUNK_SIZE`，視為
   異常封包，丟棄這 1 byte（不是丟棄整個宣稱的封包長度），往後找下一個可能
   的封包起始碼**，避免因為雜訊或錯位解析導致試圖配置異常大的緩衝區
6. 封包湊齊後，驗證結尾的 `ETX` 是否為 `0x03`：
   - 若不是：代表封包起始位置判斷錯誤（可能是雜訊或資料流中剛好出現一個
     誤判為控制碼的 byte），**只丟棄 1 byte**，從下一個位置重新嘗試找封包
     起始碼，而不是丟棄整個猜測長度
   - 若是：繼續驗證 checksum
7. Checksum 驗證：
   - 正確：依封包類型做對應處理（開檔案 / 寫入資料 / 顯示文字），並回 `ACK`
   - 錯誤：回 `NAK`，要求發送端重傳同一個 `SEQ`
8. 非以上任何已知控制碼開頭的 byte：視為雜訊，丟棄這 1 byte，繼續往後找下
   一個可能的封包起始碼

這套「找不到就丟 1 byte 繼續找」的設計，讓協定對雜訊、位元組錯位有一定的
自我修復能力，不會因為一個錯誤 byte 就讓整個解析狀態機卡死。

---

## 8. Serial Port 底層設定

兩端都必須使用以下設定才能正確通訊：

| 設定項 | 數值 |
|---|---|
| Data bits | 8 |
| Parity | None |
| Stop bits | 1 |
| 軟體流控 (XON/XOFF) | 關閉 |
| 硬體流控 (RTS/CTS, DTR/DSR) | 關閉 |
| Baudrate | 雙方需一致（9600 ~ 3000000，依裝置支援度而定） |

（俗稱 8N1，無流控。關閉流控是為了避免協定中的控制碼 `0x11`/`0x13`
被底層驅動誤判為 XON/XOFF 字元而被攔截。）

---

## 9. 範例：完整的 STX 封包 byte 序列

假設要傳送 `seq=5`，資料是文字 `"Hi"`（UTF-8 為 `0x48 0x69`，2 bytes）：

```
計算：
  SEQ    = 0x05
  LEN    = 0x02
  DATA   = 0x48 0x69
  CHECKSUM = calculate_checksum([0x05, 0x02, 0x48, 0x69])
           = 0x05 ^ 0x02 ^ 0x48 ^ 0x69
           = 0x2E

封包 bytes：
  02 05 02 48 69 2E 03
  ^^ ^^ ^^ ^^^^^ ^^ ^^
  STX SEQ LEN DATA  CHK ETX
```

接收端收到 `06 05`（`ACK` + `seq=5`）代表確認成功。
若收到 `15 05`（`NAK` + `seq=5`），代表 checksum 或 ETX 驗證失敗，需要重傳
同樣內容的封包。

---

## 10. 原始碼對照位置

| 項目 | Python (`com_tool.py`) | JavaScript (`com_tool_web.html`) |
|---|---|---|
| 控制碼常數 | 第 10~16 行 | `const SOH = ...` |
| Checksum 計算 | `calculate_checksum()` | `calculateChecksum()` |
| 封包解析主邏輯 | `_process_reliable_data()` | `processReliableData()` |
| 建構 STX 封包 | `_build_packet()` | `buildPacket()` |
| 建構 SOH 封包 | `_build_filename_packet()` | `buildFilenamePacket()` |
| 發送 ACK/NAK | `_send_ack()` / `_send_nak()` | `sendAck()` / `sendNak()` |
| 等待 ACK（含逾時） | `self.ack_event.wait(timeout=ACK_TIMEOUT)` | `waitForAck(ACK_TIMEOUT_MS)` |
| 發送檔案（可靠模式） | `_send_file_reliable()` | `sendFileReliable()` |
| 接收端開啟新檔案 | `_open_rx_file()` | `openRxFile()` |
| 收到 EOT 後處理 | `_auto_stop_logging()` | `autoStopLogging()` |
