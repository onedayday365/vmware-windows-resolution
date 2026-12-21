# VMware Windows Resolution

在 Windows VMware 客户机中通过 Python 命令行立即修改主显示器分辨率，无需重启。

- 完整安全版本：`vm_resolution.py`
- 第三方库精简版本：`vm_resolution_plumbum.py`
- 安装、使用和技术说明：[doc/2026-12-21_使用说明.md](doc/2026-12-21_使用说明.md)

```powershell
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
python vm_resolution.py set 1920 1080
```
