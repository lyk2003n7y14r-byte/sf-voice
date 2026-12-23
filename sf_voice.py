# -*- coding: utf-8 -*-
"""
硅基流动免费语音听写小挂件 (sf-voice)
- 独立外挂：零 TSF 注入，不替换/不抢注小狼毫输入法
- 极低内存：云端 SenseVoiceSmall API，本地不加载大模型
- 全场景上屏：全局热键录音 -> 剪贴板粘贴 -> 还原原剪贴板
"""

import ctypes
import ctypes.wintypes as wt
import io
import json
import logging
import os
import queue
import re
import struct
import sys
import threading
import time
import tkinter as tk
import wave
import winsound
from pathlib import Path

import pystray
import requests
import sounddevice as sd
from PIL import Image, ImageDraw, ImageTk
from pynput import keyboard as pk
from pynput import mouse as pm

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "sf_voice.log"

DEFAULT_CONFIG = {
    "api_key": "",
    "api_url": "https://api.siliconflow.cn/v1/audio/transcriptions",
    "model": "FunAudioLLM/SenseVoiceSmall",
    "mode": "toggle_mouse_x1",  # toggle_mouse_x1 | hold_mouse_x1 | toggle_f8 | hold_ralt
    "sound_cue": True,
    "show_pill": True,
    "restore_clipboard": True,
    "strip_emoji": False,
    "retry_mode": "long_auto",  # long_auto | short_auto | manual
    "use_system_proxy": False,
    "min_seconds": 0.35,
    "max_seconds": 120.0,
    "timeout_seconds": 15.0,
}

MODE_LABELS = {
    "toggle_mouse_x1": "单击切换：鼠标后退键",
    "hold_mouse_x1": "按住说话：鼠标后退键",
    "toggle_f8": "单击切换：F8",
    "hold_ralt": "按住说话：右 Alt",
}

MODEL_OPTIONS = [
    ("FunAudioLLM/SenseVoiceSmall", "SenseVoiceSmall（免费）"),
    ("Qwen/Qwen3-ASR-1.7B", "Qwen3-ASR-1.7B（约¥0.79/时）"),
    ("XingChenAGI/XingChenASR-V3.2-Ultra", "XingChenASR-V3.2-Ultra（约¥0.60/时）"),
]

RETRY_MODE_OPTIONS = [
    ("long_auto", "长等待 · 自动重发（14s→28s→60s）"),
    ("short_auto", "短等待 · 自动重发（6s→12s→25s）"),
    ("manual", "不自动重发（手动重发，30s→60s）"),
]

SAMPLE_RATE = 16000
CHANNELS = 1

_EMOJI_AND_TAG_RE = re.compile(
    r"<\|[^|]*\|>"
    r"|[\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B50\u2B55\uFE0F\u200D]+"
)


def clean_asr_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _EMOJI_AND_TAG_RE.sub("", text)
    # 清理表情移除后可能留下的多余空格，但保留英文单词间单个空格
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned

# -------------------- Logging --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")],
)
log = logging.getLogger("sf-voice")

# -------------------- Win32 Helpers --------------------
user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_V = 0x56

# Fix 64-bit pointer return/arg types for clipboard APIs
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = wt.LPVOID
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL
kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
kernel32.GlobalFree.restype = wt.HGLOBAL
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wt.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
user32.IsClipboardFormatAvailable.restype = wt.BOOL


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUTUNION)]


def acquire_single_instance_mutex(name="Global\\SfVoiceTrayMutex_v1"):
    handle = kernel32.CreateMutexW(None, False, name)
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return None
    return handle


def get_clipboard_text():
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return None
                hdata = user32.GetClipboardData(CF_UNICODETEXT)
                if not hdata:
                    return None
                ptr = kernel32.GlobalLock(hdata)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(hdata)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return None


def set_clipboard_text(text: str) -> bool:
    data = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
                if not hmem:
                    return False
                ptr = kernel32.GlobalLock(hmem)
                if not ptr:
                    kernel32.GlobalFree(hmem)
                    return False
                ctypes.memmove(ptr, data, len(data))
                kernel32.GlobalUnlock(hmem)
                if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                    kernel32.GlobalFree(hmem)
                    return False
                return True
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False


