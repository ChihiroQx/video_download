"""只读扫描用户为单部剧绑定的专属目录；不读取视频内容或修改原文件。"""
from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import re
import stat
import unicodedata


_VIDEO = {'.mp4', '.mkv', '.avi', '.mov', '.m4v', '.ts', '.m2ts', '.webm',
          '.flv', '.wmv', '.mpg', '.mpeg', '.rmvb', '.3gp', '.vob'}
_TEMP = re.compile(r'(?:^|[. _-])(?:part(?:-frag\d+)?|tmp|temp|crdownload|download|f\d+)(?:[. _-]|$)', re.I)
_TASK_ID = re.compile(r'-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.I)
_SEASON = re.compile(r'第\s*([0-9零〇一二两三四五六七八九十]+)\s*季|(?<![a-z])s(?:eason)?[ ._-]*(\d+)(?!\d)', re.I)
_EXPLICIT = re.compile(r'第\s*(\d+)\s*[集话話期]|(?<![a-z])ep?[ ._-]*(\d+)(?![a-z\d])', re.I)
_RANGE = re.compile(r'\d+\s*(?:集|话)?\s*[-~至到、&+]\s*(?:第|ep?)?\s*\d+|ep?\d+ep?\d+', re.I)
_QUALITY = re.compile(r'(?<!\d)(?:\d{3,4}x\d{3,4}|\d{3,4}[pi]|[248]k)(?![a-z\d])', re.I)
_AMBIGUOUS = {240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320}


def _other_season(name: str, season: int) -> bool:
    # 递归扫描时目录名也能限定季数（例如 Season 02/012.mp4）。
    # 不认识的中文季号先留给用户确认，不能默认为当前季。
    for match in _SEASON.finditer(name):
        number = match[1] or match[2]
        if number.isdecimal():
            if int(number) != season:
                return True
        elif not (1 <= season <= 10 and number.replace('两', '二') == '一二三四五六七八九十'[season - 1]):
            return True
    return False


def _episode(stem: str, season: int) -> int | None:
    # 队列命名为「标题 第N集-任务UUID」，须先去掉完整 UUID，避免把其中的数字当集号。
    name = unicodedata.normalize('NFKC', _TASK_ID.sub('', stem)).strip()
    if _other_season(name, season):
        return None
    name = _QUALITY.sub('', _SEASON.sub('', name)).replace('[]', '').strip(' ._')
    if _RANGE.search(name):
        return None
    explicit = [int(m[1] or m[2]) for m in _EXPLICIT.finditer(name)]
    if explicit:
        # 明确集号允许长篇动画的第 720 集；与其他集号冲突时仍然保留待确认。
        numbers = set(explicit)
        rest = _EXPLICIT.sub('', name)
        if re.search(r'\[\d+\]|[-_]\s*\d+$', rest):
            return None
        return explicit[0] if len(numbers) == 1 and explicit[0] > 0 else None

    # 只接受专属目录中的纯数字、标题后的分隔集号或方括号集号。
    # 不能直接取最后一串数字，否则年份、分辨率、编码参数很容易误报。
    candidates = re.findall(r'\[(\d+)\]|(?:^|[-_])\s*(\d+)$', name)
    if len(candidates) != 1:
        return None
    number = int(candidates[0][0] or candidates[0][1])
    if number <= 0 or number in _AMBIGUOUS or 1900 <= number <= 2099 or number > 9999:
        return None
    return number


def scan_directory(directory: str, recursive: bool, season: int,
                   cancelled: Callable[[], bool]) -> tuple[dict[int, str], list[str]]:
    """返回集号到绝对路径的映射和待确认路径。只有遍历彻底成功才返回新快照。"""
    if not directory or not os.fspath(directory).strip():
        raise OSError('未指定扫描目录')
    root = Path(directory).absolute()
    found: dict[int, str] = {}
    pending: list[str] = []
    folders = [(root, _other_season(unicodedata.normalize('NFKC', root.name), season))]
    while folders:
        if cancelled():
            raise InterruptedError('扫描已取消')
        folder, wrong_season = folders.pop()
        # scandir 与 stat 的异常直接交给上层。os.walk 默认会吞掉子目录权限错误，
        # 导致掉线的 NAS 被当成空目录，从而覆盖之前的有效扫描记录。
        with os.scandir(folder) as entries:
            for entry in entries:
                if cancelled():
                    raise InterruptedError('扫描已取消')
                if entry.name.startswith('.') or entry.is_symlink():
                    continue
                info = entry.stat(follow_symlinks=False)
                # Windows 3.11 尚无 DirEntry.is_junction；直接检查重解析点标志。
                if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                mode = info.st_mode
                path = Path(entry.path)
                if stat.S_ISDIR(mode):
                    # 不跟随目录链接或 Windows 联接点，避免循环和越过专属目录。
                    if recursive:
                        folders.append((path, wrong_season or _other_season(
                            unicodedata.normalize('NFKC', entry.name), season)))
                    continue
                if not stat.S_ISREG(mode) or path.suffix.lower() not in _VIDEO or _TEMP.search(path.stem):
                    continue
                episode = None if wrong_season else _episode(path.stem, season)
                if episode is None:
                    pending.append(entry.path)
                elif episode in found:
                    # 同集多个版本只计一次；稳定选择一个路径，保留其他候选供确认。
                    found[episode], extra = sorted((found[episode], entry.path))
                    pending.append(extra)
                else:
                    found[episode] = entry.path
    if cancelled():
        raise InterruptedError('扫描已取消')
    return found, sorted(pending)
