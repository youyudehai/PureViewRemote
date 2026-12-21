"""F8 settings. This process owns Tk and never loads the SDL or video runtime."""
from __future__ import annotations

import time
import tkinter as tk

from monitors import enable_dpi_awareness
from settings_bridge import open_child, read, send
from stream_size import NATIVE, stream_size
from viewer_stats import PresentationSummary

_HDR_MODES = ("off", "sdr", "software")


def run_panel(handle: int) -> int:
    """Read only display settings and telemetry from the viewer's private pipe."""
    enable_dpi_awareness()
    with open_child(handle) as pipe:
        def status():
            # One outstanding request at most, even when a popup menu is open.
            send(pipe, {"op": "status"})
            if not pipe.poll(4):
                raise TimeoutError
            return read(pipe)

        try:
            initial = read(pipe)
            win = tk.Tk()
            win.withdraw()
            try:
                build_settings(win, initial, status, lambda message: send(pipe, message))
                send(pipe, {"op": "ready"})
                win.mainloop()
            finally:
                if win.tk.call("info", "commands", "."):
                    win.destroy()
        except (OSError, EOFError, ValueError, tk.TclError):
            return 1
    return 0


def build_settings(win, initial, status, submit) -> None:
    # Match the launcher's theme tokens without loading its artwork in the viewer.
    BG, CARD, BORDER, INPUT_BG, TEXT, MUTED, ACCENT, PRIMARY = (
        "#0b101c", "#1e2a41", "#293751", "#0d1525", "#f1f5ff", "#9daec8", "#96b7ff", "#5363e8"
    )
    from appearance import read_theme, apply_theme
    win.title("PureView 画质与快捷控制")
    win.configure(bg=BG)
    win.withdraw()
    win.attributes("-topmost", True)
    for control in ("Button", "Checkbutton", "Menubutton", "Menu"):
        win.option_add(f"*{control}.activeForeground", TEXT)
        win.option_add(f"*{control}.activeBackground", CARD)
    win.option_add("*Menu.foreground", TEXT)
    win.option_add("*Menu.background", INPUT_BG)

    canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
    pad = tk.Frame(canvas, bg=BG, padx=18, pady=14)
    content = canvas.create_window(0, 0, anchor="nw", window=pad)

    title = tk.Frame(pad, bg=BG)
    title.pack(fill="x", pady=(0, 10))
    tk.Label(title, text="画质与快捷控制", bg=BG, fg=ACCENT, font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
    quality_hint = tk.Label(title, bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9))
    quality_hint.pack(side="right")

    vc = initial["video"]
    state = {}

    latency = tk.Label(pad, name="latency", bg=CARD, fg=ACCENT, font=("Microsoft YaHei UI", 8),
                       justify="left", anchor="w", wraplength=min(370, max(240, win.winfo_screenwidth() - 96)),
                       padx=8, pady=6)
    latency.pack(fill="x")
    frame_panel = tk.Frame(pad, bg=CARD)
    frame_panel.pack(fill="x", pady=(0, 8))
    frame_details = tk.Label(frame_panel, name="frame_details", bg=CARD, fg=TEXT,
                             font=("Microsoft YaHei UI", 8), justify="left", anchor="w",
                             wraplength=latency.cget("wraplength"), padx=8, pady=6)

    def _sync_frames():
        summary = PresentationSummary(**state["summary"])
        expanded = bool(frame_details.winfo_manager())
        frame_summary.configure(text=summary.button_text(expanded))
        if expanded:
            frame_details.configure(text=summary.details(state["hot_bitrate"]))

    def _toggle_frames():
        if frame_details.winfo_manager():
            frame_details.pack_forget()
        else:
            frame_details.pack(fill="x")
        _sync_frames()

    frame_summary = tk.Button(frame_panel, name="frame_summary", bg=INPUT_BG, fg=ACCENT,
                              font=("Microsoft YaHei UI", 9), cursor="hand2", relief="flat",
                              anchor="w", wraplength=latency.cget("wraplength"), padx=8, pady=5,
                              command=_toggle_frames)
    frame_summary.pack(fill="x")

    def _office():
        submit({"op": "office"})
        win.destroy()

    office = tk.Button(pad, name="office", bg=CARD, fg=ACCENT, relief="flat",
                       font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2", pady=7,
                       command=_office)

    # This selector commits independently of the video/audio form.
    relay_box = tk.Frame(pad, name="relay_settings", bg=CARD, padx=8, pady=7)
    relay_box.columnconfigure(1, weight=1)
    tk.Label(relay_box, text="连接线路", bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 9)).grid(
        row=0, column=0, padx=(0, 8))
    relay_menu = tk.Menubutton(relay_box, name="relay_menu", indicatoron=True, width=18,
                               anchor="w", bg=INPUT_BG, fg=TEXT, disabledforeground=MUTED,
                               font=("Microsoft YaHei UI", 9), relief="flat", padx=6, pady=5)
    relay_menu.grid(row=0, column=1, sticky="ew")
    relay_popup = tk.Menu(relay_menu, tearoff=False)
    relay_menu.configure(menu=relay_popup)
    relay_choice = tk.IntVar(master=win, value=0)
    relay_items = ()
    last_selection = None
    was_pending = False

    def _switch_relay():
        index = relay_choice.get()
        if (state["relay_available"] and not state["relay_pending"] and tuple(state["relay_options"]) == relay_items
                and relay_items and 0 <= index <= len(relay_items) and index != state["relay_selected"]):
            state.update(submit({"op": "relay", "index": index, "options": relay_items}) or {"relay_pending": True})
        _sync_relay(submitted=True)

    relay_switch = tk.Button(relay_box, name="relay_switch", text="切换线路", command=_switch_relay,
                             bg=PRIMARY, fg="white", activebackground=PRIMARY, activeforeground="white",
                             disabledforeground="#dbe3ff", relief="flat", cursor="hand2",
                             font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=5)
    relay_switch.grid(row=0, column=2, sticky="ew", padx=(8, 0))
    relay_wrap = min(360, max(230, win.winfo_screenwidth() - 108))
    relay_status = tk.Label(relay_box, name="relay_status", bg=CARD, fg=ACCENT, justify="left",
                            anchor="w", wraplength=relay_wrap, font=("Microsoft YaHei UI", 8))
    relay_status.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(5, 2))
    relay_hint = tk.Label(relay_box, name="relay_hint", bg=CARD, fg=MUTED, justify="left",
                          anchor="w", wraplength=relay_wrap, font=("Microsoft YaHei UI", 8),
                          text="自动优先直连，按延迟、丢包率和画面流畅度选择已启用的中继。\n"
                               "手动指定仅本次连接有效。上海电信公共节点需在被控端启用。\n"
                               "切换线路需两端均为 v1.5.2 或更高版本。")
    relay_hint.grid(row=2, column=0, columnspan=3, sticky="ew")

    def _sync_relay(*, submitted=False):
        nonlocal relay_items, last_selection, was_pending
        options = tuple(state["relay_options"])
        changed = relay_items != options
        if changed:
            relay_items = options
            relay_popup.unpost()
            relay_popup.delete(0, "end")
            if not options:
                relay_box.pack_forget()
                return
            relay_box.pack(fill="x", pady=(0, 8), before=hdr_row)
            for i, label in enumerate(("自动（P2P 直连优先）", *options)):
                relay_popup.add_radiobutton(label=label, variable=relay_choice, value=i, command=_sync_relay)
        if not options:
            return
        pending = state["relay_pending"]
        selected = state["relay_selected"]
        if not 0 <= selected <= len(options):
            selected = 0
        # Keep an unapplied choice across timer ticks. On completion or
        # immediate rejection, display only the confirmed selection.
        if changed or (not pending and (submitted or was_pending or selected != last_selection)):
            relay_choice.set(selected)
        was_pending, last_selection = pending, selected
        choice = relay_choice.get()
        enabled = state["relay_available"] and not pending
        relay_menu.configure(text=relay_popup.entrycget(choice, "label"),
                             state="normal" if enabled else "disabled")
        relay_switch.configure(text="切换中…" if pending else "切换线路",
                               state="normal" if enabled and choice != selected else "disabled")
        hint = "正在切换线路…" if pending else "当前连接暂不支持切换线路。"
        if enabled:
            hint = "当前设置 · " + relay_popup.entrycget(selected, "label")
        status = state["relay_status"] or hint
        if enabled and not selected and state["no_alternate"]:
            status += "\n自动换线需在两端启用至少两个不同的中继节点。"
        relay_status.configure(text=status)

    hdr_row = tk.Frame(pad, bg=BG)
    hdr_row.pack(fill="x")
    hdr_row.columnconfigure((0, 1), weight=1, uniform="hdr")
    hdr_hint = tk.Label(pad, name="hdr_status", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8), justify="left",
                        wraplength=min(480, max(240, win.winfo_screenwidth() - 90)))
    hdr_hint.pack(anchor="w", pady=(4, 8))

    def _toggle(compatibility=False):
        state.update(submit({"op": "hdr", "cpu": compatibility}) or {"hdr_pending": True})
        _sync_hdr()

    hdr_button = tk.Button(hdr_row, name="hdr", command=_toggle, bg=PRIMARY, fg="white",
                           activebackground=PRIMARY, activeforeground="white",
                           relief="flat", font=("Microsoft YaHei UI", 9, "bold"), pady=6)
    hdr_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
    cpu_button = tk.Button(hdr_row, name="hdr_cpu", command=lambda: _toggle(True), bg=CARD, fg=TEXT,
                           relief="flat", font=("Microsoft YaHei UI", 9), pady=6)
    cpu_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))

    def _sync_hdr():
        mode = state["hdr_mode"]
        supported = mode in _HDR_MODES
        pending = state["hdr_pending"]
        control_state = "normal" if supported and not pending else "disabled"
        action = "关闭" if mode in ("sdr", "software") else "开启"
        hdr_button.configure(text="正在切换…" if pending else action + " HDR → SDR", state=control_state)
        cpu_button.configure(text="改用 GPU 转换" if mode == "software" else "CPU 兼容转换", state=control_state)
        hdr_hint.configure(text=(state["hdr_detail"] + "\n仅本次连接有效。CPU 兼容转换占用较高。")
                           if supported else "请升级被控端后使用 HDR 转 SDR。")

    status_timer = None

    def _sync_status():
        # Keep unsubmitted fields intact while updating live diagnostics.
        state.update(status())
        _sync_relay()
        _sync_hdr()
        latency.configure(text=state["latency"])
        quality_hint.configure(text=state.get("quality_hint", ""))
        _sync_frames()
        if state.get("office_available"):
            rate = state.get("office_rate")
            if state.get("office_active") and rate:
                label = f"✓ 4K 办公高清   ·   HEVC 60 帧   ·   当前目标 {rate} Mbps"
            else:
                label = "启用 4K 办公高清   ·   HEVC 60 帧   ·   基础 30 Mbps"
            office.configure(text=label)
            if not office.winfo_manager():
                office.pack(after=frame_panel, fill="x", pady=(0, 8))
        elif office.winfo_manager():
            office.pack_forget()

    def _poll_status():
        nonlocal status_timer, theme, next_theme_check
        now = time.monotonic()
        if now >= next_theme_check:
            next_theme_check = now + 1.0
            selected = read_theme()
            if selected != theme:
                apply_theme(win, selected)
                theme = selected
        try:
            _sync_status()
        except (OSError, EOFError, TimeoutError, ValueError):
            win.destroy()
            return
        status_timer = win.after(250, _poll_status)

    def _cancel_status_timer(event):
        nonlocal _sync_relay, _poll_status, status_timer
        if event.widget is not win:
            return
        # Break callback cycles now, while Tk variables and commands
        # can still be disposed by their owning thread.
        _sync_relay = _poll_status = None
        if status_timer is not None:
            win.after_cancel(status_timer)
            status_timer = None

    win.bind("<Destroy>", _cancel_status_timer, add="+")
    _sync_status()

    def _row(label_txt: str):
        r = tk.Frame(pad, bg=BG)
        r.pack(fill="x", pady=4)
        tk.Label(r, text=label_txt, bg=BG, fg="#cbd5e1", font=("Microsoft YaHei UI", 9), width=11, anchor="w").pack(side="left")
        return r

    # Monitor
    r_mon = _row("显示屏幕")
    monitors = initial["monitors"]
    mon_opts = [m.get("name", f"显示器 {i+1}") if isinstance(m, dict) else f"显示器 {i+1}"
                for i, m in enumerate(monitors)] or ["当前显示器"]
    current_monitor = int(vc.get("monitor_index", 0))
    cur_index = current_monitor if 0 <= current_monitor < len(mon_opts) else 0
    var_mon = tk.StringVar(master=win, value=mon_opts[cur_index])

    # Resolution
    controller_size = initial["controller_size"]
    remote_label = "被控端原始分辨率"
    fit_label = "适配控制端"
    if all(controller_size):
        fit_label += f" ({controller_size[0]}×{controller_size[1]})"
    res_map = {
        remote_label: NATIVE, fit_label: None,
        "2K (2560×1440)": (2560, 1440), "1080p (1920×1080)": (1920, 1080),
        "720p (1280×720)": (1280, 720),
    }
    cur_wh = (int(vc.get("width", 0)), int(vc.get("height", 0)))
    if cur_wh not in res_map.values():
        res_map[f"当前 ({cur_wh[0]}×{cur_wh[1]})"] = cur_wh
    cur_res_label = (fit_label if initial["mode"] == "controller" else
                     next(k for k, v in res_map.items() if v == cur_wh))
    r_res = _row("串流分辨率")
    var_res = tk.StringVar(master=win, value=cur_res_label)
    size_hint = tk.Label(pad, bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8))

    def _selected_size():
        index = mon_opts.index(var_mon.get()) if monitors else current_monitor
        dimensions = res_map[var_res.get()]
        if dimensions is None:
            dimensions = stream_size("controller", monitors, index, controller_size)
        return index, dimensions

    def _preview_size(_=None):
        _, (w, h) = _selected_size()
        label = f"{w}×{h}" if w and h else "被控端原画"
        if var_res.get() == fit_label and (not monitors or not all(controller_size)):
            label = "屏幕信息不足，使用原画"
        size_hint.configure(text=f"本次串流 {label}  ·  被控端桌面分辨率不变")

    om_mon = tk.OptionMenu(r_mon, var_mon, *mon_opts, command=_preview_size)
    om_mon.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat", activebackground=CARD)
    om_mon.pack(side="right", fill="x", expand=True)
    om_res = tk.OptionMenu(r_res, var_res, *res_map.keys(), command=_preview_size)
    om_res.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
    om_res.pack(side="right", fill="x", expand=True)
    _preview_size()
    size_hint.pack(anchor="w", pady=(0, 4))

    # Codec
    codec_map = {"H.264 (极速兼容)": "h264", "HEVC / H.265 (省流超清)": "hevc", "AV1 (RTX 40系新锐)": "av1"}
    cur_c = str(vc.get("codec", "h264"))
    cur_c_lbl = next((k for k, v in codec_map.items() if v == cur_c), "H.264 (极速兼容)")
    r_cod = _row("编码格式")
    var_cod = tk.StringVar(master=win, value=cur_c_lbl)
    om_cod = tk.OptionMenu(r_cod, var_cod, *codec_map.keys())
    om_cod.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
    om_cod.pack(side="right", fill="x", expand=True)

    # FPS
    r_fps = _row("目标帧率")
    var_fps = tk.StringVar(master=win, value=str(vc.get("fps", 60)))
    om_fps = tk.OptionMenu(r_fps, var_fps, "30", "60", "90", "120")
    om_fps.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
    om_fps.pack(side="right", fill="x", expand=True)

    # Bitrate slider
    r_br = _row("码率 (Mbps)")
    var_br = tk.IntVar(master=win, value=max(2, min(120, int(vc.get("bitrate_mbps", 15)))))
    lbl_br = tk.Label(r_br, text=f"{var_br.get()} M", bg=BG, fg=ACCENT, font=("Consolas", 10, "bold"), width=5)
    lbl_br.pack(side="right")
    sc = tk.Scale(
        r_br, from_=2, to=120, orient="horizontal", variable=var_br, showvalue=False,
        bg=BG, fg=TEXT, troughcolor=INPUT_BG, highlightthickness=0,
        command=lambda v: lbl_br.configure(text=f"{int(float(v))} M"),
    )
    sc.pack(side="right", fill="x", expand=True)

    # Chroma
    r_chr = _row("色彩锐度")
    var_chr = tk.StringVar(master=win, value="4:4:4 文字锐利" if vc.get("chroma") == "444" else "4:2:0 游戏推荐")
    om_chr = tk.OptionMenu(r_chr, var_chr, "4:2:0 游戏推荐", "4:4:4 文字锐利")
    om_chr.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
    om_chr.pack(side="right", fill="x", expand=True)

    # Cursor mode (eliminates double cursor / ghosting!)
    r_cur = _row("鼠标光标")
    cur_mode_single = "🚀 极速零延迟单光标（无拖影·推荐）"
    cur_mode_remote = "🎮 仅远端画面光标（隐藏本地光标）"
    var_cur = tk.StringVar(master=win, value=cur_mode_remote if vc.get("draw_mouse") else cur_mode_single)
    om_cur = tk.OptionMenu(r_cur, var_cur, cur_mode_single, cur_mode_remote)
    om_cur.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
    om_cur.pack(side="right", fill="x", expand=True)

    # Audio toggle
    var_aud = tk.BooleanVar(master=win, value=initial["audio"])
    tk.Checkbutton(
        pad, text="开启远程电脑声音（Opus 低延迟音频）", variable=var_aud,
        bg=BG, fg="#cbd5e1", selectcolor=INPUT_BG, activebackground=BG, font=("Microsoft YaHei UI", 9),
    ).pack(anchor="w", pady=(8, 8))

    def _apply(override: dict | None = None) -> None:
        if override:
            mode = "remote"
            payload = {"type": "set_video", **override}
        else:
            mon_idx, (w, h) = _selected_size()
            mode = "controller" if var_res.get() == fit_label else "remote"
            payload = {
                "type": "set_video",
                "monitor_index": mon_idx,
                "width": w,
                "height": h,
                "codec": codec_map[var_cod.get()],
                "fps": int(var_fps.get()),
                "bitrate_mbps": int(var_br.get()),
                "chroma": "444" if "4:4:4" in var_chr.get() else "420",
                "draw_mouse": (var_cur.get() == cur_mode_remote),
            }
        submit({"op": "apply", "video": payload, "preset": bool(override),
                "mode": mode, "audio": bool(var_aud.get())})
        win.destroy()

    tk.Button(
        pad, text="应用设置", command=_apply,
        bg=PRIMARY, fg="white", activebackground=PRIMARY, activeforeground="white",
        relief="flat", font=("Microsoft YaHei UI", 10, "bold"), pady=8, cursor="hand2",
    ).pack(fill="x", pady=(4, 10))

    # Quick presets
    prow = tk.Frame(pad, bg=BG)
    prow.pack(fill="x", pady=(0, 12))
    prow.columnconfigure((0, 1, 2), weight=1)
    tk.Button(prow, text="⚡ 极速原画\nHEVC·15M·60", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 15, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    tk.Button(prow, text="💎 超清原画\nHEVC·30M·60", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 30, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=2)
    tk.Button(prow, text="🌐 弱网原画\nHEVC·6M·30", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 30, "bitrate_mbps": 6, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=2, sticky="ew", padx=(4, 0))

    # Quick Shortcuts & Clipboard
    tk.Label(pad, text="快捷系统按键与剪贴板", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(2, 6))
    srow1 = tk.Frame(pad, bg=BG)
    srow1.pack(fill="x", pady=2)
    srow1.columnconfigure((0, 1, 2), weight=1)
    tk.Button(srow1, text="回桌面 Win+D", command=lambda: submit({"op": "desktop"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    tk.Button(srow1, text="任务管理器", command=lambda: submit({"op": "tasks"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=2)
    tk.Button(srow1, text="🔒 锁屏电脑", command=lambda: submit({"op": "lock"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=2, sticky="ew", padx=(4, 0))

    srow2 = tk.Frame(pad, bg=BG)
    srow2.pack(fill="x", pady=(4, 2))
    srow2.columnconfigure((0, 1), weight=1)

    def _push_clip() -> None:
        try:
            t = win.clipboard_get()
            if t:
                submit({"op": "copy", "text": t})
        except Exception:
            pass

    tk.Button(srow2, text="📋 发送本机剪贴板到远程", command=_push_clip, bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    tk.Button(srow2, text="📥 拉取远程剪贴板", command=lambda: submit({"op": "paste"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=(4, 0))

    tk.Label(pad, text="常用快捷键：F8 打开本菜单  |  F11 全屏  |  Ctrl+Shift+L 锁定FPS鼠标", bg=BG, fg="#64748b", font=("Microsoft YaHei UI", 8)).pack(side="bottom", pady=(10, 0))
    # Keep all controls reachable on a short screen or at high Windows DPI.
    win.update_idletasks()
    width = min(max(430, pad.winfo_reqwidth()), win.winfo_screenwidth() - 32)
    height = min(pad.winfo_reqheight(), win.winfo_screenheight() - 110)
    canvas.configure(width=width, height=height, scrollregion=(0, 0, width, pad.winfo_reqheight()))
    # Expanding the diagnostics can overflow even on a large screen.
    scroll = tk.Scrollbar(win, orient="vertical", command=canvas.yview)
    scroll.pack(side="right", fill="y")
    canvas.configure(yscrollcommand=scroll.set)
    win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-int(e.delta / 120), "units"))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content, width=e.width))
    pad.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.pack(fill="both", expand=True)
    win.resizable(False, False)
    theme = read_theme()
    apply_theme(win, theme)
    next_theme_check = time.monotonic() + 1.0
    status_timer = win.after(250, _poll_status)
    win.deiconify()