def send_ctrl_v():
    inputs = (INPUT * 4)()
    # Ctrl down
    inputs[0].type = INPUT_KEYBOARD
    inputs[0].union.ki = KEYBDINPUT(VK_CONTROL, 0, 0, 0, 0)
    # V down
    inputs[1].type = INPUT_KEYBOARD
    inputs[1].union.ki = KEYBDINPUT(VK_V, 0, 0, 0, 0)
    # V up
    inputs[2].type = INPUT_KEYBOARD
    inputs[2].union.ki = KEYBDINPUT(VK_V, 0, KEYEVENTF_KEYUP, 0, 0)
    # Ctrl up
    inputs[3].type = INPUT_KEYBOARD
    inputs[3].union.ki = KEYBDINPUT(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0, 0)
    user32.SendInput(4, ctypes.byref(inputs), ctypes.sizeof(INPUT))


def paste_text_at_cursor(text: str, restore_clipboard: bool = True):
    prev = get_clipboard_text() if restore_clipboard else None
    if not set_clipboard_text(text):
        log.error("写入剪贴板失败")
        return False
    # Tiny delay so target window sees clipboard update
    time.sleep(0.04)
    send_ctrl_v()
    if restore_clipboard and prev is not None:
        def _restore():
            time.sleep(0.32)
            # Only restore if our pasted text is still there
            cur = get_clipboard_text()
            if cur == text:
                set_clipboard_text(prev)
        threading.Thread(target=_restore, daemon=True).start()
    return True


def make_window_noactivate(hwnd: int):
    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    ex |= WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
    user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED
    )


def apply_rounded_region(hwnd: int, w: int, h: int, radius: int = 12):
    try:
        rgn = gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, radius, radius)
        if rgn:
            user32.SetWindowRgn(hwnd, rgn, True)
    except Exception:
        pass


# -------------------- Config --------------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as e:
            log.warning("读取配置失败，使用默认值: %s", e)
    else:
        save_config(cfg)
    return cfg


def save_config(cfg: dict):
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception as e:
        log.error("保存配置失败: %s", e)


# -------------------- Icon Generator --------------------
def make_tray_icon(state: str = "idle") -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Background circle
    bg_map = {
        "idle": (38, 132, 118, 255),       # teal
        "recording": (220, 53, 69, 255),   # red
        "busy": (46, 116, 224, 255),       # blue
    }
    d.ellipse((2, 2, size - 2, size - 2), fill=bg_map.get(state, bg_map["idle"]))

    # Minimal mic glyph
    white = (255, 255, 255, 255)
    d.rounded_rectangle((23, 14, 41, 38), radius=9, fill=white)
    d.arc((16, 21, 48, 46), start=0, end=180, fill=white, width=4)
    d.line((32, 46, 32, 53), fill=white, width=4)
    d.line((23, 53, 41, 53), fill=white, width=4)
    return img


# -------------------- Floating Status Pill --------------------
_PILL_KEY_COLOR = "#010203"
_PILL_BG_RGBA = (24, 28, 34, 232)


def _make_pill_image(w: int, h: int, fill=(24, 28, 34, 255), chroma=(1, 2, 3, 255)) -> Image.Image:
    # 4 倍超采样抗锯齿圆角胶囊，只在启动/尺寸变化时画一次，零常驻性能损耗
    scale = 4
    img = Image.new("RGBA", (w * scale, h * scale), chroma)
    d = ImageDraw.Draw(img)
    r = (h * scale) // 2
    d.rounded_rectangle(
        (scale, scale, w * scale - scale - 1, h * scale - scale - 1),
        radius=r,
        fill=fill,
    )
    return img.resize((w, h), Image.Resampling.LANCZOS)


