#!/usr/bin/env python3
"""在 Windows VMware 客户机内部强制设置主显示器分辨率。

本脚本没有图形界面，所有操作都通过命令行完成。整体执行策略如下：

1. 首先确认当前系统确实具有 VMware BIOS 或 VMware 虚拟显卡驱动特征，
   防止用户误在物理开发主机上执行真实的分辨率修改。
2. 默认优先调用 VMware Tools 自带的 ``VMwareResolutionSet.exe``。这个工具
   能让 VMware 虚拟显卡接受 Windows 设置页面中未直接列出的分辨率。
3. VMware Tools 后端不可用时，回退到 Windows ``ChangeDisplaySettingsExW``。
   Win32 后端只能切换显卡驱动已经支持的模式，不能创建一个全新的显示模式。
4. 修改命令返回成功后，再使用 ``EnumDisplaySettingsW`` 读取实际宽高。只有
   Windows 真正报告目标分辨率时才返回成功，避免把“进程退出码为 0”误当成成功。

安全边界：``status`` 和 ``--dry-run`` 都是只读路径；真实修改还要求管理员权限
和非 Session 0 的交互式登录会话。本项目的单元测试会 mock 掉所有修改函数，
不会在开发主机上调用显示切换 API。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import platform
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


# EnumDisplaySettingsW 的特殊模式编号：读取当前正在使用的显示模式，
# 而不是枚举驱动支持列表中的第 N 个候选模式。
ENUM_CURRENT_SETTINGS = 0xFFFFFFFF

# ChangeDisplaySettingsExW 的标志位。
# CDS_TEST 只让驱动验证模式，不真正修改；CDS_UPDATEREGISTRY 表示在应用成功后
# 把该模式写入当前用户配置。实际切换前先测试，可以避免直接提交明显不支持的模式。
CDS_UPDATEREGISTRY = 0x00000001
CDS_TEST = 0x00000002

# DEVMODEW.dmFields 的位标志。只有显式声明这两个位，Windows 才会读取
# dmPelsWidth 和 dmPelsHeight 字段作为本次请求的目标宽高。
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000

# GetSystemMetrics(SM_REMOTESESSION) 用于判断当前进程是否运行在远程桌面会话中。
# 远程桌面有自己的显示设备，修改结果不一定会反映到 VMware 控制台画面。
SM_REMOTESESSION = 0x1000

# ChangeDisplaySettingsExW 返回 LONG，而不是通过 GetLastError 报告模式切换结果。
# 这里保留微软头文件定义的主要返回码，统一转换为后端错误信息。
DISP_CHANGE_MESSAGES = {
    0: "success",
    1: "Windows must be restarted before this display mode can take effect",
    -1: "the display driver rejected the requested graphics mode",
    -2: "the graphics driver does not support this mode",
    -3: "Windows could not write the mode to the registry",
    -4: "invalid ChangeDisplaySettingsEx flags",
    -5: "invalid ChangeDisplaySettingsEx parameters",
    -6: "the mode is incompatible with the current DualView configuration",
}


class ResolutionError(RuntimeError):
    """表示分辨率无法安全应用，或者应用后核验不通过。"""


@dataclass(frozen=True)
class VMwareDetection:
    """VMware 客户机识别结果。

    ``detected`` 表示是否找到可信的 VMware 硬件/驱动特征；``evidence`` 保存
    命中的 BIOS 字段或驱动服务名称，供 ``status`` 输出和故障排查使用。
    """

    detected: bool
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class DisplayMode:
    """从 Windows 读取出的显示模式快照，所有数值均为整数。"""

    width: int
    height: int
    bits_per_pixel: int
    frequency: int


class _POINTL(ctypes.Structure):
    """对应 Win32 POINTL；在多显示器布局中表示显示器左上角坐标。"""

    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _PrinterFields(ctypes.Structure):
    """DEVMODEW 匿名联合体的打印机字段分支。

    本脚本不会读取这些字段，但必须保留它们，才能让 ctypes 结构的字段偏移、
    联合体大小和 Windows SDK 中的 DEVMODEW 完全一致。
    """

    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DisplayFields(ctypes.Structure):
    """DEVMODEW 匿名联合体的显示设备字段分支。"""

    _fields_ = [
        ("dmPosition", _POINTL),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _ModeFields(ctypes.Union):
    """复现 DEVMODEW 中打印机字段与显示字段共享内存的匿名联合体。"""

    _fields_ = [("printer", _PrinterFields), ("display", _DisplayFields)]


class _DisplayFlags(ctypes.Union):
    """复现 dmDisplayFlags 与 dmNup 共用同一 DWORD 的匿名联合体。"""

    _fields_ = [("dmDisplayFlags", wintypes.DWORD), ("dmNup", wintypes.DWORD)]


class DEVMODEW(ctypes.Structure):
    """Windows SDK ``DEVMODEW`` 的 ctypes 映射。

    这里必须使用 Unicode 版本并严格保持字段顺序和字段宽度。Windows 64 位环境
    中该结构仍为 220 字节，因为它不包含指针。字段少一个、顺序错一个或把 WORD
    写成 DWORD，都会使 dmPelsWidth/dmPelsHeight 的内存偏移错误，轻则 API 返回
    参数无效，重则驱动读取到错误数据。测试文件会明确断言结构大小为 220 字节。
    """

    _anonymous_ = ("mode_fields", "display_flags")
    _fields_ = [
        # 设备标识、驱动版本以及结构本身的尺寸信息。
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        # 打印设备和显示设备共用的 16 字节联合体。
        ("mode_fields", _ModeFields),
        # DEVMODE 的通用打印/颜色字段；即使显示路径不使用，也不能省略。
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        # 本脚本真正关心的显示颜色深度、像素宽度和像素高度。
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("display_flags", _DisplayFlags),
        ("dmDisplayFrequency", wintypes.DWORD),
        # Windows 后续版本扩展字段。保留这些字段以维持完整结构大小。
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


def validate_dimension(value: str) -> int:
    """把命令行宽度/高度转换为整数，并限制在合理范围内。

    下限 320 用于拒绝明显的输错值；上限 16384 与常见虚拟显示设备的最大纹理/
    帧缓冲尺寸保持在同一数量级。这里仅校验输入是否合理，不代表 VMware 驱动
    一定支持该值；最终是否可用仍由 VMware Tools 或 Win32 的 CDS_TEST 决定。
    """

    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {value}") from exc
    if not 320 <= number <= 16384:
        raise argparse.ArgumentTypeError("resolution dimensions must be between 320 and 16384")
    return number


def required_vram_bytes(width: int, height: int) -> int:
    """计算单显示器 32 位色帧缓冲所需的最小显存字节数。

    Broadcom 的 VMware 配置说明采用 ``宽 x 高 x 4`` 计算一个 32-bpp 显示器的
    基础显存，并要求 Windows 客户机使用的 ``svga.vramSize`` 能被 65536 整除。
    因此这里在基础值上向上对齐到 64 KiB。此结果用于 ``--dry-run`` 提示和手工
    排查，不会自动修改宿主机上的 .vmx 文件。
    """

    raw_bytes = width * height * 4
    alignment = 65536
    # 整数向上对齐公式，避免使用浮点数后产生精度或舍入问题。
    return ((raw_bytes + alignment - 1) // alignment) * alignment


def build_vmware_command(executable: Path, width: int, height: int) -> list[str]:
    """构造 Broadcom 官方单显示器参数，不启动任何进程。

    官方格式为 ``VMwareResolutionSet.exe 0 1 , 0 0 WIDTH HEIGHT``：

    - 第一个 ``0``：主显示器索引；
    - ``1``：本次拓扑中的显示器总数；
    - 逗号：全局拓扑参数与单个显示器参数之间的分隔符；
    - 后面的 ``0 0``：显示器左上角的 X/Y 坐标；
    - 最后两个值：目标像素宽度和高度。

    返回参数列表而不是拼成 shell 字符串，调用时也不使用 ``shell=True``。这样
    ``Program Files`` 中的空格和逗号参数都会原样传给 VMware 程序，且不会发生
    shell 注入或二次转义。
    """

    return [str(executable), "0", "1", ",", "0", "0", str(width), str(height)]


def _registry_vmware_evidence() -> list[str]:
    """从只读注册表信息中收集 VMware 客户机证据。

    检查分为两层：BIOS 厂商/产品字段可以直接证明虚拟硬件来自 VMware；
    ``vm3dmp`` 和 ``vmx_svga`` 服务则代表 VMware 虚拟显卡驱动。后者作为兼容
    旧 VMware Tools 的补充。函数只读取注册表，不启动服务、不写入配置。

    非 Windows 系统直接返回空列表，让上层安全检查拒绝执行真实修改。
    """

    if sys.platform != "win32":
        return []

    import winreg

    evidence: list[str] = []

    # Windows 会把 SMBIOS 的厂商和产品信息映射到此只读注册表路径。VMware
    # 客户机通常至少有一个字段包含 "VMware, Inc." 或 "VMware Virtual Platform"。
    bios_path = r"HARDWARE\DESCRIPTION\System\BIOS"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, bios_path) as key:
            for name in (
                "SystemManufacturer",
                "SystemProductName",
                "BIOSVendor",
                "BaseBoardManufacturer",
            ):
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                # 不依赖大小写和完整固定文案，以兼容不同 VMware 产品及版本。
                if "vmware" in str(value).lower():
                    evidence.append(f"BIOS {name}={value}")
    except OSError:
        # 某个 BIOS 路径不可读时继续检查驱动服务；这里只做识别，不应因一个
        # 缺失字段让 status 命令整体崩溃。
        pass

    # vm3dmp 是较新的 VMware 3D 显示驱动服务名，vmx_svga 常见于旧版本。
    # 只检查服务键是否存在，不查询状态，也不会启动或停止驱动。
    for service_name in ("vm3dmp", "vmx_svga"):
        service_path = rf"SYSTEM\CurrentControlSet\Services\{service_name}"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, service_path):
                evidence.append(f"VMware display driver service={service_name}")
        except OSError:
            pass

    return evidence


def detect_vmware_guest() -> VMwareDetection:
    """把 VMware 证据封装成稳定的数据对象供安全检查和状态输出使用。"""

    evidence = tuple(_registry_vmware_evidence())
    return VMwareDetection(detected=bool(evidence), evidence=evidence)


def _registry_vmware_tools_paths() -> list[Path]:
    """从 VMware Tools 注册表项读取候选安装目录。

    64 位 Windows 可能把不同位数安装程序写入不同的注册表视图，因此会检查
    默认、64 位和 32 位视图。这里只返回目录候选，文件是否真实存在由
    ``find_vmware_resolution_set`` 统一验证。
    """

    if sys.platform != "win32":
        return []

    import winreg

    paths: list[Path] = []
    key_path = r"SOFTWARE\VMware, Inc.\VMware Tools"
    views = [0]
    # 某些 Python/Windows 组合中常量可能不可用，因此通过 getattr 安全读取，
    # 同时去重，避免默认视图和显式视图指向同一项时重复检查。
    for view in (getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
        if view and view not in views:
            views.append(view)

    for view in views:
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                key_path,
                0,
                winreg.KEY_READ | view,
            ) as key:
                install_path, _ = winreg.QueryValueEx(key, "InstallPath")
                paths.append(Path(os.path.expandvars(str(install_path))))
        except OSError:
            continue
    return paths


def find_vmware_resolution_set() -> Path | None:
    """按可靠程度搜索 VMwareResolutionSet.exe，并返回首个真实文件。

    搜索来源包括 Windows 的 ProgramW6432/ProgramFiles 环境变量、VMware Tools
    注册表安装目录以及 PATH。每个候选都通过 ``Path.is_file`` 验证，因此仅有
    注册表残留而文件已经被删除时不会误判为可执行后端。
    """

    candidates: list[Path] = []
    for env_name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "VMware" / "VMware Tools")
    candidates.extend(_registry_vmware_tools_paths())

    which_result = shutil.which("VMwareResolutionSet.exe")
    if which_result:
        candidates.append(Path(which_result).parent)

    seen: set[str] = set()
    for directory in candidates:
        executable = directory / "VMwareResolutionSet.exe"
        # normcase 处理 Windows 路径大小写不敏感；resolve(strict=False) 只规范化
        # 路径，不要求文件预先存在，也不会访问或修改目标文件。
        normalized = os.path.normcase(str(executable.resolve(strict=False)))
        if normalized in seen:
            continue
        seen.add(normalized)
        if executable.is_file():
            return executable
    return None


def current_session_id() -> int | None:
    """返回当前 Python 进程所属的 Windows Session ID。

    Windows 服务通常运行在 Session 0，那里没有正常登录用户的交互桌面。
    VMwareResolutionSet 在 Session 0、WinRM 服务进程等环境中经常返回失败，
    所以真实修改前必须确认 Session ID 大于 0。查询失败返回 ``None``，并由上层
    按“不安全”处理，而不是猜测当前会话可用。
    """

    if sys.platform != "win32":
        return None
    session_id = wintypes.DWORD()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # 显式声明 ctypes 签名可以避免 64 位 Python 默认参数转换造成截断或误解释。
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session_id)):
        return None
    return int(session_id.value)


def is_admin() -> bool:
    """判断当前进程令牌是否具备管理员权限，不触发 UAC 提权。"""

    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def is_remote_session() -> bool:
    """只读判断当前交互桌面是否为远程桌面会话。

    RDP 会话拥有自己的虚拟显示设备。脚本允许继续尝试，但会向用户发出警告，
    因为 RDP 中看到的宽高和 VMware 控制台主显示器可能不是同一个显示目标。
    """

    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetSystemMetrics(SM_REMOTESESSION))


def _user32() -> ctypes.WinDLL:
    """加载 user32.dll 并为两个显示 API 声明准确的 ctypes 函数签名。

    ``EnumDisplaySettingsW`` 是只读查询；``ChangeDisplaySettingsExW`` 才可能修改
    显示状态。使用 W 后缀的 Unicode 版本可与上面的 DEVMODEW 保持一致。函数
    仅完成 DLL 加载和签名配置，本身不会读取或修改分辨率。
    """

    if sys.platform != "win32":
        raise ResolutionError("this backend only works on Windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumDisplaySettingsW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(DEVMODEW),
    ]
    user32.EnumDisplaySettingsW.restype = wintypes.BOOL
    user32.ChangeDisplaySettingsExW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(DEVMODEW),
        wintypes.HWND,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    user32.ChangeDisplaySettingsExW.restype = wintypes.LONG
    return user32


def _read_devmode(display_name: str | None = None) -> DEVMODEW:
    """读取指定显示器当前 DEVMODEW；``None`` 表示 Windows 主显示器。

    微软要求调用 EnumDisplaySettingsW 前设置 ``dmSize``。不能自己创建一个只填
    宽高的空结构直接提交，因为驱动还需要从当前模式继承颜色深度、刷新率等
    合法上下文。此函数完全只读，也被修改后的结果核验逻辑复用。
    """

    mode = DEVMODEW()
    # dmSize 是结构主体大小，不包含可能跟在结构后的驱动私有 dmDriverExtra 数据。
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    if not _user32().EnumDisplaySettingsW(display_name, ENUM_CURRENT_SETTINGS, ctypes.byref(mode)):
        name = display_name or "primary display"
        raise ResolutionError(f"Windows could not read settings for {name}")
    return mode


def get_current_mode(display_name: str | None = None) -> DisplayMode:
    """把完整 DEVMODEW 转换为调用方容易比较的不可变显示模式快照。"""

    mode = _read_devmode(display_name)
    return DisplayMode(
        width=int(mode.dmPelsWidth),
        height=int(mode.dmPelsHeight),
        bits_per_pixel=int(mode.dmBitsPerPel),
        frequency=int(mode.dmDisplayFrequency),
    )


def _change_win32_resolution(
    width: int,
    height: int,
    *,
    display_name: str | None = None,
    persist: bool = False,
) -> None:
    """使用 Win32 API 测试并切换一个驱动已经支持的分辨率。

    这是备用后端，不能向 VMware 虚拟显卡注册新的自定义模式。流程分为两步：

    1. 携带 ``CDS_TEST`` 调用 ChangeDisplaySettingsExW，只让驱动验证宽高；
    2. 测试成功后再次调用，才真正应用模式。``persist=True`` 时额外使用
       ``CDS_UPDATEREGISTRY``，让 Windows 把模式保存到当前用户配置。

    任一步返回非 0 都转换为 ResolutionError。函数只负责提交，不负责确认桌面
    已经完成异步切换；最终确认由 ``_wait_for_resolution`` 完成。
    """

    user32 = _user32()
    # 从当前合法模式开始，只覆盖目标宽高，避免手工猜测刷新率或颜色深度。
    mode = _read_devmode(display_name)
    mode.dmPelsWidth = width
    mode.dmPelsHeight = height
    # 只声明本次要求驱动处理的两个字段。其他字段虽然保留在结构中，但没有在
    # dmFields 中置位，因此不会无意修改方向、刷新率或多显示器位置。
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT

    # 第一次调用是纯测试。即使测试通过，桌面此时仍保持原分辨率。
    test_result = int(
        user32.ChangeDisplaySettingsExW(display_name, ctypes.byref(mode), None, CDS_TEST, None)
    )
    if test_result != 0:
        detail = DISP_CHANGE_MESSAGES.get(test_result, f"unknown result {test_result}")
        raise ResolutionError(f"Win32 mode test failed: {detail}")

    # 第二次调用才执行真实切换。默认不写注册表，符合“立即生效、无需重启”；
    # 用户明确传入 --persist 时，Win32 回退路径才保存该设置。
    flags = CDS_UPDATEREGISTRY if persist else 0
    result = int(user32.ChangeDisplaySettingsExW(display_name, ctypes.byref(mode), None, flags, None))
    if result != 0:
        detail = DISP_CHANGE_MESSAGES.get(result, f"unknown result {result}")
        raise ResolutionError(f"Win32 mode change failed: {detail}")


def _wait_for_resolution(
    width: int,
    height: int,
    *,
    display_name: str | None = None,
    timeout_seconds: float = 6.0,
) -> DisplayMode:
    """轮询 Windows 当前模式，确认桌面真正完成目标分辨率切换。

    VMware Tools 和 Windows 显示子系统可能在命令返回后才异步完成桌面重排，
    因此不能只检查进程退出码。这里最多等待 6 秒，每 250 毫秒进行一次只读查询。
    使用 ``time.monotonic`` 不受系统时间被校时或手工修改影响。

    成功时返回最终 DisplayMode；超时时在异常中同时给出最后观察到的实际宽高。
    """

    deadline = time.monotonic() + timeout_seconds
    last_mode: DisplayMode | None = None
    while time.monotonic() < deadline:
        # get_current_mode 只调用 EnumDisplaySettingsW，不会再次触发显示修改。
        last_mode = get_current_mode(display_name)
        if (last_mode.width, last_mode.height) == (width, height):
            return last_mode
        time.sleep(0.25)

    actual = "unknown" if last_mode is None else f"{last_mode.width}x{last_mode.height}"
    raise ResolutionError(
        f"the command completed, but Windows still reports {actual} instead of {width}x{height}"
    )


def _run_vmware_resolution_set(executable: Path, width: int, height: int) -> None:
    """执行 VMware Tools 专用分辨率程序并检查进程层面的结果。

    子进程参数来自 ``build_vmware_command``，不经过 shell。标准输出和错误输出
    会被捕获，只有失败时才拼入异常，避免正常执行产生无用噪音。20 秒超时防止
    VMware Tools 异常时脚本永久卡住。

    注意：退出码 0 只表示 VMware 程序接受了命令，不足以证明 Windows 桌面已经
    改变；调用方必须继续执行 ``_wait_for_resolution`` 做结果核验。
    """

    command = build_vmware_command(executable, width, height)
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except OSError as exc:
        raise ResolutionError(f"could not start VMwareResolutionSet.exe: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ResolutionError("VMwareResolutionSet.exe timed out after 20 seconds") from exc

    if completed.returncode != 0:
        # 远程 PowerShell、WinRM 或 Session 0 中常见只有退出码 1、没有错误文本，
        # 因而无输出时也补充“需要交互式登录会话”的可执行排查建议。
        detail = (completed.stderr or completed.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise ResolutionError(
            f"VMwareResolutionSet.exe returned exit code {completed.returncode}{suffix}. "
            "Run it in an interactive logged-in session."
        )


def apply_resolution(
    width: int,
    height: int,
    *,
    backend: str,
    persist: bool,
) -> tuple[str, DisplayMode]:
    """按用户指定策略应用分辨率，并返回成功后端和最终显示模式。

    ``backend='vmware'`` 只允许 VMware Tools 路径，失败时立即报错；
    ``backend='win32'`` 只尝试 Windows 驱动已支持的模式；``backend='auto'``
    先尝试 VMware Tools，再尝试 Win32 回退。自动模式会保留两个后端的失败原因，
    便于判断究竟是 VMware Tools 缺失、会话不正确，还是驱动不支持目标模式。

    每个后端提交成功后都会立刻调用 ``_wait_for_resolution``。因此返回本函数时，
    ``DisplayMode`` 已经是 Windows 实际报告的目标宽高，而不是请求值的简单复制。
    """

    errors: list[str] = []

    # 专用 VMware 后端优先。它是解决“Windows 设置页没有目标模式”的关键路径。
    if backend in ("auto", "vmware"):
        executable = find_vmware_resolution_set()
        if executable is None:
            errors.append("VMware backend: VMwareResolutionSet.exe was not found; install VMware Tools")
        else:
            try:
                _run_vmware_resolution_set(executable, width, height)
                return "vmware", _wait_for_resolution(width, height)
            except ResolutionError as exc:
                errors.append(f"VMware backend: {exc}")
        # 用户显式指定 vmware 时不做静默回退，这有利于部署脚本发现 Tools 问题。
        if backend == "vmware":
            raise ResolutionError("\n".join(errors))

    # Win32 是兼容性回退，只能切换驱动已经接受的常规模式。
    if backend in ("auto", "win32"):
        try:
            _change_win32_resolution(
                width,
                height,
                persist=persist,
            )
            return "win32", _wait_for_resolution(width, height)
        except ResolutionError as exc:
            errors.append(f"Win32 backend: {exc}")

    raise ResolutionError("\n".join(errors))


def _format_command(command: Sequence[str]) -> str:
    """仅为 dry-run 按 Windows 命令行规则格式化参数，不执行命令。"""

    return subprocess.list2cmdline(list(command))


def print_status() -> int:
    """输出只读诊断信息，不调用任何显示修改 API。

    信息包括系统版本、VMware 识别证据、Tools 程序位置、会话编号、管理员状态、
    RDP 状态和当前主显示器模式。即使某一项读取失败也尽量继续输出其他信息，
    方便用户在虚拟机内部定位环境问题。
    """

    print(f"OS: {platform.platform()}")
    detection = detect_vmware_guest()
    print(f"VMware guest: {'yes' if detection.detected else 'no'}")
    for item in detection.evidence:
        print(f"  evidence: {item}")

    executable = find_vmware_resolution_set()
    print(f"VMwareResolutionSet.exe: {executable or 'not found'}")
    session_id = current_session_id()
    print(f"session ID: {session_id if session_id is not None else 'unknown'}")
    print(f"administrator: {'yes' if is_admin() else 'no'}")
    print(f"remote session: {'yes' if is_remote_session() else 'no'}")

    if sys.platform == "win32":
        try:
            # 这里只调用 EnumDisplaySettingsW，读取当前值不会造成屏幕闪烁或切换。
            mode = get_current_mode()
            print(
                "current primary display: "
                f"{mode.width}x{mode.height}, {mode.bits_per_pixel}-bit, {mode.frequency} Hz"
            )
        except ResolutionError as exc:
            print(f"current primary display: unavailable ({exc})")
    return 0


def _dry_run(args: argparse.Namespace) -> int:
    """展示目标后端、命令和显存估算，保证不执行任何修改操作。

    ``auto`` 在预览时仅根据 VMwareResolutionSet.exe 是否存在推导将优先选择的
    后端。函数不会调用 ``apply_resolution``、``_run_vmware_resolution_set`` 或
    ``ChangeDisplaySettingsExW``，所以可以安全地在开发主机上检查命令格式。
    """

    executable = find_vmware_resolution_set()
    selected_backend = args.backend
    if selected_backend == "auto":
        selected_backend = "vmware" if executable else "win32"

    print("DRY RUN: no display API or VMware executable will be called")
    print(f"target: {args.width}x{args.height}")
    print(f"selected backend: {selected_backend}")
    if selected_backend == "vmware":
        if executable:
            print(f"command: {_format_command(build_vmware_command(executable, args.width, args.height))}")
        else:
            print("command unavailable: VMwareResolutionSet.exe was not found")
    else:
        print("operation: ChangeDisplaySettingsExW(CDS_TEST), then apply")
    vram = required_vram_bytes(args.width, args.height)
    print(f"minimum one-display 32-bpp framebuffer: {vram} bytes ({vram / 1048576:.2f} MiB)")
    return 0


def _set_resolution(args: argparse.Namespace) -> int:
    """处理 ``set`` 子命令，并在真实修改前执行全部安全门检查。

    检查顺序有意安排为：dry-run、Windows 平台、VMware 客户机、管理员权限、
    交互式会话。任何一步不满足都会在进入 ``apply_resolution`` 前退出。

    退出码约定：0 表示修改并核验成功；1 表示后端执行失败；2 表示平台、权限、
    会话或 VMware 安全条件不满足。
    """

    # dry-run 必须最先返回，确保即使在非 Windows 开发机上也只打印计划。
    if args.dry_run:
        return _dry_run(args)

    # 第一层：底层实现只支持 Windows user32/kernel32 API。
    if sys.platform != "win32":
        print("ERROR: this tool only supports Windows guests", file=sys.stderr)
        return 2

    # 第二层：必须识别到 VMware BIOS 或虚拟显示驱动，防止物理机误操作。
    detection = detect_vmware_guest()
    if not detection.detected:
        print(
            "ERROR: VMware guest hardware was not detected. Refusing to change this machine's display.",
            file=sys.stderr,
        )
        return 2
    # 第三层：Broadcom 官方步骤要求在管理员命令提示符中运行 Tools 程序。
    if not is_admin():
        print("ERROR: run the terminal as Administrator", file=sys.stderr)
        return 2

    # 第四层：拒绝 Session 0/服务环境。必须由已登录桌面用户发起显示修改。
    session_id = current_session_id()
    if session_id in (None, 0):
        print(
            "ERROR: resolution changes require an interactive logged-in user session; session 0/services are not supported",
            file=sys.stderr,
        )
        return 2
    # RDP 仍属于交互会话，所以只警告不拒绝；最终以 Windows 宽高核验为准。
    if is_remote_session():
        print(
            "WARNING: this is a remote desktop session; the VMware console display may not follow the requested mode",
            file=sys.stderr,
        )

    # 通过所有安全检查后，才会进入包含真实显示修改调用的后端函数。
    try:
        backend, mode = apply_resolution(
            args.width,
            args.height,
            backend=args.backend,
            persist=args.persist,
        )
    except ResolutionError as exc:
        print(f"ERROR: could not set {args.width}x{args.height}", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        return 1

    print(f"OK: {mode.width}x{mode.height} applied and verified with the {backend} backend")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """定义无图形界面的命令行接口及参数约束。"""

    parser = argparse.ArgumentParser(
        description="Force a display resolution inside a Windows VMware guest (no GUI)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # status 永远只读，适合在部署前确认 VMware Tools、权限和会话环境。
    subparsers.add_parser("status", help="show read-only VMware and display diagnostics")

    # set 是唯一可能修改显示状态的公共命令；宽高在 argparse 阶段完成范围校验。
    set_parser = subparsers.add_parser("set", help="set and verify the primary display resolution")
    set_parser.add_argument("width", type=validate_dimension)
    set_parser.add_argument("height", type=validate_dimension)
    set_parser.add_argument(
        "--backend",
        choices=("auto", "vmware", "win32"),
        default="auto",
        help="auto prefers VMware Tools; win32 only switches a driver-supported mode",
    )
    set_parser.add_argument(
        "--persist",
        action="store_true",
        help="write a Win32 fallback mode to the user profile registry",
    )
    set_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the planned backend and command without changing the display",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """程序入口；允许测试传入 argv，正常命令行执行时使用 sys.argv。"""

    args = build_parser().parse_args(argv)
    if args.command == "status":
        return print_status()
    return _set_resolution(args)


if __name__ == "__main__":
    # 通过 SystemExit 把 main 的 0/1/2 返回值交给 PowerShell、计划任务或 CI 判断。
    raise SystemExit(main())
