"""Local timings and real viewer widgets, with no network, hardware decoder or host."""
import ctypes
import os
import unittest
from unittest.mock import patch

import native_viewer as viewer
from native_viewer import sdl2, tk
from viewer_stats import PresentationSummary, ViewerStats


class ViewerStatsTests(unittest.TestCase):
    def test_fps_counts_current_window_but_percentiles_cover_ten_seconds(self):
        stats = ViewerStats()
        for i in range(60):
            now = 10 + i * 0.008 + (0.5 if i == 59 else 0)
            # Two slow decodes and two slow displays. Neither alone is 5%.
            ready = 0.020 if i < 2 else 0.003
            submit = 0.019 if 2 <= i < 4 else 0.002
            stats.presented(now, now - submit - ready, now - submit)
        summary = stats.sample(11, 1)
        self.assertEqual(summary.fps, 60)
        self.assertAlmostEqual(summary.interval_p95, 8)
        self.assertAlmostEqual(summary.longest_interval, 508)
        self.assertAlmostEqual(summary.ready_p95, 3)
        self.assertAlmostEqual(summary.submit_p95, 2)
        self.assertAlmostEqual(summary.local_p95, 22)
        self.assertEqual(stats.sample(12, 1).fps, 0)
        self.assertAlmostEqual(stats.summary.local_p95, 22)
        self.assertEqual(stats.sample(22, 1), PresentationSummary())
        stats.presented(23, 22.995, 22.997)
        self.assertAlmostEqual(stats.sample(23, 1).longest_interval, 12_028)

    def test_missing_or_reversed_timestamps_do_not_fabricate_local_costs(self):
        stats = ViewerStats()
        stats.presented(10, 0, 0)
        stats.presented(10.02, 10.01, 10)
        summary = stats.sample(11, 1)
        self.assertEqual(summary.fps, 2)
        self.assertAlmostEqual(summary.interval_p95, 20)
        self.assertIsNone(summary.local_p95)
        self.assertEqual(summary.title_suffix(), "")

    def test_hidden_window_does_not_become_a_long_stall(self):
        stats = ViewerStats()
        stats.presented(1, 0.9, 0.99)
        stats.reset()
        stats.presented(8, 7.994, 7.997)
        summary = stats.sample(8, 1)
        self.assertEqual(summary.fps, 1)
        self.assertIsNone(summary.longest_interval)
        self.assertAlmostEqual(summary.local_p95, 6)


class ViewerStatsIntegrationTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer.socket, "socket"),
              patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "", client_name="test")
        self.v.authenticated = True

    def test_sdl_title_excludes_splash_redraw_and_upload_or_copy_failures(self):
        v = self.v
        v._last_stat_ts = 10
        v._init_audio = v._rx_loop = lambda: None
        ticks = iter([(10, "splash"), (10.1, "frame"), (10.2, "redraw"),
                      (10.3, "upload_failed"), (10.4, "copy_failed"),
                      (10.5, "frame"), (11, "redraw"), (12, "redraw")])
        upload, copy = sdl2.SDL_UpdateTexture, sdl2.SDL_RenderCopy

        def tick(ptr, _timeout):
            stamp, action = next(ticks, (None, None))
            if stamp is None:
                ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents.type = sdl2.SDL_QUIT
                return 1
            clock.perf_counter.return_value = stamp
            update.side_effect = (lambda *args: -1) if action == "upload_failed" else upload
            render.side_effect = (lambda *args: -1) if action == "copy_failed" else copy
            if action not in ("splash", "redraw"):
                cost = 0.016 if action == "frame" else 0.075
                v._latest_frame = viewer.DecodedFrameSlot(
                    64, 48, "bgra", viewer.av.VideoFrame(64, 48, "bgra"),
                    received_at=stamp - cost, decoded_at=stamp - 0.003,
                )
                v._frame_dirty = True
            return 0

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "time") as clock,
            patch.object(sdl2, "SDL_WaitEventTimeout", tick),
            patch.object(sdl2, "SDL_UpdateTexture") as update,
            patch.object(sdl2, "SDL_RenderCopy") as render,
            patch.object(sdl2, "SDL_SetWindowTitle") as rename,
        ):
            self.assertEqual(v.run(), 0)
        titles = [c.args[1].decode() for c in rename.call_args_list]
        self.assertIn(" · 2 FPS · ", titles[-2])
        self.assertIn("本机处理 P95 16.0ms", titles[-2])
        self.assertIn(" · 0 FPS · ", titles[-1])
        self.assertAlmostEqual(v._viewer_stats.summary.longest_interval, 400)

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_f8_compact_and_expanded_metrics_on_short_screen(self):
        v = self.v
        v._hot_bitrate = True
        v._viewer_stats.presented(10, 9.994, 9.998)
        v._viewer_stats.presented(10.02, 10.014, 10.018)
        v._viewer_stats.sample(11, 1)

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def inspect(win):
            try:
                win.update()
                controls = list(widgets(win))
                by_name = {w.winfo_name(): w for w in controls}
                button, details = by_name["frame_summary"], by_name["frame_details"]
                self.assertIn("当前 RTT", by_name["latency"]["text"])
                self.assertIn("2 FPS", button["text"])
                self.assertIn("帧间隔 P95 20.0 ms", button["text"])
                self.assertFalse(details.winfo_ismapped())
                button.invoke()
                win.update_idletasks()
                self.assertTrue(details.winfo_ismapped())
                for text in ("最长帧间隔 20.0 ms", "本机处理 P95 6.0 ms", "转色 P95 4.0 ms",
                             "提交显示 P95 2.0 ms", "不含远端", "支持"):
                    self.assertIn(text, details["text"])
                canvas = next(w for w in controls if isinstance(w, tk.Canvas))
                self.assertLess(canvas.yview()[1], 1)
                canvas.yview_moveto(1)
                win.update_idletasks()
                self.assertEqual(canvas.yview()[1], 1)
                button.invoke()
                self.assertFalse(details.winfo_manager())
            finally:
                win.destroy()

        with (patch("appearance.read_theme", return_value="light"),
              patch.object(tk.Tk, "winfo_screenheight", return_value=540),
              patch.object(tk.Tk, "mainloop", inspect)):
            v._run_settings_tk()
