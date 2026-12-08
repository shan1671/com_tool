import os
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import serial
import serial.tools.list_ports

# 協定常數
SOH = 0x01  # 檔案資訊封包（包含檔名）
STX = 0x02  # 資料封包開始
ETX = 0x03  # 封包結束
EOT = 0x04  # 傳輸結束
ENQ = 0x05  # 測試封包（顯示到畫面，不寫入檔案）
ACK = 0x06  # 確認收到
NAK = 0x15  # 要求重傳
CHUNK_SIZE = 128  # 每個封包的資料大小 (LEN 欄位 1 byte，最大 255)
MAX_RETRIES = 5  # 最大重傳次數 (高速時可能需要更多重傳)
ACK_TIMEOUT = 0.2  # 等待 ACK 的逾時時間 (秒，適當放寬減少誤判)


def calculate_checksum(data: bytes) -> int:
    """計算 XOR 校驗碼"""
    checksum = 0
    for b in data:
        checksum ^= b
    return checksum


def bytes_to_hex_display(data: bytes) -> str:
    """將 bytes 轉成以空格分隔的 16 進位字串，用於畫面顯示"""
    return " ".join(f"{b:02X}" for b in data) + " "


def parse_hex_input(text: str) -> bytes:
    """將使用者輸入的 16 進位字串（可用空白分隔，如 "02 1A FF"）轉成 bytes"""
    cleaned = text.replace(" ", "").replace("-", "")
    if len(cleaned) % 2 != 0:
        raise ValueError("Hex 字串長度必須為偶數")
    return bytes.fromhex(cleaned)


