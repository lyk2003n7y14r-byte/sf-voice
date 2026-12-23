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
    "fallback_model": "",
    "mode": "toggle_mouse_x1",  # toggle_mouse_x1 | hold_mouse_x1 | toggle_f8 | hold_ralt
    "sound_cue": True,
    "show_pill": True,
    "restore_clipboard": True,
    "auto_copy_on_fail": False,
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
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_V = 0x56
PENDING_PASTE_TTL = 60.0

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
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = wt.SHORT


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


def _read_clipboard_snapshot():
    """返回 (status, text, seq)：status 为 'text' | 'non_text' | 'empty' | 'error'。"""
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                seq = int(user32.GetClipboardSequenceNumber())
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    has_any = bool(user32.EnumClipboardFormats(0)) if hasattr(user32, "EnumClipboardFormats") else False
                    return ("non_text" if has_any else "empty"), None, seq
                hdata = user32.GetClipboardData(CF_UNICODETEXT)
                if not hdata:
                    return "error", None, seq
                ptr = kernel32.GlobalLock(hdata)
                if not ptr:
                    return "error", None, seq
                try:
                    return "text", ctypes.wstring_at(ptr), seq
                finally:
                    kernel32.GlobalUnlock(hdata)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return "error", None, 0


def get_clipboard_text():
    status, text, _ = _read_clipboard_snapshot()
    return text if status == "text" else None


def _write_clipboard_text_locked(text: str) -> bool:
    """调用方必须已持有 OpenClipboard。"""
    data = (text + "\0").encode("utf-16-le")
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


def set_clipboard_text(text: str) -> bool:
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                return _write_clipboard_text_locked(text)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False


def _set_clipboard_text_with_seq(text: str) -> tuple[bool, int]:
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                if _write_clipboard_text_locked(text):
                    return True, int(user32.GetClipboardSequenceNumber())
                return False, 0
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False, 0


