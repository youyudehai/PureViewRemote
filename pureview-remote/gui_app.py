"""PureView Remote — Modern Dark Desktop GUI (All-in-One Host + Client + Token Authorization)."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import secrets
import threading
import time
import tkinter as tk
from copy import deepcopy
from dataclasses import replace
from tkinter import messagebox, simpledialog

from PIL import Image, ImageTk

from access_keys import fingerprint, password_key, password_pin, public_key_hex, valid_public_key
from client_tunnel import EasyTierClientTunnel
from config import CONFIG_PATH, DEFAULT_EASYTIER_PEERS, AppConfig
from monitors import detect_gpu_info, enable_dpi_awareness, list_monitors
from network_info import generate_qr_matrix
from pairing import (
    format_device_id,
    generate_auth_code,
    make_connect_token,
    normalize_device_id,
    parse_connect_token,
)
from paths import RESOURCE_DIR
from server import PureViewServer
from tray_icon import TrayIcon

log = logging.getLogger("pureview.gui")

# Modern dark theme palette
BG = "#090d18"
CARD = "#111829"
CARD_ALT = "#162036"
BORDER = "#24324d"
INPUT_BG = "#0a101f"
TEXT = "#f1f5f9"
MUTED = "#94a3b8"
ACCENT = "#38bdf8"
ACCENT_DARK = "#0284c7"
PRIMARY = "#4f46e5"
PRIMARY_HOVER = "#6366f1"
SUCCESS = "#22c55e"
WARN = "#f59e0b"
DANGER = "#ef4444"

FONT_FAMILY = "Microsoft YaHei UI"
MONO_FAMILY = "Consolas"


def _apply_windows_dark_titlebar(win: tk.Tk | tk.Toplevel) -> None:
    if os.name != "nt":
        return
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win10 2004+ / Win11)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def _strong_password(value: str) -> bool:
    if not 12 <= len(value) <= 128 or value != value.strip() or not value.isprintable():
        return False
    kinds = {("letter" if c.isalpha() else "digit" if c.isdigit() else "symbol") for c in value}
    return len(kinds) >= 2 and len(set(value)) >= 5


class _HostEngine:
    """Runs PureViewServer + EasyTier host asynchronously inside a dedicated background loop thread."""

    def __init__(
        self,
        config: AppConfig,
        approval_cb,
        on_event,
        on_state_change,
    ) -> None:
        self.config = config
        self.approval_cb = approval_cb
        self.on_event = on_event
        self.on_state_change = on_state_change
        self.loop = asyncio.new_event_loop()
        self._settings_lock = asyncio.Lock()
        self.server: PureViewServer | None = None
        self.running = False
        self._thread = threading.Thread(target=self._run_loop, name="host-asyncio", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def start(self) -> None:
        asyncio.run_coroutine_threadsafe(self._start_async(), self.loop)

    def stop(self):
        # Tk must keep processing worker callbacks while shutdown is in progress.
        return asyncio.run_coroutine_threadsafe(self._stop_async(), self.loop)

    def save_settings(self, *, reload_network: bool = False, peers: list[str] | None = None,
                      dual_stack: bool | None = None) -> None:
        asyncio.run_coroutine_threadsafe(self._save_settings_async(reload_network, peers, dual_stack), self.loop)

    def change_access(self, unattended: bool, pin: str = "", password: str = ""):
        return asyncio.run_coroutine_threadsafe(self._change_access_async(unattended, pin, password), self.loop)

    def revoke_device(self, public_key: str):
        return asyncio.run_coroutine_threadsafe(self._revoke_device_async(public_key), self.loop)

    def apply_video_preset(self, preset_name: str) -> None:
        asyncio.run_coroutine_threadsafe(self._apply_preset_async(preset_name), self.loop)

    async def _start_async(self) -> None:
        async with self._settings_lock:
            await self._start_locked()

    async def _start_locked(self) -> None:
        if self.running:
            return
        self.on_state_change("starting", "正在启动原画编码与 EasyTier P2P 通道...")
        try:
            self.server = PureViewServer(
                self.config,
                config_path=CONFIG_PATH,
                manage_easytier=True,
                approval_callback=self.approval_cb,
                on_event=self.on_event,
            )
            await self.server.start()
            self.running = True
            et = await asyncio.to_thread(self.server.easytier.get_status)
            if et.running and et.connected_connectors > 0:
                self.on_state_change("online", et.note)
            elif et.running:
                self.on_state_change("starting", et.note)
            else:
                self.on_state_change("warn", f"局域网已就绪（{et.note}）")
            self.on_event(f"被控服务已启动，本机设备码 {format_device_id(self.config.device_id)}")
        except Exception as exc:
            await self._stop_locked()
            self.on_state_change("error", f"启动失败: {exc}")
            self.on_event(f"被控服务启动失败: {exc}")

    async def _stop_async(self) -> None:
        async with self._settings_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self.running = False
        if self.server is not None:
            try:
                await self.server.stop()
            except Exception:
                log.exception("Error stopping host")
                self.on_state_change("error", "被控服务未能完全停止，请退出程序")
                raise
            self.server = None
        self.on_state_change("offline", "被控服务已暂停")

    async def _trust_device_async(self, public_key: str, name: str) -> bool:
        """Persist the verified controller key only after a local, explicit decision."""
        async with self._settings_lock:
            if (not valid_public_key(public_key) or not self.running or not self.server
                    or self.server._has_any_client() or self.server._stopping):
                self.on_event("无法添加长期授权。请先断开其他远程连接。")
                return False
            if self.config.is_trusted(public_key):
                return True
            if len(self.config.trusted_devices) >= 32:
                self.on_event("长期授权已达 32 台，请先移除不用的设备。")
                return False
            entry = {"public_key": public_key, "name": name[:48]}
            try:
                await asyncio.to_thread(self.config.save_trust, [*self.config.trusted_devices, entry], CONFIG_PATH)
            except OSError:
                self.on_event("长期授权保存失败，本次请求已拒绝。请检查配置目录权限。")
                return False
            self.on_event(f"已长期授权 {entry['name']}，可在「长期授权」中撤销。")
            return True

    async def _revoke_device_async(self, public_key: str) -> None:
        async with self._settings_lock:
            if not self.config.is_trusted(public_key):
                return
            # Stop existing streams so a revoked controller cannot retain its session.
            was_running = self.running
            await self._stop_locked()
            trusted = [d for d in self.config.trusted_devices if d["public_key"] != public_key]
            await asyncio.to_thread(self.config.save_trust, trusted, CONFIG_PATH)
            if was_running:
                await self._start_locked()

    async def _change_access_async(self, unattended: bool, pin: str = "", password: str = "") -> None:
        """Revoke existing sessions and keys before accepting new connections."""
        async with self._settings_lock:
            if password and (not unattended or not _strong_password(password)):
                raise ValueError("连接密码需为 12 至 128 个字符，含至少两类字符，首尾不能有空格。")
            if unattended and self.server and self.server._has_any_client():
                raise RuntimeError("请先断开所有远程连接，再在本机设置无人值守。")
            was_running = self.running
            await self._stop_locked()
            updated = deepcopy(self.config)
            updated.password_public_key = ""
            updated.trusted_devices = []
            if password:
                key = await asyncio.to_thread(password_key, password, updated.device_id)
                updated.pin = password_pin(key)
                updated.password_public_key = public_key_hex(key)
            elif unattended:
                # Preserve refresh for pre-v1.4 random-code unattended installations.
                alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
                updated.pin = "".join(secrets.choice(alphabet) for _ in range(16))
            else:
                updated.pin = pin or generate_auth_code()
                while not pin and updated.pin == self.config.pin:
                    updated.pin = generate_auth_code()
            updated.token_secret = secrets.token_hex(32)
            updated.require_approval = not unattended or bool(password)
            updated.unattended_enabled = unattended and not password
            await asyncio.to_thread(updated.save, CONFIG_PATH)
            self.config.pin = updated.pin
            self.config.token_secret = updated.token_secret
            self.config.pair_token = updated.pair_token
            self.config.require_approval = updated.require_approval
            self.config.unattended_enabled = updated.unattended_enabled
            self.config.password_public_key = updated.password_public_key
            self.config.trusted_devices = []
            self.config.sync_easytier_from_pairing()
            if was_running:
                await self._start_locked()

    async def _save_settings_async(self, reload_network: bool, peers: list[str] | None = None,
                                   dual_stack: bool | None = None) -> None:
        async with self._settings_lock:
            try:
                server = self.server
                if peers is not None and server is not None and self.running:
                    await server._apply_easytier_settings({"peers": peers}, local_dual_stack=dual_stack)
                else:
                    previous = self.config.easytier
                    if peers is not None:
                        self.config.easytier = replace(
                            previous, peers=peers, dual_stack=previous.dual_stack if dual_stack is None else dual_stack,
                        ).sanitize()
                    try:
                        await asyncio.to_thread(self.config.save, CONFIG_PATH)
                    except Exception:
                        if peers is not None:
                            self.config.easytier = previous
                        raise
                    if reload_network and server is not None and self.running:
                        async with server._easytier_lock:
                            await server.easytier.restart(self.config.easytier)
                if reload_network and server is not None and self.running:
                    et = await asyncio.to_thread(server.easytier.get_status)
                    self.on_state_change("online" if et.running else "warn", et.note)
                if reload_network:
                    self.on_event("组网设置已保存")
            except Exception as exc:
                log.exception("Cannot save or apply host settings")
                self.on_event(f"保存或应用设置失败，请检查配置目录权限与网络状态。{exc}")

    async def _apply_preset_async(self, preset_name: str) -> None:
        codec, bitrate, preset = {
            "game": ("h264", 18, "ull"),
            "ultra": ("hevc", 35, "hq"),
            "wan": ("hevc", 8, "ull"),
        }[preset_name]
        updates = dict(codec=codec, width=0, height=0, fps=60, bitrate_mbps=bitrate,
                       chroma="420", preset=preset)
        async with self._settings_lock:
            try:
                if self.server is not None:
                    vc = await self.server.apply_video_settings(updates)
                else:
                    previous = self.config.video
                    self.config.video = vc = replace(previous, **updates)
                    try:
                        await asyncio.to_thread(self.config.save, CONFIG_PATH)
                    except Exception:
                        self.config.video = previous
                        raise
                self.on_event(f"默认原画画质已切换为 {vc.codec.upper()} · {vc.fps}FPS · {vc.bitrate_mbps}Mbps · {vc.chroma}")
            except Exception as exc:
                log.exception("Cannot apply video preset")
                self.on_event(f"画质设置失败，请检查配置目录权限。{exc}")


class PureViewGUI:
    def __init__(self) -> None:
        enable_dpi_awareness()
        self.config = AppConfig.load(CONFIG_PATH)
        self.show_pin = False
        self._exiting = False
        self._changing_access = False
        self._approval_window = None
        self.client_tunnel: EasyTierClientTunnel | None = None
        self._qr_photo: ImageTk.PhotoImage | None = None

        self.root = tk.Tk()
        self.root.title("PureView Remote v1.4.2 · 2K/4K 原画远控")
        self.root.configure(bg=BG)
        # Leave space for the tray/exit row and the access controls on scaled displays.
        scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
        width = min(int(960 * scale), self.root.winfo_screenwidth() - 40)
        height = min(int(708 * scale), self.root.winfo_screenheight() - 84)
        self.root.geometry(f"{max(880, width)}x{max(590, height)}")
        self.root.minsize(880, 590)

        ico_path = RESOURCE_DIR / "web" / "icon.ico"
        if ico_path.is_file():
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass
        _apply_windows_dark_titlebar(self.root)

        self._build_ui()

        self.host = _HostEngine(
            config=self.config,
            approval_cb=self._handle_approval_async,
            on_event=self._log_from_thread,
            on_state_change=self._host_state_from_thread,
        )

        self.tray = TrayIcon(
            self.root, ico_path, on_show=self._show_window, on_toggle=self._toggle_host,
            on_exit=self._quit, is_running=lambda: self.host.running,
            is_unattended=lambda: self.config.password_active or self.config.unattended_active
            or bool(self.config.trusted_devices), on_unavailable=self._tray_unavailable,
        )
        if not self.tray.start():
            self.lbl_tray.configure(text="托盘不可用，点 × 最小化")

        # Auto-start host & detect hardware asynchronously
        threading.Thread(target=self._probe_hardware_bg, daemon=True).start()
        self.host.start()
        self.root.after(4500, self._poll_host_easytier_status)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _poll_host_easytier_status(self) -> None:
        if self.host.running and self.host.server is not None:
            def _check() -> None:
                srv = self.host.server
                if srv is None or not self.host.running:
                    return
                et = srv.easytier.get_status()
                if et.running and et.connected_connectors > 0:
                    self._host_state_from_thread("online", et.note)
                elif et.running:
                    self._host_state_from_thread("warn", et.note)
            threading.Thread(target=_check, daemon=True).start()
        self.root.after(6000, self._poll_host_easytier_status)

    # ---------------- UI Construction ----------------
    def _make_btn(
        self,
        parent: tk.Widget,
        text: str,
        command,
        bg: str = CARD_ALT,
        fg: str = TEXT,
        hover: str = "#24324d",
        font_size: int = 10,
        bold: bool = False,
        padx: int = 12,
        pady: int = 6,
    ) -> tk.Button:
        weight = "bold" if bold else "normal"
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=(FONT_FAMILY, font_size, weight),
            padx=padx,
            pady=pady,
        )
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover  # type: ignore[attr-defined]
        btn.bind("<Enter>", lambda _e: btn.configure(bg=btn._hover_bg))  # type: ignore[attr-defined]
        btn.bind("<Leave>", lambda _e: btn.configure(bg=btn._base_bg))  # type: ignore[attr-defined]
        return btn

    def _style_btn(self, btn: tk.Button, text: str, bg: str, hover: str) -> None:
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover  # type: ignore[attr-defined]
        btn.configure(text=text, bg=bg, activebackground=hover)

    def _build_ui(self) -> None:
        # Top Header Bar
        header = tk.Frame(self.root, bg="#0c1222", height=64)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        left_h = tk.Frame(header, bg="#0c1222")
        left_h.pack(side="left", padx=22, pady=10)
        tk.Label(left_h, text="PureView Remote", bg="#0c1222", fg=TEXT, font=(FONT_FAMILY, 16, "bold")).pack(side="left")
        tk.Label(
            left_h,
            text="  2K/4K 原画 · 原生独立窗口 · 免浏览器  ",
            bg="#12263f",
            fg=ACCENT,
            font=(FONT_FAMILY, 9, "bold"),
            padx=6,
            pady=3,
        ).pack(side="left", padx=(12, 0))

        right_h = tk.Frame(header, bg="#0c1222")
        right_h.pack(side="right", padx=22)
        self.lbl_hw = tk.Label(right_h, text="正在检测显卡与显示器...", bg="#0c1222", fg=MUTED, font=(FONT_FAMILY, 9))
        self.lbl_hw.pack(side="right", padx=(0, 12))
        self._make_btn(right_h, "⚙️ 节点设置", self._open_node_settings, padx=10, pady=4, font_size=9).pack(side="right", padx=(0, 10))

        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x")

        # Bottom Status Bar
        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x", side="bottom")
        footer = tk.Frame(self.root, bg="#0c1222", height=34)
        footer.pack(fill="x", side="bottom")
        footer.pack_propagate(False)
        self.lbl_log = tk.Label(footer, text="就绪", bg="#0c1222", fg=MUTED, font=(FONT_FAMILY, 9), anchor="w")
        self._make_btn(footer, "退出程序", self._quit, font_size=9, padx=8, pady=2).pack(side="right", padx=10)
        self.lbl_tray = tk.Label(footer, text="点 × 收到系统托盘", bg="#0c1222", fg=MUTED, font=(FONT_FAMILY, 9))
        self.lbl_tray.pack(side="right")
        self.lbl_log.pack(side="left", fill="x", expand=True, padx=18)

        # Main Two-Column Content Area
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=22, pady=18)
        body.columnconfigure(0, weight=1, uniform="col")
        body.columnconfigure(1, weight=1, uniform="col")
        body.rowconfigure(0, weight=1)

        # ---- LEFT CARD: HOST (被控端) ----
        left_card = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        left_card.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self._build_host_card(left_card)

        # ---- RIGHT CARD: CONTROLLER (控制端) ----
        right_card = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        right_card.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        self._build_client_card(right_card)

    def _build_host_card(self, parent: tk.Frame) -> None:
        pad = tk.Frame(parent, bg=CARD)
        pad.pack(fill="both", expand=True, padx=22, pady=20)

        top = tk.Frame(pad, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text="🖥️ 允许远程控制本机", bg=CARD, fg=TEXT, font=(FONT_FAMILY, 13, "bold")).pack(side="left")
        self.btn_host_toggle = self._make_btn(top, "暂停服务", self._toggle_host, font_size=9, padx=10, pady=4)
        self.btn_host_toggle.pack(side="right")

        self.lbl_host_status = tk.Label(pad, text="● 正在启动...", bg=CARD, fg=WARN, font=(FONT_FAMILY, 9), anchor="w")
        self.lbl_host_status.pack(fill="x", pady=(6, 14))

        # Device ID Box
        id_box = tk.Frame(pad, bg=INPUT_BG, highlightbackground=BORDER, highlightthickness=1)
        id_box.pack(fill="x", pady=(0, 10))
        tk.Label(id_box, text="本机设备识别码", bg=INPUT_BG, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", padx=14, pady=(10, 0))
        id_row = tk.Frame(id_box, bg=INPUT_BG)
        id_row.pack(fill="x", padx=14, pady=(2, 10))
        self.lbl_device_id = tk.Label(
            id_row,
            text=format_device_id(self.config.device_id),
            bg=INPUT_BG,
            fg=ACCENT,
            font=(MONO_FAMILY, 22, "bold"),
        )
        self.lbl_device_id.pack(side="left")
        self._make_btn(id_row, "复制", self._copy_device_id, font_size=9, padx=10, pady=4).pack(side="right")

        # Auth Code Box
        pin_box = tk.Frame(pad, bg=INPUT_BG, highlightbackground=BORDER, highlightthickness=1)
        pin_box.pack(fill="x", pady=(0, 12))
        tk.Label(pin_box, text="本机授权码（仅与受信任的设备共享）", bg=INPUT_BG, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", padx=14, pady=(10, 0))
        pin_row = tk.Frame(pin_box, bg=INPUT_BG)
        pin_row.pack(fill="x", padx=14, pady=(2, 10))
        self.btn_custom = self._make_btn(pin_row, "自定义", self._set_custom_pin, font_size=9, padx=6, pady=4)
        self.btn_custom.pack(side="right", padx=(4, 0))
        self.btn_refresh = self._make_btn(pin_row, "刷新", self._refresh_pin, font_size=9, padx=6, pady=4)
        self.btn_refresh.pack(side="right", padx=(4, 0))
        self.btn_eye = self._make_btn(pin_row, "显示", self._toggle_pin_visibility, font_size=9, padx=6, pady=4)
        self.btn_eye.pack(side="right")
        self.lbl_pin = tk.Label(pin_row, bg=INPUT_BG, fg=TEXT)
        self.lbl_pin.pack(side="left")
        self._render_pin()

        # One-click Copy Token CTA
        self.btn_copy_token = self._make_btn(
            pad,
            "📋 复制完整连接令牌",
            self._copy_full_token,
            bg=ACCENT_DARK,
            hover=ACCENT,
            font_size=10,
            bold=True,
            pady=9,
        )
        self.btn_copy_token.pack(fill="x", pady=(0, 12))

        access = tk.Frame(pad, bg=CARD)
        access.pack(fill="x", pady=(0, 8))
        self.var_unattended = tk.BooleanVar(value=False)
        self.chk_unattended = tk.Checkbutton(
            access, variable=self.var_unattended, command=self._on_unattended_toggle,
            bg=CARD, fg="#cbd5e1", selectcolor=INPUT_BG, activebackground=CARD,
            activeforeground=TEXT, font=(FONT_FAMILY, 9), anchor="w",
        )
        self.chk_unattended.pack(side="left")
        self.btn_trust = self._make_btn(access, "长期授权", self._show_trust_list, font_size=9, padx=7, pady=4)
        self.btn_trust.pack(side="right")
        self.btn_password = self._make_btn(access, "设置连接密码", self._set_password, font_size=9, padx=7, pady=4)
        self.btn_password.pack(side="right", padx=5)
        self._sync_access()

        # Default Quality Quick Presets
        tk.Label(pad, text="默认输出画质（连接后也可在画面内实时无上限调节）", bg=CARD, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", pady=(2, 6))
        qrow = tk.Frame(pad, bg=CARD)
        qrow.pack(fill="x", pady=(0, 12))
        qrow.columnconfigure((0, 1, 2), weight=1)
        self._make_btn(qrow, "⚡ 2K电竞\n60fps·18M", lambda: self.host.apply_video_preset("game"), font_size=9, pady=6).grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self._make_btn(qrow, "💎 原画极清\nHEVC·35M", lambda: self.host.apply_video_preset("ultra"), font_size=9, pady=6).grid(row=0, column=1, sticky="ew", padx=3)
        self._make_btn(qrow, "📱 外网省流\nHEVC·8M", lambda: self.host.apply_video_preset("wan"), font_size=9, pady=6).grid(row=0, column=2, sticky="ew", padx=(5, 0))

        # Mobile QR Button
        self._make_btn(pad, "📱 查看手机扫码直连二维码 / 局域网地址", self._open_qr_dialog, font_size=9, pady=7).pack(fill="x", side="bottom")

    def _build_client_card(self, parent: tk.Frame) -> None:
        pad = tk.Frame(parent, bg=CARD)
        pad.pack(fill="both", expand=True, padx=22, pady=20)

        tk.Label(pad, text="🚀 远程控制其他电脑", bg=CARD, fg=TEXT, font=(FONT_FAMILY, 13, "bold")).pack(anchor="w")
        tk.Label(pad, text="输入对方设备码，选择授权码或无人值守连接密码", bg=CARD, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", pady=(4, 14))

        # Target Device ID / Token
        r1 = tk.Frame(pad, bg=CARD)
        r1.pack(fill="x")
        tk.Label(r1, text="对方设备码 / 粘贴完整令牌", bg=CARD, fg="#cbd5e1", font=(FONT_FAMILY, 9)).pack(side="left")
        self._make_btn(r1, "📋 粘贴令牌", self._paste_token, font_size=8, padx=8, pady=2).pack(side="right")

        self.var_target_id = tk.StringVar()
        self.entry_target_id = tk.Entry(
            pad,
            textvariable=self.var_target_id,
            bg=INPUT_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            relief="flat",
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            highlightthickness=1,
            font=(MONO_FAMILY, 14),
        )
        self.entry_target_id.pack(fill="x", ipady=8, pady=(5, 12))
        self.entry_target_id.bind("<KeyRelease>", self._on_target_input_change)

        # Target Auth Code
        methods = tk.Frame(pad, bg=CARD)
        methods.pack(fill="x")
        self.var_method = tk.StringVar(value="code")
        for method, name in (("code", "授权码"), ("password", "连接密码（无人值守）")):
            tk.Radiobutton(
                methods, text=name, variable=self.var_method, value=method,
                command=self._change_login_method, bg=CARD, fg=TEXT, selectcolor=INPUT_BG,
                activebackground=CARD, activeforeground=TEXT, font=(FONT_FAMILY, 9), padx=4,
            ).pack(side="left")
        self.var_target_pin = tk.StringVar()
        self.entry_target_pin = tk.Entry(
            pad,
            textvariable=self.var_target_pin,
            show="•",
            bg=INPUT_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            relief="flat",
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            highlightthickness=1,
            font=(MONO_FAMILY, 14),
        )
        self.entry_target_pin.pack(fill="x", ipady=8, pady=(5, 10))
        self.entry_target_pin.bind("<Return>", lambda _e: self._on_connect_click())

        # Remember device checkbox
        self.var_remember = tk.BooleanVar(value=False)
        self.chk_remember = tk.Checkbutton(
            pad,
            text="在本机保存对方授权码（仅限私人电脑）",
            variable=self.var_remember,
            bg=CARD,
            fg=MUTED,
            selectcolor=INPUT_BG,
            activebackground=CARD,
            activeforeground=TEXT,
            font=(FONT_FAMILY, 9),
        )
        self.chk_remember.pack(anchor="w", pady=(0, 12))

        # Main Connect CTA + Reopen button
        btn_bar = tk.Frame(pad, bg=CARD)
        btn_bar.pack(fill="x", pady=(0, 10))
        self.btn_connect = self._make_btn(
            btn_bar,
            "🚀 连接远程电脑（原生窗口 · 2K原画）",
            self._on_connect_click,
            bg=PRIMARY,
            hover=PRIMARY_HOVER,
            font_size=11,
            bold=True,
            pady=10,
        )
        self.btn_connect.pack(side="left", fill="x", expand=True)
        self.btn_reopen = self._make_btn(btn_bar, "🖥️ 打开窗口", self._reopen_client_window, font_size=9, padx=10, pady=10)

        # Live Client Connection Status Box
        st_box = tk.Frame(pad, bg=INPUT_BG, highlightbackground=BORDER, highlightthickness=1)
        st_box.pack(fill="x", pady=(0, 14))
        self.lbl_client_status = tk.Label(
            st_box,
            text="○ 直连优先 · 局域网或跨网 P2P 不可用时自动尝试中继",
            bg=INPUT_BG,
            fg=MUTED,
            font=(FONT_FAMILY, 9),
            anchor="w",
            justify="left",
            wraplength=370,
            padx=12,
            pady=9,
        )
        self.lbl_client_status.pack(fill="x")

        # Recent Devices List
        tk.Label(pad, text="最近连接过的电脑（单击填入，双击直接连接）", bg=CARD, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", pady=(0, 6))
        self.lst_recent = tk.Listbox(
            pad,
            bg=INPUT_BG,
            fg=TEXT,
            selectbackground="#1e3a5f",
            selectforeground="#ffffff",
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            font=(FONT_FAMILY, 9),
            activestyle="none",
        )
        self.lst_recent.pack(fill="both", expand=True)
        self.lst_recent.bind("<<ListboxSelect>>", self._on_recent_select)
        self.lst_recent.bind("<Double-Button-1>", self._on_recent_double_click)
        self._refresh_recent_list()

    # ---------------- Background / Callback Bridges ----------------
    def _probe_hardware_bg(self) -> None:
        try:
            gpu = detect_gpu_info()
            mons = list_monitors()
            m0 = mons[0]
            nv = [k.upper() for k, ok in gpu.get("nvenc", {}).items() if ok]
            txt = f"{gpu.get('gpu_name')} ({'/'.join(nv) or 'CPU'}) · {m0.width}×{m0.height} @{m0.refresh_hz}Hz"
            self.root.after(0, lambda: self.lbl_hw.configure(text=txt))
        except Exception:
            pass

    def _log_from_thread(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.root.after(0, lambda: self.lbl_log.configure(text=f"[{ts}] {msg}"))

    def _host_state_from_thread(self, state: str, msg: str) -> None:
        color_map = {"online": SUCCESS, "starting": WARN, "warn": WARN, "error": DANGER, "offline": MUTED}
        color = color_map.get(state, MUTED)

        def _update() -> None:
            self.lbl_host_status.configure(text=f"● {msg}", fg=color)
            self.btn_host_toggle.configure(text="暂停服务" if self.host.running else "启动服务")

        self.root.after(0, _update)

    async def _handle_approval_async(self, client_name: str, remote_ip: str, public_key: str = "") -> bool:
        """Display one time-limited request. A cancelled connection closes its prompt."""
        loop = asyncio.get_running_loop()
        decision = loop.create_future()
        deadline = time.monotonic() + 32

        def resolve(approved):
            if not decision.done():
                decision.set_result(approved if time.monotonic() < deadline else False)

        def ask():
            if decision.done():
                return
            if (self._exiting or self._changing_access or self._approval_window is not None
                    or not self.host.running or time.monotonic() >= deadline):
                loop.call_soon_threadsafe(resolve, False)
                return
            self._show_window()
            dialog = tk.Toplevel(self.root, bg=CARD)
            self._approval_window = dialog
            dialog.title("PureView · 远程控制请求")
            dialog.transient(self.root)
            dialog.resizable(False, False)
            dialog.attributes("-topmost", True)
            name = " ".join(client_name.split())[:48]
            tk.Label(dialog, bg=CARD, fg=TEXT, padx=24, pady=18, font=(FONT_FAMILY, 11),
                     text=f"允许此设备查看并控制你的电脑吗？\n\n设备名  {name}\n来源  {remote_ip}",
                     justify="left", wraplength=360).pack(anchor="w")
            can_trust = valid_public_key(public_key)
            if can_trust:
                tk.Label(dialog, bg=CARD, fg=MUTED, padx=24, pady=6, font=(FONT_FAMILY, 9),
                         text=f"设备指纹  {fingerprint(public_key)}\n长期授权后，此设备凭有效授权码重连时不再弹窗。",
                         justify="left").pack(anchor="w")
            row = tk.Frame(dialog, bg=CARD)
            row.pack(fill="x", padx=20, pady=(0, 18))
            poll_timer = None

            def finish(allowed=False):
                if self._approval_window is not dialog:
                    return
                self._approval_window = None
                if poll_timer is not None:
                    dialog.after_cancel(poll_timer)
                dialog.destroy()
                loop.call_soon_threadsafe(resolve, allowed)

            def poll():
                nonlocal poll_timer
                poll_timer = None
                if self._approval_window is not dialog:
                    return
                if decision.done() or self._exiting or not self.host.running or time.monotonic() >= deadline:
                    finish()
                else:
                    poll_timer = dialog.after(200, poll)

            dialog.protocol("WM_DELETE_WINDOW", finish)
            dialog.bind("<Escape>", lambda _e: finish())
            if can_trust:
                self._make_btn(row, "允许并长期授权", lambda: finish("trust"), bg=PRIMARY,
                               hover=PRIMARY_HOVER).pack(side="right", padx=(8, 0))
            self._make_btn(row, "允许本次连接", lambda: finish(True)).pack(side="right")
            deny = self._make_btn(row, "拒绝", finish, bg=DANGER, hover="#dc2626")
            deny.pack(side="right", padx=10)
            deny.focus_set()
            poll()

        self.root.after(0, ask)
        result = await asyncio.wait_for(decision, timeout=33)
        if result == "trust" and valid_public_key(public_key):
            trusted = await self.host._trust_device_async(public_key, client_name)
            self.root.after(0, self._sync_access)
            return trusted
        return result is True

    # ---------------- Host Actions ----------------
    def _toggle_host(self) -> None:
        if self._exiting:
            return
        if self._changing_access:
            self._log_from_thread("正在更新本机连接权限，请稍后再试。")
            return
        if self.host.running:
            self.host.stop()
        else:
            self.host.start()

    def _copy_to_clipboard(self, text: str, toast: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self._log_from_thread(toast)

    def _copy_device_id(self) -> None:
        self._copy_to_clipboard(self.config.device_id, f"已复制本机设备码: {format_device_id(self.config.device_id)}")

    def _copy_full_token(self) -> None:
        tok = make_connect_token(self.config.device_id, self.config.pin)
        self._copy_to_clipboard(tok, "已复制完整连接令牌，请通过私密渠道传递")
        self.btn_copy_token.configure(text="✅ 已复制连接令牌")
        self.root.after(2000, lambda: self.btn_copy_token.configure(text="📋 复制完整连接令牌"))

    def _render_pin(self) -> None:
        pin = self.config.pin
        size = 19 if len(pin) <= 8 else 13 if len(pin) <= 16 else 10
        self.lbl_pin.configure(text=pin if self.show_pin else "•" * min(8, len(pin)),
                               font=(MONO_FAMILY, size, "bold"))
        self.btn_eye.configure(text="隐藏" if self.show_pin else "显示")

    def _toggle_pin_visibility(self) -> None:
        self.show_pin = not self.show_pin
        self._render_pin()

    def _sync_access(self) -> None:
        legacy = self.config.unattended_active
        password = self.config.password_active
        self.var_unattended.set(password or legacy)
        self.chk_unattended.configure(text="随机码直连" if legacy else "无人值守")
        self.btn_password.configure(text="更改连接密码" if password else "设置连接密码")
        self.btn_trust.configure(text=f"长期授权 ({len(self.config.trusted_devices)})")
        for button in (self.btn_refresh, self.btn_custom):
            button.configure(state="disabled" if password else "normal")

    def _show_trust_list(self) -> None:
        dlg = tk.Toplevel(self.root, bg=CARD)
        dlg.title("管理长期授权")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        _apply_windows_dark_titlebar(dlg)
        tk.Label(dlg, text="已长期授权的控制端", bg=CARD, fg=TEXT,
                 font=(FONT_FAMILY, 13, "bold")).pack(anchor="w", padx=20, pady=(18, 6))
        tk.Label(dlg, text="首次接入时选择「允许并长期授权」。重连仍需有效授权码或配对令牌。\n"
                 "撤销后该设备需重新确认。已知连接密码的设备仍可以用密码登录。",
                 bg=CARD, fg=MUTED, justify="left", font=(FONT_FAMILY, 9)).pack(anchor="w", padx=20)
        entries = list(self.config.trusted_devices)
        devices = tk.Listbox(dlg, height=7, width=56, bg=INPUT_BG, fg=TEXT, selectbackground=PRIMARY,
                             relief="flat", font=(MONO_FAMILY, 10), exportselection=False)
        devices.pack(fill="x", padx=20, pady=12)
        for item in entries:
            devices.insert(tk.END, f"  {fingerprint(item['public_key'])}    {item['name'][:20]}")
        if not entries:
            devices.insert(tk.END, "  暂无长期授权设备")

        def revoke() -> None:
            if not entries or not devices.curselection() or self._changing_access:
                return
            selected = entries[devices.curselection()[0]]
            if not messagebox.askyesno("撤销长期授权",
                    f"确定撤销 {selected['name']} 的长期授权？为立即生效，当前所有连接将断开。",
                    parent=dlg, default="no"):
                return
            dlg.destroy()
            self._request_access_change(False, revoke=selected["public_key"])

        row = tk.Frame(dlg, bg=CARD)
        row.pack(fill="x", padx=20, pady=(0, 16))
        self._make_btn(row, "关闭", dlg.destroy).pack(side="right")
        if entries:
            self._make_btn(row, "撤销选中设备", revoke, bg=DANGER, hover="#dc2626").pack(side="left")

    def _refresh_pin(self) -> None:
        if self.config.password_active:
            return
        if messagebox.askyesno("刷新授权码", "当前连接将断开，旧授权码、二维码和长期授权将失效。继续刷新？",
                               default="no", parent=self.root):
            self._request_access_change(self.config.unattended_active)

    def _set_custom_pin(self) -> None:
        if self.config.unattended_active or self.config.password_active:
            messagebox.showinfo("无人值守已开启", "自定义授权码前请先关闭无人值守。", parent=self.root)
            return
        new_pin = simpledialog.askstring(
            "设置本机授权码", "输入 4 至 24 位英文字母或数字。更改后会断开连接，撤销所有长期授权。",
            show="•", parent=self.root,
        )
        if not new_pin:
            return
        cleaned = new_pin.strip()
        if not (4 <= len(cleaned) <= 24 and cleaned.isascii() and cleaned.isalnum()):
            messagebox.showwarning("格式无效", "请输入 4 至 24 位英文字母或数字。", parent=self.root)
            return
        if cleaned != self.config.pin:
            self._request_access_change(False, cleaned)

    def _set_password(self) -> None:
        if self._changing_access or self._exiting:
            return
        if self.host.server and self.host.server._has_any_client():
            messagebox.showwarning("正在远程连接", "请先断开所有远程连接，在被控电脑本机设置密码。",
                                   parent=self.root)
            return
        dlg = tk.Toplevel(self.root, bg=CARD)
        dlg.title("无人值守 · 连接密码")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        _apply_windows_dark_titlebar(dlg)
        tk.Label(dlg, text="设置无人值守连接密码", bg=CARD, fg=TEXT,
                 font=(FONT_FAMILY, 13, "bold")).pack(anchor="w", padx=22, pady=(18, 8))
        tk.Label(dlg, text="持有设备码和密码的人可直接控制本机。请使用独立强密码。\n"
                 "使用授权码连接的新设备仍需确认。保存会重置授权码、二维码和长期授权。",
                 bg=CARD, fg=MUTED, justify="left", font=(FONT_FAMILY, 9)).pack(anchor="w", padx=22)
        inputs = []
        for label in ("连接密码", "再次输入"):
            tk.Label(dlg, text=label, bg=CARD, fg=TEXT, font=(FONT_FAMILY, 9)).pack(anchor="w", padx=22, pady=(12, 4))
            field = tk.Entry(dlg, bg=INPUT_BG, fg=TEXT, insertbackground=TEXT, show="•",
                             font=(FONT_FAMILY, 11), relief="flat")
            field.pack(fill="x", ipady=7, padx=22)
            inputs.append(field)
        hint = tk.Label(dlg, text="12 至 128 个字符，字母、数字和符号中至少两类，至少五种不同字符。",
                        bg=CARD, fg=MUTED, font=(FONT_FAMILY, 9))
        hint.pack(anchor="w", padx=22, pady=10)

        def save():
            first, second = (e.get() for e in inputs)
            if not _strong_password(first):
                hint.configure(fg=WARN, text="请使用 12 至 128 位、至少两类且五种不同字符，首尾不能有空格。")
                return
            if first != second:
                hint.configure(fg=WARN, text="两次密码不一致，请重新输入。")
                return
            dlg.destroy()
            self._request_access_change(True, password=first)

        row = tk.Frame(dlg, bg=CARD)
        row.pack(fill="x", padx=22, pady=(0, 18))
        self._make_btn(row, "保存并开启无人值守", save, bg=PRIMARY, hover=PRIMARY_HOVER).pack(side="right")
        self._make_btn(row, "取消", dlg.destroy).pack(side="right", padx=8)
        dlg.bind("<Escape>", lambda _: dlg.destroy())
        dlg.grab_set()
        inputs[0].focus_set()

    def _on_unattended_toggle(self) -> None:
        enable = bool(self.var_unattended.get())
        self.var_unattended.set(self.config.unattended_active or self.config.password_active)
        prompt = (
            "设置连接密码后，持有密码的人可以直接控制本机。使用授权码的新设备仍需确认。\n\n继续设置？"
            if enable else
            "关闭后会断开当前连接、作废旧密码和授权码，清除全部长期授权。\n\n"
            "是否关闭无人值守？"
        )
        if messagebox.askyesno("本机远程访问权限", prompt, default="no", parent=self.root):
            if enable:
                self._set_password()
            else:
                self._request_access_change(False)

    def _request_access_change(self, unattended: bool, pin: str = "", *, password: str = "", revoke: str = "") -> None:
        if self._changing_access or self._exiting:
            return
        self._changing_access = True
        controls = (self.chk_unattended, self.btn_custom, self.btn_refresh, self.btn_copy_token,
                    self.btn_eye, self.btn_trust, self.btn_password)
        for control in controls:
            control.configure(state="disabled")
        self.show_pin = False
        self._render_pin()
        self._log_from_thread("正在更新本机连接权限…")
        pending = self.host.revoke_device(revoke) if revoke else self.host.change_access(unattended, pin, password)

        def finish():
            if self._exiting:
                return
            if not pending.done():
                self.root.after(80, finish)
                return
            self._changing_access = False
            for control in controls:
                control.configure(state="normal")
            self._sync_access()
            self._render_pin()
            try:
                pending.result()
            except Exception as exc:
                messagebox.showerror("权限更新未完成", f"{exc}\n请检查服务状态和配置目录权限，重试前请勿离开本机。",
                                     parent=self.root)
                return
            if revoke:
                self._log_from_thread("已撤销该设备的长期授权。")
            elif self.config.password_active:
                self._log_from_thread("已设置无人值守密码。控制端选择「连接密码」即可登录，授权码另需本机确认。")
            else:
                mode = "已开启随机码直连" if self.config.unattended_active else "新连接需本机确认"
                self._log_from_thread(f"{mode}。已更换授权码，请重新配对。")

        self.root.after(80, finish)

    # ---------------- Client Actions ----------------
    def _change_login_method(self) -> None:
        use_password = self.var_method.get() == "password"
        self.var_target_pin.set("")
        self.var_remember.set(False)
        self.chk_remember.configure(
            state="disabled" if use_password else "normal",
            text="连接密码不会保存在本机" if use_password else "在本机保存对方授权码（仅限私人电脑）",
        )

    def _try_parse_token_into_fields(self, raw: str) -> bool:
        parsed = parse_connect_token(raw)
        if parsed:
            did, code = parsed
            if self.var_method.get() != "code":
                self.var_method.set("code")
                self._change_login_method()
            self.var_target_id.set(format_device_id(did))
            self.var_target_pin.set(code)
            return True
        return False

    def _on_target_input_change(self, _event=None) -> None:
        val = self.var_target_id.get()
        if "PV" in val.upper() or (val.count("-") >= 1 and len(val) >= 12):
            self._try_parse_token_into_fields(val)

    def _paste_token(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
        except Exception:
            self._log_from_thread("剪贴板为空")
            return
        if self._try_parse_token_into_fields(clip):
            self._log_from_thread("已自动识别并填入对方设备码和授权码！")
        else:
            self.var_target_id.set(clip)

    def _refresh_recent_list(self) -> None:
        self.lst_recent.delete(0, tk.END)
        for item in self.config.recent_devices:
            did = format_device_id(item.get("device_id", ""))
            has_pin = ("使用连接密码" if item.get("method") == "password" else
                       "已存授权码" if item.get("auth_code") else "需手输授权码")
            self.lst_recent.insert(tk.END, f"  🖥️  {did}   ({has_pin})")

    def _on_recent_select(self, _event=None) -> None:
        sel = self.lst_recent.curselection()
        if not sel:
            return
        item = self.config.recent_devices[sel[0]]
        self.var_method.set("password" if item.get("method") == "password" else "code")
        self._change_login_method()
        self.var_remember.set(bool(item.get("auth_code")))
        self.var_target_id.set(format_device_id(item.get("device_id", "")))
        self.var_target_pin.set(item.get("auth_code", ""))

    def _on_recent_double_click(self, _event=None) -> None:
        self._on_recent_select()
        if self.var_target_id.get().strip() and self.var_target_pin.get().strip():
            self._on_connect_click()

    def _on_connect_click(self) -> None:
        if self.client_tunnel is not None:
            self._disconnect_client()
            return

        raw_id = self.var_target_id.get().strip()
        self._try_parse_token_into_fields(raw_id)
        raw_after = self.var_target_id.get().strip()
        is_direct_addr = ("." in raw_after or ":" in raw_after) and " " not in raw_after
        did = raw_after if is_direct_addr else normalize_device_id(raw_after)
        use_password = self.var_method.get() == "password"
        code = self.var_target_pin.get() if use_password else self.var_target_pin.get().strip()

        if len(did) < 4:
            messagebox.showwarning("请输入设备码", "请输入有效的对方设备码 / IP地址，或直接粘贴对方完整连接令牌。", parent=self.root)
            return
        if not is_direct_addr and did == self.config.device_id:
            messagebox.showwarning("设备码", "这是本机设备码，请输入被控电脑左侧显示的设备码。", parent=self.root)
            return
        if use_password and not _strong_password(code):
            messagebox.showwarning("连接密码", "请输入在被控端设置的连接密码，或改选「授权码」。", parent=self.root)
            return
        if len(code) < 4:
            messagebox.showwarning("请输入授权码", "请输入对方软件显示的连接授权码。", parent=self.root)
            return

        if not is_direct_addr:
            if use_password:
                self.config.remember_device(did, "")
                self.config.recent_devices[0]["method"] = "password"
            elif self.var_remember.get():
                self.config.remember_device(did, code)
            else:
                self.config.remember_device(did, "")
            self.host.save_settings()
            self._refresh_recent_list()

        self._style_btn(self.btn_connect, "⏹ 取消 / 断开连接", DANGER, "#dc2626")
        client = EasyTierClientTunnel(
            device_id=did,
            auth_code=code,
            password_mode=use_password,
            peers=self.config.easytier.peers,
            dual_stack=self.config.easytier.dual_stack,
            remote_ip=self.config.easytier.target_ip,
            remote_port=self.config.port,
            use_tls=self.config.use_tls,
            enable_kcp=self.config.easytier.enable_kcp,
            on_status=lambda state, msg: self._client_status_from_thread(state, msg, client),
        )
        self.client_tunnel = client
        if use_password:
            self.var_target_pin.set("")
        self.client_tunnel.start(auto_open_window=True)

    def _disconnect_client(self) -> None:
        client, self.client_tunnel = self.client_tunnel, None
        if client is not None:
            client.cancel()
        self.btn_reopen.pack_forget()
        self._style_btn(self.btn_connect, "🚀 连接远程电脑（原生窗口 · 2K原画）", PRIMARY, PRIMARY_HOVER)
        self.lbl_client_status.configure(text="○ 已断开远程连接", fg=MUTED)
        self._log_from_thread("已断开远程控制隧道")

    def _reopen_client_window(self) -> None:
        if self.client_tunnel and self.client_tunnel.connected:
            self.client_tunnel.open_window()

    def _client_status_from_thread(self, state: str, msg: str, source: EasyTierClientTunnel) -> None:
        color_map = {"connecting": WARN, "connected": SUCCESS, "error": DANGER, "stopped": MUTED}
        color = color_map.get(state, MUTED)

        def _update() -> None:
            if self._exiting or self.client_tunnel is not source:
                return
            self.lbl_client_status.configure(text=f"● {msg}", fg=color)
            self._log_from_thread(msg)
            if state == "connected":
                if not self.btn_reopen.winfo_ismapped():
                    self.btn_reopen.pack(side="right", padx=(8, 0))
            elif state in ("error", "stopped"):
                self.btn_reopen.pack_forget()
                self._style_btn(self.btn_connect, "🚀 连接远程电脑（原生窗口 · 2K原画）", PRIMARY, PRIMARY_HOVER)
                self.client_tunnel = None

        self.root.after(0, _update)

    # ---------------- Popups: Mobile QR & Node Settings ----------------
    def _open_qr_dialog(self) -> None:
        srv = self.host.server
        if srv is None:
            messagebox.showinfo("提示", "请先启动本机被控服务。", parent=self.root)
            return
        pending = asyncio.run_coroutine_threadsafe(srv._get_state_payload(), self.host.loop)

        def show_when_ready():
            if self.host.server is not srv:
                return
            if not pending.done():
                self.root.after(50, show_when_ready)
                return
            try:
                st = pending.result()
            except Exception:
                self._log_from_thread("获取组网信息失败，请稍后重试")
                return
            self._show_qr_dialog(st)

        self.root.after(50, show_when_ready)

    def _show_qr_dialog(self, st: dict) -> None:
        urls = st["network"]["urls"]
        lan_url = urls["lan"][0]["pair_url"] if urls["lan"] else urls["local"][0]["pair_url"]
        et_url = urls["remote"][0]["pair_url"] if urls["remote"] else ""

        dlg = tk.Toplevel(self.root)
        dlg.transient(self.root)
        dlg.title("手机 / 平板扫码连接")
        dlg.configure(bg=BG)
        dlg.geometry("460x560")
        dlg.resizable(False, False)
        _apply_windows_dark_titlebar(dlg)

        tk.Label(dlg, text="📱 手机配对二维码（请勿分享截图）", bg=BG, fg=TEXT, font=(FONT_FAMILY, 12, "bold")).pack(pady=(16, 4))
        tk.Label(dlg, text="同 Wi-Fi 下直接扫码；外网在手机 EasyTier App 填入下方参数后访问外网地址", bg=BG, fg=MUTED, font=(FONT_FAMILY, 8)).pack(pady=(0, 10))

        # Render crisp QR bitmap using Pillow
        mat = generate_qr_matrix(lan_url)
        n = len(mat)
        border = 3
        scale = max(4, 220 // (n + border * 2))
        dim = (n + border * 2) * scale
        img = Image.new("RGB", (dim, dim), (255, 255, 255))
        px = img.load()
        for r in range(n):
            for c in range(n):
                if mat[r][c]:
                    for dy in range(scale):
                        for dx in range(scale):
                            px[(c + border) * scale + dx, (r + border) * scale + dy] = (11, 15, 25)
        self._qr_photo = ImageTk.PhotoImage(img)
        tk.Label(dlg, image=self._qr_photo, bg="#ffffff", bd=6, relief="flat").pack(pady=8)
        tk.Label(dlg, text=f"局域网地址: {lan_url.split('/?')[0]}", bg=BG, fg=ACCENT, font=(MONO_FAMILY, 9)).pack(pady=(2, 10))

        info_box = tk.Frame(dlg, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        info_box.pack(fill="x", padx=22, pady=6)
        et_txt = (
            f"手机外网 EasyTier 参数（免注册账号）：\n"
            f"• 网络名称: {self.config.easytier.network_name}\n"
            f"• 网络密钥: {self.config.easytier.network_secret}\n"
            f"• 公共节点: {self.config.easytier.peers[0]}\n"
            f"• 外网网址: {et_url.split('/?')[0] if et_url else '未启用'}"
        )
        tk.Label(info_box, text=et_txt, bg=CARD, fg="#cbd5e1", font=(MONO_FAMILY, 9), justify="left", anchor="w", padx=12, pady=10).pack(fill="x")
        self._make_btn(
            dlg,
            "📋 复制手机 EasyTier 参数",
            lambda: self._copy_to_clipboard(et_txt, "已复制手机 EasyTier 参数"),
            bg=ACCENT_DARK,
            hover=ACCENT,
            pady=7,
        ).pack(fill="x", padx=22, pady=(10, 0))

    def _open_node_settings(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.transient(self.root)
        dlg.title("EasyTier 中继/打洞节点设置")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        _apply_windows_dark_titlebar(dlg)

        tk.Label(dlg, text="EasyTier 公网打洞节点（多个节点用逗号分隔，支持填自建节点）", bg=BG, fg=TEXT, font=(FONT_FAMILY, 10, "bold")).pack(anchor="w", padx=20, pady=(18, 6))
        var_peers = tk.StringVar(value=", ".join(self.config.easytier.peers))
        tk.Entry(dlg, textvariable=var_peers, bg=INPUT_BG, fg=TEXT, insertbackground=ACCENT, relief="flat", highlightbackground=BORDER, highlightthickness=1, font=(MONO_FAMILY, 10)).pack(fill="x", padx=20, ipady=7)

        dual_stack = tk.BooleanVar(value=self.config.easytier.dual_stack)
        tk.Checkbutton(
            dlg, text="扩展直连（IPv4 / IPv6）", variable=dual_stack, bg=BG, fg=TEXT,
            selectcolor=INPUT_BG, activebackground=BG, activeforeground=TEXT, font=(FONT_FAMILY, 10),
        ).pack(anchor="w", padx=16, pady=(12, 4))
        tk.Label(
            dlg, text="开启后，内置 EasyTier 可在多个网卡上尝试私有组网直连。\n"
            "检测到代理 TUN 时沿用原网卡。直连失败仍可使用中继。\n"
            "若中继延迟一直偏高，两端可改用同一台就近、可信的高速中继。\n"
            "更改设置会重启本机组网服务，控制端下次连接时生效。",
            bg=BG, fg=MUTED, font=(FONT_FAMILY, 9), justify="left",
        ).pack(anchor="w", padx=20, pady=(0, 14))

        def _save() -> None:
            peers = [p.strip() for p in var_peers.get().replace("\n", ",").split(",") if p.strip()]
            if not peers:
                messagebox.showwarning("节点为空", "请填写一个节点，或恢复默认节点。", parent=dlg)
                return
            peers = replace(self.config.easytier, peers=peers).sanitize().peers
            if peers != self.config.easytier.peers or dual_stack.get() != self.config.easytier.dual_stack:
                self._log_from_thread("正在后台保存并应用节点设置…")
                self.host.save_settings(reload_network=True, peers=peers, dual_stack=dual_stack.get())
            dlg.destroy()

        def _reset_default() -> None:
            var_peers.set(", ".join(DEFAULT_EASYTIER_PEERS))

        brow = tk.Frame(dlg, bg=BG)
        brow.pack(fill="x", padx=20, pady=(0, 18))
        self._make_btn(brow, "🔄 恢复默认节点", _reset_default, font_size=9, pady=8).pack(side="left", padx=(0, 8))
        self._make_btn(brow, "保存并生效", _save, bg=PRIMARY, hover=PRIMARY_HOVER, bold=True, pady=8).pack(side="right", fill="x", expand=True)

    def _show_window(self) -> None:
        if self._exiting:
            return
        self.root.deiconify()
        self.root.lift()
        if self._approval_window is not None:
            self._approval_window.lift()

    def _tray_unavailable(self) -> None:
        if not self._exiting:
            self.lbl_tray.configure(text="托盘不可用，点 × 最小化")
            self._show_window()

    def _on_close(self) -> None:
        if self._exiting:
            return
        if self._approval_window is not None:
            self._approval_window.lift()
            return
        self.show_pin = False
        self._render_pin()
        if self.tray.available:
            self.root.withdraw()
        else:
            # Always leave a way back when Explorer cannot display the icon.
            self.root.iconify()

    def _quit(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        self.tray.stop()
        self.root.protocol("WM_DELETE_WINDOW", lambda: None)
        self.root.withdraw()
        client = self.client_tunnel
        self.client_tunnel = None
        client_stop = None
        if client is not None:
            client_stop = threading.Thread(target=client.stop, daemon=True)
            client_stop.start()
        stop = self.host.stop()
        deadline = time.monotonic() + 6.0

        def finish():
            waiting = not stop.done() or (client_stop is not None and client_stop.is_alive())
            if waiting and time.monotonic() < deadline:
                self.root.after(50, finish)
                return
            self.host.loop.call_soon_threadsafe(self.host.loop.stop)
            self.root.destroy()

        self.root.after(50, finish)

    def run(self) -> None:
        self.root.mainloop()


def _run_self_test() -> int:
    """Verify all bundled resources, binaries, and imports inside the frozen single-file EXE."""
    import subprocess
    import sys
    import traceback

    from easytier_mgr import find_easytier_binaries
    from paths import DATA_DIR, RESOURCE_DIR, get_ffmpeg_exe, get_hdr_helper, is_frozen

    try:
        checks = []
        checks.append(f"frozen={is_frozen()}")
        checks.append(f"resource_dir={RESOURCE_DIR}")
        checks.append(f"data_dir={DATA_DIR}")

        index_html = RESOURCE_DIR / "web" / "index.html"
        assert index_html.is_file(), f"Missing web/index.html at {index_html}"
        assert (index_html.parent / "auth.js").is_file(), "Missing web/auth.js"

        ico = RESOURCE_DIR / "web" / "icon.ico"
        assert ico.is_file(), f"Missing web/icon.ico at {ico}"

        ffmpeg = get_ffmpeg_exe()
        r_ff = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert r_ff.returncode == 0, f"ffmpeg failed: {r_ff.stderr}"
        checks.append(f"ffmpeg_ok={ffmpeg}")

        if is_frozen() or get_hdr_helper().is_file():
            hdr = subprocess.run(
                [str(get_hdr_helper()), "--self-test"], capture_output=True, text=True, timeout=40,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert hdr.returncode == 0, f"HDR shader failed: {hdr.stderr}"
            checks.append("hdr_sdr_ok=True")

        core, cli = find_easytier_binaries()
        assert core and core.is_file(), "Missing bundled easytier-core.exe"
        assert cli and cli.is_file(), "Missing bundled easytier-cli.exe"
        r_et = subprocess.run([str(core), "--version"], capture_output=True, text=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert r_et.returncode == 0, f"easytier-core failed: {r_et.stderr}"
        checks.append(f"easytier_ok={r_et.stdout.strip()}")

        # Verify cryptography, websockets, and TLS cert generation inside frozen EXE
        from tls_cert import ensure_tls_cert, get_cert_spki_pin
        cpath, _kpath = ensure_tls_cert(ips=["10.126.126.1"], certs_dir=DATA_DIR / "test_certs")
        pin = get_cert_spki_pin(cpath)
        assert len(pin) > 20
        checks.append(f"tls_spki_ok={pin[:12]}...")

        # Verify PyAV + SDL2 native viewer libraries inside frozen EXE
        import av
        _sdl_dir = RESOURCE_DIR / "bin" / "sdl2"
        if _sdl_dir.is_dir():
            os.environ["PYSDL2_DLL_PATH"] = str(_sdl_dir)
        import sdl2
        import native_viewer
        assert native_viewer.NativeRemoteViewer is not None
        _vdec = av.CodecContext.create("h264", "r")
        assert _vdec is not None and sdl2.__version__
        checks.append(f"native_av_sdl2_ok=av-{av.__version__}+sdl2-{sdl2.__version__}")

        if os.name == "nt":
            import tempfile
            from pathlib import Path
            from access_keys import load_controller_key, sign_challenge, verify_signature
            from client_tunnel import _launch_viewer

            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "controller.key"
                identity = load_controller_key(path)
                assert identity is not None, "DPAPI storage failed"
                nonce = secrets.token_hex(32)
                proof = sign_challenge(identity, "device", "12345678", nonce)
                assert verify_signature(public_key_hex(load_controller_key(path)), "device", "12345678", nonce, proof)
            if is_frozen():
                child = _launch_viewer([sys.executable, "--check-auth-pipe"], "test", True, "12345678")
                assert child.wait(timeout=20) == 0, "Viewer could not read inherited pipe"
            checks.append("auth_signing_ok=True")

        # Verify Tkinter & Pillow ImageTk instantiate cleanly
        root = tk.Tk()
        root.withdraw()
        img = Image.new("RGB", (32, 32), (11, 16, 32))
        _photo = ImageTk.PhotoImage(img)
        root.destroy()
        checks.append("gui_tk_pil_ok=True")

        out_path = DATA_DIR / "self_test_ok.txt"
        out_path.write_text("\n".join(checks) + "\n", encoding="utf-8")
        if sys.stdout is not None:
            sys.stdout.write("\n".join(checks) + "\n")
        return 0
    except Exception:
        err_txt = traceback.format_exc()
        (DATA_DIR / "self_test_err.txt").write_text(err_txt, encoding="utf-8")
        return 2


def main() -> None:
    import sys

    if sys.argv[1:3] == ["--check-auth-pipe", "--auth-pipe"] and len(sys.argv) == 4:
        from native_viewer import _read_viewer_auth
        result = _read_viewer_auth(int(sys.argv[3]))
        raise SystemExit(0 if result == ("test", True, "12345678") else 1)

    if "--viewer" in sys.argv:
        idx = sys.argv.index("--viewer")
        viewer_args = sys.argv[idx + 1 :]
        import native_viewer
        raise SystemExit(native_viewer.main(viewer_args))

    if "--self-test" in sys.argv:
        raise SystemExit(_run_self_test())

    from paths import DATA_DIR

    log_file = DATA_DIR / "pureview.log"
    handlers: list[logging.Handler] = [logging.FileHandler(log_file, encoding="utf-8")]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    app = PureViewGUI()
    app.run()


if __name__ == "__main__":
    main()
