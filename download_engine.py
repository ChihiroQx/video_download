from __future__ import annotations

from typing import Any, Callable


class DownloadCancelled(Exception):
    pass


class DownloadPaused(Exception):
    pass


def extract_metadata(
    url: str,
    headers: dict[str, str] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadError
    except ImportError:
        if log:
            log('未找到 yt-dlp。\n')
        return []
    options: dict[str, Any] = {
        'flat_playlist': True,
        'skip_download': True,
        'quiet': True,
        'no_warnings': True,
        'socket_timeout': 20,
    }
    if headers:
        options['http_headers'] = headers
    try:
        with YoutubeDL(options) as ydl:
            if should_cancel and should_cancel():
                return []
            info = ydl.extract_info(url, download=False)
    except DownloadError as error:
        if log:
            log(f'yt-dlp 提取失败: {error}\n')
        return []
    if not info:
        return []
    entries = info.get('entries') if isinstance(info, dict) else None
    if entries:
        return [entry for entry in entries if entry]
    return [info] if isinstance(info, dict) else []


def download_video(
    url: str,
    options: dict[str, Any],
    should_cancel: Callable[[], bool],
    should_pause: Callable[[], bool],
    on_progress: Callable[[dict[str, Any]], None],
    log: Callable[[str], None],
) -> None:
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadError
    except ImportError as error:
        raise RuntimeError('未找到 yt-dlp。') from error

    class GuiLogger:
        def debug(self, message: str) -> None:
            if message.startswith('[download]'):
                return
            if message.strip():
                log(message.rstrip() + '\n')

        def warning(self, message: str) -> None:
            if message.strip():
                log(message.rstrip() + '\n')

        def error(self, message: str) -> None:
            if message.strip():
                log(message.rstrip() + '\n')

    def progress_hook(status: dict[str, Any]) -> None:
        if should_cancel():
            raise DownloadCancelled()
        if should_pause():
            raise DownloadPaused()
        on_progress(status)

    settings = dict(options)
    settings['continuedl'] = True
    settings['logger'] = GuiLogger()
    settings['progress_hooks'] = [progress_hook]
    try:
        with YoutubeDL(settings) as ydl:
            result = ydl.download([url])
    except (DownloadCancelled, DownloadPaused):
        raise
    except DownloadError as error:
        raise RuntimeError(str(error)) from error
    if result:
        raise RuntimeError(f'yt-dlp 返回错误码 {result}')
