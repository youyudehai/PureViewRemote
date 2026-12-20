"""Read-only Windows startup diagnostics. No changes to permissions or firewall rules."""
from __future__ import annotations

import ctypes
import sys

from mesh_runtime import process_elevated, using_fixed_path
from paths import is_frozen

_LAYERS = r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"


def admin_layers(exe: str) -> tuple[list[str], bool]:
    """Read only the current executable's explicit RunAsAdmin compatibility flags."""
    import winreg

    sources, complete = [], True
    for root, label in ((winreg.HKEY_CURRENT_USER, "当前用户"), (winreg.HKEY_LOCAL_MACHINE, "所有用户")):
        try:
            with winreg.OpenKey(root, _LAYERS) as key:
                flags, kind = winreg.QueryValueEx(key, exe)
            if kind == winreg.REG_SZ and "RUNASADMIN" in flags.upper().split():
                sources.append(label)
        except FileNotFoundError:
            pass
        except OSError:
            complete = False
    return sources, complete


def report(no_tun: bool) -> tuple[str, str, str]:
    """Return the header and actionable explanations for two unrelated OS dialogs."""
    if sys.platform != "win32" or not is_frozen():
        return ("当前为源码环境", "权限检查适用于 Windows 单文件版。", "源码版使用本地组件目录。")
    elevated = process_elevated()
    admin, complete = admin_layers(sys.executable)
    title = {True: "正在以管理员身份运行", False: "正在使用普通权限", None: "无法读取进程权限"}[elevated]
    if admin:
        hint = f"已检测到强制管理员启动（{'、'.join(admin)}）。"
    elif not complete:
        hint = "部分 Windows 兼容性设置无法读取。"
    else:
        hint = "未检测到当前 EXE 的强制管理员启动标记。"
    if no_tun:
        hint += " 默认免虚拟网卡模式无需提权。"
    else:
        hint += " 当前虚拟网卡模式可能需要管理员权限。"
    hint += ("\n\n如每次都出现 UAC，请在 EXE 属性 → 兼容性中检查「以管理员身份运行此程序」。"
             "也请检查快捷方式 → 属性 → 快捷方式 → 高级。"
             "使用普通权限时，取消对应勾选，从托盘退出再重新打开。")
    if elevated:
        mesh = "当前进程已提升权限，为安全起见仅使用本次解压的组件。使用普通权限可复用固定目录。"
    elif using_fixed_path() is True:
        mesh = "EasyTier 已校验，同版本组件复用当前用户的固定目录。"
    elif using_fixed_path() is False:
        mesh = "当前无法安全复用固定目录，已使用临时组件。防火墙可能再次询问。"
    else:
        mesh = "EasyTier 尚未完成初始化。"
    mesh += "\n首次使用或组件更新后，Windows 可能询问联网权限。请按需选择可信网络。"
    return title, hint, mesh


def open_properties(hwnd: int) -> bool:
    """Let Windows display the real property sheet, only on an explicit click."""
    if sys.platform != "win32" or not is_frozen():
        return False
    try:
        show = ctypes.WinDLL("shell32", winmode=0x800).SHObjectProperties
        show.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p)
        show.restype = ctypes.c_int
        return bool(show(hwnd, 0x0002, sys.executable, None))  # SHOP_FILEPATH
    except (AttributeError, OSError):
        return False