class StatusPill:
    FIXED_W = 128
    FIXED_H = 28

    def __init__(self):
        self.cmd_q: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.root = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.ready.wait(timeout=3.0)

    def _run(self):
        root = tk.Tk()
        self.root = root
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", _PILL_KEY_COLOR)
        except Exception:
            pass
        try:
            root.attributes("-alpha", 0.90)
        except Exception:
            pass
        root.configure(bg=_PILL_KEY_COLOR)

        canvas = tk.Canvas(
            root,
            width=self.FIXED_W,
            height=self.FIXED_H,
            bg=_PILL_KEY_COLOR,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack()

        bg_cache: dict[tuple[int, int], ImageTk.PhotoImage] = {}

        def get_bg_photo(w: int, h: int) -> ImageTk.PhotoImage:
            key = (w, h)
            if key not in bg_cache:
                img = _make_pill_image(w, h, fill=(24, 28, 34, 255), chroma=(1, 2, 3, 255))
                bg_cache[key] = ImageTk.PhotoImage(img)
            return bg_cache[key]

        bg_item = canvas.create_image(0, 0, anchor="nw", image=get_bg_photo(self.FIXED_W, self.FIXED_H))
        dot_item = canvas.create_oval(13, 10, 21, 18, fill="#26A69A", outline="")
        txt_item = canvas.create_text(
            28,
            self.FIXED_H // 2,
            anchor="w",
            text="",
            fill="#ECEFF4",
            font=("Microsoft YaHei UI", 9),
        )

        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        make_window_noactivate(hwnd)
        root.withdraw()

        self._hide_after_id = None
        self.ready.set()

        def poll():
            try:
                while True:
                    action, text, color, auto_hide_ms = self.cmd_q.get_nowait()
                    if action == "quit":
                        root.destroy()
                        return
                    if self._hide_after_id is not None:
                        try:
                            root.after_cancel(self._hide_after_id)
                        except Exception:
                            pass
                        self._hide_after_id = None
                    if action == "hide":
                        root.withdraw()
                    elif action == "show":
                        canvas.itemconfigure(dot_item, fill=color)
                        canvas.itemconfigure(txt_item, text=text)
                        bbox = canvas.bbox(txt_item)
                        tw = (bbox[2] - bbox[0]) if bbox else 48
                        # 按当前文字精准贴合宽，点与文字整体绝对居中；去掉长点点点后不再频繁抖动
                        w = min(360, max(76, tw + 36))
                        h = self.FIXED_H
                        canvas.configure(width=w, height=h)
                        canvas.itemconfigure(bg_item, image=get_bg_photo(w, h))
                        canvas.coords(dot_item, 12, (h - 8) // 2, 20, (h + 8) // 2)
                        canvas.coords(txt_item, 26, h // 2)
                        sw = root.winfo_screenwidth()
                        sh = root.winfo_screenheight()
                        x = (sw - w) // 2
                        y = sh - h - 54
                        root.geometry(f"{w}x{h}+{x}+{y}")
                        root.deiconify()
                        make_window_noactivate(hwnd)
                        if auto_hide_ms > 0:
                            self._hide_after_id = root.after(auto_hide_ms, root.withdraw)
            except queue.Empty:
                pass
            root.after(40, poll)

        root.after(40, poll)
        root.mainloop()

    def show(self, text: str, color: str = "#26A69A", auto_hide_ms: int = 0):
        self.cmd_q.put(("show", text, color, auto_hide_ms))

    def hide(self):
        self.cmd_q.put(("hide", "", "", 0))

    def quit(self):
        self.cmd_q.put(("quit", "", "", 0))


# -------------------- Main App --------------------
class VoiceApp:
    def __init__(self):
        self.cfg = load_config()
        self.session = requests.Session()
        self.state_lock = threading.Lock()
        self.recording = False
        self.busy = False
        self.record_start = 0.0
        self.audio_chunks: list[bytes] = []
        self.stream = None
        self.stop_event = threading.Event()
        self.pill = StatusPill()
        self.tray = None
        self.kb_listener = None
        self.mouse_listener = None
        self.ralt_down = False
        self.x1_down = False
        self.last_text = ""
        self.last_pcm: bytes | None = None
        self.last_duration = 0.0
        self.req_id = 0
        self.pending_retry = False
        self.retry_level = 0
        self.rec_stop_ev: threading.Event | None = None
        self.icons = {
            "idle": make_tray_icon("idle"),
            "recording": make_tray_icon("recording"),
            "busy": make_tray_icon("busy"),
        }

    def beep(self, kind: str):
        if not self.cfg.get("sound_cue", True):
            return
        def _play():
            try:
                if kind == "start":
                    winsound.Beep(880, 55)
                elif kind == "stop":
                    winsound.Beep(620, 55)
                elif kind == "done":
                    winsound.Beep(1040, 45)
                elif kind == "err":
                    winsound.Beep(360, 120)
            except Exception:
                pass
        threading.Thread(target=_play, daemon=True).start()

    def set_tray_state(self, state: str):
        if self.tray is not None:
            try:
                self.tray.icon = self.icons.get(state, self.icons["idle"])
            except Exception:
                pass

    def show_pill(self, text: str, color: str = "#26A69A", auto_hide_ms: int = 0):
        if self.cfg.get("show_pill", True):
            self.pill.show(text, color, auto_hide_ms)

    def _audio_cb(self, indata, frames, time_info, status):
        if self.recording:
            self.audio_chunks.append(bytes(indata))

    def start_recording(self):
        with self.state_lock:
            if self.recording or self.busy:
                return
            self.audio_chunks = []
            self.recording = True
            self.record_start = time.monotonic()

        try:
            self.stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=1024,
                callback=self._audio_cb,
            )
            self.stream.start()
        except Exception as e:
            log.error("打开麦克风失败: %s", e)
            with self.state_lock:
                self.recording = False
                self.stream = None
            self.beep("err")
            self.show_pill(f"麦克风打不开: {e}", "#E5534B", 2600)
            return

        self.set_tray_state("recording")
        self.beep("start")
        rec_ev = threading.Event()
        self.rec_stop_ev = rec_ev
        self._start_recording_pulse(rec_ev)
        log.info("开始录音 (mode=%s)", self.cfg.get("mode"))

        # Safety max duration watcher
        max_s = float(self.cfg.get("max_seconds", 120.0))
        start_ts = self.record_start

        def _watchdog():
            time.sleep(max_s)
            if self.recording and self.record_start == start_ts:
                log.info("达到最大录音时长 %.0fs，自动停止", max_s)
                self.stop_and_transcribe()

        threading.Thread(target=_watchdog, daemon=True).start()

    def _start_recording_pulse(self, stop_ev: threading.Event):
        colors = ("#FF4D4F", "#8A2C30")
        def _pulse():
            i = 0
            while not stop_ev.is_set() and self.recording:
                self.show_pill("录音中", colors[i % 2], 0)
                i += 1
                stop_ev.wait(0.48)
        threading.Thread(target=_pulse, daemon=True).start()

    def stop_and_transcribe(self):
        with self.state_lock:
            if not self.recording:
                return
            self.recording = False
            self.busy = True
            self.req_id += 1
            my_req_id = self.req_id
            duration = time.monotonic() - self.record_start
            chunks = self.audio_chunks
            self.audio_chunks = []
            stream = self.stream
            self.stream = None
            if self.rec_stop_ev is not None:
                self.rec_stop_ev.set()
                self.rec_stop_ev = None

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                log.warning("关闭录音流异常: %s", e)

        min_s = float(self.cfg.get("min_seconds", 0.35))
        if duration < min_s or not chunks:
            log.info("录音过短 (%.2fs)，已忽略", duration)
            with self.state_lock:
                if self.req_id == my_req_id:
                    self.busy = False
            self.set_tray_state("idle")
            self.pill.hide()
            return

        self.beep("stop")
        self.set_tray_state("busy")
        self.show_pill("识别中", "#4A90E2", 0)

        threading.Thread(target=self._do_transcribe, args=(b"".join(chunks), duration, my_req_id), daemon=True).start()

    def _build_wav_bytes(self, pcm_bytes: bytes) -> io.BytesIO:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm_bytes)
        buf.seek(0)
        return buf

    def _calc_timeout(self, duration: float, level: int = 0) -> float:
        rm = self.cfg.get("retry_mode", "long_auto")
        if rm == "short_auto":
            seq = (6.0, 12.0, 25.0)
        elif rm == "manual":
            seq = (30.0, 60.0, 60.0)
        else:  # long_auto
            seq = (14.0, 28.0, 60.0)
        return seq[min(max(0, level), 2)]

    def _post_audio(self, wav_bytes: bytes, base_duration: float = 5.0, start_level: int = 0, req_id: int | None = None, status_ref: list | None = None) -> dict:
        api_key = (self.cfg.get("api_key") or "").strip()
        if not api_key:
            raise RuntimeError("未配置 api_key，请右键托盘打开配置文件填写")
        api_url = self.cfg.get("api_url", DEFAULT_CONFIG["api_url"])
        model = self.cfg.get("model", DEFAULT_CONFIG["model"])
        use_proxy = bool(self.cfg.get("use_system_proxy", False))
        proxies = None if use_proxy else {"http": None, "https": None}
        max_attempts = 1 if self.cfg.get("retry_mode", "long_auto") == "manual" else 2

        last_err = None
        for attempt in range(max_attempts):
            if req_id is not None and req_id != self.req_id:
                raise RuntimeError("__CANCELLED__")
            cur_level = start_level + attempt
            timeout = self._calc_timeout(base_duration, cur_level)
            if attempt == 1 and status_ref is not None:
                status_ref[0] = "重试中"
                status_ref[1] = "#D29922"
            try:
                r = self.session.post(
                    api_url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("voice.wav", io.BytesIO(wav_bytes), "audio/wav")},
                    data={"model": model},
                    timeout=timeout,
                    proxies=proxies,
                )
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 429:
                    raise RuntimeError("请求太频繁（429），稍等两秒再试")
                if r.status_code == 401:
                    raise RuntimeError("API Key 无效或未实名（401）")
                if r.status_code in (502, 503, 504):
                    last_err = f"服务繁忙 ({r.status_code})"
                    if attempt + 1 < max_attempts:
                        time.sleep(0.5)
                        continue
                    raise RuntimeError(last_err)
                raise RuntimeError(f"接口报错 HTTP {r.status_code}")
            except (requests.ConnectionError, requests.Timeout):
                last_err = f"超时({timeout:.0f}s)"
                if attempt + 1 < max_attempts:
                    time.sleep(0.25)
                    continue
        raise RuntimeError(f"网络异常: {last_err}")

    def _start_wait_ticker(self, t0: float, req_id: int | None, status_ref: list, stop_ev: threading.Event):
        pulse_map = {
            "#4A90E2": ("#4A90E2", "#264B75"),
            "#D29922": ("#D29922", "#6E5012"),
        }
        def _tick():
            i = 0
            while not stop_ev.is_set():
                if req_id is not None and req_id != self.req_id:
                    return
                elapsed = int(time.monotonic() - t0)
                base_col = status_ref[1]
                colors = pulse_map.get(base_col, (base_col, base_col))
                self.show_pill(f"{status_ref[0]} {elapsed}s", colors[i % 2], 0)
                i += 1
                stop_ev.wait(0.48)
        threading.Thread(target=_tick, daemon=True).start()

    def _do_transcribe(self, pcm_bytes: bytes, duration: float, my_req_id: int | None = None):
        # 只保留最近一段音频在内存（30s ≈ 0.9MB），方便失败后一键重发
        self.last_pcm = pcm_bytes
        self.last_duration = duration
        stop_ev = threading.Event()
        start_lvl = self.retry_level
        status_ref = ["重试中" if start_lvl > 0 else "识别中", "#D29922" if start_lvl > 0 else "#4A90E2"]
        try:
            t0 = time.monotonic()
            self._start_wait_ticker(t0, my_req_id, status_ref, stop_ev)
            wav_buf = self._build_wav_bytes(pcm_bytes)
            data = self._post_audio(
                wav_buf.getvalue(),
                base_duration=duration,
                start_level=start_lvl,
                req_id=my_req_id,
                status_ref=status_ref,
            )
            stop_ev.set()

            # 若等待期间被用户手动取消/重发，丢弃过期结果，避免重复粘贴
            with self.state_lock:
                if my_req_id is not None and my_req_id != self.req_id:
                    log.info("已丢弃过期请求结果 (req_id=%s)", my_req_id)
                    return

            raw_text = data.get("text") or ""
            text = clean_asr_text(raw_text) if self.cfg.get("strip_emoji", False) else raw_text.strip()
            cost = time.monotonic() - t0
            log.info("识别完成 %.2fs -> 耗时 %.2fs -> 字数 %d", duration, cost, len(text))

            self.pending_retry = False
            self.retry_level = 0
            if text:
                self.last_text = text
                ok = paste_text_at_cursor(text, bool(self.cfg.get("restore_clipboard", True)))
                if ok:
                    self.beep("done")
                    self.show_pill("已上屏", "#3FB950", 750)
                else:
                    self.beep("err")
                    self.show_pill("粘贴失败·可右键打捞", "#E5534B", 2000)
            else:
                self.show_pill("未听清", "#D29922", 1000)
        except Exception as e:
            if str(e) == "__CANCELLED__":
                return
            with self.state_lock:
                if my_req_id is not None and my_req_id != self.req_id:
                    return
                self.pending_retry = True
                self.retry_level = min(3, self.retry_level + 1)
            log.error("转写失败: %s", e)
            self.beep("err")
            self.show_pill(f"{e}·再按重发", "#E5534B", 2800)
        finally:
            stop_ev.set()
            with self.state_lock:
                if my_req_id is None or my_req_id == self.req_id:
                    self.busy = False
                    self.set_tray_state("idle")

    def toggle_recording(self):
        with self.state_lock:
            is_rec = self.recording
            is_busy = self.busy
            should_retry = self.pending_retry and (self.last_pcm is not None)
        if is_rec:
            self.stop_and_transcribe()
        elif is_busy:
            # 识别中再按一下：取消当前等待并保留音频，下次按侧键直接重发
            with self.state_lock:
                self.req_id += 1
                self.busy = False
                self.pending_retry = self.last_pcm is not None
            log.info("用户取消当前识别等待，已保留音频待重发")
            self.set_tray_state("idle")
            self.show_pill("已暂停·再按重发", "#D29922", 1800)
        elif should_retry:
            self._resend_last_audio()
        else:
            self.start_recording()

    # -------------------- Hotkeys --------------------
    def _on_key_press(self, key):
        mode = self.cfg.get("mode", "toggle_f8")
        if mode == "toggle_f8" and key == pk.Key.f8:
            threading.Thread(target=self.toggle_recording, daemon=True).start()
        elif mode == "hold_ralt" and key in (pk.Key.alt_r, pk.Key.alt_gr):
            if not self.ralt_down:
                self.ralt_down = True
                threading.Thread(target=self.start_recording, daemon=True).start()

    def _on_key_release(self, key):
        mode = self.cfg.get("mode", "toggle_f8")
        if mode == "hold_ralt" and key in (pk.Key.alt_r, pk.Key.alt_gr):
            if self.ralt_down:
                self.ralt_down = False
                threading.Thread(target=self.stop_and_transcribe, daemon=True).start()

    def _win32_mouse_filter(self, msg, data):
        mode = self.cfg.get("mode", "toggle_mouse_x1")
        if mode not in ("toggle_mouse_x1", "hold_mouse_x1"):
            return True
        # WM_XBUTTONDOWN = 0x020B, WM_XBUTTONUP = 0x020C; high word 1 = XBUTTON1 (后退侧键)
        if msg in (0x020B, 0x020C) and (data.mouseData >> 16) == 1:
            pressed = (msg == 0x020B)
            if mode == "toggle_mouse_x1":
                if pressed and not self.x1_down:
                    self.x1_down = True
                    threading.Thread(target=self.toggle_recording, daemon=True).start()
                elif not pressed:
                    self.x1_down = False
            elif mode == "hold_mouse_x1":
                if pressed and not self.x1_down:
                    self.x1_down = True
                    threading.Thread(target=self.start_recording, daemon=True).start()
                elif not pressed and self.x1_down:
                    self.x1_down = False
                    threading.Thread(target=self.stop_and_transcribe, daemon=True).start()
            # 拦截浏览器/资源管理器“后退”，避免切页
            if self.mouse_listener is not None:
                self.mouse_listener.suppress_event()
            return False
        return True

    def _on_mouse_click(self, x, y, button, pressed):
        # X1 已在 _win32_mouse_filter 中处理并拦截后退副作用
        return

    # -------------------- Tray Actions --------------------
    def _set_mode(self, mode: str):
        if self.recording:
            self.stop_and_transcribe()
        self.cfg["mode"] = mode
        save_config(self.cfg)
        log.info("切换模式 -> %s", mode)
        self.show_pill(f"已切换：{MODE_LABELS.get(mode, mode)}", "#26A69A", 1600)

    def _set_model(self, model_id: str, label: str):
        self.cfg["model"] = model_id
        save_config(self.cfg)
        log.info("切换模型 -> %s", model_id)
        self.show_pill(f"已切模型：{label}", "#26A69A", 1800)

    def _resend_last_audio(self):
        with self.state_lock:
            if self.recording or self.busy:
                return
            if not self.last_pcm:
                self.show_pill("暂无上一段语音", "#D29922", 1200)
                return
            self.busy = True
            self.pending_retry = False
            self.req_id += 1
            my_req_id = self.req_id
            pcm = self.last_pcm
            dur = self.last_duration
        self.set_tray_state("busy")
        self.show_pill("重发中", "#4A90E2", 0)
        threading.Thread(target=self._do_transcribe, args=(pcm, dur, my_req_id), daemon=True).start()

    def _discard_retry(self):
        with self.state_lock:
            self.pending_retry = False
            self.retry_level = 0
        self.show_pill("已放弃重发·下次录新句", "#26A69A", 1400)

    def _copy_last_text(self):
        if not self.last_text:
            self.show_pill("暂无上一句", "#D29922", 1200)
            return
        if set_clipboard_text(self.last_text):
            self.show_pill("已复制上一句", "#3FB950", 1200)
        else:
            self.show_pill("复制失败", "#E5534B", 1500)

    def _set_retry_mode(self, mode_key: str, label: str):
        self.cfg["retry_mode"] = mode_key
        save_config(self.cfg)
        log.info("切换重试策略 -> %s", mode_key)
        short = label.split("（")[0]
        self.show_pill(f"已切：{short}", "#26A69A", 1400)

    def _set_restore_clipboard(self, restore: bool):
        self.cfg["restore_clipboard"] = restore
        save_config(self.cfg)
        msg = "已设为：恢复剪贴板" if restore else "已设为：自动留存剪贴板"
        self.show_pill(msg, "#26A69A", 1400)

    def _toggle_option(self, key: str, label: str):
        self.cfg[key] = not bool(self.cfg.get(key, True))
        save_config(self.cfg)
        state_txt = "开" if self.cfg[key] else "关"
        self.show_pill(f"{label}：{state_txt}", "#26A69A", 1200)

    def _test_api(self):
        def _run():
            self.show_pill("正在测试硅基流动接口…", "#4A90E2", 0)
            try:
                # 0.4s silent PCM wav
                pcm = struct.pack("<" + "h" * int(SAMPLE_RATE * 0.4), *([0] * int(SAMPLE_RATE * 0.4)))
                wav_buf = self._build_wav_bytes(pcm)
                t0 = time.monotonic()
                self._post_audio(wav_buf.getvalue())
                ms = int((time.monotonic() - t0) * 1000)
                self.beep("done")
                self.show_pill(f"✓ 接口正常 ({ms} ms)", "#3FB950", 2000)
                log.info("API 连通测试成功 (%d ms)", ms)
            except Exception as e:
                self.beep("err")
                self.show_pill(f"测试失败: {e}", "#E5534B", 3000)
                log.error("API 连通测试失败: %s", e)
        threading.Thread(target=_run, daemon=True).start()

    def _open_file(self, path: Path):
        try:
            os.startfile(str(path))
        except Exception as e:
            log.error("打开文件失败: %s", e)

    def _build_menu(self):
        def mode_item(mode_key):
            return pystray.MenuItem(
                MODE_LABELS[mode_key],
                lambda icon, item: self._set_mode(mode_key),
                checked=lambda item: self.cfg.get("mode", "toggle_mouse_x1") == mode_key,
                radio=True,
            )

        def model_item(model_id, label):
            return pystray.MenuItem(
                label,
                lambda icon, item: self._set_model(model_id, label),
                checked=lambda item: self.cfg.get("model", DEFAULT_CONFIG["model"]) == model_id,
                radio=True,
            )

        def retry_item(mode_key, label):
            return pystray.MenuItem(
                label,
                lambda icon, item: self._set_retry_mode(mode_key, label),
                checked=lambda item: self.cfg.get("retry_mode", "long_auto") == mode_key,
                radio=True,
            )

        return pystray.Menu(
            pystray.MenuItem("开始 / 停止录音", lambda icon, item: self.toggle_recording(), default=True),
            pystray.MenuItem("复制上一句结果（打捞）", lambda icon, item: self._copy_last_text()),
            pystray.MenuItem("重发上一段语音", lambda icon, item: self._resend_last_audio()),
            pystray.MenuItem("放弃重发（下次录新句）", lambda icon, item: self._discard_retry()),
            pystray.MenuItem(
                "热键模式",
                pystray.Menu(
                    mode_item("toggle_mouse_x1"),
                    mode_item("hold_mouse_x1"),
                    mode_item("toggle_f8"),
                    mode_item("hold_ralt"),
                ),
            ),
            pystray.MenuItem(
                "识别模型",
                pystray.Menu(*[model_item(mid, lbl) for mid, lbl in MODEL_OPTIONS]),
            ),
            pystray.MenuItem(
                "重试策略",
                pystray.Menu(*[retry_item(k, lbl) for k, lbl in RETRY_MODE_OPTIONS]),
            ),
            pystray.MenuItem(
                "粘贴后剪贴板",
                pystray.Menu(
                    pystray.MenuItem(
                        "恢复原剪贴板（贴空了右键打捞）",
                        lambda icon, item: self._set_restore_clipboard(True),
                        checked=lambda item: bool(self.cfg.get("restore_clipboard", True)),
                        radio=True,
                    ),
                    pystray.MenuItem(
                        "自动留存识别结果（可直接 Ctrl+V）",
                        lambda icon, item: self._set_restore_clipboard(False),
                        checked=lambda item: not bool(self.cfg.get("restore_clipboard", True)),
                        radio=True,
                    ),
                ),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "声音提示",
                lambda icon, item: self._toggle_option("sound_cue", "声音提示"),
                checked=lambda item: bool(self.cfg.get("sound_cue", True)),
            ),
            pystray.MenuItem(
                "底部状态条",
                lambda icon, item: self._toggle_option("show_pill", "底部状态条"),
                checked=lambda item: bool(self.cfg.get("show_pill", True)),
            ),
            pystray.MenuItem(
                "过滤情绪表情",
                lambda icon, item: self._toggle_option("strip_emoji", "过滤情绪表情"),
                checked=lambda item: bool(self.cfg.get("strip_emoji", False)),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("测试 API 连通性", lambda icon, item: self._test_api()),
            pystray.MenuItem("打开配置文件", lambda icon, item: self._open_file(CONFIG_PATH)),
            pystray.MenuItem("打开运行日志", lambda icon, item: self._open_file(LOG_PATH)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", lambda icon, item: self.quit()),
        )

    def quit(self):
        log.info("正在退出 sf-voice")
        self.stop_event.set()
        if self.kb_listener:
            try:
                self.kb_listener.stop()
            except Exception:
                pass
        if self.mouse_listener:
            try:
                self.mouse_listener.stop()
            except Exception:
                pass
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.pill.quit()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass

    def run(self):
        self.kb_listener = pk.Listener(
            on_press=self._on_key_press,
            on_release=self._on_key_release,
        )
        self.kb_listener.daemon = True
        self.kb_listener.start()

        self.mouse_listener = pm.Listener(
            on_click=self._on_mouse_click,
            win32_event_filter=self._win32_mouse_filter,
        )
        self.mouse_listener.daemon = True
        self.mouse_listener.start()

        mode_label = MODE_LABELS.get(self.cfg.get("mode", "toggle_mouse_x1"), "鼠标后退键")
        log.info("sf-voice 已启动 | 当前模式: %s", mode_label)
        self.show_pill(f"语音听写已就绪 · {mode_label}", "#26A69A", 2200)

        self.tray = pystray.Icon(
            "sf-voice",
            self.icons["idle"],
            f"硅基语音听写 ({mode_label})",
            self._build_menu(),
        )
        self.tray.run()


def run_selftest() -> int:
    print("=== sf-voice 自检开始 ===")
    cfg = load_config()
    print(f"配置文件: {CONFIG_PATH} (exists={CONFIG_PATH.exists()})")
    print(f"当前模式: {cfg.get('mode')}")
    print(f"API 地址: {cfg.get('api_url')}")
    print(f"模型: {cfg.get('model')}")
    print(f"API Key 已填: {bool((cfg.get('api_key') or '').strip())}")

    # Test mic open/close
    s = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="int16", blocksize=1024)
    s.start()
    time.sleep(0.15)
    s.stop()
    s.close()
    print("麦克风检查: OK")

    # Test API with 0.4s silence (direct connection)
    pcm = struct.pack("<" + "h" * int(SAMPLE_RATE * 0.4), *([0] * int(SAMPLE_RATE * 0.4)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)
    proxies = None if cfg.get("use_system_proxy", False) else {"http": None, "https": None}
    t0 = time.monotonic()
    r = requests.post(
        cfg["api_url"],
        headers={"Authorization": f"Bearer {cfg['api_key']}"},
        files={"file": ("selftest.wav", io.BytesIO(buf.getvalue()), "audio/wav")},
        data={"model": cfg["model"]},
        timeout=15,
        proxies=proxies,
    )
    ms = int((time.monotonic() - t0) * 1000)
    print(f"API 连通检查: HTTP {r.status_code} ({ms} ms)")
    if r.status_code != 200:
        print("API 错误响应:", r.text[:200])
        return 1

    # Test clipboard roundtrip without touching Ctrl+V
    old = get_clipboard_text()
    sentinel = "__sf_voice_selftest_中文__"
    ok = set_clipboard_text(sentinel) and get_clipboard_text() == sentinel
    if old is not None:
        set_clipboard_text(old)
    print(f"剪贴板读写检查: {'OK' if ok else 'FAIL'}")
    print("=== 自检全部通过 ===")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(run_selftest())
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        log.info("已有实例在运行，本次启动退出")
        sys.exit(0)
    app = VoiceApp()
    app.run()
