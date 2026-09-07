from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path


APP_NAME = '视频下载工具'


def is_frozen() -> bool:
    return bool(getattr(sys, 'frozen', False))


def resource_dir() -> Path:
    bundle_dir = getattr(sys, '_MEIPASS', None)
    if bundle_dir:
        return Path(bundle_dir)
    return Path(__file__).resolve().parent


def resource_path(*parts: str) -> Path:
    return resource_dir().joinpath(*parts)


def user_data_dir() -> Path:
    home = Path.home()
    system = platform.system()
    if system == 'Windows':
        base = Path(os.environ.get('LOCALAPPDATA', home / 'AppData' / 'Local'))
    elif system == 'Darwin':
        base = home / 'Library' / 'Application Support'
    else:
        base = Path(os.environ.get('XDG_DATA_HOME', home / '.local' / 'share'))
    return base / APP_NAME


def ensure_user_data_dir() -> Path:
    path = user_data_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_data_path(filename: str) -> Path:
    return ensure_user_data_dir() / filename


def default_output_dir() -> Path:
    downloads = Path.home() / 'Downloads'
    return downloads if downloads.is_dir() else Path.home()


def seed_user_file(filename: str) -> Path:
    destination = user_data_path(filename)
    if destination.exists():
        return destination
    source = resource_path('defaults', filename)
    if source.is_file():
        shutil.copyfile(source, destination)
    return destination


def legacy_data_roots() -> list[Path]:
    roots = [Path(sys.executable).resolve().parent, resource_dir()]
    unique_roots: list[Path] = []
    for root in roots:
        if root not in unique_roots:
            unique_roots.append(root)
    return unique_roots


def migrate_legacy_data() -> None:
    settings_target = user_data_path('settings.json')
    rules_target = user_data_path('rules.json')
    for root in legacy_data_roots():
        if not settings_target.exists():
            legacy_settings = root / 'gui_settings.json'
            if legacy_settings.is_file():
                shutil.copyfile(legacy_settings, settings_target)
        if not rules_target.exists():
            legacy_rules = root / 'rules.json'
            if legacy_rules.is_file():
                shutil.copyfile(legacy_rules, rules_target)


def bundled_browser_dir() -> Path | None:
    path = resource_path('browsers')
    return path if path.is_dir() else None


def configure_playwright_browsers() -> Path | None:
    path = bundled_browser_dir()
    if path:
        os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(path)
    return path


def open_directory(path: str | Path) -> None:
    target = str(path)
    system = platform.system()
    if system == 'Windows':
        os.startfile(target)
    elif system == 'Darwin':
        import subprocess
        subprocess.Popen(['open', target])
    else:
        import subprocess
        subprocess.Popen(['xdg-open', target])
