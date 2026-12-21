"""vm_resolution 的安全单元测试。

本文件不会调用真实的 VMwareResolutionSet.exe 或 ChangeDisplaySettingsExW。
所有可能产生显示修改的函数都会被 unittest.mock 替换，只检查纯计算、命令参数、
后端回退和安全拒绝逻辑，因此可在开发主机上运行而不改变分辨率。
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import vm_resolution
import vm_resolution_plumbum


class PureFunctionTests(unittest.TestCase):
    """验证不访问系统状态、没有任何副作用的纯函数。"""

    def test_build_vmware_command_uses_official_single_monitor_layout(self) -> None:
        # 重点检查逗号必须是一个独立参数，以及宽高位于参数列表末尾。
        executable = Path(r"C:\Program Files\VMware\VMware Tools\VMwareResolutionSet.exe")
        self.assertEqual(
            vm_resolution.build_vmware_command(executable, 1920, 1080),
            [str(executable), "0", "1", ",", "0", "0", "1920", "1080"],
        )

    def test_vram_is_rounded_to_64_kib(self) -> None:
        # Broadcom 示例中的 2560x2048 恰好需要 20971520 字节。
        self.assertEqual(vm_resolution.required_vram_bytes(2560, 2048), 20_971_520)
        value = vm_resolution.required_vram_bytes(1920, 1080)
        self.assertEqual(value % 65_536, 0)
        self.assertGreaterEqual(value, 1920 * 1080 * 4)

    def test_dimension_validation(self) -> None:
        self.assertEqual(vm_resolution.validate_dimension("1920"), 1920)
        with self.assertRaises(argparse.ArgumentTypeError):
            vm_resolution.validate_dimension("100")

    @unittest.skipUnless(sys.platform == "win32", "DEVMODEW is a Windows structure")
    def test_devmodew_layout_matches_windows_header(self) -> None:
        # 只检查 ctypes 内存布局，不会加载 user32.dll 或调用显示 API。
        self.assertEqual(vm_resolution.ctypes.sizeof(vm_resolution.DEVMODEW), 220)


class BackendTests(unittest.TestCase):
    """使用 mock 验证后端编排，禁止启动真实程序或显示 API。"""

    @patch("vm_resolution.subprocess.run")
    def test_vmware_backend_uses_argument_array_without_shell(self, run) -> None:
        # subprocess.run 已替换为 mock；这里捕获参数，但不会创建任何子进程。
        run.return_value = subprocess.CompletedProcess([], 0, "", "")
        executable = Path(r"C:\VMware Tools\VMwareResolutionSet.exe")

        vm_resolution._run_vmware_resolution_set(executable, 1920, 1080)

        command = run.call_args.args[0]
        self.assertEqual(command, vm_resolution.build_vmware_command(executable, 1920, 1080))
        self.assertNotIn("shell", run.call_args.kwargs)

    @patch("vm_resolution._wait_for_resolution")
    @patch("vm_resolution._change_win32_resolution")
    @patch("vm_resolution._run_vmware_resolution_set")
    @patch("vm_resolution.find_vmware_resolution_set")
    def test_auto_falls_back_to_win32_after_vmware_failure(
        self,
        find,
        run_vmware,
        change_win32,
        wait_for_resolution,
    ) -> None:
        # 模拟 VMware 后端失败，再确认 auto 会调用同样被 mock 的 Win32 回退。
        find.return_value = Path(r"C:\VMware Tools\VMwareResolutionSet.exe")
        run_vmware.side_effect = vm_resolution.ResolutionError("simulated failure")
        expected = vm_resolution.DisplayMode(1600, 900, 32, 60)
        wait_for_resolution.return_value = expected

        backend, mode = vm_resolution.apply_resolution(
            1600,
            900,
            backend="auto",
            persist=False,
        )

        self.assertEqual((backend, mode), ("win32", expected))
        change_win32.assert_called_once_with(1600, 900, persist=False)


class SafetyTests(unittest.TestCase):
    """确认安全条件不满足或 dry-run 时，真实应用入口绝不会被调用。"""

    @patch("vm_resolution.apply_resolution")
    @patch("vm_resolution.detect_vmware_guest")
    def test_non_vmware_machine_is_refused_before_apply(self, detect, apply) -> None:
        # 模拟物理机识别结果，断言 apply_resolution 在安全门之前没有机会执行。
        detect.return_value = vm_resolution.VMwareDetection(False, ())
        stderr = io.StringIO()
        with patch.object(vm_resolution.sys, "platform", "win32"), patch("sys.stderr", stderr):
            result = vm_resolution.main(["set", "1920", "1080"])
        self.assertEqual(result, 2)
        apply.assert_not_called()
        self.assertIn("Refusing", stderr.getvalue())

    @patch("vm_resolution.apply_resolution")
    @patch("vm_resolution.find_vmware_resolution_set", return_value=None)
    def test_dry_run_never_applies_resolution(self, _find, apply) -> None:
        # dry-run 只允许生成说明文本；apply_resolution 必须保持零调用。
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            result = vm_resolution.main(["set", "1600", "900", "--dry-run"])
        self.assertEqual(result, 0)
        apply.assert_not_called()
        self.assertIn("DRY RUN", stdout.getvalue())


class ThirdPartyWrapperTests(unittest.TestCase):
    """验证 plumbum 精简脚本的参数传递，不启动 VMwareResolutionSet.exe。"""

    @patch("vm_resolution_plumbum.local")
    def test_plumbum_wrapper_passes_each_argument_separately(self, local) -> None:
        # 测试文件本身是一个真实存在的路径，可绕过文件缺失检查；local 已被 mock，
        # 因而即使传入该路径也绝不会把测试文件当作外部程序执行。
        executable = Path(__file__)
        command = local.__getitem__.return_value

        vm_resolution_plumbum.set_resolution(1920, 1080, executable=executable)

        local.__getitem__.assert_called_once_with(str(executable))
        command.assert_called_once_with(
            "0", "1", ",", "0", "0", "1920", "1080", retcode=0
        )

    @patch("vm_resolution_plumbum.set_resolution")
    def test_invalid_size_is_rejected_before_execution(self, set_resolution) -> None:
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            result = vm_resolution_plumbum.main(["100", "1080"])

        self.assertEqual(result, 2)
        set_resolution.assert_not_called()


if __name__ == "__main__":
    unittest.main()
