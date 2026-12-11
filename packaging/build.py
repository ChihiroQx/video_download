from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app_version import APP_NAME, APP_VERSION

DIST_DIR = Path(os.environ.get('VIDEO_DOWNLOAD_DIST_DIR', ROOT / 'dist'))
BUILD_DIR = ROOT / 'build'
BROWSER_DIR = ROOT / 'browsers'
LICENSE_DIR = BUILD_DIR / 'licenses'
WINDOWS_LAUNCHER_SOURCE = ROOT / 'packaging' / 'windows_launcher.cs'


def run(command: list[str], env: dict[str, str] | None = None) -> None:
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def data_separator() -> str:
    return ';' if platform.system() == 'Windows' else ':'


def install_browser() -> None:
    # Playwright checks its own installation markers and repairs partial downloads.
    BROWSER_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(BROWSER_DIR))
    run([sys.executable, '-m', 'playwright', 'install', 'chromium'], env)


def prepare_license_directory() -> None:
    if LICENSE_DIR.exists():
        shutil.rmtree(LICENSE_DIR)
    LICENSE_DIR.mkdir(parents=True)
    shutil.copyfile(ROOT / 'THIRD_PARTY_NOTICES.md', LICENSE_DIR / 'THIRD_PARTY_NOTICES.md')
    for package in ('yt-dlp', 'imageio-ffmpeg', 'Pillow', 'playwright', 'pyinstaller'):
        distribution = importlib.metadata.distribution(package)
        for file in distribution.files or []:
            name = file.name.lower()
            if not (name.startswith('license') or name.startswith('copying') or name.startswith('notice')):
                continue
            source = Path(distribution.locate_file(file))
            if source.is_file():
                target = LICENSE_DIR / f'{package}-{file.name}'
                shutil.copyfile(source, target)



