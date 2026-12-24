"""PureView Remote — Modern Dark Desktop GUI (All-in-One Host + Client + Token Authorization)."""

from __future__ import annotations

import sys

# The single-file EXE also hosts the isolated F8 dialog. Start it before
# importing the launcher, networking, capture and media stacks.
if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--viewer-files":
    from file_window import run_panel
    raise SystemExit(run_panel(int(sys.argv[2])))

if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--viewer-settings":
    from viewer_settings import run_panel
    raise SystemExit(run_panel(int(sys.argv[2])))

if __name__ == "__main__" and sys.argv[1:2] == ["--viewer"]:
    from native_viewer import main as run_viewer
    raise SystemExit(run_viewer(sys.argv[2:]))

import asyncio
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

import device_history
from appearance import read_theme, apply_theme, write_theme, color as themed
from access_keys import fingerprint, password_key, password_pin, public_key_hex, valid_public_key
from client_tunnel import EasyTierClientTunnel
from config import CONFIG_PATH, DEFAULT_EASYTIER_PEERS, SHANGHAI_RELAY, AppConfig
from link_route import has_multiple_relays
from node_diagnostics import NodeDiagnostics
from desktop_widgets import (Action, Surface, Switch, icon, device_icon, scale, HERO, BG, CARD, SOFT as CARD_ALT,
                             LINE as BORDER, FIELD as INPUT_BG, INK as TEXT, SECONDARY as MUTED, BLUE as ACCENT, PRIMARY)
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
from preconnect import Preconnect
from server import PureViewServer, SessionGate
from tray_icon import TrayIcon
from version_info import PRODUCT_NAME, VERSION
from windows_update import WindowsUpdates

log = logging.getLogger("pureview.gui")

PRIMARY_HOVER = "#224ccc"
SUCCESS = "#59dcb1"
WARN = "#eab963"
DANGER = "#cf4357"

