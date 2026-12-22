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
    BG, PAPER, CARD, BORDER, INPUT_BG = "#0b101c", "#131c2d", "#1e2a41", "#293751", "#0d1525"
    TEXT, MUTED, ACCENT, TINT, PRIMARY = "#f1f5ff", "#9daec8", "#96b7ff", "#2a3e65", "#315be9"
    from appearance import read_theme, apply_theme

    scale = max(1.0, win.winfo_fpixels("1i") / 96.0)

    def px(value):
        return round(value * scale)

    font = ("Microsoft YaHei UI", 9)
    small = ("Microsoft YaHei UI", 8)
    bold = (*font, "bold")
    wide = win.winfo_screenwidth() >= px(814)
    width = min(px(776 if wide else 416), win.winfo_screenwidth() - px(52))
    margin = px(16 if width >= px(380) else 10)
    inner = width - margin * 2
    column = (inner - px(12)) // 2 if wide else inner
    wrap = column - px(34)
    button = dict(bg=CARD, fg=TEXT, activebackground=TINT, activeforeground=ACCENT,
                  cursor="hand2", relief="flat", bd=0, highlightthickness=0, pady=px(7), font=font)
    primary = dict(button, bg=PRIMARY, fg="white", activebackground="#224ccc", activeforeground="white", font=bold)

    win.title("PureView 画质与快捷控制")
    win.configure(bg=BG)
    win.withdraw()
    win.attributes("-topmost", True)
    for control in ("Button", "Checkbutton", "Menubutton", "Menu"):
        win.option_add(f"*{control}.activeForeground", TEXT)
        win.option_add(f"*{control}.activeBackground", CARD)
    win.option_add("*Menu.foreground", TEXT)
    win.option_add("*Menu.background", INPUT_BG)

    win.option_add("*Menu.font", font)
    canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
    pad = tk.Frame(canvas, bg=BG, padx=margin, pady=px(14))
    content = canvas.create_window(0, 0, anchor="nw", window=pad)

    title = tk.Frame(pad, bg=BG)
    title.pack(fill="x", pady=(0, px(12)))
    tk.Label(title, text="F8", bg=PRIMARY, fg="white", font=("Segoe UI", 10, "bold"),
             padx=px(7), pady=px(3)).pack(side="left", padx=(0, px(9)))
    tk.Label(title, text="远控设置", bg=BG, fg=TEXT, font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
    quality_hint = tk.Label(title, bg=BG, fg=MUTED, font=font, wraplength=inner // 2)
    quality_hint.pack(side="right")

    vc = initial["video"]
    state = {}

    # Keep the live readings visible without dedicating half the panel to explanations.
    frame_panel = tk.Frame(pad, bg=PAPER, padx=px(12), pady=px(5))
    frame_panel.pack(fill="x", pady=(0, px(10)))
    readings = tk.Frame(frame_panel, bg=PAPER)
    readings.pack(fill="x")
    latency = tk.Label(readings, name="latency", bg=PAPER, fg="#59dcb1", font=font,
                       justify="left", anchor="w", wraplength=wrap)
    latency.pack(side="left" if wide else "top", fill="x")
    frame_details = tk.Label(frame_panel, name="frame_details", bg=PAPER, fg=MUTED,
                             font=font, justify="left", anchor="w", wraplength=inner - px(30), pady=px(6))

    def _sync_frames():
        summary = PresentationSummary(**state["summary"])
        expanded = bool(frame_details.winfo_manager())
        first, _, detail = state["latency"].partition("\n")
        latency.configure(text=first)
        frame_summary.configure(text=summary.button_text(expanded))
        if expanded:
            frame_details.configure(text=(detail + "\n" + summary.details(state["hot_bitrate"])).strip())

    def _toggle_frames():
        if frame_details.winfo_manager():
            frame_details.pack_forget()
        else:
            frame_details.pack(fill="x")
        _sync_frames()

    frame_summary = tk.Button(readings, name="frame_summary", bg=PAPER, fg=ACCENT, bd=0,
                              font=font, cursor="hand2", relief="flat", highlightthickness=0,
                              anchor="w", wraplength=wrap, padx=0, pady=px(4), command=_toggle_frames)
    frame_summary.pack(side="right" if wide else "top", fill="x")

    def _office():
        submit({"op": "office"})
        win.destroy()

    office = tk.Button(pad, name="office", command=_office, wraplength=inner - px(18),
                       **dict(button, bg=TINT, fg=ACCENT, font=bold, activebackground=CARD))

    # Use the same controls in a single stack on narrower or highly scaled screens.
    body = tk.Frame(pad, bg=BG)
    body.pack(fill="x")
    body.columnconfigure(0, weight=1, uniform="panel")
    if wide:
        body.columnconfigure(1, weight=1, uniform="panel")
    form = tk.Frame(body, name="video_form", bg=PAPER, padx=px(14), pady=px(12))
    form.grid(row=0, column=0, sticky="nsew", padx=(0, px(6) if wide else 0))
    session = tk.Frame(body, name="session", bg=BG)
    session.grid(row=0 if wide else 1, column=1 if wide else 0, sticky="nsew",
                 padx=(px(6) if wide else 0, 0), pady=(0 if wide else px(12), 0))

    def _section(parent, heading, caption=""):
        line = tk.Frame(parent, bg=PAPER)
        line.pack(fill="x", pady=(0, px(8)))
        label = tk.Label(line, text=heading, font=("Microsoft YaHei UI", 11, "bold"), bg=PAPER, fg=TEXT)
        label.pack(side="left")
        if caption:
            tk.Label(line, text=caption, font=small, bg=PAPER, fg=MUTED).pack(side="right")
        return label

    def _divider(parent):
        tk.Frame(parent, bg=BORDER, height=1).pack(fill="x", pady=px(10))

    _section(form, "画面设置")
    live = tk.Frame(session, bg=PAPER, padx=px(14), pady=px(12))
    live.pack(fill="x")
    live_heading = _section(live, "HDR 转换", "检测到 HDR 时恢复偏好")

    # This selector commits independently of the video/audio form.
    relay_box = tk.Frame(live, name="relay_settings", bg=PAPER)
    relay_box.columnconfigure(0, weight=1)
    relay_menu = tk.Menubutton(relay_box, name="relay_menu", indicatoron=True, width=1,
                               anchor="w", bg=INPUT_BG, fg=TEXT, disabledforeground=MUTED, cursor="hand2",
                               font=font, relief="flat", bd=0, padx=px(7), pady=px(7))
    relay_menu.grid(row=0, column=0, sticky="ew")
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
                             disabledforeground=MUTED, padx=px(12), **button)
    relay_switch.grid(row=0, column=1, sticky="ew", padx=(px(8), 0))
    relay_status = tk.Label(relay_box, name="relay_status", bg=PAPER, fg=MUTED, justify="left",
                            anchor="w", wraplength=wrap - px(84), font=small)
    relay_status.grid(row=1, column=0, sticky="ew", pady=(px(5), px(2)))

    def _toggle_relay_help():
        if relay_hint.winfo_manager():
            relay_hint.grid_remove()
            relay_help.configure(text="线路说明  ▾")
        else:
            relay_hint.grid()
            relay_help.configure(text="收起说明  ▴")

    relay_help = tk.Button(relay_box, name="relay_help", text="线路说明  ▾", command=_toggle_relay_help,
                           **dict(button, bg=PAPER, fg=ACCENT, font=small, padx=0, pady=px(2)))
    relay_help.grid(row=1, column=1, sticky="e", pady=(px(5), px(2)))
    relay_hint = tk.Label(relay_box, name="relay_hint", bg=PAPER, fg=MUTED, justify="left",
                          anchor="w", wraplength=wrap, font=small,
                          text="优先直连，按延迟、丢包和流畅度选择中继。\n"
                               "中继连接后会尝试上次选定且仍启用的节点。\n"
                               "切换需双方 v1.5.2 及以上，未启用的节点仅本次连接有效。\n"
                               "上海电信公共节点需在被控端启用。")
    relay_hint.grid(row=2, column=0, columnspan=2, sticky="ew")
    relay_hint.grid_remove()
    tk.Frame(relay_box, bg=BORDER, height=1).grid(row=3, column=0, columnspan=2, sticky="ew", pady=px(10))

    def _sync_relay(*, submitted=False):
        nonlocal relay_items, last_selection, was_pending
        options = tuple(state["relay_options"])
        changed = relay_items != options
        if changed:
            relay_items = options
            relay_popup.unpost()
            relay_popup.delete(0, "end")
            live_heading.configure(text="线路与色彩" if options else "HDR 转换")
            if not options:
                relay_box.pack_forget()
                return
            relay_box.pack(fill="x", before=hdr_row)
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
            hint = ("当前设置 · " + relay_popup.entrycget(selected, "label")
                    if selected or choice else "直连不可用时自动选择中继")
        status = state["relay_status"] or hint
        if enabled and not selected and state["no_alternate"]:
            status += "\n自动换线需在两端启用至少两个不同的中继节点。"
        relay_status.configure(text=status)

    hdr_row = tk.Frame(live, bg=PAPER)
    hdr_row.pack(fill="x")
    hdr_row.columnconfigure((0, 1), weight=1, uniform="hdr")
    hdr_hint = tk.Label(live, name="hdr_status", bg=PAPER, fg=MUTED, font=small, justify="left",
                        anchor="w", wraplength=wrap)
    hdr_hint.pack(fill="x", pady=(px(5), 0))

    def _toggle(compatibility=False):
        state.update(submit({"op": "hdr", "cpu": compatibility}) or {"hdr_pending": True})
        _sync_hdr()

    hdr_button = tk.Button(hdr_row, name="hdr", command=_toggle, disabledforeground=MUTED,
                           **dict(button, fg=ACCENT, bg=TINT, activebackground=CARD))
    hdr_button.grid(row=0, column=0, sticky="ew", padx=(0, px(4)))
    cpu_button = tk.Button(hdr_row, name="hdr_cpu", command=lambda: _toggle(True),
                           disabledforeground=MUTED, **button)
    cpu_button.grid(row=0, column=1, sticky="ew", padx=(px(4), 0))

    def _sync_hdr():
        mode = state["hdr_mode"]
        supported = mode in _HDR_MODES
        pending = state["hdr_pending"]
        control_state = "normal" if supported and not pending else "disabled"
        action = "关闭" if mode in ("sdr", "software") else "开启"
        hdr_button.configure(text="正在切换…" if pending else action + " HDR → SDR", state=control_state)
        cpu_button.configure(text="改用 GPU 转换" if mode == "software" else "CPU 兼容转换", state=control_state)
        hdr_hint.configure(text=(state["hdr_detail"] + "\nCPU 兼容转换占用较高。")
                           if supported else "请升级被控端后使用 HDR 转 SDR。")

    status_timer = None

    def _sync_status():
        # Keep unsubmitted fields intact while updating live diagnostics.
        state.update(status())
        _sync_relay()
        _sync_hdr()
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
                office.pack(after=frame_panel, fill="x", pady=(0, px(10)))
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
        row = tk.Frame(form, bg=PAPER)
        # Changing relay messages on the right must not move the slider under the pointer.
        row.pack(fill="x", pady=px(6 if wide else 4))
        tk.Label(row, text=label_txt, bg=PAPER, fg="#cbd5e1", font=font, width=10, anchor="w").pack(side="left")
        return row

    def _select(row, var, options, command=None):
        menu = tk.OptionMenu(row, var, *options, command=command)
        menu.configure(bg=INPUT_BG, fg=TEXT, font=font, relief="flat", bd=0, width=1, anchor="w",
                       padx=px(8), pady=px(6), highlightthickness=1, highlightbackground=BORDER,
                       highlightcolor=ACCENT, activebackground=CARD, cursor="hand2")
        menu.pack(side="right", fill="x", expand=True)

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
    size_hint = tk.Label(form, bg=PAPER, fg=MUTED, font=small, wraplength=wrap)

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
        size_hint.configure(text=f"串流 {label}  ·  不改变桌面分辨率")

    _select(r_mon, var_mon, mon_opts, _preview_size)
    _select(r_res, var_res, res_map.keys(), _preview_size)
    _preview_size()
    size_hint.pack(anchor="e", pady=(0, px(4)))

    codec_map = {"H.264": "h264", "HEVC / H.265": "hevc", "AV1": "av1"}
    cur_c = str(vc.get("codec", "h264"))
    cur_c_lbl = next((k for k, v in codec_map.items() if v == cur_c), "H.264")
    var_cod = tk.StringVar(master=win, value=cur_c_lbl)
    _select(_row("编码格式"), var_cod, codec_map.keys())

    var_fps = tk.StringVar(master=win, value=str(vc.get("fps", 60)))
    _select(_row("目标帧率"), var_fps, ("30", "60", "90", "120"))

    var_chr = tk.StringVar(master=win, value="4:4:4 文字锐利" if vc.get("chroma") == "444" else "4:2:0 游戏推荐")
    _select(_row("色彩采样"), var_chr, ("4:2:0 游戏推荐", "4:4:4 文字锐利"))

    # Dragging is a local edit. Send only after the user applies the form.
    r_br = _row("视频码率")
    var_br = tk.IntVar(master=win, value=max(2, min(120, int(vc.get("bitrate_mbps", 15)))))
    lbl_br = tk.Label(r_br, text=f"{var_br.get()} Mbps", bg=PAPER, fg=ACCENT, font=bold, width=9, anchor="e")
    lbl_br.pack(side="right")
    sc = tk.Scale(
        r_br, from_=2, to=120, orient="horizontal", variable=var_br, showvalue=False,
        bg=PRIMARY, activebackground=PRIMARY, fg=TEXT, troughcolor=CARD, highlightthickness=0,
        borderwidth=0, sliderrelief="flat", width=px(10), sliderlength=px(18), cursor="hand2",
        command=lambda v: lbl_br.configure(text=f"{int(float(v))} Mbps"),
    )
    sc.pack(side="right", fill="x", expand=True)

    _divider(form)
    _section(form, "光标与声音")
    cur_mode_single = "本地单光标（推荐）"
    cur_mode_remote = "远端光标（隐藏本地）"
    var_cur = tk.StringVar(master=win, value=cur_mode_remote if vc.get("draw_mouse") else cur_mode_single)
    _select(_row("鼠标光标"), var_cur, (cur_mode_single, cur_mode_remote))

    var_aud = tk.BooleanVar(master=win, value=initial["audio"])
    tk.Checkbutton(
        form, text="播放远端声音  ·  Opus", variable=var_aud, cursor="hand2",
        bg=PAPER, fg=TEXT, selectcolor=INPUT_BG, activebackground=PAPER, font=font,
        highlightbackground=PAPER, highlightcolor=ACCENT,
    ).pack(anchor="w", pady=(px(6), 0))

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

    quick = tk.Frame(session, bg=PAPER, padx=px(14), pady=px(12))
    quick.pack(fill="both", expand=True, pady=(px(12), 0))

    def _actions(parent, actions):
        row = tk.Frame(parent, bg=PAPER)
        row.pack(fill="both", expand=True)
        row.rowconfigure(0, weight=1)
        for i, (label, command) in enumerate(actions):
            row.columnconfigure(i, weight=1, uniform="actions")
            tk.Button(row, text=label, command=command, padx=0, **button).grid(
                row=0, column=i, sticky="nsew", padx=(px(3) if i else 0, px(3) if i + 1 < len(actions) else 0))

    def _preset(rate, fps):
        _apply({"codec": "hevc", "width": 0, "height": 0, "fps": fps, "bitrate_mbps": rate, "chroma": "420"})

    _section(quick, "原画预设", "HEVC  ·  点击即应用")
    _actions(quick, (
        ("流畅\n15M · 60 帧", lambda: _preset(15, 60)),
        ("超清\n30M · 60 帧", lambda: _preset(30, 60)),
        ("弱网\n6M · 30 帧", lambda: _preset(6, 30)),
    ))
    _divider(quick)
    _section(quick, "快捷操作")
    _actions(quick, (
        ("回到桌面", lambda: submit({"op": "desktop"})),
        ("任务管理器", lambda: submit({"op": "tasks"})),
        ("锁定电脑", lambda: submit({"op": "lock"})),
    ))

    def _push_clip() -> None:
        try:
            t = win.clipboard_get()
            if t:
                submit({"op": "copy", "text": t})
        except Exception:
            pass

    tk.Frame(quick, bg=PAPER, height=px(6)).pack(fill="x")
    _actions(quick, (
        ("发送本机剪贴板", _push_clip),
        ("获取远端剪贴板", lambda: submit({"op": "paste"})),
    ))

    def _files():
        submit({"op": "files"})
        win.destroy()

    # A fixed footer keeps the only form submit action reachable at any DPI.
    footer = tk.Frame(win, name="footer", bg=PAPER, padx=margin, pady=px(11))
    footer.pack(side="bottom", fill="x")
    tk.Button(footer, text="文件收发" + ("  Ctrl+Shift+F" if wide else ""),
              command=_files, padx=px(10), **button).pack(side="left", padx=(0, px(8)))
    tk.Button(footer, text="应用设置", command=_apply, padx=px(23), **primary).pack(side="right")
    tk.Button(footer, text="关闭", command=win.destroy, padx=px(18), **button).pack(
        side="right", padx=(0, px(8)))
    tk.Label(footer if wide else pad, text="F11  全屏      Ctrl+Shift+L  锁定 FPS 鼠标",
             bg=PAPER if wide else BG, fg=MUTED, font=small).pack(
        side="left" if wide else "top", pady=(0 if wide else px(10), 0))
    win.bind("<Escape>", lambda _event: win.destroy())

    win.update_idletasks()
    height = min(pad.winfo_reqheight(), win.winfo_screenheight() - footer.winfo_reqheight() - px(80))
    win.geometry(f"{width}x{height + footer.winfo_reqheight()}")
    canvas.configure(width=width, height=height, scrollregion=(0, 0, width, pad.winfo_reqheight()))
    scroll = tk.Scrollbar(win, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scroll.set)
    canvas.pack(fill="both", expand=True)

    def _resize_content(_event):
        canvas.configure(scrollregion=canvas.bbox("all"))
        if pad.winfo_height() > height:
            if not scroll.winfo_manager():
                scroll.pack(side="right", fill="y", before=canvas)
        elif scroll.winfo_manager():
            scroll.pack_forget()

    win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-int(e.delta / 120), "units"))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content, width=e.width))
    pad.bind("<Configure>", _resize_content)
    win.resizable(False, False)
    theme = read_theme()
    apply_theme(win, theme)
    next_theme_check = time.monotonic() + 1.0
    status_timer = win.after(250, _poll_status)
    win.deiconify()