def find_csharp_compiler() -> Path:
    candidates = [
        shutil.which('csc.exe'),
        Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319' / 'csc.exe',
        Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET' / 'Framework' / 'v4.0.30319' / 'csc.exe',
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise RuntimeError('未找到 Windows C# 编译器（csc.exe），无法生成安全启动器。')


def create_windows_launcher(application: Path) -> None:
    launcher = application / f'启动{APP_NAME}.exe'
    if launcher.exists():
        launcher.unlink()
    run([
        str(find_csharp_compiler()),
        '/nologo',
        '/target:winexe',
        '/optimize+',
        '/r:System.Windows.Forms.dll',
        f'/out:{launcher}',
        str(WINDOWS_LAUNCHER_SOURCE),
    ])
def build_application() -> Path:
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    prepare_license_directory()
    separator = data_separator()
    command = [
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed',
        '--name', APP_NAME,
        '--distpath', str(DIST_DIR),
        '--workpath', str(BUILD_DIR / 'work'),
        '--specpath', str(BUILD_DIR / 'spec'),
        '--add-data', f'{ROOT / "defaults"}{separator}defaults',
        '--add-data', f'{LICENSE_DIR}{separator}licenses',
        '--collect-all', 'yt_dlp',
        '--collect-all', 'imageio_ffmpeg',
        '--collect-all', 'playwright',
        '--collect-all', 'PIL',
        str(ROOT / 'video_dl_gui.py'),
    ]
    if platform.system() != 'Darwin':
        command[-1:-1] = ['--add-data', f'{BROWSER_DIR}{separator}browsers']
    run(command)
    if platform.system() == 'Windows':
        create_windows_launcher(DIST_DIR / APP_NAME)
    if platform.system() == 'Darwin':
        application = DIST_DIR / f'{APP_NAME}.app'
        bundle_macos_browsers(application)
        return application
    return DIST_DIR / APP_NAME


def bundle_macos_browsers(application: Path) -> None:
    # Keep Chromium's nested bundles and symlinks intact, outside PyInstaller's
    # binary collection/re-signing pass. _MEIPASS points into Frameworks.
    resources = application / 'Contents' / 'Resources' / 'browsers'
    run(['ditto', str(BROWSER_DIR), str(resources)])
    link = application / 'Contents' / 'Frameworks' / 'browsers'
    link.symlink_to('../Resources/browsers', target_is_directory=True)
    run(['codesign', '--force', '--sign', '-', str(application)])
    run(['codesign', '--verify', '--deep', '--strict', str(application)])


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(application: Path, version: str) -> None:
    release_data = {
        'application': APP_NAME,
        'version': version,
        'platform': platform.platform(),
        'architecture': platform.machine(),
        'python': sys.version,
        'dependencies': {
            package: importlib.metadata.version(package)
            for package in ('yt-dlp', 'imageio-ffmpeg', 'Pillow', 'playwright', 'pyinstaller')
        },
        'browser_directories': sorted(path.name for path in BROWSER_DIR.iterdir()),
    }
    (DIST_DIR / 'RELEASE_MANIFEST.json').write_text(
        json.dumps(release_data, ensure_ascii=False, indent=2), encoding='utf-8')
    target = DIST_DIR / 'SHA256SUMS.txt'
    files = [path for path in application.rglob('*') if path.is_file()]
    with target.open('w', encoding='utf-8') as stream:
        for path in sorted(files):
            stream.write(f'{sha256(path)}  {path.relative_to(DIST_DIR)}\n')


def portable_archive_name(version: str) -> str:
    system = platform.system().lower()
    architecture = platform.machine().lower().replace('amd64', 'x64').replace('x86_64', 'x64')
    return f'{APP_NAME}-{version}-{system}-{architecture}'


def package_portable_zip(application: Path, version: str) -> Path:
    staging = BUILD_DIR / 'portable-zip'
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    if platform.system() == 'Darwin':
        run(['ditto', str(application), str(staging / application.name)])
    else:
        shutil.copytree(application, staging / application.name)
    shutil.copyfile(DIST_DIR / 'RELEASE_MANIFEST.json', staging / 'RELEASE_MANIFEST.json')
    shutil.copyfile(DIST_DIR / 'SHA256SUMS.txt', staging / 'SHA256SUMS.txt')
    archive_base = DIST_DIR / portable_archive_name(version)
    archive_path = Path(f'{archive_base}.zip')
    if archive_path.exists():
        archive_path.unlink()
    if platform.system() == 'Darwin':
        # Archive the staging contents (app + manifests), retaining symlinks and
        # resource forks. No --keepParent: the staging directory is not a product.
        run(['ditto', '-c', '-k', '--sequesterRsrc', str(staging), str(archive_path)])
        return archive_path
    with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as bundle:
        for path in staging.rglob('*'):
            if path.is_file():
                bundle.write(path, path.relative_to(staging).as_posix())
    return archive_path

def remove_uncompressed_release(application: Path) -> None:
    if application.exists():
        shutil.rmtree(application)
    for filename in ('RELEASE_MANIFEST.json', 'SHA256SUMS.txt'):
        path = DIST_DIR / filename
        if path.exists():
            path.unlink()

def package_windows(application: Path, version: str) -> None:
    compiler = os.environ.get('ISCC', 'ISCC.exe')
    run([
        compiler,
        f'/DSourceDir={application}',
        f'/DAppVersion={version}',
        str(ROOT / 'packaging' / 'windows_installer.iss'),
    ])


def package_macos(application: Path, version: str) -> None:
    staging = BUILD_DIR / 'dmg'
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    run(['ditto', str(application), str(staging / application.name)])
    os.symlink('/Applications', staging / 'Applications')
    target = DIST_DIR / f'{APP_NAME}-{version}-{platform.machine()}.dmg'
    run([
        'hdiutil', 'create', '-volname', APP_NAME, '-srcfolder', str(staging),
        '-ov', '-format', 'UDZO', str(target),
    ])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--version', default=APP_VERSION)
    parser.add_argument('--skip-installer', action='store_true')
    args = parser.parse_args()
    if platform.system() not in {'Windows', 'Darwin'}:
        raise SystemExit('仅支持在 Windows 或 macOS 原生环境构建发行包。')
    install_browser()
    application = build_application()
    write_manifest(application, args.version)
    package_portable_zip(application, args.version)
    if not args.skip_installer:
        if platform.system() == 'Windows':
            package_windows(application, args.version)
        else:
            package_macos(application, args.version)
    if platform.system() == 'Windows':
        remove_uncompressed_release(application)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
