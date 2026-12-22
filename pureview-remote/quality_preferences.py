"""Local Windows viewer choices. Never store a live session or host config."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from config import VideoConfig
from stream_size import NATIVE, RESOLUTION_MODES, stream_size

OFFICE = dict(codec="hevc", preset="hq", chroma="420", fps=60, bitrate_mbps=30, draw_mouse=False)
FIELDS = frozenset(OFFICE) | {"width", "height", "monitor_index"}
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quality-save")
log = logging.getLogger("pureview.viewer")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def display_key(monitor: dict) -> str:
    # An index alone can point at a different monitor after a hardware change.
    if (not isinstance(monitor, dict) or type(monitor.get("index")) is not int
            or not isinstance(monitor.get("device"), str) or not monitor["device"]):
        return ""
    return fingerprint(json.dumps([monitor["index"], monitor["device"], monitor.get("name")]))


def _local_settings(obj) -> dict:
    flags = {"audio", "fullscreen", "locked", "maximized"}
    if not isinstance(obj, dict) or obj.keys() - flags - {"window", "relay", "hdr"}:
        raise ValueError
    if any(type(obj[k]) is not bool for k in flags & obj.keys()):
        raise ValueError
    if "window" in obj:
        size = obj["window"]
        if (not isinstance(size, list) or len(size) != 2
                or any(type(n) is not int or not 120 <= n <= 32768 for n in size)):
            raise ValueError
    if "relay" in obj and not re.fullmatch("[0-9a-f]{64}", obj["relay"]):
        raise ValueError
    hdr = obj.get("hdr", {})
    if (not isinstance(hdr, dict) or len(hdr) > 8 or
            any(not re.fullmatch("[0-9a-f]{64}", key) or mode not in ("sdr", "software", "off")
                for key, mode in hdr.items())):
        raise ValueError
    return dict(obj)


@dataclass(frozen=True)
class Choice:
    mode: str = "remote"
    # No explicit encoder settings means prefer Office on capable 4K direct links.
    values: dict = field(default_factory=dict)
    local: dict = field(default_factory=dict)

    @property
    def automatic(self):
        return "codec" not in self.values

    def with_size(self, mode: str) -> Choice:
        values = dict(self.values)
        if not self.automatic:
            values.update(width=0, height=0)
        return Choice(mode, values, self.local)

    def desired(self, current: dict, monitors: list, controller: tuple, office: bool) -> dict:
        changes = self.values.copy()
        index = changes.get("monitor_index", current["monitor_index"])
        if type(index) is not int or not 0 <= index < len(monitors):
            changes.pop("monitor_index", None)
            index = 0
            if monitors:
                changes["monitor_index"] = 0
        if self.mode == "controller":
            w, h = stream_size(self.mode, monitors, index, controller)
        elif self.automatic:
            w, h = NATIVE
        else:
            w, h = changes["width"], changes["height"]
        changes.update(width=w, height=h)
        if self.automatic and office and (w, h) == NATIVE:
            changes.update(OFFICE)
        return changes

    @classmethod
    def parse(cls, obj) -> Choice:
        if (not isinstance(obj, dict) or set(obj) - {"local"} != {"mode", "values"}
                or obj["mode"] not in RESOLUTION_MODES):
            raise ValueError
        video = obj["values"]
        if not isinstance(video, dict) or not (video.keys() <= {"monitor_index"} or video.keys() == FIELDS):
            raise ValueError
        defaults = VideoConfig()
        if any(type(getattr(defaults, k)) is not type(v) for k, v in video.items()):
            raise ValueError
        clean = VideoConfig(**video).sanitize()
        if (any(getattr(clean, k) != v for k, v in video.items()) or clean.monitor_index >= 64
                or ((clean.width or clean.height) and (clean.width < 320 or clean.height < 240))):
            raise ValueError
        return cls(obj["mode"], dict(video), _local_settings(obj.get("local", {})))


def for_device(root: Path, device_id: str) -> Path | None:
    if not isinstance(device_id, str) or not re.fullmatch("[A-Z0-9]{4,32}", device_id):
        return None
    name = hashlib.sha256(device_id.encode("ascii")).hexdigest()
    return root / "viewer-quality" / (name + ".json")


def load(path: Path | None) -> Choice:
    if path is not None:
        try:
            with path.open("rb") as source:
                data = source.read(2049)
            if len(data) <= 2048:
                return Choice.parse(json.loads(data))
        except (OSError, RecursionError, ValueError, TypeError):
            pass
    return Choice()


def _write(path: Path, data: str) -> bool:
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
        tmp.replace(path)
        return True
    except OSError:
        log.warning("Cannot save local viewer quality preference")
        if tmp:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def save(path: Path, choice: Choice):
    # Serialize a snapshot before queueing. A single worker preserves click
    # order and drains on normal process exit without blocking SDL or UDP.
    data = {"mode": choice.mode, "values": choice.values}
    if choice.local:
        data["local"] = choice.local
    Choice.parse(data)
    return _writer.submit(_write, path, json.dumps(data, separators=(",", ":")))