def send_unicode_text(text: str, check_can_paste=None) -> str:
    """不碰剪贴板，通过 SendInput(KEYEVENTF_UNICODE) 直接注入文本（按完整字符分批，换行转空格防误发送）。
    返回 'ok' | 'cancelled' | 'focus_changed' | 'partial' | 'send_error'。
    """
    if not text:
        return "ok"
    # 避免聊天框/终端中换行直接触发发送或执行命令
    normalized = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")

    # 按完整 Unicode 字符组批（不拆分 UTF-16 代理对和 Down/Up 配对），每批最多 ~32 个字符
    batches: list[list[tuple[int, int, int]]] = []
    cur_batch: list[tuple[int, int, int]] = []
    for ch in normalized:
        raw = ch.encode("utf-16-le")
        units = struct.unpack(f"<{len(raw) // 2}H", raw)
        char_events: list[tuple[int, int, int]] = []
        for u in units:
            char_events.append((0, u, KEYEVENTF_UNICODE))
            char_events.append((0, u, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        if cur_batch and len(cur_batch) + len(char_events) > 64:
            batches.append(cur_batch)
            cur_batch = []
        cur_batch.extend(char_events)
    if cur_batch:
        batches.append(cur_batch)

    if not batches:
        return "ok"

    sent_total = 0
    for chunk in batches:
        if check_can_paste is not None:
            reason = check_can_paste()
            if reason:
                if sent_total == 0:
                    return reason
                log.warning("Unicode 注入中途中断 (%s, sent=%d)", reason, sent_total)
                return "partial"
        inputs = (INPUT * len(chunk))()
        for idx, (vk, scan, flags) in enumerate(chunk):
            inputs[idx].type = INPUT_KEYBOARD
            inputs[idx].union.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        sent = int(user32.SendInput(len(chunk), ctypes.byref(inputs), ctypes.sizeof(INPUT)))
        sent_total += sent
        if sent != len(chunk):
            log.warning("Unicode SendInput 未完整注入 (sent=%d/%d, total=%d)", sent, len(chunk), sent_total)
            return "partial" if sent_total > 0 else "send_error"
    return "ok"


def send_ctrl_v() -> bool:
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
    sent = int(user32.SendInput(4, ctypes.byref(inputs), ctypes.sizeof(INPUT)))
    if sent != 4:
        log.warning("SendInput 未完整注入 (sent=%d/4)", sent)
        if 0 < sent < 4:
            # 尽力释放可能残留的 Ctrl 按键
            rel = (INPUT * 1)()
            rel[0].type = INPUT_KEYBOARD
            rel[0].union.ki = KEYBDINPUT(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0, 0)
            user32.SendInput(1, ctypes.byref(rel), ctypes.sizeof(INPUT))
        return False
    return True


def paste_text_at_cursor(text: str, restore_clipboard: bool = True, check_can_paste=None) -> str:
    """返回 'ok' | 'cancelled' | 'focus_changed' | 'clip_error' | 'send_error'。"""
    if check_can_paste is not None:
        reason = check_can_paste()
        if reason:
            return reason

    prev_status, prev_text = "empty", None
    if restore_clipboard:
        prev_status, prev_text, _ = _read_clipboard_snapshot()

    ok, expected_seq = _set_clipboard_text_with_seq(text)
    if not ok:
        log.error("写入剪贴板失败")
        return "clip_error"

    # Tiny delay so target window sees clipboard update
    time.sleep(0.04)

    if check_can_paste is not None:
        reason = check_can_paste()
        if reason:
            # 已写入剪贴板但取消/切窗：若原为文本且序列号未变，尽力立即恢复
            if restore_clipboard and prev_status == "text" and prev_text is not None:
                _restore_if_unchanged(expected_seq, text, prev_text)
            return reason

    if not send_ctrl_v():
        return "send_error"

    if restore_clipboard and prev_status == "text" and prev_text is not None:
        def _restore():
            time.sleep(0.32)
            _restore_if_unchanged(expected_seq, text, prev_text)
        threading.Thread(target=_restore, daemon=True).start()
    return "ok"


def _restore_if_unchanged(expected_seq: int, expected_text: str, prev_text: str):
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                cur_seq = int(user32.GetClipboardSequenceNumber())
                if cur_seq != expected_seq:
                    return
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return
                hdata = user32.GetClipboardData(CF_UNICODETEXT)
                if not hdata:
                    return
                ptr = kernel32.GlobalLock(hdata)
                if not ptr:
                    return
                try:
                    cur = ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(hdata)
                if cur == expected_text:
                    _write_clipboard_text_locked(prev_text)
                return
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)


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
_VALID_RETRY_MODES = {k for k, _ in RETRY_MODE_OPTIONS}


def _safe_float(val, default: float, lo: float, hi: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num or num < lo or num > hi:
        return default
    return num


def _sanitize_config(cfg: dict) -> dict:
    out = dict(DEFAULT_CONFIG)
    if isinstance(cfg, dict):
        out.update(cfg)
    if out.get("mode") not in MODE_LABELS:
        out["mode"] = DEFAULT_CONFIG["mode"]
    if out.get("retry_mode") not in _VALID_RETRY_MODES:
        out["retry_mode"] = DEFAULT_CONFIG["retry_mode"]
    api_url = str(out.get("api_url") or "").strip()
    if not api_url.startswith(("http://", "https://")):
        api_url = DEFAULT_CONFIG["api_url"]
    out["api_url"] = api_url
    model = str(out.get("model") or "").strip()
    out["model"] = model or DEFAULT_CONFIG["model"]
    out["fallback_model"] = str(out.get("fallback_model") or "").strip()
    out["api_key"] = str(out.get("api_key") or "")
    out["min_seconds"] = _safe_float(out.get("min_seconds"), DEFAULT_CONFIG["min_seconds"], 0.05, 10.0)
    out["max_seconds"] = _safe_float(out.get("max_seconds"), DEFAULT_CONFIG["max_seconds"], 5.0, 600.0)
    if out["max_seconds"] < out["min_seconds"]:
        out["max_seconds"] = max(out["min_seconds"], DEFAULT_CONFIG["max_seconds"])
    out["timeout_seconds"] = _safe_float(out.get("timeout_seconds"), DEFAULT_CONFIG["timeout_seconds"], 3.0, 120.0)
    for bkey in ("sound_cue", "show_pill", "restore_clipboard", "auto_copy_on_fail", "strip_emoji", "use_system_proxy"):
        out[bkey] = bool(out.get(bkey, DEFAULT_CONFIG[bkey]))
    return out


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = _sanitize_config(loaded)
        except Exception as e:
            log.warning("读取配置失败，使用默认值: %s", e)
    else:
        save_config(cfg)
    return cfg


def save_config(cfg: dict):
    tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp_path.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, CONFIG_PATH)
    except Exception as e:
        log.error("保存配置失败: %s", e)
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass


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


def _make_pill_image(
    w: int,
    h: int,
    fill=(24, 28, 34, 255),
    chroma=(1, 2, 3, 255),
    bottom_accent=None,
) -> Image.Image:
    # 先用超采样生成形状蒙版，再二值化裁剪到精确透明键 chroma，彻底杜绝 Lanczos 振铃黑点/黑边
    scale = 4
    mask_hi = Image.new("L", (w * scale, h * scale), 0)
    md = ImageDraw.Draw(mask_hi)
    r = (h * scale) // 2
    md.rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=r,
        fill=255,
    )
    mask = mask_hi.resize((w, h), Image.Resampling.BILINEAR)

    # 内部底图（含可选免费模型绿条）画在纯 fill 底上，不与 chroma 混色
    inner = Image.new("RGBA", (w * scale, h * scale), fill)
    if bottom_accent is not None:
        idraw = ImageDraw.Draw(inner)
        pad_x = max(r, w * scale // 5)
        bar_y1 = h * scale - 10
        bar_y2 = h * scale - 4
        if w * scale - pad_x > pad_x:
            idraw.rounded_rectangle(
                (pad_x, bar_y1, w * scale - pad_x, bar_y2),
                radius=3,
                fill=bottom_accent,
            )
    inner_1x = inner.resize((w, h), Image.Resampling.BILINEAR)

    out = Image.new("RGBA", (w, h), chroma)
    bin_mask = mask.point(lambda p: 255 if p >= 128 else 0)
    out.paste(inner_1x, (0, 0), bin_mask)
    return out


_PILL_FREE_FILL = (20, 44, 34, 255)
_PILL_FREE_ACCENT = (58, 178, 122, 255)
_FREE_MODELS = {mid for mid, lbl in MODEL_OPTIONS if "免费" in lbl}


def _is_free_model(model_id: str) -> bool:
    return model_id in _FREE_MODELS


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

        bg_cache: dict[tuple[int, int, bool], ImageTk.PhotoImage] = {}

        def get_bg_photo(w: int, h: int, is_free: bool = False) -> ImageTk.PhotoImage:
            key = (w, h, bool(is_free))
            if key not in bg_cache:
                if is_free:
                    img = _make_pill_image(
                        w,
                        h,
                        fill=_PILL_FREE_FILL,
                        chroma=(1, 2, 3, 255),
                        bottom_accent=_PILL_FREE_ACCENT,
                    )
                else:
                    img = _make_pill_image(w, h, fill=(24, 28, 34, 255), chroma=(1, 2, 3, 255))
                bg_cache[key] = ImageTk.PhotoImage(img)
            return bg_cache[key]

        bg_item = canvas.create_image(0, 0, anchor="nw", image=get_bg_photo(self.FIXED_W, self.FIXED_H, False))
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
                    action, text, color, auto_hide_ms, is_free = self.cmd_q.get_nowait()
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
                        canvas.itemconfigure(bg_item, image=get_bg_photo(w, h, is_free))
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

    def show(self, text: str, color: str = "#26A69A", auto_hide_ms: int = 0, is_free: bool = False):
        self.cmd_q.put(("show", text, color, auto_hide_ms, bool(is_free)))

    def hide(self):
        self.cmd_q.put(("hide", "", "", 0, False))

    def quit(self):
        self.cmd_q.put(("quit", "", "", 0, False))


# -------------------- Main App --------------------
class VoiceApp:
    def __init__(self):
        self.cfg = load_config()
        self.session = requests.Session()
        self.direct_session = requests.Session()
        self.direct_session.trust_env = False
        self.state_lock = threading.Lock()
        self.starting = False
        self.cancel_start = False
        self.recording = False
        self.busy = False
        self.record_start = 0.0
        self.rec_id = 0
        self.audio_chunks: list[bytes] = []
        self.audio_status_flags: list[str] = []
        self.stream = None
        self.stop_event = threading.Event()
        self.pill = StatusPill()
        self.tray = None
        self.kb_listener = None
        self.mouse_listener = None
        self.ralt_down = False
        self.x1_down = False
        self.f8_down = False
        self.last_text = ""
        self.pending_paste_text = ""
        self.pending_paste_expire = 0.0
        self.last_pcm: bytes | None = None
        self.last_duration = 0.0
        self.last_target_hwnd = 0
        self.req_id = 0
        self.in_flight = 0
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
            is_free = _is_free_model(self.cfg.get("model", ""))
            self.pill.show(text, color, auto_hide_ms, is_free=is_free)

    def _audio_cb(self, indata, frames, time_info, status):
        if status:
            flag = str(status)
            if len(self.audio_status_flags) < 8:
                self.audio_status_flags.append(flag)
        if self.recording:
            self.audio_chunks.append(bytes(indata))

    def start_recording(self):
        with self.state_lock:
            if self.starting or self.recording or self.busy:
                return
            self.starting = True
            self.cancel_start = False
            self.pending_retry = False
            self.retry_level = 0
            self.audio_chunks = []
            self.audio_status_flags = []
            self.rec_id += 1
            my_rec_id = self.rec_id
            self.record_start = time.monotonic()

        stream = None
        try:
            stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=1024,
                callback=self._audio_cb,
            )
            stream.start()
        except Exception as e:
            log.error("打开麦克风失败: %s", e)
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            with self.state_lock:
                self.starting = False
                self.cancel_start = False
                self.recording = False
                self.stream = None
            self.beep("err")
            self.show_pill(f"麦克风打不开: {e}", "#E5534B", 2600)
            return

        with self.state_lock:
            if self.cancel_start or self.rec_id != my_rec_id:
                self.starting = False
                self.cancel_start = False
                aborted = True
                rec_ev = None
            else:
                aborted = False
                self.starting = False
                self.recording = True
                self.stream = stream
                rec_ev = threading.Event()
                self.rec_stop_ev = rec_ev

        if aborted:
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                log.warning("关闭取消的录音流异常: %s", e)
            log.info("开麦期间已取消，已释放麦克风")
            return

        self.set_tray_state("recording")
        self.beep("start")
        self._start_recording_pulse(rec_ev, my_rec_id)
        log.info("开始录音 (mode=%s)", self.cfg.get("mode"))

        # Safety max duration watcher (uses rec_ev so thread exits immediately on stop)
        max_s = _safe_float(self.cfg.get("max_seconds"), DEFAULT_CONFIG["max_seconds"], 5.0, 600.0)

        def _watchdog():
            if rec_ev.wait(max_s):
                return
            with self.state_lock:
                still_same = self.recording and self.rec_id == my_rec_id
            if still_same:
                log.info("达到最大录音时长 %.0fs，自动停止", max_s)
                self.stop_and_transcribe()

        threading.Thread(target=_watchdog, daemon=True).start()

    def _start_recording_pulse(self, stop_ev: threading.Event, rec_id: int):
        colors = ("#FF4D4F", "#8A2C30")
        def _pulse():
            i = 0
            while not stop_ev.is_set() and self.recording and self.rec_id == rec_id:
                self.show_pill("录音中", colors[i % 2], 0)
                i += 1
                stop_ev.wait(0.48)
        threading.Thread(target=_pulse, daemon=True).start()

    def stop_and_transcribe(self):
        with self.state_lock:
            if self.starting:
                self.cancel_start = True
                return
            if not self.recording:
                return
            self.recording = False
            self.busy = True
            self.req_id += 1
            my_req_id = self.req_id
            wall_duration = time.monotonic() - self.record_start
            chunks = self.audio_chunks
            self.audio_chunks = []
            status_flags = list(self.audio_status_flags)
            self.audio_status_flags = []
            stream = self.stream
            self.stream = None
            target_hwnd = int(user32.GetForegroundWindow() or 0)
            if self.rec_stop_ev is not None:
                self.rec_stop_ev.set()
                self.rec_stop_ev = None

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                log.warning("关闭录音流异常: %s", e)

        if status_flags:
            log.warning("录音流状态异常: %s", ", ".join(status_flags))

        pcm_bytes = b"".join(chunks)
        pcm_duration = len(pcm_bytes) / float(SAMPLE_RATE * CHANNELS * 2) if pcm_bytes else 0.0
        min_s = _safe_float(self.cfg.get("min_seconds"), DEFAULT_CONFIG["min_seconds"], 0.05, 10.0)
        if pcm_duration < min_s or not pcm_bytes:
            log.info("录音过短 (pcm=%.2fs, wall=%.2fs)，已忽略", pcm_duration, wall_duration)
            with self.state_lock:
                if self.req_id == my_req_id:
                    self.busy = False
            self.set_tray_state("idle")
            self.pill.hide()
            return

        # 原子保存本次音频，避免在后台线程启动前被取消导致重发上一句或无音频
        with self.state_lock:
            if self.req_id == my_req_id:
                self.last_pcm = pcm_bytes
                self.last_duration = pcm_duration
                self.last_target_hwnd = target_hwnd
            else:
                return

        self.beep("stop")
        self.set_tray_state("busy")
        self.show_pill("识别中", "#4A90E2", 0)

        threading.Thread(
            target=self._do_transcribe,
            args=(pcm_bytes, pcm_duration, my_req_id, target_hwnd),
            daemon=True,
        ).start()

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
        fallback_model = (self.cfg.get("fallback_model") or "").strip()
        use_proxy = bool(self.cfg.get("use_system_proxy", False))
        sess = self.session if use_proxy else self.direct_session
        max_attempts = 1 if self.cfg.get("retry_mode", "long_auto") == "manual" else 2

        last_err = None
        for attempt in range(max_attempts):
            if req_id is not None and req_id != self.req_id:
                raise RuntimeError("__CANCELLED__")
            cur_level = start_level + attempt
            use_model = model
            used_fallback = False
            if cur_level >= 1 and fallback_model and fallback_model != model:
                use_model = fallback_model
                used_fallback = True
                log.info("重试切换备选模型 (level=%d) -> %s", cur_level, use_model)
            timeout = self._calc_timeout(base_duration, cur_level)
            if status_ref is not None and (attempt >= 1 or used_fallback):
                status_ref[0] = "备选重试" if used_fallback else "重试中"
                status_ref[1] = "#D29922"
            t_req = time.monotonic()
            try:
                r = sess.post(
                    api_url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("voice.wav", io.BytesIO(wav_bytes), "audio/wav")},
                    data={"model": use_model},
                    timeout=timeout,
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
                        if self._sleep_unless_cancelled(0.5, req_id):
                            raise RuntimeError("__CANCELLED__")
                        continue
                    raise RuntimeError(last_err)
                raise RuntimeError(f"接口报错 HTTP {r.status_code}")
            except requests.exceptions.SSLError as e:
                elapsed = time.monotonic() - t_req
                last_err = f"SSL异常 ({type(e).__name__}, {elapsed:.1f}s)"
            except requests.exceptions.ProxyError as e:
                elapsed = time.monotonic() - t_req
                last_err = f"代理异常 ({type(e).__name__}, {elapsed:.1f}s)"
            except requests.exceptions.ConnectTimeout:
                elapsed = time.monotonic() - t_req
                last_err = f"连接超时 ({elapsed:.1f}s/{timeout:.0f}s)"
            except requests.exceptions.ReadTimeout:
                elapsed = time.monotonic() - t_req
                last_err = f"响应超时 ({elapsed:.1f}s/{timeout:.0f}s)"
            except requests.exceptions.ConnectionError as e:
                elapsed = time.monotonic() - t_req
                last_err = f"连接失败 ({type(e).__name__}, {elapsed:.1f}s)"
            except requests.exceptions.Timeout:
                elapsed = time.monotonic() - t_req
                last_err = f"超时 ({elapsed:.1f}s/{timeout:.0f}s)"
            if attempt + 1 < max_attempts:
                if self._sleep_unless_cancelled(0.25, req_id):
                    raise RuntimeError("__CANCELLED__")
                continue
        raise RuntimeError(f"网络异常: {last_err}")

    def _sleep_unless_cancelled(self, seconds: float, req_id: int | None) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if req_id is not None and req_id != self.req_id:
                return True
            time.sleep(0.05)
        return req_id is not None and req_id != self.req_id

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

    def _do_transcribe(self, pcm_bytes: bytes, duration: float, my_req_id: int | None = None, target_hwnd: int = 0):
        stop_ev = threading.Event()
        with self.state_lock:
            if my_req_id is not None and my_req_id != self.req_id:
                return
            self.in_flight += 1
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
            # 去掉识别结果末尾多余的中文句号（保留问号/感叹号与句中标点）
            text = text.rstrip("。").strip()
            cost = time.monotonic() - t0
            log.info("识别完成 %.2fs -> 耗时 %.2fs -> 字数 %d", duration, cost, len(text))

            with self.state_lock:
                if my_req_id is not None and my_req_id != self.req_id:
                    log.info("已丢弃过期请求结果 (req_id=%s)", my_req_id)
                    return
                self.pending_retry = False
                self.retry_level = 0
                if text:
                    self.last_text = text

            if text:
                def _check_paste():
                    if my_req_id is not None and my_req_id != self.req_id:
                        return "cancelled"
                    if target_hwnd:
                        cur_hwnd = int(user32.GetForegroundWindow() or 0)
                        if not cur_hwnd or cur_hwnd != target_hwnd:
                            return "focus_changed"
                    return ""

                res = send_unicode_text(text, check_can_paste=_check_paste)
                with self.state_lock:
                    if my_req_id is not None and my_req_id != self.req_id:
                        log.info("注入结果返回前已取消，忽略状态更新 (req_id=%s, res=%s)", my_req_id, res)
                        return
                    if res == "ok":
                        self.pending_paste_text = ""
                        self.pending_paste_expire = 0.0
                    elif res in ("focus_changed", "send_error"):
                        self.pending_paste_text = text
                        self.pending_paste_expire = time.monotonic() + PENDING_PASTE_TTL
                    elif res == "partial":
                        self.pending_paste_text = ""
                        self.pending_paste_expire = 0.0

                if res == "ok":
                    self.beep("done")
                    self.show_pill("已发送", "#3FB950", 750)
                elif res == "cancelled":
                    log.info("提交前已取消，跳过注入 (req_id=%s)", my_req_id)
                elif res == "focus_changed":
                    auto_copied = bool(self.cfg.get("auto_copy_on_fail", False)) and set_clipboard_text(text)
                    if auto_copied:
                        log.info("识别期间窗口已切换，已自动写入剪贴板并内存暂存 %.0fs", PENDING_PASTE_TTL)
                        self.show_pill("已切窗口·已存剪贴板/按热键补写", "#D29922", 3200)
                    else:
                        log.info("识别期间窗口已切换，已内存暂存 %.0fs，等待点框后按热键补写", PENDING_PASTE_TTL)
                        self.show_pill("已切窗口·点框后按热键补写", "#D29922", 3200)
                    self.beep("done")
                elif res == "partial":
                    auto_copied = bool(self.cfg.get("auto_copy_on_fail", False)) and set_clipboard_text(text)
                    self.beep("err")
                    self.show_pill("注入未完成·已存剪贴板" if auto_copied else "注入未完成·可右键打捞", "#E5534B", 2600)
                else:
                    auto_copied = bool(self.cfg.get("auto_copy_on_fail", False)) and set_clipboard_text(text)
                    self.beep("err")
                    self.show_pill("未注入·已存剪贴板/按热键补写" if auto_copied else "未注入·点框后按热键补写", "#E5534B", 2800)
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
                self.in_flight = max(0, self.in_flight - 1)
                if my_req_id is None or my_req_id == self.req_id:
                    self.busy = False
                    self.set_tray_state("idle")

    def _flush_pending_paste(self, text: str, target_hwnd: int, flush_req_id: int):
        try:
            # 短暂等待确保焦点稳定
            time.sleep(0.03)

            def _check_flush():
                if flush_req_id != self.req_id:
                    return "cancelled"
                if target_hwnd:
                    cur_hwnd = int(user32.GetForegroundWindow() or 0)
                    if not cur_hwnd or cur_hwnd != target_hwnd:
                        return "focus_changed"
                return ""

            res = send_unicode_text(text, check_can_paste=_check_flush)
            if res == "ok":
                log.info("已完成待补写文本注入（字数 %d）", len(text))
                self.beep("done")
                self.show_pill("已补写", "#3FB950", 900)
            elif res == "cancelled":
                log.info("补写前已取消")
            elif res == "focus_changed":
                with self.state_lock:
                    if flush_req_id == self.req_id:
                        self.pending_paste_text = text
                        self.pending_paste_expire = time.monotonic() + PENDING_PASTE_TTL
                self.show_pill("窗口已变·请点框后再按热键", "#D29922", 2200)
            else:
                log.warning("待补写文本注入结果: %s", res)
                self.beep("err")
                self.show_pill("补写未完成·可右键打捞", "#E5534B", 2400)
        finally:
            with self.state_lock:
                if flush_req_id == self.req_id:
                    self.busy = False
                    self.set_tray_state("idle")

    def toggle_recording(self):
        pending_text = ""
        flush_hwnd = 0
        flush_req_id = 0
        cancelled_start = False
        cancelled_busy = False
        with self.state_lock:
            is_starting = self.starting
            is_rec = self.recording
            is_busy = self.busy
            if is_starting:
                self.cancel_start = True
                cancelled_start = True
            elif is_rec:
                pass
            elif is_busy:
                self.req_id += 1
                self.busy = False
                self.pending_retry = self.last_pcm is not None
                cancelled_busy = True
            elif self.pending_paste_text:
                if time.monotonic() < self.pending_paste_expire:
                    pending_text = self.pending_paste_text
                    flush_hwnd = int(user32.GetForegroundWindow() or 0)
                    self.busy = True
                    self.req_id += 1
                    flush_req_id = self.req_id
                self.pending_paste_text = ""
                self.pending_paste_expire = 0.0
            should_retry = (not cancelled_start) and (not is_rec) and (not cancelled_busy) and (not pending_text) and self.pending_retry and (self.last_pcm is not None)
        if cancelled_start:
            log.info("开麦期间收到停止指令，已标记取消")
        elif is_rec:
            self.stop_and_transcribe()
        elif cancelled_busy:
            log.info("用户取消当前识别等待，已保留音频待重发")
            self.set_tray_state("idle")
            self.show_pill("已暂停·再按重发", "#D29922", 1800)
        elif pending_text:
            threading.Thread(
                target=self._flush_pending_paste,
                args=(pending_text, flush_hwnd, flush_req_id),
                daemon=True,
            ).start()
        elif should_retry:
            self._resend_last_audio()
        else:
            self.start_recording()

    # -------------------- Hotkeys --------------------
    def _on_key_press(self, key):
        mode = self.cfg.get("mode", "toggle_f8")
        if mode == "toggle_f8" and key == pk.Key.f8:
            if not self.f8_down:
                self.f8_down = True
                threading.Thread(target=self.toggle_recording, daemon=True).start()
        elif mode == "hold_ralt" and key in (pk.Key.alt_r, pk.Key.alt_gr):
            if not self.ralt_down:
                self.ralt_down = True
                threading.Thread(target=self.start_recording, daemon=True).start()

    def _on_key_release(self, key):
        mode = self.cfg.get("mode", "toggle_f8")
        if mode == "toggle_f8" and key == pk.Key.f8:
            self.f8_down = False
        elif mode == "hold_ralt" and key in (pk.Key.alt_r, pk.Key.alt_gr):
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
        if self.recording or self.starting:
            self.stop_and_transcribe()
        self.x1_down = False
        self.ralt_down = False
        self.f8_down = False
        self.cfg["mode"] = mode
        save_config(self.cfg)
        log.info("切换模式 -> %s", mode)
        self.show_pill(f"已切换：{MODE_LABELS.get(mode, mode)}", "#26A69A", 1600)

    def _set_model(self, model_id: str, label: str):
        self.cfg["model"] = model_id
        save_config(self.cfg)
        log.info("切换模型 -> %s", model_id)
        self.show_pill(f"已切模型：{label}", "#26A69A", 1800)

    def _set_fallback_model(self, model_id: str, label: str):
        self.cfg["fallback_model"] = model_id
        save_config(self.cfg)
        log.info("切换重试备选模型 -> %s", model_id or "(关闭)")
        self.show_pill(f"备选模型：{label}", "#26A69A", 1800)

    def _resend_last_audio(self):
        with self.state_lock:
            if self.starting or self.recording or self.busy:
                return
            if self.in_flight >= 3:
                self.show_pill("前序请求仍在结束，稍等一下", "#D29922", 1400)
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
            hwnd = self.last_target_hwnd
        self.set_tray_state("busy")
        self.show_pill("重发中", "#4A90E2", 0)
        threading.Thread(target=self._do_transcribe, args=(pcm, dur, my_req_id, hwnd), daemon=True).start()

    def _discard_retry(self):
        with self.state_lock:
            self.pending_retry = False
            self.retry_level = 0
            self.pending_paste_text = ""
            self.pending_paste_expire = 0.0
        self.show_pill("已放弃重发/补写·下次录新句", "#26A69A", 1400)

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

    def _set_auto_copy_on_fail(self, enabled: bool):
        self.cfg["auto_copy_on_fail"] = enabled
        save_config(self.cfg)
        msg = "未上屏兜底：自动写入剪贴板" if enabled else "未上屏兜底：仅手动打捞（不碰剪贴板）"
        log.info("切换未上屏兜底 -> %s", "auto_copy" if enabled else "manual")
        self.show_pill(msg, "#26A69A", 1600)

    def _set_restore_clipboard(self, restore: bool):
        self.cfg["restore_clipboard"] = restore
        save_config(self.cfg)
        msg = "已设为：恢复剪贴板" if restore else "已设为：自动留存剪贴板"
        self.show_pill(msg, "#26A69A", 1400)

    def _toggle_option(self, key: str, label: str):
        self.cfg[key] = not bool(self.cfg.get(key, True))
        save_config(self.cfg)
        if key == "show_pill" and not self.cfg[key]:
            self.pill.hide()
            return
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

        def fallback_item(model_id, label):
            return pystray.MenuItem(
                label,
                lambda icon, item: self._set_fallback_model(model_id, label),
                checked=lambda item: (self.cfg.get("fallback_model") or "") == model_id,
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
                "重试备选模型",
                pystray.Menu(
                    fallback_item("", "关闭（重试仍用当前模型）"),
                    *[fallback_item(mid, lbl) for mid, lbl in MODEL_OPTIONS],
                ),
            ),
            pystray.MenuItem(
                "重试策略",
                pystray.Menu(*[retry_item(k, lbl) for k, lbl in RETRY_MODE_OPTIONS]),
            ),
            pystray.MenuItem(
                "未上屏兜底（成功时不碰剪贴板）",
                pystray.Menu(
                    pystray.MenuItem(
                        "手动打捞（不自动写剪贴板）",
                        lambda icon, item: self._set_auto_copy_on_fail(False),
                        checked=lambda item: not bool(self.cfg.get("auto_copy_on_fail", False)),
                        radio=True,
                    ),
                    pystray.MenuItem(
                        "未上屏时自动写入剪贴板（可直接 Ctrl+V）",
                        lambda icon, item: self._set_auto_copy_on_fail(True),
                        checked=lambda item: bool(self.cfg.get("auto_copy_on_fail", False)),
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
    sess = requests.Session()
    sess.trust_env = bool(cfg.get("use_system_proxy", False))
    t0 = time.monotonic()
    r = sess.post(
        cfg["api_url"],
        headers={"Authorization": f"Bearer {cfg['api_key']}"},
        files={"file": ("selftest.wav", io.BytesIO(buf.getvalue()), "audio/wav")},
        data={"model": cfg["model"]},
        timeout=15,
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


def prompt_api_key_if_missing(cfg: dict):
    """若 api_key 为空，启动时弹出简洁图形窗口让用户直接粘贴保存（无需手改 JSON）。"""
    if (cfg.get("api_key") or "").strip():
        return
    try:
        win = tk.Tk()
        win.title("sf-voice 首次配置")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.configure(padx=18, pady=14)

        tk.Label(
            win,
            text="检测到尚未填写硅基流动 (SiliconFlow) API Key：\n粘贴到下方即可自动保存（免费模型无需付费）。",
            justify="left",
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(0, 8))

        entry_var = tk.StringVar()
        entry = tk.Entry(win, textvariable=entry_var, width=48, show="*", font=("Consolas", 10))
        entry.pack(fill="x", pady=(0, 10))
        entry.focus_set()

        saved = {"ok": False}

        def _on_save():
            key = entry_var.get().strip()
            if not key:
                return
            cfg["api_key"] = key
            save_config(cfg)
            saved["ok"] = True
            win.destroy()

        def _on_skip():
            win.destroy()

        btn_frame = tk.Frame(win)
        btn_frame.pack(fill="x")
        tk.Button(btn_frame, text="稍后再填", width=10, command=_on_skip).pack(side="right", padx=(6, 0))
        tk.Button(btn_frame, text="保存并启动", width=12, command=_on_save).pack(side="right")
        win.bind("<Return>", lambda _e: _on_save())
        win.bind("<Escape>", lambda _e: _on_skip())

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        ww, wh = win.winfo_width(), win.winfo_height()
        win.geometry(f"+{(sw - ww) // 2}+{(sh - wh) // 2}")
        win.mainloop()
        if saved["ok"]:
            log.info("已通过首次配置弹窗保存 api_key")
    except Exception as e:
        log.warning("弹出首次配置窗口失败: %s", e)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(run_selftest())
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        log.info("已有实例在运行，本次启动退出")
        sys.exit(0)
    _boot_cfg = load_config()
    prompt_api_key_if_missing(_boot_cfg)
    app = VoiceApp()
    app.run()
