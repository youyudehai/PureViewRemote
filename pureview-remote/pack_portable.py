"""Pack PureView Remote into a single portable dual-role ZIP ready to send to another Windows PC."""

from __future__ import annotations

import zipfile
from pathlib import Path

from config import BASE_DIR, AppConfig
from easytier_mgr import find_easytier_binaries
from network_info import get_network_info
from tls_cert import ensure_tls_cert, get_cert_spki_pin

DIST_DIR = BASE_DIR / "dist"
ZIP_NAME = "PureView-Remote-双端便携包.zip"

_EXCLUDE_DIRS = {"__pycache__", "certs", "dist", "tests", ".git", ".venv"}
_EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".log"}


def build_portable_zip(output_path: Path | None = None) -> Path:
    """Initialize shared config + host TLS SPKI fingerprint and build a clean portable ZIP."""
    cfg = AppConfig.load()

    # Ensure host TLS cert exists and record its public SPKI fingerprint in config.json
    # (Private key in certs/ is NEVER packed into the portable ZIP!)
    net = get_network_info(easytier_ip=cfg.easytier.target_ip, easytier_running=True)
    san_ips = list(net.all_ips())
    for extra in (cfg.easytier.ipv4, cfg.easytier.service_ip):
        if extra and extra not in san_ips:
            san_ips.append(extra)
    cert_path, _ = ensure_tls_cert(ips=san_ips, dns_names=net.all_dns_names())
    cfg.cert_spki_pin = get_cert_spki_pin(cert_path)
    cfg.save()

    core, _ = find_easytier_binaries()
    if core is None:
        raise RuntimeError("未找到 bin/easytier/easytier-core.exe，请先运行「下载EasyTier组件.bat」")

    out = output_path or (DIST_DIR / ZIP_NAME)
    out.parent.mkdir(parents=True, exist_ok=True)

    file_count = 0
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(BASE_DIR.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(BASE_DIR)
            if any(part in _EXCLUDE_DIRS for part in rel.parts):
                continue
            if path.suffix.lower() in _EXCLUDE_SUFFIXES:
                continue
            arcname = Path("PureView-Remote") / rel
            zf.write(path, arcname=str(arcname))
            file_count += 1

    size_mb = out.stat().st_size / (1024 * 1024)
    print("=" * 64)
    print("  [打包完成] PureView Remote 双端便携包已生成！")
    print("=" * 64)
    print(f"  压缩包路径 : {out}")
    print(f"  文件数量   : {file_count} 个  |  压缩包大小: {size_mb:.1f} MB")
    print(f"  共享网络名 : {cfg.easytier.network_name}")
    print(f"  共享连接码 : {cfg.pin}")
    print("-" * 64)
    print("  使用方式：")
    print("   1) 家里被控电脑：双击「1-被控端-启动家里电脑.bat」")
    print("   2) 把上面的 ZIP 发给另一台 Windows 电脑解压，")
    print("      双击「2-控制端-连接家里电脑.bat」即可零配置直接连接！")
    print("      （另一台电脑无需装 Python、无需装 EasyTier、无需管理员权限）")
    print("=" * 64)
    return out


if __name__ == "__main__":
    build_portable_zip()
