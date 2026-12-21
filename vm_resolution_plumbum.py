#!/usr/bin/env python3
"""使用第三方 plumbum 库调用 VMware Tools 修改虚拟机分辨率。

这个精简版本只负责可靠地执行 VMware 官方命令，不再重复原生版本中的 VMware
硬件识别、Win32 回退和修改后轮询校验。请只在已安装 VMware Tools 的 Windows
虚拟机交互式管理员终端中运行。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

from plumbum import local
from plumbum.commands.processes import ProcessExecutionError


VMWARE_RESOLUTION_SET = Path(
    r"C:\Program Files\VMware\VMware Tools\VMwareResolutionSet.exe"
)


def set_resolution(
    width: int,
    height: int,
    executable: Path = VMWARE_RESOLUTION_SET,
) -> None:
    """执行 Broadcom 官方单显示器命令，非零退出码由 plumbum 自动转成异常。"""

    if not executable.is_file():
        raise FileNotFoundError(f"未找到 VMware Tools 程序：{executable}")

    # local[path] 能正确处理 Program Files 中的空格；每个参数独立传递，不经过 shell。
    command = local[str(executable)]
    command("0", "1", ",", "0", "0", str(width), str(height), retcode=0)


def main(argv: Sequence[str] | None = None) -> int:
    """解析 ``宽 高`` 两个参数，并把可供 PowerShell 判断的退出码返回给系统。"""

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("用法：python vm_resolution_plumbum.py <宽度> <高度>", file=sys.stderr)
        return 2

    try:
        width, height = (int(value) for value in args)
    except ValueError:
        print("错误：宽度和高度必须是整数", file=sys.stderr)
        return 2

    if not (320 <= width <= 16384 and 320 <= height <= 16384):
        print("错误：宽度和高度必须在 320 到 16384 之间", file=sys.stderr)
        return 2

    try:
        set_resolution(width, height)
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except ProcessExecutionError as exc:
        # Session 0、非交互式远程执行或 VMware Tools 异常时通常会进入这里。
        print(f"错误：VMwareResolutionSet.exe 退出码为 {exc.retcode}", file=sys.stderr)
        return 1

    print(f"已提交分辨率：{width}x{height}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