FONT_FAMILY = "Microsoft YaHei UI"
MONO_FAMILY = "Consolas"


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
        update_gate=None,
    ) -> None:
        self.update_gate = update_gate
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
                      dual_stack: bool | None = None, shanghai: bool | None = None) -> None:
        asyncio.run_coroutine_threadsafe(self._save_settings_async(reload_network, peers, dual_stack, shanghai), self.loop)

    def update_history(self, did: str, method: str, secret: str, *, remove=False):
        async def persist():
            async with self._settings_lock:
                if remove:
                    return await asyncio.to_thread(self.config.delete_device, did, path=CONFIG_PATH)
                return await asyncio.to_thread(self.config.save_device, did, secret, method=method, path=CONFIG_PATH)
        return asyncio.run_coroutine_threadsafe(persist(), self.loop)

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
                update_gate=self.update_gate,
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
        # Invalidate grants immediately, even if Tk has not yet processed
        # the service state change or the server takes time to stop.
        grants = getattr(self.config, "account_grants", None)
        if grants is not None:
            grants.reset()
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
                                   dual_stack: bool | None = None, shanghai: bool | None = None) -> None:
        async with self._settings_lock:
            try:
                server = self.server
                if peers is not None and server is not None and self.running:
                    await server._apply_easytier_settings({"peers": peers}, local_dual_stack=dual_stack,
                                                          local_shanghai=shanghai)
                else:
                    previous = self.config.easytier
                    if peers is not None:
                        self.config.easytier = replace(
                            previous, peers=peers, dual_stack=previous.dual_stack if dual_stack is None else dual_stack,
                            shanghai_relay=previous.shanghai_relay if shanghai is None else shanghai,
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


class _DeviceRow(Surface):
    """A stable sidebar row. Presence and selection never recreate its buttons."""

    def __init__(self, app, did, title, detail, select, connect, remove=None, credential="", *, account=False):
        super().__init__(app._recent_box, fill=INPUT_BG, radius=13, edge=None)
        p = app._px
        self.configure(height=p(76))
        self.pack(fill="x", pady=(0, p(8)))
        self.pack_propagate(False)
        self.did, self.selected = did, False
        if remove:
            app._action(self, "", remove, symbol="trash", fill=INPUT_BG,
                        fg=MUTED, pixels=29, padx=4).pack(side="right", padx=(0, p(5)))
        self.connect = app._action(self, "连接" if account else "", connect, symbol="" if account else "arrow",
                                   fill="#283b70", fg=ACCENT, pixels=32, padx=7, bold=account, radius=11)
        self.connect.pack(side="right", padx=(p(2), p(3 if remove else 10)))
        pc = device_icon(self, did, size=38)
        pc.pack(side="left", padx=(p(10), p(10)))
        labels = tk.Frame(self, bg=INPUT_BG)
        labels.pack(side="left", expand=True, fill="x")
        name = app._caption(labels, title, size=10, bold=True, fg=TEXT, anchor="w", width=1)
        name.pack(fill="x")
        def fit_name(event):
            text = title
            while len(text) > 1 and name.tk.call("font", "measure", name["font"], text) > event.width:
                text = text[:-2] + "…"
            if text != name["text"]:
                name.configure(text=text)
        name.bind("<Configure>", fit_name)
        secondary = tk.Frame(labels, bg=INPUT_BG)
        secondary.pack(fill="x", pady=(p(1 if credential else 4), 0))
        self.status = app._caption(secondary, "", size=8)
        self.status.pack(side="left", padx=(0, p(6)))
        note = app._caption(secondary, detail, size=8, anchor="w", width=1)
        note.pack(side="left", expand=True, fill="x")
        parts = [self, pc, labels, name, secondary, self.status, note]
        if credential:
            hint = app._caption(labels, credential, size=8)
            hint.pack(anchor="w")
            parts.append(hint)
        for part in parts:
            part.configure(cursor="hand2")
            part.bind("<Button-1>", lambda event: select())
            part.bind("<Double-Button-1>", lambda event: connect())

    def set_status(self, status):
        text, fg = {"online": ("● 在线", SUCCESS), "offline": ("● 离线", MUTED),
                    "warming": ("◌ 预连接中", ACCENT), "ready": ("● 已就绪", SUCCESS)}.get(status, ("○ 未知", MUTED))
        if text != self.status["text"]:
            self.status.configure(text=text, fg=themed(self, fg))

    def set_selected(self, selected):
        if self.selected == selected:
            return
        self.selected = selected
        self._edge = ACCENT if selected else None
        self._draw()
        self.connect.style(fill=PRIMARY if selected else "#283b70", fg="white" if selected else ACCENT,
                           hover=PRIMARY_HOVER if selected else "#2a3856")


class PureViewGUI:
    _preconnect = None
    _files_only = False

    def __init__(self) -> None:
        enable_dpi_awareness()
        self.config = AppConfig.load(CONFIG_PATH)
        self.show_pin = False
        self._exiting = False
        self._changing_access = False
        self._approval_window = None
        self.client_tunnel: EasyTierClientTunnel | None = None

        self.root = tk.Tk()
        self.root.title(f"{PRODUCT_NAME} v{VERSION}")
        self.root.configure(bg=BG)
        # Leave space for status and access controls on scaled displays.
        scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
        width = min(int(1090 * scale), self.root.winfo_screenwidth() - 40)
        height = min(int(710 * scale), self.root.winfo_screenheight() - 84)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(int(880 * scale), width), min(590, height))

        ico_path = RESOURCE_DIR / "web" / "icon.ico"
        if ico_path.is_file():
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass

        self._build_ui()
        self._preconnect = Preconnect(self)
        self._devices().start()

        self.host = _HostEngine(
            config=self.config,
            approval_cb=self._handle_approval_async,
            update_gate=self.update_gate,
            on_event=self._log_from_thread,
            on_state_change=self._host_state_from_thread,
        )

        self.tray = TrayIcon(
            self.root, ico_path, on_show=self._show_window, on_toggle=self._toggle_host,
            on_exit=self._quit, is_running=lambda: self.host.running,
            is_unattended=lambda: self.config.password_active or self.config.unattended_active
            or bool(self.config.trusted_devices) or bool(self._devices().monitor.epoch),
            on_unavailable=self._tray_unavailable,
        )
        self.tray.start()

        # Auto-start host & detect hardware asynchronously
        threading.Thread(target=self._probe_hardware_bg, daemon=True).start()
        self.host.start()
        # The default host already prepares the bundled mesh. A paused or
        # client-only launch can warm the same local cache off the UI thread.
        self.root.after(1000, self._prepare_controller)
        self.root.after(4500, self._poll_host_easytier_status)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _prepare_controller(self) -> None:
        if self._exiting or self.client_tunnel is not None or not self.config.easytier.dual_stack:
            return
        from easytier_mgr import prepare_mesh_runtime
        threading.Thread(target=prepare_mesh_runtime, name="Prepare-Mesh", daemon=True).start()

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
        self._updates.tick()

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
        if bg in (PRIMARY, DANGER):
            fg = "white"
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
        btn.bind("<Enter>", lambda _e: btn.configure(bg=themed(btn,btn._hover_bg)))  # type: ignore[attr-defined]
        btn.bind("<Leave>", lambda _e: btn.configure(bg=themed(btn,btn._base_bg)))  # type: ignore[attr-defined]
        return btn

    def _action(self, parent, text, command, **kw) -> Action:
        return Action(parent, text, command, family=FONT_FAMILY, **kw)

    def _caption(self, parent, text, *, size=9, bold=False, fg=MUTED, **kw) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            fg=fg,
            bg=parent["bg"],
            bd=0,
            padx=0,
            pady=0,
            font=(FONT_FAMILY, size, "bold" if bold else "normal"),
            **kw,
        )

    def _section(self, parent, symbol, title):
        row = tk.Frame(parent, bg=parent["bg"])
        row.pack(fill="x")
        icon(row, symbol, size=21).pack(side="left", padx=(0, self._px(9)))
        self._caption(row, title, size=13, bold=True, fg=TEXT).pack(side="left")
        return row

    def _switch_theme(self) -> None:
        self._theme = "light" if self._theme == "dark" else "dark"
        self._paint_theme()

        # Serialize writes even when the user toggles rapidly. Keep disk I/O off Tk.
        async def save():
            async with self.host._settings_lock:
                await asyncio.to_thread(write_theme, mode)

        mode = self._theme
        future = asyncio.run_coroutine_threadsafe(save(), self.host.loop)
        self._history_jobs.add(future)

        def finish():
            if not self._exiting:
                if not future.done():
                    self.root.after(60, finish)
                    return
                self._history_jobs.discard(future)
                if future.exception():
                    self._log_from_thread("主题已切换，但无法保存到本机")

        self.root.after(60, finish)

    def _paint_theme(self):
        apply_theme(self.root, self._theme)
        dark = self._theme == "dark"
        self.btn_theme.style(text="浅色模式" if dark else "暗黑模式", symbol="sun" if dark else "moon")

    def _devices(self):
        if getattr(self, "_device_center", None) is None:
            from device_center import DeviceCenter
            self._device_center = DeviceCenter(self)
        return self._device_center

    def _build_ui(self) -> None:
        self._theme = read_theme()
        factor = scale(self.root)
        self._px = p = lambda n: int(round(n * factor))
        self._pending_history = None
        self._saved_selection = None
        self._history_jobs = set()
        self._diagnostics = None
        self._recent_page = 0
        main = tk.Frame(self.root, bg=BG)
        main.pack(fill="both", expand=True, padx=p(18), pady=(p(16), 0))
        self.sidebar = Surface(main)
        self.sidebar.configure(width=p(282))

        def fit_sidebar(event):
            width = p(282 if event.width >= p(948) else 250)
            if self.sidebar.winfo_reqwidth() != width:
                self.sidebar.configure(width=width)

        main.bind("<Configure>", fit_sidebar)
        self.sidebar.pack_propagate(False)
        self.sidebar.pack(side="left", fill="y", padx=(0, p(16)))
        workspace = tk.Frame(main, bg=BG)
        workspace.pack(side="right", fill="both", expand=True)
        header = tk.Frame(workspace, bg=BG)
        header.pack(fill="x", padx=p(3), pady=(p(2), p(15)))
        try:
            with Image.open(RESOURCE_DIR / "web" / "icon.ico") as logo:
                self._brand = ImageTk.PhotoImage(
                    logo.convert("RGBA").resize((p(38), p(38)), Image.Resampling.LANCZOS), master=self.root
                )
            tk.Label(header, image=self._brand, bg=BG, bd=0).pack(side="left", padx=(0, p(9)))
        except OSError:
            icon(header, "screen", size=32).pack(side="left", padx=(0, p(9)))
        self._caption(header, "PureView", size=16, bold=True, fg=TEXT).pack(side="left")
        subtitle = self._caption(header, " Remote", size=16, fg=ACCENT)
        subtitle.pack(side="left")
        version = self._action(header, f"v{VERSION}  ·  检查更新", lambda: self._updates.show(), fg=ACCENT,
                               pixels=24, size=8, padx=8, fill="#283b70", radius=12)
        version.pack(side="left", padx=p(10), pady=(p(5), 0))
        self._action(header, "节点设置", self._open_node_settings, symbol="tune", pixels=36, fill=CARD, radius=11).pack(side="right")
        self.btn_theme = self._action(header, "浅色模式", self._switch_theme, symbol="sun", pixels=36, fill=CARD, radius=11)
        self.btn_theme.pack(side="right", padx=p(9))
        self.lbl_hw = self._caption(header, "正在读取显示设备…", anchor="e", width=1)
        self.lbl_hw.pack(side="right", fill="x", expand=True, padx=p(10))
        self._hardware = ()
        self.lbl_hw.bind("<Configure>", lambda event: self._fit_hardware())

        def fit_header(event):
            if event.width < p(655):
                subtitle.pack_forget()
            elif not subtitle.winfo_manager():
                subtitle.pack(side="left", before=version)

        header.bind("<Configure>", fit_header)

        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=p(28), pady=p(9))
        self._action(footer, "关于与帮助", lambda: self._devices().about(), fill=BG, fg=MUTED,
                     pixels=28, padx=6).pack(side="right")
        self.update_gate = SessionGate()
        self._updates = WindowsUpdates(self, footer)
        self.lbl_log = self._caption(footer, "就绪", anchor="w", width=1)
        self.lbl_log.pack(side="left", fill="x", expand=True)

        # Keep controls reachable on work areas smaller than the scaled content.
        view = tk.Canvas(workspace, bg=BG, bd=0, highlightthickness=0, width=1, height=1)
        view.pack(fill="both", expand=True)
        bar = tk.Scrollbar(
            workspace, orient="vertical", command=view.yview, width=p(10), bd=0, highlightthickness=0
        )
        view.configure(yscrollcommand=bar.set)
        body = tk.Frame(view, bg=BG)
        content = view.create_window(0, 0, window=body, anchor="nw")
        body.columnconfigure(0, weight=1)
        self._client_panel, self._host_panel = Surface(body), Surface(body)
        self._client_panel.grid(row=0, column=0, sticky="nsew", pady=(0, p(14)))
        self._host_panel.grid(row=1, column=0, sticky="nsew")
        self._build_host_card(self._host_panel)
        self._build_client_card(self._client_panel)
        self._build_sidebar(self.sidebar)

        def resized(event):
            if event.widget is view:
                view.itemconfigure(content, width=event.width)
            view.configure(scrollregion=(0, 0, body.winfo_width(), body.winfo_height()))
            if body.winfo_height() > view.winfo_height():
                if not bar.winfo_manager():
                    bar.pack(side="right", before=view, fill="y", padx=(p(3), 0))
            else:
                bar.pack_forget()
                view.yview_moveto(0)

        view.bind("<Configure>", resized)
        body.bind("<Configure>", resized)
        self.root.bind("<MouseWheel>", lambda ev: view.yview_scroll(-1 if ev.delta > 0 else 1, "units"))
        self.root.bind("<Next>", lambda ev: view.yview_scroll(1, "pages"))
        self.root.bind("<Prior>", lambda ev: view.yview_scroll(-1, "pages"))

        def theme_dialog(event):
            if isinstance(event.widget, tk.Toplevel) and event.widget.master is self.root:
                apply_theme(event.widget, self._theme)

        self.root.bind_class("Toplevel", "<Map>", theme_dialog, add="+")
        self.root.bind("<Destroy>", self._dispose_images, add="+")
        self._paint_theme()

    def _dispose_images(self, event):
        if event.widget is self.root:
            self._brand = None

    def _columns(self, parent):
        """Two equal columns on common sizes, stacked on narrow high-DPI displays."""
        p = self._px
        area = tk.Frame(parent, bg=CARD)
        area.pack(fill="x", pady=(p(15), 0))
        left, right = tk.Frame(area, bg=CARD), tk.Frame(area, bg=CARD)
        left.grid(row=0, column=0, sticky="new")
        area.columnconfigure(0, weight=1, uniform="card")
        stacked = None

        def arrange(event=None):
            nonlocal stacked
            narrow = event is not None and event.width < p(514)
            if narrow == stacked:
                return
            stacked = narrow
            area.columnconfigure(1, weight=0 if narrow else 1, uniform="" if narrow else "card")
            left.grid_configure(padx=(0, 0 if narrow else p(10)))
            right.grid(row=int(narrow), column=int(not narrow), sticky="nsew",
                       padx=(0 if narrow else p(10), 0), pady=(p(14) if narrow else 0, 0))

        arrange()
        area.bind("<Configure>", arrange)
        return left, right

    def _build_host_card(self, parent) -> None:
        p = self._px
        pad = tk.Frame(parent, bg=CARD)
        pad.pack(fill="both", expand=True, padx=p(20), pady=p(19))
        top = self._section(pad, "screen", "本机设备")
        self.btn_host_toggle = self._action(top, "暂停服务", self._toggle_host, pixels=30, fg="#cedaf1", radius=10)
        self.btn_host_toggle.pack(side="right")
        self.btn_files = self._action(top, "文件收发", self._file_folders, pixels=30, radius=10)
        self.btn_files.pack(side="right", padx=(0, p(8)))
        self.lbl_host_status = self._caption(top, "●  正在启动…", fg=WARN, anchor="w", width=1)
        self.lbl_host_status.pack(side="left", fill="x", expand=True, padx=p(16))
        identity, settings = self._columns(pad)
        hero = Surface(identity, fill=HERO, radius=15, edge=None, hero=True)
        hero.pack(fill="x")
        text = tk.Frame(hero, bg=HERO)
        text.pack(side="left", padx=p(17), pady=p(16))
        self._caption(text, "本机设备码", fg="#d8e7ff").pack(anchor="w")
        self.lbl_device_id = tk.Label(
            text,
            text=format_device_id(self.config.device_id),
            bg=HERO,
            fg="white",
            font=(MONO_FAMILY, 22, "bold"),
            padx=0,
            pady=0,
            bd=0,
        )
        self.lbl_device_id.pack(anchor="w", pady=(p(2), p(9)))
        tools = tk.Frame(text, bg=HERO)
        tools.pack(anchor="w")
        self._action(
            tools,
            "复制",
            self._copy_device_id,
            symbol="copy",
            fill="#3558ad",
            fg="white",
            hover="#4462a2",
            pixels=29,
            padx=9,
        ).pack(side="left")
        self._action(
            tools,
            "扫码",
            self._open_qr_dialog,
            symbol="qr",
            fill=HERO,
            hover="#3558ad",
            fg="#cee1ff",
            pixels=29,
            padx=7,
        ).pack(side="left", padx=(p(4), 0))

        line = tk.Frame(identity, bg=CARD)
        line.pack(fill="x", pady=(p(14), p(4)))
        self._caption(line, "本机授权码", fg=TEXT, bold=True, size=10).pack(side="left")
        self.btn_copy_token = self._action(
            line, "复制完整令牌", self._copy_full_token, fill=CARD, fg=ACCENT, symbol="copy", pixels=27, padx=4
        )
        self.btn_copy_token.pack(side="right")
        pin_row = tk.Frame(identity, bg=CARD)
        pin_row.pack(fill="x")
        pin_row.columnconfigure(0, weight=1)
        self._pin_tools = tk.Frame(pin_row, bg=CARD)
        self._pin_tools.grid(row=0, column=1, sticky="e")
        for key, title, callback in (
            ("custom", "自定义", self._set_custom_pin),
            ("refresh", "刷新", self._refresh_pin),
            ("eye", "显示", self._toggle_pin_visibility),
        ):
            btn = self._action(self._pin_tools, title, callback, fg="#c9d6ea", pixels=28, padx=6, size=8)
            setattr(self, "btn_" + key, btn)
            btn.pack(side="right", padx=(p(5), 0))
        self.lbl_pin = tk.Label(pin_row, bg=CARD, fg=TEXT, bd=0, anchor="w", width=1, height=1)
        self.lbl_pin.grid(row=0, column=0, sticky="ew")
        self._render_pin()
        security = tk.Frame(settings, bg=CARD)
        security.pack(fill="x")
        icon(security, "shield", size=17).pack(side="left", padx=(0, p(6)))
        self._caption(security, "访问权限", fg=TEXT, bold=True, size=10).pack(side="left")
        self.var_unattended = tk.BooleanVar(value=False)
        self.chk_unattended = Switch(
            security,
            variable=self.var_unattended,
            command=self._on_unattended_toggle,
            bg=CARD,
            fg="#c5d4eb",
            selectcolor=INPUT_BG,
            activebackground=CARD,
            activeforeground=TEXT,
            font=(FONT_FAMILY, 9),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.chk_unattended.pack(side="right")
        access = tk.Frame(settings, bg=CARD)
        access.pack(fill="x", pady=(p(10), p(14)))
        access.columnconfigure((0, 1), weight=1, uniform="access")
        self.btn_password = self._action(access, "设置连接密码", self._set_password, pixels=37, symbol="lock", padx=5)
        self.btn_password.grid(row=0, column=0, padx=(0, p(4)), sticky="ew")
        self.btn_trust = self._action(access, "长期授权", self._show_trust_list, pixels=37, symbol="shield", padx=5)
        self.btn_trust.grid(row=0, column=1, padx=(p(4), 0), sticky="ew")
        self._sync_access()
        tk.Frame(settings, bg=BORDER, height=1).pack(fill="x")
        quality = tk.Frame(settings, bg=CARD)
        quality.pack(fill="x", pady=(p(12), p(10)))
        icon(quality, "speed", size=17).pack(side="left", padx=(0, p(6)))
        self._caption(quality, "默认画质", fg=TEXT, bold=True, size=10).pack(side="left")
        self.lbl_preset = self._caption(quality, "")
        self.lbl_preset.pack(side="right")
        qrow = tk.Frame(settings, bg=CARD)
        qrow.pack(fill="x")
        qrow.columnconfigure((0, 1, 2), weight=1, uniform="presets")
        self._presets = {}
        for i, (name, title) in enumerate(
            (("game", "流畅游戏\n18 Mbps"), ("ultra", "原画超清\n35 Mbps"), ("wan", "节省流量\n8 Mbps"))
        ):
            btn = self._action(
                qrow, title, lambda key=name: self.host.apply_video_preset(key),
                pixels=80, radius=11, symbol=name, stacked=True, padx=3, fg="#cedaf1"
            )
            self._presets[name] = btn
            btn.grid(row=0, column=i, padx=(p(4) if i else 0, p(4) if i < 2 else 0), sticky="ew")
        self._sync_quality()

    def _sync_quality(self) -> None:
        vc = self.config.video
        self.lbl_preset.configure(text=f"{vc.codec.upper()}  ·  {vc.fps} FPS  ·  {vc.bitrate_mbps} Mbps")
        selected = {("h264", 18): "game", ("hevc", 35): "ultra", ("hevc", 8): "wan"}.get(
            (vc.codec, vc.bitrate_mbps)
        )
        for name, btn in self._presets.items():
            btn.style(
                fill="#283b70" if name == selected else CARD_ALT, fg=ACCENT if name == selected else "#cedaf1"
            )

    def _entry(self, parent, var, *, secret=False, symbol=None):
        p = self._px
        wrap = Surface(parent, fill=INPUT_BG, radius=11)
        wrap.pack(fill="x")
        if symbol:
            badge = icon(wrap, symbol, color=MUTED, size=18)
            badge.pack(side="left", padx=(p(14), 0))
        edit = tk.Entry(
            wrap,
            textvariable=var,
            show="•" if secret else "",
            bg=INPUT_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            selectbackground=PRIMARY,
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=(MONO_FAMILY, 14),
            width=1,
            exportselection=False,
        )
        edit.pack(side="left", expand=True, fill="x", padx=p(11), pady=p(11))
        if symbol:
            badge.bind("<Button-1>", lambda _: edit.focus_set())

        def focus(on):
            wrap._edge = ACCENT if on else BORDER
            wrap._draw()

        edit.bind("<FocusIn>", lambda _: focus(True))
        edit.bind("<FocusOut>", lambda _: focus(False))
        wrap.bind("<Button-1>", lambda _: edit.focus_set())
        return edit

    def _build_client_card(self, parent) -> None:
        p = self._px
        pad = tk.Frame(parent, bg=CARD)
        pad.pack(fill="both", expand=True, padx=p(20), pady=(p(16), p(12)))
        title = tk.Frame(pad, bg=CARD)
        title.pack(fill="x")
        icon(title, "link", size=21).pack(side="left", padx=(0, p(9)))
        self._client_title = self._caption(title, "手动连接", size=13, bold=True, fg=TEXT)
        self._client_title.pack(side="left")

        target, launch = self._columns(pad)
        row = tk.Frame(target, bg=CARD, height=p(26))
        row.pack(fill="x", pady=(0, p(6)))
        self._caption(row, "对方设备码", size=10, bold=True, fg=TEXT).pack(side="left")
        self._paste_button = self._action(
            row, "粘贴令牌", self._paste_token, fill=CARD, fg=ACCENT, symbol="paste", pixels=26, padx=4
        )
        self._paste_button.pack(side="right")
        self.var_target_id = tk.StringVar()
        self.entry_target_id = self._entry(target, self.var_target_id, symbol="screen")
        self.entry_target_id.bind("<KeyRelease>", self._on_target_input_change)
        self.var_target_id.trace_add("write", self._target_changed)

        credentials = tk.Frame(target, bg=CARD)
        credentials.pack(fill="x", pady=(p(11), 0))
        credentials.columnconfigure(0, weight=1)
        # Keep the selector visible when account progress replaces the entry.
        self._method_bar = methods = Surface(credentials, fill=INPUT_BG, radius=9, edge=None)
        methods.grid(row=0, column=0, sticky="w")
        methods.columnconfigure((0, 1), weight=1, uniform="method")
        self.var_method = tk.StringVar(value=self.config.launcher.method)
        self._methods = {}
        for i, (key, label) in enumerate((("password", "连接密码"), ("code", "授权码"))):
            btn = self._action(methods, label, lambda mode=key: self._select_method(mode), pixels=28, padx=10, bold=True)
            btn.grid(row=0, column=i, padx=p(3), pady=p(3), sticky="ew")
            self._methods[key] = btn
        self._manual_fields = tk.Frame(credentials, bg=CARD)
        self._manual_fields.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(p(6), 0))
        self.var_target_pin = tk.StringVar()
        self.entry_target_pin = self._entry(self._manual_fields, self.var_target_pin, secret=True, symbol="lock")
        self.entry_target_pin.bind("<Return>", lambda _e: self._on_connect_click())
        self.var_remember = tk.BooleanVar(value=False)
        self.chk_remember = Switch(
            credentials,
            variable=self.var_remember,
            bg=CARD,
            fg=MUTED,
            selectcolor=INPUT_BG,
            activebackground=CARD,
            activeforeground=TEXT,
            font=(FONT_FAMILY, 9),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        credentials.bind("<Configure>", self._fit_remember)
        self._progress_field = tk.Frame(credentials, bg=CARD)
        self._caption(self._progress_field, "连接状态", size=10, bold=True, fg=TEXT).pack(anchor="w", pady=(p(3), 0))
        self._change_login_method()

        sizing = tk.Frame(launch, bg=CARD, height=p(26))
        sizing.pack(fill="x", pady=(0, p(6)))
        sizing.pack_propagate(False)
        self._caption(sizing, "远控分辨率", size=10, bold=True, fg=TEXT).pack(side="left")
        self._caption(sizing, "仅缩放画面，不改变桌面布局", size=8).pack(side="right")
        choices = Surface(launch, fill=INPUT_BG, radius=9, edge=None)
        choices.pack(fill="both", expand=True)
        choices.columnconfigure((0, 1, 2), weight=1, uniform="size")
        choices.rowconfigure(0, weight=1)
        self._resolution_buttons = {}
        sizes = (("last", "上次设置"), ("remote", "被控端原画"), ("controller", "适配控制端"))
        for i, (key, label) in enumerate(sizes):
            option = self._action(choices, label, lambda mode=key: self._select_resolution(mode), pixels=38, padx=4, radius=9)
            option.grid(row=0, column=i, padx=p(3), pady=p(3), sticky="nsew")
            self._resolution_buttons[key] = option
        self._select_resolution(self.config.launcher.resolution, notify=False)

        actions = tk.Frame(launch, bg=CARD)
        actions.pack(fill="both", expand=True, pady=(p(11), 0))
        actions.columnconfigure((0, 1), weight=1, uniform="action")
        actions.rowconfigure(0, weight=1)
        self.btn_connect = self._action(
            actions, "连接电脑", self._on_connect_click, fill=PRIMARY, hover=PRIMARY_HOVER, fg="white",
            size=11, bold=True, pixels=78, radius=12, symbol="screen", stacked=True,
        )
        self.btn_transfer = self._action(
            actions, "文件传输", lambda: self._on_connect_click(files_only=True), fill="#283b70", fg=ACCENT,
            size=11, bold=True, pixels=78, radius=12, symbol="link", stacked=True,
        )
        self.btn_connect.grid(row=0, column=0, sticky="nsew", padx=(0, p(6)))
        self.btn_transfer.grid(row=0, column=1, sticky="nsew", padx=(p(6), 0))

        # Use the same live status for manual validation, account progress and
        # a running tunnel. During a connection it replaces the secret field.
        self.lbl_client_status = self._caption(
            pad, "文件传输无需打开远程桌面", anchor="w", justify="left", width=1, wraplength=p(245)
        )
        self.lbl_client_status.pack(fill="x", pady=(p(7), 0))

        def fit_status(event):
            if event.width > 1 and event.width != self.lbl_client_status["wraplength"]:
                self.lbl_client_status.configure(wraplength=event.width)

        self.lbl_client_status.bind("<Configure>", fit_status)

    def _fit_remember(self, event=None):
        if not self._manual_fields.winfo_manager():
            return
        width = self.chk_remember.master.winfo_width()
        if width < self._method_bar.winfo_reqwidth() + self.chk_remember.winfo_reqwidth() + self._px(8):
            self.chk_remember.grid(row=2, column=0, columnspan=2, sticky="w", pady=(self._px(5), 0))
        else:
            self.chk_remember.grid(row=0, column=1, columnspan=1, sticky="e", pady=0)

    def _remember_launcher(self, **changes):
        prefs = replace(self.config.launcher, **changes)
        if prefs != self.config.launcher:
            self.config.launcher = prefs
            # The host serializes atomic config writes off Tk without restarting the network.
            self.host.save_settings()

    def _select_resolution(self, mode, *, notify=True):
        # A fresh click, even on the same option, is for the next launch.
        self._resolution_submitted = False
        self._resolution_override = mode != "last"
        self.resolution_mode = mode if self._resolution_override else "remote"
        self._remember_launcher(resolution=mode)
        for key, option in self._resolution_buttons.items():
            selected = key == mode
            option.style(fill="#2a3e65" if selected else INPUT_BG, fg=ACCENT if selected else MUTED)
        if notify and self.client_tunnel is not None:
            self.lbl_client_status.configure(
                text="所选分辨率下次连接生效，当前连接请在远程窗口按 F8 调整。",
                fg=themed(self.root, ACCENT),
            )

    def _connection_view(self, active, *, account=False):
        # Keep the cancellation button in its usual position. An in-progress
        # account request can still be cancelled by choosing either manual tab.
        transferring = active and self._files_only
        title = "文件传输" if transferring else "远程连接"
        self._client_title.configure(text=title if active else "手动连接")
        for button in self._resolution_buttons.values():
            button.style(enabled=not transferring)
        self.btn_connect.style(text="连接电脑", fill=CARD_ALT if transferring else PRIMARY,
                               hover=PRIMARY_HOVER, symbol="screen", enabled=not transferring)
        self.btn_transfer.style(text="文件传输", fill="#283b70" if not active else CARD_ALT,
                                hover="#2a3856", fg=ACCENT, symbol="link", enabled=not active or transferring)
        if active:
            self._updates.require_confirmation()
            button = self.btn_transfer if transferring else self.btn_connect
            button.style(text="取消连接", fill=DANGER, hover="#e05868", fg="white", symbol="stop")
        self.lbl_client_status.pack_forget()
        locked = active and self.client_tunnel is not None
        self._paste_button.style(enabled=not locked)
        self.entry_target_id.configure(state="disabled" if locked else "normal",
                                       disabledbackground=themed(self.root, INPUT_BG),
                                       disabledforeground=themed(self.root, TEXT))
        self.entry_target_pin.configure(state="disabled" if active else "normal")
        if locked:
            self.lbl_client_status.configure(text="正在建立连接…", fg=themed(self.root, ACCENT))
        if active:
            if self.root.focus_get() is self.entry_target_pin:
                self.root.focus_set()
            self._manual_fields.grid_remove()
            self.chk_remember.grid_remove()
            self._progress_field.grid(row=1, column=0, columnspan=2, sticky="ew")
            self.lbl_client_status.pack(in_=self._progress_field, fill="x", expand=True, pady=self._px(8))
        else:
            self._progress_field.grid_remove()
            self._manual_fields.grid()
            self._fit_remember()
            self.lbl_client_status.pack(fill="x", pady=(self._px(7), 0))
        for mode, button in self._methods.items():
            selected = not account and mode == self.var_method.get()
            button.style(fill="#2a3e65" if selected else INPUT_BG, fg=ACCENT if selected else MUTED,
                         enabled=not locked)

    def _build_sidebar(self, parent):
        from account_profile import build_profile
        p = self._px
        pad = tk.Frame(parent, bg=CARD)
        pad.pack(fill="both", expand=True, padx=p(13), pady=p(13))
        self.profile = build_profile(self, pad)
        self.profile.pack(fill="x")
        self.btn_sync = self._action(pad, "设备同步  ·  未启用", lambda: self._devices().show(),
                                     symbol="cloud", fg=MUTED, pixels=33, padx=6, radius=10)
        self.btn_sync.pack(fill="x", pady=(p(2), 0))
        tk.Frame(pad, bg=BORDER, height=1).pack(fill="x", pady=(p(13), p(9)))
        heading = tk.Frame(pad, bg=CARD)
        heading.pack(fill="x", pady=(0, p(9)))
        self.btn_devices = self._action(heading, "我的设备", lambda: self._devices().show(),
                                        size=12, pixels=30, fg=TEXT, fill=CARD, bold=True, padx=5)
        self.btn_devices.pack(side="left")
        self._action(heading, "管理", lambda: self._devices().show(), fg=ACCENT, fill=CARD, symbol="tune",
                     pixels=30, padx=6).pack(side="right")
        history = Surface(pad, fill=INPUT_BG, radius=10, edge=None)
        history.pack(fill="x", pady=(0, p(12)))
        history.columnconfigure((0, 1), weight=1, uniform="tabs")
        self._home_choice = self.config.launcher.tab
        self._synced_page = 0
        self._page_rows = 5
        self._home_tabs = {}
        for i, (mode, title, symbol) in enumerate((("synced", "同步设备", "cloud"), ("recent", "最近连接", "history"))):
            tab = self._action(history, title, lambda key=mode: self._home_select(key),
                               symbol=symbol, pixels=32, padx=5, bold=True)
            tab.grid(row=0, column=i, padx=p(3), pady=p(3), sticky="ew")
            self._home_tabs[mode] = tab
        nav = tk.Frame(pad, bg=CARD, height=p(30))
        nav.pack(side="bottom", fill="x", pady=(p(4), 0))
        nav.pack_propagate(False)
        self._prev = self._action(nav, "上页", lambda: self._page(-1), fill=CARD, fg=ACCENT, pixels=26, padx=7)
        self._next = self._action(nav, "下页", lambda: self._page(1), fill=CARD, fg=ACCENT, pixels=26, padx=7)
        self._recent_hint = self._caption(nav, "", size=8)
        self._recent_box = tk.Frame(pad, bg=CARD, height=1)
        self._recent_box.pack(fill="both", expand=True)
        self._recent_box.pack_propagate(False)

        def fit(event):
            rows = max(1, min(12, event.height // p(84)))
            if rows != self._page_rows:
                self._synced_page = self._synced_page * self._page_rows // rows
                self._recent_page = self._recent_page * self._page_rows // rows
                self._page_rows = rows
                self._refresh_recent_list()

        self._recent_box.bind("<Configure>", fit)
        self._refresh_recent_list()

    # ---------------- Background / Callback Bridges ----------------
    def _fit_hardware(self, details=None):
        if details:
            self._hardware = details
        if self._hardware:
            width = self.lbl_hw.winfo_width()
            font = self.lbl_hw["font"]
            text = next((value for value in self._hardware
                         if self.root.tk.call("font", "measure", font, value) <= width), "")
            if text != self.lbl_hw["text"]:
                self.lbl_hw.configure(text=text)

    def _probe_hardware_bg(self) -> None:
        try:
            gpu = detect_gpu_info()
            mons = list_monitors()
            m0 = mons[0]
            nv = [k.upper() for k, ok in gpu.get("nvenc", {}).items() if ok]
            name = gpu.get("gpu_name") or "CPU"
            display = f"{m0.width}×{m0.height} @{m0.refresh_hz}Hz"
            details = (f"{name} ({'/'.join(nv) or 'CPU'}) · {display}", f"{name} · {display}", display)
            self.root.after(0, self._fit_hardware, details)
        except Exception:
            if not self._exiting:
                self.root.after(0, self._fit_hardware, ("显示信息暂不可用",))

    def _log_from_thread(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.root.after(0, lambda: self.lbl_log.configure(text=f"{ts}    {msg}"))
        if msg.startswith("默认原画画质"):
            self.root.after(0, self._sync_quality)

    def _host_state_from_thread(self, state: str, msg: str) -> None:
        color_map = {"online": SUCCESS, "starting": WARN, "warn": WARN, "error": DANGER, "offline": MUTED}
        color = color_map.get(state, MUTED)

        def _update() -> None:
            if self._exiting:
                return
            self.lbl_host_status.configure(text=f"● {msg}", fg=themed(self.root, color))
            self.btn_host_toggle.style(text="暂停服务" if self.host.running else "启动服务")
            center = getattr(self, "_device_center", None)
            if center:
                center.host_changed()
                if not center.stopped:
                    center.update_presence()

        self.root.after(0, _update)

    async def _handle_approval_async(self, client_name: str, remote_ip: str, public_key: str = "",
                                     *, files_only: bool = False) -> bool:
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
            dialog.title("PureView · 文件传输请求" if files_only else "PureView · 远程控制请求")
            dialog.transient(self.root)
            dialog.resizable(False, False)
            dialog.attributes("-topmost", True)
            name = " ".join(client_name.split())[:48]
            question = ("允许此设备通过专用文件夹收发文件吗？\n仅限本次传输，无法查看或控制桌面。"
                        if files_only else "允许此设备查看并控制你的电脑吗？")
            tk.Label(dialog, bg=CARD, fg=TEXT, padx=24, pady=18, font=(FONT_FAMILY, 11),
                     text=f"{question}\n\n设备名  {name}\n来源  {remote_ip}",
                     justify="left", wraplength=360).pack(anchor="w")
            can_trust = not files_only and valid_public_key(public_key)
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
            self._make_btn(row, "允许本次传输" if files_only else "允许本次连接",
                           lambda: finish(True)).pack(side="right")
            deny = self._make_btn(row, "拒绝", finish, bg=DANGER, hover="#dc2626")
            deny.pack(side="right", padx=10)
            deny.focus_set()
            poll()

        self.root.after(0, ask)
        result = await asyncio.wait_for(decision, timeout=33)
        if result == "trust" and not files_only and valid_public_key(public_key):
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
        self.btn_copy_token.style(text="已复制令牌")
        self.root.after(2000, lambda: self.btn_copy_token.style(text="复制完整令牌"))

    def _render_pin(self) -> None:
        pin = self.config.pin
        long_code = self.show_pin and len(pin) > 10
        if hasattr(self, "_pin_tools"):
            self._pin_tools.grid_configure(row=int(long_code))
            self.lbl_pin.grid_configure(columnspan=2 if long_code else 1)
        size = (18 if len(pin) <= 8 else 12 if len(pin) <= 16 else 10) if self.show_pin else (
            14 if len(pin) <= 6 else 11)
        self.lbl_pin.configure(text=pin if self.show_pin else "•" * min(8, len(pin)),
                               font=(MONO_FAMILY, size, "bold"))
        self.btn_eye.style(text="隐藏" if self.show_pin else "显示")

    def _toggle_pin_visibility(self) -> None:
        self.show_pin = not self.show_pin
        self._render_pin()

    def _sync_access(self) -> None:
        legacy = self.config.unattended_active
        password = self.config.password_active
        self.var_unattended.set(password or legacy)
        self.chk_unattended.configure(text="随机码直连" if legacy else "密码无人值守")
        self.btn_password.style(text="更改连接密码" if password else "设置连接密码")
        self.btn_trust.style(text="长期授权")
        for button in (self.btn_refresh, self.btn_custom):
            button.style(enabled=not password)

    def _show_trust_list(self) -> None:
        dlg = tk.Toplevel(self.root, bg=CARD)
        dlg.title("管理长期授权")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        tk.Label(dlg, text="已长期授权的控制端", bg=CARD, fg=TEXT,
                 font=(FONT_FAMILY, 13, "bold")).pack(anchor="w", padx=20, pady=(18, 6))
        tk.Label(dlg, text="同账号快连会逐次验证设备。撤销后需重新通过 OneDrive 验证。\n"
                 "授权码设备撤销后需重新确认。连接密码仍可单独使用。",
                 bg=CARD, fg=MUTED, justify="left", font=(FONT_FAMILY, 9)).pack(anchor="w", padx=20)
        grants = self._devices().monitor.grants
        entries = [("同账号", item["key"], item["name"], time.strftime("%m-%d %H:%M", time.localtime(item["created"])))
                   for item in grants.list_trusted()]
        entries.extend(("授权码", item["public_key"], item["name"], "") for item in self.config.trusted_devices)
        devices = tk.Listbox(dlg, height=7, width=66, bg=INPUT_BG, fg=TEXT, selectbackground=PRIMARY,
                             relief="flat", font=(MONO_FAMILY, 10), exportselection=False)
        devices.pack(fill="x", padx=20, pady=12)
        for method, key, name, when in entries:
            devices.insert(tk.END, f"  {method}   {fingerprint(key)}   {when}   {name[:14]}")
        if not entries:
            devices.insert(tk.END, "  暂无长期授权设备")

        def revoke() -> None:
            if not entries or not devices.curselection() or self._changing_access:
                return
            method, key, name, _ = entries[devices.curselection()[0]]
            account = method == "同账号"
            impact = ("此设备的同账号会话将断开。重新通过 OneDrive 验证后仍可连接。"
                      if account else "为立即生效，当前所有连接将断开。")
            if not messagebox.askyesno("撤销长期授权",
                    f"确定撤销 {name} 的{method}信任？\n{fingerprint(key)}\n\n{impact}",
                    parent=dlg, default="no"):
                return
            dlg.destroy()
            if account:
                def remove():
                    try:
                        removed = grants.revoke_trusted(key)
                        notice = "已撤销该设备的同账号快连。" if removed else "信任记录已变化，请重新查看长期授权。"
                    except Exception:
                        notice = "无法保存撤销结果，请暂停被控服务并检查本机存储。"
                    self._log_from_thread(notice)
                threading.Thread(target=remove, name="Revoke-Account", daemon=True).start()
            else:
                self._request_access_change(False, revoke=key)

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

    def _file_folders(self):
        from file_window import host_folders
        host_folders(self)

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
                hint.configure(fg=themed(self.root,WARN), text="请使用 12 至 128 位、至少两类且五种不同字符，首尾不能有空格。")
                return
            if first != second:
                hint.configure(fg=themed(self.root,WARN), text="两次密码不一致，请重新输入。")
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
            "服务恢复后仍可使用同账号连接。是否关闭密码或随机码无人值守？"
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
            if isinstance(control, Action):
                control.style(enabled=False)
            else:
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
                if isinstance(control, Action):
                    control.style(enabled=True)
                else:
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
    def _select_method(self, mode, *, remember=True):
        if remember:
            self._remember_launcher(method=mode)
        center = getattr(self, "_device_center", None)
        if mode != self.var_method.get() or (center and center.connecting):
            self.var_method.set(mode)
            self._change_login_method()
            if self.client_tunnel is None:
                self._method_hint()

    def _method_hint(self):
        text = "请输入被控端的连接密码" if self.var_method.get() == "password" else "请输入被控端的授权码"
        self.entry_target_pin.focus_set()
        self.lbl_client_status.configure(text=text, fg=themed(self.root, MUTED))

    def _select_device_method(self, did, mode):
        # Selecting a synchronized device only fills its ID. Connecting by
        # account is an explicit sidebar action, never a form submission.
        self.var_method.set(mode)
        self._change_login_method()
        self.var_target_id.set(format_device_id(did))
        self._method_hint()

    def _change_login_method(self) -> None:
        center = getattr(self, "_device_center", None)
        if center and center.connecting:
            center.cancel_connection()
        self._saved_selection = None
        self.var_target_pin.set("")
        self.var_remember.set(False)
        for key, btn in self._methods.items():
            selected = key == self.var_method.get()
            btn.style(fill="#2a3e65" if selected else INPUT_BG, fg=ACCENT if selected else MUTED)
        self._target_changed()

    def _target_changed(self, *_):
        raw = self.var_target_id.get().strip()
        selected = device_history.device_id(raw)
        for row in getattr(self, "_device_rows", ()):
            row.set_selected(row.did == selected)
        center = getattr(self, "_device_center", None)
        if center and center.connecting and normalize_device_id(raw) != center.connecting[0]:
            center.cancel_connection()
        if self._saved_selection and self._saved_selection != (normalize_device_id(raw), self.var_method.get()):
            # A recalled credential must never follow an edited ID or pasted endpoint.
            self._saved_selection = None
            self.var_target_pin.set("")
            self.var_remember.set(False)
        if "." in raw or ":" in raw:
            self.var_remember.set(False)
            self.chk_remember.configure(state="disabled", text="IP 连接无法保存")
        else:
            self.chk_remember.configure(state="normal", text="记住（仅私人电脑）")
        self._fit_remember()

    def _try_parse_token_into_fields(self, raw: str) -> bool:
        parsed = parse_connect_token(raw)
        if not parsed:
            return False
        did, code = parsed
        self._select_method("code", remember=False)
        self.var_target_id.set(format_device_id(did))
        self.var_target_pin.set(code)
        return True

    def _on_target_input_change(self, _event=None) -> None:
        val = self.var_target_id.get()
        if "PV" in val.upper() or (val.count("-") >= 1 and len(val) >= 12):
            self._try_parse_token_into_fields(val)

    def _paste_token(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
        except tk.TclError:
            self._log_from_thread("剪贴板为空")
            return
        if self._try_parse_token_into_fields(clip):
            self._log_from_thread("已填入设备码和授权码")
        else:
            self.var_target_id.set(clip)

    def _home_select(self, mode):
        self._home_choice = mode
        self._remember_launcher(tab=mode)
        self._refresh_recent_list()

    def _page(self, step: int):
        self._home_choice = self._home_mode
        if self._home_mode == "synced":
            self._synced_page += step
        else:
            self._recent_page += step
        self._refresh_recent_list()

    def _refresh_recent_list(self) -> None:
        p = self._px
        self._device_rows = []
        for row in self._recent_box.winfo_children():
            row.destroy()
        # DeviceCenter publishes immutable snapshots on Tk. Rendering a tab
        # must not start a provider, read a profile or unlock local credentials.
        center = getattr(self, "_device_center", None)
        names = center.state.items if center else {}
        signed_in = bool(center and center.state.mode == "account_graph")
        remote = [did for did in names if did != self.config.device_id]
        # Prefer the first available sync snapshot, unless the user already
        # chose a tab or paged through their local history while it loaded.
        self._home_mode = self._home_choice or ("synced" if remote else "recent")
        synced = self._home_mode == "synced"
        for key, tab in self._home_tabs.items():
            active = key == self._home_mode
            tab.style(fill="#283b70" if active else INPUT_BG, fg=ACCENT if active else MUTED)
        devices = sorted(remote, key=lambda did: (names[did].casefold(), did)) if synced else self.config.recent_devices
        last = max(0, (len(devices) - 1) // self._page_rows)
        page = max(0, min(last, self._synced_page if synced else self._recent_page))
        if synced:
            self._synced_page = page
        else:
            self._recent_page = page
        start = page * self._page_rows
        for button in (self._next, self._recent_hint, self._prev):
            button.pack_forget()
        if last:
            self._next.pack(side="right")
            self._prev.pack(side="left")
            self._prev.style(enabled=start > 0)
            self._next.style(enabled=page < last)
            self._recent_hint.configure(text=f"{page + 1} / {last + 1}")
        else:
            hint = "单击填入  ·  双击同账号连接" if synced and signed_in else "单击填入  ·  双击连接"
            self._recent_hint.configure(text=hint if devices else "")
        self._recent_hint.pack(fill="both", expand=True)
        if not devices:
            empty = Surface(self._recent_box, fill=INPUT_BG, radius=10, edge=None)
            empty.pack(fill="x")
            icon(empty, "cloud" if synced else "history", size=25).pack(pady=(p(17), p(8)))
            if synced:
                self._caption(empty, "暂无其他同步设备").pack()
                self._action(empty, "管理同步", lambda: self._devices().show(), fg=ACCENT,
                             pixels=29).pack(pady=p(12))
            else:
                self._caption(empty, "连接成功后，设备会显示在这里", size=8).pack(pady=(0, p(17)))
        selected = device_history.device_id(self.var_target_id.get())
        for item in devices[start : start + self._page_rows]:
            if synced:
                row = self._synced_row(center, item, names[item])
            else:
                did = item["device_id"]
                kind = "密码" if item["method"] == "password" else "授权码"
                saved = ("已存" if item.get("protected_credential") else "需输入") + kind
                alias = names.get(did)
                row = _DeviceRow(self, did, alias or format_device_id(did), format_device_id(did) if alias else saved,
                                 lambda entry=item: self._on_recent_select(entry),
                                 lambda entry=item: self._on_recent_select(entry, connect=True),
                                 lambda entry=item: self._remove_recent(entry), saved if alias else "")
            self._device_rows.append(row)
            row.set_selected(row.did == selected)
        if self._theme == "light":
            apply_theme(self._recent_box, self._theme)
        self._refresh_device_status()

    def _refresh_device_status(self):
        # Query only the snapshot supplied on Tk, never ping from a widget.
        center = getattr(self, "_device_center", None)
        for row in self._device_rows:
            prepared = self._preconnect.status(row.did) if self._preconnect and self._home_mode == "synced" else None
            row.set_status(prepared or (center.device_status(row.did) if center else "unknown"))

    def _synced_row(self, center, did, name):
        provider = center.state.mode
        detail = format_device_id(did)
        saved = ""
        if provider != "account_graph":
            entry = center._recent(did)
            kind = "密码" if entry["method"] == "password" else "授权码"
            saved = "本机已存" + kind if entry.get("protected_credential") else "连接时验证"

        def select(connect=False):
            if provider == center.state.mode and did in center.state.items and did != self.config.device_id:
                if connect:
                    center._connect(did)
                elif provider == "account_graph":
                    if not self.client_tunnel and not center.connecting:
                        self._select_device_method(did, self.var_method.get())
                else:
                    self._on_recent_select(center._recent(did))

        return _DeviceRow(self, did, name, detail, select, lambda: select(True), credential=saved,
                          account=provider == "account_graph")

    def _on_recent_select(self, item: dict, *, connect=False) -> None:
        if self.client_tunnel is not None:
            self._log_from_thread("请先断开当前连接")
            return
        did, method = item["device_id"], item["method"]
        self.var_method.set(method)
        self._change_login_method()
        self.var_target_id.set(format_device_id(did))
        credential = self.config.recall_device(did, method)
        if not credential:
            kind = "连接密码" if method == "password" else "授权码"
            self.lbl_client_status.configure(
                text=f"请输入{kind}，勾选记住后可直接重连", fg=themed(self.root, WARN)
            )
            self.entry_target_pin.focus_set()
            return
        self._saved_selection = (did, method)
        self.var_target_pin.set(credential)
        self.var_remember.set(True)
        self.lbl_client_status.configure(text="已载入本机加密保存的凭据", fg=themed(self.root, SUCCESS))
        if connect:
            self._on_connect_click()

    def _remove_recent(self, item):
        did = item["device_id"]
        if self._pending_history and self._pending_history[0] == did:
            self._log_from_thread("该设备正在连接，请稍后再移除")
            return
        if not messagebox.askyesno(
            "移除设备",
            f"移除 {format_device_id(did)} 的连接记录和本机保存的凭据？",
            parent=self.root,
            default="no",
        ):
            return
        if self.client_tunnel is None and normalize_device_id(self.var_target_id.get()) == did:
            self._saved_selection = None
            self.var_target_pin.set("")
            self.var_remember.set(False)
            self.var_target_id.set("")
        self._write_history(did, remove=True)

    def _write_history(self, did, method="code", secret="", *, remove=False) -> None:
        future = self.host.update_history(did, method, secret, remove=remove)
        self._history_jobs.add(future)

        def finish():
            if self._exiting:
                return
            if not future.done():
                self.root.after(60, finish)
                return
            self._history_jobs.discard(future)
            try:
                saved = future.result()
            except Exception:
                messagebox.showwarning(
                    "连接记录未更新", "无法写入本机配置。原有记录和已保存的凭据仍保留。", parent=self.root
                )
                return
            if not remove:
                self._recent_page = 0
                if not saved:
                    self._log_from_thread("Windows 加密不可用，仅记录设备码。下次请重新输入凭据。")
            else:
                self._log_from_thread("已移除设备及其保存的凭据")
            self._refresh_recent_list()

        self.root.after(60, finish)

    def _account_status(self, text):
        self.lbl_client_status.configure(text=text, fg=themed(self.root, WARN))

    def _account_progress(self, text):
        self.lbl_client_status.configure(text=text, fg=themed(self.root, ACCENT))

    def _prepare_account(self, did):
        self._account_started = time.perf_counter()
        self._pending_history = None
        self._change_login_method()
        self.var_target_id.set(format_device_id(did))
        self._connection_view(True, account=True)

    def _on_connect_click(self, *, files_only=False) -> None:
        center = getattr(self, "_device_center", None)
        if center and center.connecting:
            center.cancel_connection()
            return
        if self.client_tunnel is not None:
            self._disconnect_client()
            return

        self._try_parse_token_into_fields(self.var_target_id.get().strip())
        raw = self.var_target_id.get().strip()
        is_direct_addr = ("." in raw or ":" in raw) and " " not in raw
        did = raw if is_direct_addr else normalize_device_id(raw)
        method = self.var_method.get()
        use_password = method == "password"
        code = self.var_target_pin.get() if use_password else self.var_target_pin.get().strip()

        if len(did) < 4 or (not is_direct_addr and not device_history.device_id(raw)):
            messagebox.showwarning(
                "请输入设备码", "请输入对方设备码、IP 地址，或粘贴完整连接令牌。", parent=self.root
            )
            return
        if not is_direct_addr and did == self.config.device_id:
            messagebox.showwarning(
                "设备码", "这是本机设备码，请输入被控电脑的设备码。", parent=self.root
            )
            return
        if use_password and not _strong_password(code):
            messagebox.showwarning(
                "连接密码", "请输入在被控端设置的连接密码，或改选「授权码」。", parent=self.root
            )
            return
        if len(code) < 4:
            messagebox.showwarning("请输入授权码", "请输入对方软件显示的连接授权码。", parent=self.root)
            return
        if self._saved_selection and (is_direct_addr or self._saved_selection != (did, method)):
            self._change_login_method()
            return

        self._pending_history = (
            None if is_direct_addr else (did, method, code if self.var_remember.get() else "")
        )
        self._start_tunnel(did, code, use_password, files_only=files_only)

    def _start_tunnel(self, did, code, use_password, *, account=None, attempt=None, files_only=False):
        extra = {}
        self._account_session = (attempt.login, did) if attempt else None
        self._quick_attempt = attempt if attempt and attempt.resume else None
        if account:
            self._pending_history = None
            extra = dict(account_seed=account.seed, account_mesh=account.mesh,
                         account_started=getattr(self, "_account_started", None))
            if attempt and attempt.resume:
                extra["account_resume"] = True
            elif attempt:
                service = self._devices().service
                extra.update(account_trust=attempt.proof(),
                             on_account_trusted=lambda: attempt.confirm(service))
            self.var_target_id.set(format_device_id(did))
        if files_only:
            extra["files_only"] = True
        self._resolution_submitted = not files_only and getattr(self, "_resolution_override", False)
        client = EasyTierClientTunnel(
            **extra,
            device_id=did,
            auth_code=code,
            password_mode=use_password,
            resolution_mode=getattr(self, "resolution_mode", "remote"),
            resolution_override=self._resolution_submitted,
            peers=self.config.easytier.active_peers,
            dual_stack=self.config.easytier.dual_stack,
            remote_ip="10.126.126.1" if account else self.config.easytier.target_ip,
            remote_port=account.port if account else self.config.port,
            use_tls=self.config.use_tls,
            enable_kcp=self.config.easytier.enable_kcp,
            on_status=lambda state, msg: self._client_status_from_thread(state, msg, client),
        )
        prepared = self._preconnect.take(client, attempt) if self._preconnect else None
        self.client_tunnel = prepared or client
        self._files_only = files_only
        self._connection_view(True, account=bool(account))
        self.var_target_pin.set("")
        self._saved_selection = None
        self.var_remember.set(False)
        if prepared is None:
            client.start(auto_open_window=True)

    def _reset_client(self) -> None:
        self._account_session = self._quick_attempt = None
        self._pending_history = None
        self.client_tunnel = None
        self._files_only = False
        self._connection_view(False)

    def _disconnect_client(self) -> None:
        message = "已断开文件传输" if self._files_only else "已断开远程连接"
        if self.client_tunnel is not None:
            self.client_tunnel.cancel()
        self._reset_client()
        self.lbl_client_status.configure(text=message, fg=themed(self.root, MUTED))

    def _client_status_from_thread(self, state: str, msg: str, source: EasyTierClientTunnel) -> None:
        colors = {
            "connecting": WARN,
            "connected": ACCENT,
            "authenticated": SUCCESS,
            "first_frame": SUCCESS,
            "error": DANGER,
            "stopped": MUTED,
        }

        def _update() -> None:
            if self._exiting or self.client_tunnel is not source:
                return
            self.lbl_client_status.configure(text=msg, fg=themed(self.root, colors.get(state, MUTED)))
            if state == "authenticated":
                attempt = getattr(self, "_quick_attempt", None)
                if attempt:
                    threading.Thread(target=attempt.mark_used, args=(self._devices().service,),
                                     name="Recent-Trusted", daemon=True).start()
                self._quick_attempt = None
                # Failed attempts retain the choice. Never consume a later
                # selection made while this viewer was waiting for approval.
                if self._resolution_submitted:
                    self._select_resolution("last", notify=False)
                button = self.btn_transfer if self._files_only else self.btn_connect
                button.style(text="断开连接")
                pending, self._pending_history = self._pending_history, None
                if pending:
                    self._write_history(*pending)
            elif state in ("account_rejected", "account_unreachable"):
                attempt = getattr(self, "_quick_attempt", None)
                self._reset_client()
                if attempt:
                    self._devices().retry_quick(attempt, msg, rejected=state == "account_rejected")
            elif state in ("error", "stopped"):
                self._reset_client()

        self.root.after(0, _update)

    # ---------------- Popups: Mobile QR & Node Settings ----------------
    def _open_qr_dialog(self) -> None:
        existing = self.root.children.get("mobile_pairing")
        if existing:
            existing.lift()
            return
        srv = self.host.server
        if srv is None or not self.host.running:
            messagebox.showinfo("提示", "请先启动本机被控服务。", parent=self.root)
            return
        pending = asyncio.run_coroutine_threadsafe(srv._get_state_payload(), self.host.loop)

        def show_when_ready():
            if self._exiting or self.host.server is not srv or not self.host.running:
                return
            if not pending.done():
                self.root.after(50, show_when_ready)
                return
            try:
                st = pending.result()
            except Exception:
                self._log_from_thread("获取组网信息失败，请稍后重试")
                return
            if "mobile_pairing" not in self.root.children:
                self._show_qr_dialog(st)

        self.root.after(50, show_when_ready)

    def _show_qr_dialog(self, st: dict) -> None:
        from mobile_pairing import pairing_links, pairing_security_code, qr_image

        links = pairing_links(self.config, st)
        p = self._px
        dlg = tk.Toplevel(self.root, name="mobile_pairing", bg=BG)
        dlg.transient(self.root)
        dlg.title("手机配对")
        dlg.resizable(False, False)
        dlg.bind("<Escape>", lambda _: dlg.destroy())
        body = tk.Frame(dlg, bg=BG)
        body.pack(padx=p(22), pady=p(18), fill="both")
        header = self._section(body, "qr", "手机配对")
        local_id = "本机  " + format_device_id(self.config.device_id)
        subtitle = self._caption(header, local_id)
        subtitle.pack(side="right")
        tabs = Surface(body, fill=INPUT_BG, edge=None, radius=9)
        tabs.pack(fill="x", pady=(p(14), p(10)))
        tabs.columnconfigure((0, 1), weight=1, uniform="tabs")
        buttons = {}
        for column, (mode, text) in enumerate((("lan", "局域网"), ("mesh", "手机流量 · 内置组网"))):
            button = self._action(tabs, text, lambda key=mode: render(key), pixels=35, bold=True)
            button.grid(row=0, column=column, padx=p(3), pady=p(3), sticky="ew")
            buttons[mode] = button

        card = Surface(body)
        card.pack(fill="x")
        edge = p(245)
        image_area = tk.Frame(card, bg=CARD, width=edge, height=edge)
        image_area.grid(row=0, column=0, padx=p(17), pady=p(17))
        image_area.pack_propagate(False)
        code = tk.Label(image_area, bd=0, padx=0, pady=0, bg=INPUT_BG, fg=MUTED,
                        font=(FONT_FAMILY, 10), text="暂无二维码")
        code.pack(fill="both", expand=True)
        card.columnconfigure(1, minsize=p(333), weight=1)
        details = tk.Frame(card, bg=CARD)
        details.grid(row=0, column=1, sticky="nsew", padx=(0, p(20)), pady=p(18))
        link_info = tk.Frame(details, bg=CARD)
        top = tk.Frame(link_info, bg=CARD)
        top.pack(fill="x")
        endpoint = self._caption(top, "", size=10, bold=True, fg=TEXT)
        endpoint.pack(side="left", pady=p(4))
        switch = self._action(top, "", lambda: render("lan", (index + 1) % len(links.lan)),
                              fg=ACCENT, pixels=27, padx=6)
        instructions = self._caption(link_info, "", anchor="w", justify="left", wraplength=p(308))
        instructions.pack(fill="x", pady=(p(8), p(12)))
        address = tk.Label(link_info, bg=INPUT_BG, fg=TEXT, font=(MONO_FAMILY, 9), bd=0,
                           wraplength=p(288), padx=p(10), pady=p(9), anchor="w", justify="left")
        address.pack(fill="x")
        # The QR and copy button still carry the full public key fingerprint.
        # Reserve this space for a readable comparison on first manual pairing.
        manual = tk.Frame(details, bg=CARD)
        if links.mesh:
            fields = tk.Frame(manual, bg=CARD)
            fields.pack(fill="x")
            fields.columnconfigure(0, weight=1)
            identity = (("设备码", self.config.device_id.upper()), ("端口", str(self.config.port)))
            for col, (name, value) in enumerate(identity):
                self._caption(fields, name).grid(row=0, column=col, sticky="w")
                label = tk.Label(fields, text=value, bg=CARD, fg=TEXT, bd=0, padx=0, pady=0,
                                 font=(MONO_FAMILY, 13, "bold"), justify="left", wraplength=p(210))
                label.grid(row=1, column=col, sticky="w", pady=(p(2), 0))
            check = tk.Frame(manual, bg=INPUT_BG)
            check.pack(fill="x", pady=p(10))
            self._caption(check, "安全码", fg=ACCENT, bold=True).pack(
                anchor="w", padx=p(12), pady=(p(7), 0))
            tk.Label(check, text=pairing_security_code(self.config.cert_spki_pin), bg=INPUT_BG, fg=TEXT,
                     font=(MONO_FAMILY, 15, "bold"), bd=0, padx=0, pady=0).pack(
                anchor="w", padx=p(12), pady=(p(1), p(8)))
            self._caption(manual, "首次手动配对，请核对手机上的四组安全码。\n"
                          "完全一致再确认，否则请取消连接。", wraplength=p(308),
                          justify="left", anchor="w").pack(fill="x")
        copy = self._action(details, "复制配对链接", lambda: copy_link(), symbol="copy", bold=True,
                            fill=PRIMARY, hover=PRIMARY_HOVER, fg="white", pixels=36)
        copy.pack(side="bottom", fill="x", pady=(p(12), 0))
        footer = tk.Frame(body, bg=BG)
        footer.pack(fill="x", pady=(p(10), 0))
        warning = "请勿分享二维码或配对链接"
        notice = self._caption(footer, warning, fg=WARN)
        notice.pack(side="left", pady=p(5))

        def copy_link():
            if link:
                self._copy_to_clipboard(link, "已复制配对链接，请勿转发")
                notice.configure(text="已复制配对链接，请勿转发")

        def copy_external():
            if not messagebox.askyesno(
                "复制外置 EasyTier 参数",
                "这些参数包含私有网络密钥，仅供手动配置外置 EasyTier。\n"
                "PureView 安卓端无需此操作。仍要复制到剪贴板吗？",
                default="no", parent=dlg,
            ):
                return
            et = self.config.easytier
            params = (f"网络名称  {et.network_name}\n网络密钥  {et.network_secret}\n"
                      f"公共节点  {et.active_peers[0]}\n网址  https://{et.target_ip}:{self.config.port}/")
            self._copy_to_clipboard(params, "已复制外置 EasyTier 参数，请勿分享")
            notice.configure(text="已复制含密钥的参数，请妥善保管")

        if self.config.use_tls and self.config.easytier.enabled and self.config.easytier.active_peers:
            self._action(footer, "复制外置 EasyTier 参数（含密钥）", copy_external, pixels=29,
                         fill=BG, fg=ACCENT, padx=4).pack(side="right")

        link, index = "", 0

        def render(mode, selected=None):
            nonlocal link, index
            lan = mode == "lan"
            if selected is not None:
                index = selected
            for key, button in buttons.items():
                button.style(fill="#283b70" if key == mode else INPUT_BG, fg=ACCENT if key == mode else MUTED)
            link = (links.lan[index] if links.lan else "") if lan else links.mesh
            notice.configure(text=warning)
            if not lan and link:
                link_info.pack_forget()
                address.configure(text="")
                manual.pack(fill="x")
                subtitle.configure(text="安卓手机扫码或输入设备码")
            else:
                manual.pack_forget()
                link_info.pack(fill="x")
                subtitle.configure(text=local_id)
            switch.pack_forget()
            if lan and len(links.lan) > 1:
                switch.style(text=f"切换地址  {index + 1}/{len(links.lan)}")
                switch.pack(side="right")
            copy.style(enabled=bool(link))
            if link:
                if lan:
                    endpoint.configure(text=link.split("/")[2])
                    instructions.configure(text="手机与电脑需在同一局域网。用安卓客户端或手机浏览器扫码。")
                    address.configure(text=link)
                code.image = ImageTk.PhotoImage(qr_image(generate_qr_matrix(link), edge), master=dlg)
                code.configure(image=code.image)
            else:
                endpoint.configure(text="暂时无法配对")
                instructions.configure(text=links.lan_error if lan else links.mesh_error)
                address.configure(text="当前方式没有可用链接")
                code.configure(image="")
                code.image = None

        render("lan" if links.lan or not links.mesh else "mesh")
        apply_theme(dlg, self._theme)

    def _startup_access(self, owner) -> None:
        import startup_access

        title, access, mesh = startup_access.report(self.config.easytier.no_tun)
        dlg = tk.Toplevel(owner, bg=BG)
        dlg.title("权限检查 · PureView Remote")
        dlg.transient(owner)
        dlg.resizable(False, False)
        p = self._px
        body = tk.Frame(dlg, bg=BG)
        body.pack(padx=p(22), pady=p(20))
        for symbol, label, text in (("screen", title, access), ("link", "Windows 防火墙", mesh)):
            self._section(body, symbol, label)
            self._caption(body, text, fg=TEXT, size=10, justify="left", wraplength=p(432)).pack(
                anchor="w", pady=(p(8), p(20)))

        def properties():
            if not startup_access.open_properties(dlg.winfo_id()):
                messagebox.showinfo("文件属性", "请右键点击当前 PureViewRemote.exe，选择「属性 → 兼容性」。",
                                    parent=dlg)

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x")
        if startup_access.is_frozen():
            self._action(buttons, "打开 EXE 属性", properties, pixels=34, fg=ACCENT).pack(side="left")
        self._action(buttons, "关闭", dlg.destroy, pixels=34, fill=PRIMARY, hover=PRIMARY_HOVER,
                     fg="white", padx=22).pack(side="right")
        dlg.bind("<Escape>", lambda _ev: dlg.destroy())
        apply_theme(dlg, self._theme)
        dlg.grab_set()

    def _open_node_settings(self) -> None:
        current_dialog = getattr(self, "_node_editor", None)
        if current_dialog and current_dialog.winfo_exists():
            current_dialog.lift()
            return
        dlg = tk.Toplevel(self.root, bg=BG)
        self._node_editor = dlg
        dlg.transient(self.root)
        dlg.title("节点设置")
        dlg.resizable(False, False)
        current = self.config.easytier
        p = self._px
        # Leave room for the taskbar and title bar on scaled laptop displays.
        screen_height = dlg.winfo_screenheight()
        if screen_height < p(550):
            gap, inset, lines = p(5), p(11), 2
        elif screen_height < p(640):
            gap, inset, lines = p(8), p(14), 3
        else:
            gap, inset, lines = p(12), p(18), 4
        body = tk.Frame(dlg, bg=BG)
        body.pack(fill="both", expand=True, padx=inset, pady=inset)
        heading = self._section(body, "tune", "节点与线路")
        self._action(heading, "权限检查", lambda: self._startup_access(dlg),
                     symbol="shield", pixels=30, fg=ACCENT).pack(side="right")
        self._caption(body, "两端请配置相同的节点。测速会连接所填及勾选的地址，无需先保存。").pack(
            anchor="w", pady=(p(3), gap)
        )
        dual_stack = tk.BooleanVar(value=current.dual_stack)
        shanghai = tk.BooleanVar(value=current.shanghai_relay)
        preconnect = tk.BooleanVar(value=self.config.preconnect)

        peers_card = Surface(body)
        peers_card.pack(fill="x")
        header = tk.Frame(peers_card, bg=CARD)
        header.pack(fill="x", padx=inset, pady=(gap, p(8)))
        self._caption(header, "中继与发现节点", fg=TEXT, bold=True, size=10).pack(side="left")
        self._caption(header, "每行一个地址，或用逗号分隔").pack(side="right")
        editor = tk.Text(
            body,
            name="peers",
            width=58,
            height=lines,
            wrap="char",
            undo=True,
            bg=INPUT_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            selectbackground=PRIMARY,
            selectforeground="white",
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            highlightthickness=1,
            bd=0,
            font=(MONO_FAMILY, 10),
            padx=p(10),
            pady=p(8),
        )
        # Keep the named form controls on the dialog body across both cards.
        editor.pack(in_=peers_card, fill="x", padx=inset)
        editor.insert("1.0", "\n".join(current.peers))
        route = tk.Frame(peers_card, bg=CARD)
        route.pack(fill="x", padx=inset, pady=(p(8), gap))
        icon(route, "link", size=16).pack(side="left", padx=(0, p(6)))
        state = self._caption(route, "", fg=ACCENT)
        state.pack(side="left")

        options = Surface(body)
        options.pack(fill="x", pady=gap)

        def option(label, detail, variable, key):
            tk.Checkbutton(
                body,
                text=label,
                name=key,
                variable=variable,
                bg=CARD,
                fg=TEXT,
                selectcolor=INPUT_BG,
                activebackground=CARD,
                activeforeground=ACCENT,
                font=(FONT_FAMILY, 10, "bold"),
                highlightbackground=CARD,
                highlightcolor=ACCENT,
                highlightthickness=1,
                bd=0,
                cursor="hand2",
            ).pack(in_=options, anchor="w", padx=inset, pady=(gap, p(3)))
            if detail:
                self._caption(options, detail, justify="left").pack(anchor="w", padx=inset, pady=(0, gap))

        option("自动预连接最近使用的信任设备", "", preconnect, "preconnect")
        option("扩展直连  ·  IPv4 / IPv6", "允许多网卡尝试直连。检测到代理 TUN 时沿用原策略。",
               dual_stack, "dual_stack")
        tk.Frame(options, bg=BORDER, height=1).pack(fill="x", padx=inset)
        option("上海电信公共中继  ·  试用",
               f"{SHANGHAI_RELAY}  ·  带宽未公布，延迟可能波动。\n"
               "勾选后将连接此第三方节点，请在两端同时启用。",
               shanghai, "shanghai")
        self._caption(body, "修改节点或直连选项会重启本机组网服务，控制端下次连接时生效。").pack(anchor="w")

        def addresses():
            return list(
                dict.fromkeys(
                    t.strip() for t in editor.get("1.0", "end").replace(",", "\n").splitlines() if t.strip()
                )
            )

        def selected(peers):
            return list(dict.fromkeys(peers + ([SHANGHAI_RELAY] if shanghai.get() else [])))

        def test_nodes():
            nodes = selected(addresses())
            if not nodes:
                messagebox.showwarning("节点为空", "请先填写节点地址或勾选上海电信。", parent=dlg)
                return
            if self._diagnostics and self._diagnostics.window.winfo_exists():
                self._diagnostics.window.lift()
                return
            self._diagnostics = NodeDiagnostics(self, dlg, nodes)

        def show_count(*_):
            peers = addresses()
            nodes = selected(peers)
            test = self._diagnostics
            if test and test.window.master is dlg and test.urls != nodes:
                test.window.destroy()
            if not peers:
                text = "可单独测速，保存前请填写节点地址。" if nodes else "请填写地址或恢复默认节点。"
                state.configure(text=text, fg=themed(state, WARN))
            else:
                text = (
                    "多节点选路  ·  跳数相同的中继优先选择总延迟较低的线路"
                    if has_multiple_relays(nodes)
                    else "单节点  ·  同一地址的 UDP 和 TCP 计作一个节点"
                )
                state.configure(text=text, fg=themed(state, ACCENT))

        def save():
            peers = addresses()
            if not peers:
                messagebox.showwarning("节点为空", "请填写一个节点，或恢复默认节点。", parent=dlg)
                return
            chosen = replace(
                current, peers=peers, dual_stack=dual_stack.get(), shanghai_relay=shanghai.get()
            ).sanitize()
            if chosen.peers != peers:
                messagebox.showwarning(
                    "节点已停用",
                    "列表包含旧版停用的节点。请移除旧地址或恢复默认节点。\n"
                    "如需试用上海电信，请使用下方的独立选项。",
                    parent=dlg,
                )
                return
            changed = self.config.preconnect != preconnect.get()
            if changed or chosen != self.config.easytier:
                self.config.preconnect = preconnect.get()
                if self._preconnect:
                    self._preconnect.clear()
            if chosen != self.config.easytier:
                self._log_from_thread("正在后台应用节点设置…")
                self.host.save_settings(
                    reload_network=True,
                    peers=chosen.peers,
                    dual_stack=chosen.dual_stack,
                    shanghai=chosen.shanghai_relay,
                )
            elif changed:
                self.host.save_settings()
            dlg.destroy()

        def reset():
            editor.delete("1.0", "end")
            editor.insert("1.0", "\n".join(DEFAULT_EASYTIER_PEERS))
            shanghai.set(False)
            show_count()

        def edited(_event):
            if editor.edit_modified():
                editor.edit_modified(False)
                show_count()

        shanghai.trace_add("write", show_count)
        editor.bind("<<Modified>>", edited)
        show_count()
        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=(gap, 0))
        self._action(buttons, "恢复默认节点", reset, symbol="history", pixels=36, fill=BG,
                     fg=MUTED, padx=4).pack(side="left")
        self._action(buttons, "节点测速", test_nodes, symbol="speed", pixels=36, fg=ACCENT, bold=True).pack(
            side="left", padx=p(10)
        )
        self._action(
            buttons,
            "保存并生效",
            save,
            fill=PRIMARY,
            hover=PRIMARY_HOVER,
            fg="white",
            bold=True,
            pixels=36,
            padx=24,
        ).pack(side="right")
        dlg.bind("<Escape>", lambda _ev: dlg.destroy())
        apply_theme(dlg, self._theme)

    def _show_window(self) -> None:
        if self._exiting:
            return
        self.root.deiconify()
        self.root.lift()
        if self._preconnect:
            self._preconnect.update()
        if self._approval_window is not None:
            self._approval_window.lift()

    def _tray_unavailable(self) -> None:
        if not self._exiting:
            self._log_from_thread("托盘不可用，可从「关于与帮助」退出程序。")
            self._show_window()

    def _on_close(self) -> None:
        if self._exiting:
            return
        if self._approval_window is not None:
            self._approval_window.lift()
            return
        self.show_pin = False
        self._render_pin()
        if self._preconnect:
            self._preconnect.clear()
        if self.tray.available:
            self.root.withdraw()
        else:
            # Always leave a way back when Explorer cannot display the icon.
            self.root.iconify()

    def _quit(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        if hasattr(self, "_updates"):
            self._updates.close()
        if self._preconnect:
            self._preconnect.clear()
        if getattr(self, "_device_center", None):
            self._device_center.stop()
        if getattr(self, "_diagnostics", None):
            self._diagnostics.stop.set()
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
            waiting = (not stop.done() or (client_stop is not None and client_stop.is_alive())
                       or (self._preconnect and self._preconnect.closing())
                       or any(not future.done() for future in getattr(self, "_history_jobs", ())))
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

    from easytier_mgr import find_easytier_binaries, mesh_process_options
    from paths import DATA_DIR, RESOURCE_DIR, get_ffmpeg_exe, get_hdr_helper, get_nvenc_helper, is_frozen

    try:
        checks = []
        checks.append(f"frozen={is_frozen()}")
        checks.append(f"resource_dir={RESOURCE_DIR}")
        checks.append(f"data_dir={DATA_DIR}")
        # Exercise the frozen sync stack without accessing a user's profile or cloud.
        import certifi
        from cloud_directory import new_key, merge, seal, change, account_merge, account_seal
        from onedrive_auth import MicrosoftLogin
        from onedrive_graph import GraphStore
        from onedrive_folder import FolderStore, KeyFolderStore
        from device_center import DeviceCenter
        sync_key, writer = new_key(), "a" * 32
        sample = change({}, "12345678", "设备")
        assert merge(sync_key, {f"pv1-{writer}.pvault": seal(sync_key, writer, sample)}) == sample
        assert account_merge({f"pva1-{writer}.pvlist": account_seal(writer, sample)}) == sample
        assert os.path.isfile(certifi.where()) and MicrosoftLogin and GraphStore and FolderStore and DeviceCenter
        checks.append("onedrive_offline_ok=True")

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

        if is_frozen() or get_nvenc_helper().is_file():
            nv = subprocess.run(
                [str(get_nvenc_helper()), "--self-test"], capture_output=True, text=True, timeout=40,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert nv.returncode == 0, f"NVENC HDR shader failed: {nv.stderr}"
            checks.append("nvenc_hdr_shader_ok=True")

        core, cli = find_easytier_binaries()
        assert core and core.is_file(), "Missing bundled easytier-core.exe"
        assert cli and cli.is_file(), "Missing bundled easytier-cli.exe"
        if is_frozen():
            import startup_access
            assert startup_access.process_elevated() is not None
            assert all(startup_access.report(True))
            assert find_easytier_binaries() == (core, cli)
            checks.append("startup_access_ok=True")
        r_et = subprocess.run([str(core), "--version"], **mesh_process_options(core),
                              capture_output=True, text=True, timeout=8,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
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
            from client_tunnel import _launch_viewer, _prepare_viewer

            with tempfile.TemporaryDirectory() as folder:
                shared = KeyFolderStore(folder)
                assert shared.read_all() == {}
                shared.put(f"pv1-{writer}.pvault", seal(sync_key, writer, sample))
                assert merge(sync_key, shared.read_all()) == sample
                from cloud_sync import LocalProfile
                profile = LocalProfile(Path(folder) / "onedrive.bin")
                profile.write({"key": sync_key})
                assert profile.read() == {"key": sync_key}
                profile.clear()
                path = Path(folder) / "controller.key"
                identity = load_controller_key(path)
                assert identity is not None, "DPAPI storage failed"
                nonce = secrets.token_hex(32)
                proof = sign_challenge(identity, "device", "12345678", nonce)
                assert verify_signature(public_key_hex(load_controller_key(path)), "device", "12345678", nonce, proof)
            if is_frozen():
                child = _launch_viewer([sys.executable, "--check-auth-pipe"], "test", True, "12345678")
                assert child.wait(timeout=20) == 0, "Viewer could not read inherited pipe"
            readiness = ""
            if is_frozen():
                # Measure a real child of an open one-file launcher. No
                # transport, account or remote device is needed to import it.
                began = time.perf_counter()
                proc, control = _prepare_viewer([sys.executable, "--viewer"])
                try:
                    with control:
                        assert control.poll(20) and control.recv_bytes(1) == b"R"
                        ready_ms = round((time.perf_counter() - began) * 1000)
                        control.send_bytes(b"X")
                        assert proc.wait(timeout=8) == 0
                finally:
                    EasyTierClientTunnel._terminate(proc)
                readiness = f", viewer import from open launcher {ready_ms} ms"
            checks.append("auth_signing_ok=True" + readiness)

        # Exercise the frozen Tk/Pillow dashboard without loading any real
        # profile, starting services, writing preferences or showing a window.
        root = tk.Tk()
        root.withdraw()
        root.configure(bg=BG)
        demo = PureViewGUI.__new__(PureViewGUI)
        demo.root, demo.config = root, AppConfig(device_id="12345678", pin="123456")
        demo.show_pin = False
        demo._build_ui()
        for mode in ("light", "dark"):
            demo._theme = mode
            demo._paint_theme()
            root.update_idletasks()
        assert demo._brand.width() > 0
        # The file dialog gets only a private pipe, never needs to open a
        # host folder, socket, or chooser as part of the build self-test.
        from file_window import Files
        from file_client import Operation
        assert callable(Operation.run)
        panel = tk.Toplevel(root)
        panel.withdraw()
        files = Files(panel, {}, None)
        root.update_idletasks()
        assert str(files.upload.cget("state")) == "disabled"
        checks.append("file_window_ok=True")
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
    from app_upgrade import confirm_startup
    app.root.after_idle(confirm_startup)
    app.run()


if __name__ == "__main__":
    main()
