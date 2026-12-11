# 视频下载工具

面向普通用户的跨平台图形化视频下载工具。发行版将内置 Python 运行时、yt-dlp、FFmpeg、Playwright 和 Chromium；安装后无需配置 Python 或浏览器。

## 下载与安装

请从仓库的 **Release 页面** 下载对应安装包；安装包作为 Release 附件发布，不提交到 Git 代码历史。

- Windows 10/11：`视频下载工具-<版本>-windows-x64-setup.exe`
- Intel Mac：`视频下载工具-<版本>-x86_64.dmg`
- Apple Silicon Mac（M 系列）：`视频下载工具-<版本>-arm64.dmg`
- 便携压缩包：`视频下载工具-<版本>-<系统>-<架构>.zip`（解压后保留完整目录再运行）

### Windows

运行安装程序并按向导完成安装。首次启动时，未签名版本可能显示 Microsoft Defender SmartScreen；选择“更多信息”后点击“仍要运行”。

便携 ZIP 必须完整解压后，双击其中的 `启动视频下载工具.exe`。该启动器会自动隔离系统中可能存在的 `PYTHONHOME` 和 `PYTHONPATH`，无需配置 Python。

### macOS

打开 DMG 后，将“视频下载工具”拖入“应用程序”。首次打开未签名版本时，请在 Finder 中按住 Control 点击应用并选择“打开”，或在“系统设置 → 隐私与安全性”中允许打开。

## 使用

1. 打开“视频下载工具”。
2. 在图形界面粘贴一个或多个视频链接，每行一个。
3. 点击“提取”，勾选要下载的视频。
4. 选择保存目录，点击单项“加入下载”或批量“加入下载列表”，任务会排队开始下载。
5. 点击“下载列表”查看任务、进度和速度，可暂停、继续、移除任务或清理已完成记录；关闭下载列表窗口后仍会继续下载。
6. 下载期间可以继续粘贴其他链接并提取、选集，嗅探结果与下载任务互不覆盖。

下载入口实时显示当前进度和速度。未完成任务会自动保存，程序重启后在下载列表点击“全部继续”或“继续所选”恢复。恢复会使用原任务的保存目录和下载选项，已有下载分片由下载引擎尝试续传；源站是否支持续传会影响实际恢复方式。移除任务和清理已完成记录不会删除已下载文件。

默认保存到当前用户的 `Downloads` 目录。设置、站点规则及下载队列存放在用户数据目录，不会写入安装目录：

- Windows：`%LOCALAPPDATA%\视频下载工具`
- macOS：`~/Library/Application Support/视频下载工具`

请确保下载及使用内容符合目标网站服务条款和当地法律法规。

## 构建发行版

构建必须在目标系统原生环境进行，不能在 Windows 上构建 macOS 包，也不能在 macOS 上构建 Windows 包。

```bash
python -m pip install -r requirements.txt
python packaging/build.py --version 0.2.4
```

构建过程会下载与当前系统架构匹配的 Chromium，并生成：

- Windows：PyInstaller 应用目录和 Inno Setup 安装程序；入口 `启动视频下载工具.exe` 会启动主程序并隔离 Python 环境变量。
- macOS：`.app` 与 DMG。
- `dist/视频下载工具-<版本>-<系统>-<架构>.zip`：包含应用、发行清单和哈希文件的便携压缩包（Windows 为应用目录及 `_internal`，macOS 为 `.app`）。
- Windows 在打包完成后删除未压缩的应用目录和外部清单；macOS 保留 `.app` 及清单，方便直接运行和校验。所有构建产物均不应提交到 Git。

Windows 构建安装包需要安装 Inno Setup，并确保 `ISCC.exe` 位于 `PATH`，或通过 `ISCC` 环境变量提供其路径。

构建完成后，请按 `RELEASE.md` 将 `dist/` 和 Windows 安装程序产物上传为 Gitee Release 附件；不要执行 `git add` 将安装包或 ZIP 加入代码提交。GitHub Actions 工作流位于 `.github/workflows/release.yml`，当前只构建 Windows 产物。Intel macOS 与 Apple Silicon macOS 需要分别在对应架构的 Mac 上本地构建，再上传到 Release。macOS 构建保留 Chromium 的应用结构和符号链接，并使用本地 ad-hoc 签名；未进行 Apple 公证。

## 开发运行

开发环境仍可直接运行：

```bash
python video_dl_gui.py
```

开发环境若要测试内置浏览器流程，需要先执行：

```bash
python -m playwright install chromium
```
