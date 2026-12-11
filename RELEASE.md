# 发布安装包

安装包体积较大（内置 Chromium、FFmpeg 与 Python 运行时），不得提交到 Git 历史。代码仓库只保存构建脚本和发布说明；安装包作为 Release 附件上传。

当前 GitHub Actions 只构建 **Windows** 安装程序和便携 ZIP。macOS DMG/ZIP 需要在对应 Mac 上本地构建后再手动上传。

## 1. 原生构建

必须在目标系统与对应 CPU 架构上构建：

```bash
python -m pip install -r requirements.txt
python packaging/build.py --version 0.2.4
```

构建完成后检查以下目录：

- `dist/`：便携 ZIP、macOS DMG、清单与哈希。
- `release/`：Windows Inno Setup 安装程序。

Windows 打包完成后删除未压缩的 PyInstaller 应用目录；macOS 保留 `.app`、清单和哈希文件，ZIP/DMG 保留应用内部符号链接。macOS 使用本地 ad-hoc 签名，不包含 Apple 公证。不要把 `dist/` 或 `release/` 中的大文件执行 `git add`。

## 2. 创建 Release

1. 推送对应版本标签，例如 `v0.2.4`。
2. GitHub：推送 `v*` 标签后，Actions 会构建 Windows 包并挂到同名 Release。
3. Gitee：在仓库页面创建同名 Release，上传 Windows 安装程序与 Windows ZIP。
4. 如需 macOS，在 Intel Mac / Apple Silicon Mac 上本地构建后手动上传 DMG 和 ZIP。
5. 在 Release 描述中注明系统、CPU 架构、文件哈希及未签名应用的首次启动说明。

## 3. 发布前验证

- 解压 Windows ZIP 后确认存在 `_internal/base_library.zip`；macOS ZIP 应包含 `.app/Contents`，并保留 `Contents/Frameworks/browsers` 相对符号链接。
- Windows 便携版从 `启动视频下载工具.exe` 打开。
- 在没有 Python、FFmpeg 或 Chrome 的干净系统中启动并完成一次下载。
- 验证安装包和 ZIP 均未出现在 `git status` 的待提交文件中。