class SerialApp:

    def __init__(self, root):
        self.root = root
        self.root.title("COM Port 序列通訊工具 v2.0")
        self.root.geometry("900x600")

        self.ser = None
        self.is_receiving = False
        self.receive_thread = None
        self.log_file = None  # 用於寫入接收資料的檔案
        self.rx_save_dir = os.getcwd()  # 接收檔案儲存目錄，預設為執行目錄

        # 顯示與傳輸選項
        self.reliable_mode = tk.BooleanVar(value=True)  # 預設勾選可靠傳輸
        self.display_received = tk.BooleanVar(value=False)  # 預設不顯示接收資料
        self.rx_buffer = bytearray()  # 協定解析緩衝區
        self.rx_data_buffer = bytearray()  # 累積已確認的原始資料（未解碼）
        self.expected_seq = 0  # 期望的下一個序號
        self.ack_event = threading.Event()  # 等待 ACK 的事件
        self.ack_received = False  # ACK 是否收到
        self.ack_seq = -1  # 收到的 ACK 序號

        self.setup_ui()
        self.refresh_ports()

    def setup_ui(self):
        """建構 GUI 介面"""
        # --- 上方設定區塊 ---
        config_frame = ttk.LabelFrame(self.root, text="連線設定", padding=10)
        config_frame.pack(fill="x", padx=10, pady=5)

        # COM Port 下拉選單
        tk.Label(config_frame, text="COM Port:").grid(
            row=0, column=0, sticky="w"
        )
        self.port_combobox = ttk.Combobox(config_frame, width=15)
        self.port_combobox.grid(row=0, column=1, padx=5)

        # 重新整理按鈕
        self.btn_refresh = tk.Button(
            config_frame, text="🔄 重新整理", command=self.refresh_ports
        )
        self.btn_refresh.grid(row=0, column=2, padx=5)

        # 波特率下拉選單
        tk.Label(config_frame, text="波特率 (Baudrate):").grid(
            row=0, column=3, sticky="w", padx=10
        )
        self.baud_combobox = ttk.Combobox(
            config_frame,
            values=[
                "9600",
                "19200",
                "38400",
                "57600",
                "115200",
                "230400",
                "460800",
                "921600",
                "1000000",
                "1500000",
                "2000000",
                "3000000",
            ],
            width=10,
        )
        self.baud_combobox.current(4)  # 預設 115200
        self.baud_combobox.grid(row=0, column=4, padx=5)

        # 連線 / 斷開按鈕
        self.btn_connect = tk.Button(
            config_frame,
            text="開啟連線",
            bg="lightgreen",
            command=self.toggle_connect,
        )
        self.btn_connect.grid(row=0, column=5, padx=15)

        # --- 中間接收資料區塊 ---
        receive_frame = ttk.LabelFrame(self.root, text="接收資料", padding=10)
        receive_frame.pack(fill="both", expand=True, padx=10, pady=5)

        # 工具列：Hex 顯示切換與清除按鈕
        rx_toolbar = tk.Frame(receive_frame)
        rx_toolbar.pack(fill="x", pady=(0, 5))

        self.hex_display = tk.BooleanVar(value=False)
        self.chk_hex_display = tk.Checkbutton(
            rx_toolbar, text="Hex 顯示", variable=self.hex_display
        )
        self.chk_hex_display.pack(side="left")

        self.btn_clear_receive = tk.Button(
            rx_toolbar, text="清除", command=self._clear_receive
        )
        self.btn_clear_receive.pack(side="right")

        txt_container = tk.Frame(receive_frame)
        txt_container.pack(fill="both", expand=True)

        self.txt_receive = tk.Text(txt_container, wrap="word", state="disabled", height=10)
        self.txt_receive.pack(fill="both", expand=True, side="left")

        scrollbar = tk.Scrollbar(txt_container, command=self.txt_receive.yview)
        scrollbar.pack(fill="y", side="right")
        self.txt_receive.config(yscrollcommand=scrollbar.set)

        # 右鍵選單 - 複製功能
        self.context_menu = tk.Menu(self.txt_receive, tearoff=0)
        self.context_menu.add_command(label="複製", command=self._copy_selection)
        self.context_menu.add_command(label="全選", command=self._select_all)
        self.txt_receive.bind("<Button-3>", self._show_context_menu)

        # --- 傳輸檔案區塊 ---
        file_frame = ttk.LabelFrame(self.root, text="傳輸檔案", padding=10)
        file_frame.pack(fill="x", padx=10, pady=5)

        # 第一行：選項與按鈕
        row1 = tk.Frame(file_frame)
        row1.pack(fill="x", pady=(0, 5))

        self.chk_reliable = tk.Checkbutton(
            row1, text="可靠傳輸模式", variable=self.reliable_mode
        )
        self.chk_reliable.pack(side="left", padx=5)

        self.chk_display = tk.Checkbutton(
            row1, text="顯示接收資料", variable=self.display_received
        )
        self.chk_display.pack(side="left", padx=5)

        self.btn_send_file = tk.Button(
            row1, text="讀取檔案並發送", command=self.send_file
        )
        self.btn_send_file.pack(side="left", padx=5)

        self.lbl_log_status = tk.Label(row1, text="", fg="gray")
        self.lbl_log_status.pack(side="left", padx=10)

        # 第二行：儲存目錄
        row2 = tk.Frame(file_frame)
        row2.pack(fill="x", pady=(0, 5))

        tk.Label(row2, text="儲存目錄:").pack(side="left", padx=5)
        self.ent_rx_dir = tk.Entry(row2, width=50)
        self.ent_rx_dir.insert(0, self.rx_save_dir)
        self.ent_rx_dir.pack(side="left", padx=5, fill="x", expand=True)

        self.btn_browse_dir = tk.Button(
            row2, text="瀏覽...", command=self._browse_rx_dir
        )
        self.btn_browse_dir.pack(side="left", padx=5)

        # 第三行：傳輸進度
        row3 = tk.Frame(file_frame)
        row3.pack(fill="x")

        self.lbl_progress = tk.Label(row3, text="", anchor="w")
        self.lbl_progress.pack(fill="x", padx=5)

        self.progress_bar = ttk.Progressbar(
            row3, orient="horizontal", mode="determinate"
        )
        self.progress_bar.pack(fill="x", padx=5, pady=(2, 0))

        # --- 下方發送資料區塊 ---
        send_frame = ttk.LabelFrame(self.root, text="發送資料", padding=10)
        send_frame.pack(fill="x", padx=10, pady=5)

        self.hex_send = tk.BooleanVar(value=False)
        self.chk_hex_send = tk.Checkbutton(
            send_frame, text="Hex 發送", variable=self.hex_send
        )
        self.chk_hex_send.pack(side="left", padx=(0, 5))

        self.ent_send = tk.Entry(send_frame)
        self.ent_send.pack(fill="x", side="left", expand=True, padx=5)
        self.ent_send.bind("<Return>", lambda event: self.send_data())

        self.btn_send = tk.Button(
            send_frame, text="發送", width=10, command=self.send_data
        )
        self.btn_send.pack(side="right", padx=5)

        # 視窗關閉事件
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

    def refresh_ports(self):
        """自動偵測電腦上目前可用的 COM Ports"""
        ports = serial.tools.list_ports.comports()
        port_list = [port.device for port in ports]

        self.port_combobox["values"] = port_list
        if port_list:
            self.port_combobox.current(0)
            self.port_combobox.config(state="readonly")
        else:
            self.port_combobox.set("未偵測到 COM Port")
            self.port_combobox.config(state="normal")

    def toggle_connect(self):
        """切換連線與斷開狀態"""
        if self.ser is None or not self.ser.is_open:
            # 執行連線
            selected_port = self.port_combobox.get()
            selected_baud = self.baud_combobox.get()

            if "未偵測到" in selected_port or not selected_port:
                messagebox.showwarning("警告", "請選擇正確的 COM Port！")
                return

            try:
                self.ser = serial.Serial(
                    port=selected_port,
                    baudrate=int(selected_baud),
                    timeout=0.1,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    xonxoff=False,  # 關閉軟體流控（避免誤判 XON/XOFF 字元）
                    rtscts=False,   # 關閉硬體流控
                    dsrdtr=False,   # 關閉 DSR/DTR
                )
                self.is_receiving = True

                # 開啟背景線程接收資料
                self.receive_thread = threading.Thread(
                    target=self.receive_data, daemon=True
                )
                self.receive_thread.start()

                # 更新 UI 狀態
                self.btn_connect.config(text="關閉連線", bg="tomato")
                self.port_combobox.config(state="disabled")
                self.baud_combobox.config(state="disabled")
                self.btn_refresh.config(state="disabled")
                self.log_to_screen(f"系統: 已成功開啟 {selected_port}\n")

            except Exception as e:
                messagebox.showerror("錯誤", f"無法開啟序列埠:\n{str(e)}")
        else:
            # 執行斷開
            self.close_serial()

    def close_serial(self):
        """關閉序列埠並重置 UI"""
        self.is_receiving = False
        if self.ser and self.ser.is_open:
            self.ser.close()
        self.ser = None

        self.btn_connect.config(text="開啟連線", bg="lightgreen")
        # 保持目前選擇的 COM Port，只重新啟用控制項
        self.port_combobox.config(state="readonly")
        self.baud_combobox.config(state="readonly")
        self.btn_refresh.config(state="normal")
        self.log_to_screen("系統: 連線已關閉\n")

    def receive_data(self):
        """背景線程：持續監聯並接收序列埠資料"""
        while self.is_receiving:
            if self.ser and self.ser.is_open:
                try:
                    if self.ser.in_waiting > 0:
                        raw_data = self.ser.read(self.ser.in_waiting)
                        if self.reliable_mode.get():
                            self._process_reliable_data(raw_data)
                        else:
                            self._log_bytes_from_thread(raw_data)
                except Exception:
                    break
            time.sleep(0.05)

    def _process_reliable_data(self, raw_data: bytes):
        """處理可靠傳輸模式的接收資料"""
        self.rx_buffer.extend(raw_data)

        while len(self.rx_buffer) >= 1:
            first_byte = self.rx_buffer[0]

            # 檢查是否為 EOT（只需 1 byte）
            if first_byte == EOT:
                # 傳輸結束，強制清空剩餘資料緩衝區並關閉檔案
                del self.rx_buffer[:1]
                self._force_flush_rx_data_buffer()
                self.root.after(0, self._auto_stop_logging)
                continue

            # 以下處理需要至少 2 bytes
            if len(self.rx_buffer) < 2:
                break

            # 檢查是否為 ACK/NAK 回應
            if first_byte == ACK:
                self.ack_seq = self.rx_buffer[1]
                self.ack_received = True
                self.ack_event.set()
                del self.rx_buffer[:2]
                continue
            elif first_byte == NAK:
                self.ack_seq = self.rx_buffer[1]
                self.ack_received = False
                self.ack_event.set()
                del self.rx_buffer[:2]
                continue

            # 檢查是否為檔案資訊封包 (SOH) 或測試封包 (ENQ)
            if first_byte == SOH or first_byte == ENQ:
                if len(self.rx_buffer) < 5:
                    break

                seq = self.rx_buffer[1]
                length = self.rx_buffer[2]
                packet_size = 3 + length + 2

                if len(self.rx_buffer) < packet_size:
                    break

                data = bytes(self.rx_buffer[3 : 3 + length])
                received_checksum = self.rx_buffer[3 + length]
                etx = self.rx_buffer[3 + length + 1]

                if etx != ETX:
                    del self.rx_buffer[:1]
                    continue

                expected_checksum = calculate_checksum(bytes([seq, length]) + data)
                if received_checksum == expected_checksum:
                    self._send_ack(seq)
                    if first_byte == SOH:
                        # 檔案資訊封包：解析檔名並開啟檔案
                        filename = data.decode("utf-8", errors="replace")
                        self.root.after(0, lambda f=filename: self._open_rx_file(f))
                    else:
                        # 測試封包：顯示到畫面，不寫入檔案
                        self.root.after(0, lambda d=data: self._display_text(d))
                else:
                    self._send_nak(seq)

                del self.rx_buffer[:packet_size]
                continue

            # 檢查是否為資料封包 (STX)
            if first_byte == STX:
                # 需要至少 5 bytes: STX + SEQ + LEN + CHECKSUM + ETX (無資料時)
                if len(self.rx_buffer) < 5:
                    break

                seq = self.rx_buffer[1]
                length = self.rx_buffer[2]

                # 防止 length 異常導致記憶體問題
                if length > CHUNK_SIZE:
                    self.root.after(0, lambda: self.log_to_screen("系統: 封包長度異常，丟棄\n"))
                    del self.rx_buffer[:1]
                    continue

                packet_size = 3 + length + 2  # STX+SEQ+LEN + DATA + CHECKSUM+ETX

                if len(self.rx_buffer) < packet_size:
                    break  # 等待更多資料

                # 解析封包
                data = bytes(self.rx_buffer[3 : 3 + length])
                received_checksum = self.rx_buffer[3 + length]
                etx = self.rx_buffer[3 + length + 1]

                # 驗證 ETX
                if etx != ETX:
                    self.root.after(0, lambda: self.log_to_screen("系統: 封包格式錯誤 (ETX)，丟棄\n"))
                    del self.rx_buffer[:1]  # 跳過一個 byte 繼續找 STX
                    continue

                # 驗證 checksum
                expected_checksum = calculate_checksum(bytes([seq, length]) + data)
                if received_checksum == expected_checksum:
                    # 校驗成功，發送 ACK
                    self._send_ack(seq)
                    # 檢查是否為重複封包（避免重傳時重複寫入）
                    if seq == self.expected_seq:
                        # 新封包，寫入資料
                        self.rx_data_buffer.extend(data)
                        self._write_to_log_file(data)
                        self._flush_rx_data_buffer()
                        self.expected_seq = (seq + 1) % 256
                    else:
                        # 重複封包，只回 ACK 不寫入
                        self.root.after(0, lambda s=seq: self.log_to_screen(f"系統: 封包 #{s} 重複，已忽略\n"))
                else:
                    # 校驗失敗，發送 NAK
                    self._send_nak(seq)
                    self.root.after(0, lambda s=seq: self.log_to_screen(f"系統: 封包 #{s} 校驗失敗，要求重傳\n"))

                del self.rx_buffer[:packet_size]
            else:
                # 非協定起始字元，跳過尋找下一個 STX
                del self.rx_buffer[:1]

    def _send_ack(self, seq: int):
        """發送 ACK 確認"""
        if self.ser and self.ser.is_open:
            self.ser.write(bytes([ACK, seq]))
            self.ser.flush()

    def _send_nak(self, seq: int):
        """發送 NAK 要求重傳"""
        if self.ser and self.ser.is_open:
            self.ser.write(bytes([NAK, seq]))
            self.ser.flush()

    def _browse_rx_dir(self):
        """瀏覽並選擇接收檔案儲存目錄"""
        dir_path = filedialog.askdirectory(
            title="選擇接收檔案儲存目錄",
            initialdir=self.rx_save_dir,
        )
        if dir_path:
            self.rx_save_dir = dir_path
            self.ent_rx_dir.delete(0, tk.END)
            self.ent_rx_dir.insert(0, dir_path)

    def _open_rx_file(self, filename: str):
        """根據傳送端指定的檔名開啟接收檔案"""
        # 從輸入框取得最新目錄設定
        self.rx_save_dir = self.ent_rx_dir.get()

        # 安全性檢查：移除路徑分隔符，只取檔名
        safe_filename = os.path.basename(filename)
        if not safe_filename:
            self.log_to_screen("系統: 無效的檔名\n")
            return

        file_path = os.path.join(self.rx_save_dir, safe_filename)

        # 關閉先前的檔案（如果有）
        if self.log_file:
            self.log_file.close()
            self.log_file = None

        try:
            self.log_file = open(file_path, "wb")
            self.expected_seq = 0  # 重置序號
            self.rx_data_buffer.clear()
            self.lbl_log_status.config(text=f"接收中: {safe_filename}", fg="green")
            self.log_to_screen(f"系統: 開始接收檔案 → {file_path}\n")
        except Exception as e:
            self.log_to_screen(f"系統: 無法建立檔案 {file_path}: {e}\n")

    def _flush_rx_data_buffer(self):
        """嘗試解碼累積的資料用於顯示，處理 UTF-8 字元被切割的情況"""
        if not self.rx_data_buffer or not self.display_received.get():
            return

        # Hex 模式：每個 byte 皆獨立，無跨字元邊界問題，直接顯示整段緩衝區
        if self.hex_display.get():
            data = bytes(self.rx_data_buffer)
            self.rx_data_buffer.clear()
            self.root.after(0, lambda d=data: self._display_text(d))
            return

        # 嘗試解碼，找出可以完整解碼的部分
        for i in range(len(self.rx_data_buffer), 0, -1):
            try:
                self.rx_data_buffer[:i].decode("utf-8")
                # 解碼成功，顯示並清除已解碼的部分
                data = bytes(self.rx_data_buffer[:i])
                self.root.after(0, lambda d=data: self._display_text(d))
                del self.rx_data_buffer[:i]
                return
            except UnicodeDecodeError:
                continue
        # 完全無法解碼，保留等待更多資料

    def _display_text(self, data: bytes):
        """僅顯示資料到視窗（不寫入檔案），依 Hex 顯示設定決定格式"""
        if self.hex_display.get():
            text = bytes_to_hex_display(data)
        else:
            text = data.decode("utf-8", errors="replace")
        self.txt_receive.config(state="normal")
        self.txt_receive.insert(tk.END, text)
        self.txt_receive.see(tk.END)
        self.txt_receive.config(state="disabled")

    def _update_progress(self, sent: int, total: int, start_time=None):
        """更新傳輸進度顯示"""
        if total == 0:
            self.progress_bar["value"] = 0
            self.lbl_progress.config(text="")
        else:
            percent = (sent / total) * 100
            self.progress_bar["value"] = percent

            # 計算預估剩餘時間
            eta_str = ""
            if start_time and sent > 0:
                elapsed = time.time() - start_time
                speed = sent / elapsed  # bytes per second
                remaining = total - sent
                if speed > 0:
                    eta_seconds = remaining / speed
                    if eta_seconds < 60:
                        eta_str = f" | 剩餘: {eta_seconds:.0f}s"
                    elif eta_seconds < 3600:
                        eta_str = f" | 剩餘: {eta_seconds/60:.1f}m"
                    else:
                        eta_str = f" | 剩餘: {eta_seconds/3600:.1f}h"

            self.lbl_progress.config(text=f"已傳送: {sent:,} / {total:,} bytes ({percent:.1f}%){eta_str}")

    def _show_context_menu(self, event):
        """顯示右鍵選單"""
        self.context_menu.tk_popup(event.x_root, event.y_root)

    def _copy_selection(self):
        """複製選取的文字到剪貼簿"""
        try:
            selected = self.txt_receive.get(tk.SEL_FIRST, tk.SEL_LAST)
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
        except tk.TclError:
            pass  # 沒有選取文字

    def _select_all(self):
        """全選接收區文字"""
        self.txt_receive.config(state="normal")
        self.txt_receive.tag_add(tk.SEL, "1.0", tk.END)
        self.txt_receive.config(state="disabled")

    def _clear_receive(self):
        """清除接收區畫面顯示內容（不影響檔案接收狀態）"""
        self.txt_receive.config(state="normal")
        self.txt_receive.delete("1.0", tk.END)
        self.txt_receive.config(state="disabled")

    def _force_flush_rx_data_buffer(self):
        """強制清空資料緩衝區（傳輸結束時呼叫）"""
        if self.rx_data_buffer:
            if self.display_received.get():
                data = bytes(self.rx_data_buffer)
                self.root.after(0, lambda d=data: self._display_text(d))
            self.rx_data_buffer.clear()

    def _write_to_log_file(self, data: bytes):
        """將原始 bytes 寫入記錄檔案"""
        if self.log_file:
            try:
                self.log_file.write(data)
                self.log_file.flush()
            except Exception:
                pass

    def send_data(self):
        """發送輸入框中的資料"""
        if self.ser and self.ser.is_open:
            text_to_send = self.ent_send.get()
            if text_to_send:
                if self.hex_send.get():
                    try:
                        payload = parse_hex_input(text_to_send)
                    except ValueError as e:
                        messagebox.showerror("Hex 格式錯誤", f"無法解析 Hex 字串: {e}")
                        return
                else:
                    payload = (text_to_send + "\r\n").encode("utf-8")

                try:
                    if self.reliable_mode.get():
                        # 可靠傳輸模式：使用測試封包 (ENQ)，在背景執行緒發送
                        self.ent_send.delete(0, tk.END)
                        threading.Thread(
                            target=self._send_test_packet,
                            args=(payload,),
                            daemon=True,
                        ).start()
                    else:
                        # 一般模式：直接發送資料
                        self.ser.write(payload)
                        self.ent_send.delete(0, tk.END)
                except Exception as e:
                    messagebox.showerror("發送失敗", f"資料發送失敗: {e}")
        else:
            messagebox.showwarning("提示", "請先開啟 COM Port 連線！")

    def _send_test_packet(self, data: bytes):
        """發送測試封包 (ENQ)，在背景執行緒中執行"""
        length = len(data)
        if length > 255:
            data = data[:255]
            length = 255
        seq = 0
        checksum = calculate_checksum(bytes([seq, length]) + data)
        packet = bytes([ENQ, seq, length]) + data + bytes([checksum, ETX])

        for retry in range(MAX_RETRIES):
            self.ack_event.clear()
            self.ack_received = False
            self.ser.write(packet)
            self.ser.flush()

            if self.ack_event.wait(timeout=ACK_TIMEOUT):
                if self.ack_received and self.ack_seq == seq:
                    return  # 成功
            # 逾時或 NAK，重傳
        self.root.after(0, lambda: self.log_to_screen("系統: 測試封包發送失敗\n"))

    def send_file(self):
        """開啟檔案並將內容透過 COM Port 發送"""
        if not self.ser or not self.ser.is_open:
            messagebox.showwarning("提示", "請先開啟 COM Port 連線！")
            return

        file_path = filedialog.askopenfilename(
            title="選擇要發送的檔案",
            filetypes=[("文字檔案", "*.txt"), ("所有檔案", "*.*")],
        )
        if not file_path:
            return

        try:
            with open(file_path, "rb") as f:
                data = f.read()
            # 使用背景執行緒分段發送，避免阻塞 UI 且防止資料遺失
            threading.Thread(
                target=self._send_file_chunked,
                args=(data, file_path),
                daemon=True,
            ).start()
        except Exception as e:
            messagebox.showerror("錯誤", f"檔案發送失敗:\n{str(e)}")

    def _send_file_chunked(self, data, file_path):
        """分段發送檔案內容，避免緩衝區溢出"""
        total = len(data)
        sent = 0
        start_time = time.time()

        if self.reliable_mode.get():
            self._send_file_reliable(data, file_path)
            return

        self.root.after(0, lambda: self.log_to_screen(f"系統: 開始發送檔案 {file_path} ({total} bytes)\n"))
        self.root.after(0, lambda: self._update_progress(0, total, start_time))

        try:
            while sent < total:
                chunk = data[sent : sent + CHUNK_SIZE]
                self.ser.write(chunk)
                self.ser.flush()
                sent += len(chunk)
                self.root.after(0, lambda s=sent, t=total, st=start_time: self._update_progress(s, t, st))
                time.sleep(0.01)

            self.root.after(0, lambda: self._update_progress(total, total, start_time))
            self.root.after(0, lambda: self.log_to_screen("系統: 檔案發送完成\n"))
        except Exception as e:
            self.root.after(0, lambda: messagebox.showerror("錯誤", f"檔案發送失敗:\n{str(e)}"))

    def _send_file_reliable(self, data, file_path: str):
        """使用可靠傳輸協定發送檔案"""
        if isinstance(data, str):
            data = data.encode("utf-8")
        total = len(data)
        sent = 0
        seq = 0
        retries_total = 0
        start_time = time.time()

        # 取得檔名（不含路徑）
        filename = os.path.basename(file_path)

        self.root.after(0, lambda: self.log_to_screen(
            f"系統: [可靠模式] 開始發送檔案 {filename} ({total:,} bytes)\n"
        ))

        # 先發送檔名資訊封包 (SOH)
        if not self._send_filename_packet(filename):
            self.root.after(0, lambda: messagebox.showerror("錯誤", "檔名發送失敗"))
            return

        self.root.after(0, lambda: self._update_progress(0, total, start_time))

        try:
            while sent < total:
                chunk = data[sent : sent + CHUNK_SIZE]
                packet = self._build_packet(seq, chunk)
                success = False

                for retry in range(MAX_RETRIES):
                    # 發送封包
                    self.ack_event.clear()
                    self.ack_received = False
                    self.ser.write(packet)
                    self.ser.flush()

                    # 等待 ACK
                    if self.ack_event.wait(timeout=ACK_TIMEOUT):
                        if self.ack_received and self.ack_seq == seq:
                            success = True
                            break
                        else:
                            # NAK 或序號不符，重傳
                            retries_total += 1
                            self.root.after(0, lambda s=seq, r=retry+1: self.log_to_screen(
                                f"系統: 封包 #{s} 重傳 ({r}/{MAX_RETRIES})\n"
                            ))
                    else:
                        # 逾時，重傳
                        retries_total += 1
                        self.root.after(0, lambda s=seq, r=retry+1: self.log_to_screen(
                            f"系統: 封包 #{s} 逾時，重傳 ({r}/{MAX_RETRIES})\n"
                        ))

                if not success:
                    self.root.after(0, lambda: self._update_progress(0, 0, None))
                    self.root.after(0, lambda s=seq: messagebox.showerror(
                        "錯誤", f"封包 #{s} 傳送失敗，已達最大重傳次數"
                    ))
                    return

                sent += len(chunk)
                seq = (seq + 1) % 256  # 序號循環
                self.root.after(0, lambda s=sent, t=total, st=start_time: self._update_progress(s, t, st))

            # 發送結束標記
            self.ser.write(bytes([EOT]))
            self.ser.flush()

            elapsed = time.time() - start_time
            speed = total / elapsed if elapsed > 0 else 0
            self.root.after(0, lambda: self._update_progress(total, total, start_time))
            self.root.after(0, lambda r=retries_total, e=elapsed, sp=speed: self.log_to_screen(
                f"系統: [可靠模式] 檔案發送完成 (耗時: {e:.1f}s, 速度: {sp/1024:.1f} KB/s, 重傳: {r})\n"
            ))

        except Exception as e:
            self.root.after(0, lambda: messagebox.showerror("錯誤", f"檔案發送失敗:\n{str(e)}"))

    def _build_packet(self, seq: int, data: bytes) -> bytes:
        """建構帶 checksum 的資料封包 (STX)"""
        length = len(data)
        checksum = calculate_checksum(bytes([seq, length]) + data)
        return bytes([STX, seq, length]) + data + bytes([checksum, ETX])

    def _build_filename_packet(self, filename: str) -> bytes:
        """建構檔名資訊封包 (SOH)"""
        data = filename.encode("utf-8")
        length = len(data)
        seq = 0  # 檔名封包固定使用 seq=0
        checksum = calculate_checksum(bytes([seq, length]) + data)
        return bytes([SOH, seq, length]) + data + bytes([checksum, ETX])

    def _send_filename_packet(self, filename: str) -> bool:
        """發送檔名資訊封包並等待 ACK"""
        packet = self._build_filename_packet(filename)

        for retry in range(MAX_RETRIES):
            self.ack_event.clear()
            self.ack_received = False
            self.ser.write(packet)
            self.ser.flush()

            if self.ack_event.wait(timeout=ACK_TIMEOUT):
                if self.ack_received and self.ack_seq == 0:
                    return True
                else:
                    self.root.after(0, lambda r=retry+1: self.log_to_screen(
                        f"系統: 檔名封包重傳 ({r}/{MAX_RETRIES})\n"
                    ))
            else:
                self.root.after(0, lambda r=retry+1: self.log_to_screen(
                    f"系統: 檔名封包逾時，重傳 ({r}/{MAX_RETRIES})\n"
                ))

        return False

    def _auto_stop_logging(self):
        """收到 EOT 後自動停止記錄"""
        if self.log_file:
            self.log_file.close()
            self.log_file = None
            self.lbl_log_status.config(text="接收完成", fg="blue")
            self.log_to_screen("系統: [可靠模式] 接收完成，檔案已自動儲存\n")
        else:
            self.log_to_screen("系統: [可靠模式] 接收完成\n")

    def log_to_screen(self, text):
        """將資料安全地寫入文字顯示視窗，並自動捲動到最下方（必須在主執行緒呼叫）"""
        is_system_msg = text.startswith("系統:")

        # 顯示到視窗（系統訊息一律顯示，資料則依設定）
        if is_system_msg or self.display_received.get():
            self.txt_receive.config(state="normal")
            self.txt_receive.insert(tk.END, text)
            self.txt_receive.see(tk.END)
            self.txt_receive.config(state="disabled")

        # 如果正在記錄，同時寫入檔案（排除系統訊息）
        if self.log_file and not is_system_msg:
            try:
                # 二進位模式寫入
                if isinstance(text, str):
                    self.log_file.write(text.encode("utf-8"))
                else:
                    self.log_file.write(text)
                self.log_file.flush()
            except Exception:
                pass

    def _log_from_thread(self, text):
        """從背景執行緒安全地呼叫 log_to_screen"""
        self.root.after(0, lambda: self.log_to_screen(text))

    def _log_bytes_from_thread(self, raw_data: bytes):
        """從背景執行緒安全地顯示接收到的原始 bytes（依 Hex 顯示設定）"""
        if self.hex_display.get():
            text = bytes_to_hex_display(raw_data)
        else:
            text = raw_data.decode("utf-8", errors="ignore")
        self.root.after(0, lambda t=text: self.log_to_screen(t))

    def on_closing(self):
        """關閉視窗時的防呆機制"""
        # 關閉接收檔案
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self.close_serial()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = SerialApp(root)
    root.mainloop()
