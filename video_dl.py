# -*- coding: utf-8 -*-
"""通用视频下载工具

用法:
    python video_dl.py <视频链接> [更多链接...]        # 下载视频(自动合并 mp4)
    python video_dl.py <链接> --audio                  # 下载并提取完整音频 mp3
    python video_dl.py <链接> --audio --duration 31    # 下载并提取前 31 秒音频
    python video_dl.py <链接> -o D:/下载               # 指定保存目录
    python video_dl.py                                 # 不带链接,进入交互式输入

依赖:
    yt-dlp   -> pip install yt-dlp
    ffmpeg   -> pip install imageio-ffmpeg(自带 ffmpeg)
"""

import argparse
import os
import shutil
import subprocess
import sys

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
      'AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/126.0.0.0 Safari/537.36')

# 默认保存到本脚本所在目录
DEFAULT_DIR = os.path.dirname(os.path.abspath(__file__))


def find_ffmpeg():
    """自动定位 ffmpeg:优先 imageio-ffmpeg 自带,其次系统 PATH。"""
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    return shutil.which('ffmpeg')


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')


def download(url, out_dir, ffmpeg):
    """下载单个视频,返回生成的 mp4 路径,失败返回 None。"""
    before = {f for f in os.listdir(out_dir) if f.lower().endswith('.mp4')}

    cmd = [sys.executable, '-m', 'yt_dlp',
           '--ffmpeg-location', ffmpeg,
           '--retries', '5',
           '--user-agent', UA]
    # B 站有风控,需要额外带 Referer
    if 'bilibili' in url:
        cmd += ['--add-header', 'Referer:https://www.bilibili.com/']
    cmd += ['-f', 'bv*+ba/b',
            '--merge-output-format', 'mp4',
            '-o', os.path.join(out_dir, '%(title)s.%(ext)s'),
            url]

    r = run(cmd)
    if r.returncode != 0:
        print('下载失败:')
        print(r.stderr[-1500:])
        return None

    after = {f for f in os.listdir(out_dir) if f.lower().endswith('.mp4')}
    new = [f for f in after - before]
    if not new:
        print('没有生成新文件(可能已存在同名文件被跳过):')
        print(r.stdout[-400:])
        return None
    return os.path.join(out_dir, new[0])


def extract_audio(mp4, ffmpeg, duration=None):
    """从 mp4 提取音频为 mp3,可指定时长(秒)。返回 mp3 路径或 None。"""
    suffix = f'_前{duration}秒' if duration else ''
    mp3 = mp4[:-4] + suffix + '.mp3'
    cmd = [ffmpeg, '-y', '-i', mp4, '-vn', '-c:a', 'libmp3lame', '-b:a', '192k']
    if duration:
        cmd += ['-t', str(duration)]
    cmd += [mp3]
    r = run(cmd)
    if r.returncode != 0 or not os.path.exists(mp3):
        print('音频提取失败:')
        print(r.stderr[-1000:])
        return None
    return mp3


def main():
    parser = argparse.ArgumentParser(description='通用视频下载工具')
    parser.add_argument('urls', nargs='*', help='视频链接,可多个,空格分隔')
    parser.add_argument('-o', '--output-dir', default=DEFAULT_DIR,
                        help='保存目录(默认脚本所在目录)')
    parser.add_argument('--audio', action='store_true', help='同时提取音频 mp3')
    parser.add_argument('--duration', type=int, default=None,
                        help='音频时长(秒),如 31;不填则提取完整音频')
    args = parser.parse_args()

    # 依赖检查
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        print('未找到 ffmpeg,请先执行: pip install imageio-ffmpeg')
        return
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        print('未找到 yt-dlp,请先执行: pip install yt-dlp')
        return

    os.makedirs(args.output_dir, exist_ok=True)

    urls = args.urls
    if not urls:
        print('请输入视频链接(每行一个,空行结束):')
        urls = []
        while True:
            line = input().strip()
            if not line:
                break
            urls.append(line)
        if not urls:
            print('未输入任何链接。')
            return

    for url in urls:
        print(f'\n===== 处理: {url} =====')
        mp4 = download(url, args.output_dir, ffmpeg)
        if not mp4:
            continue
        print(f'视频已保存: {mp4}')
        if args.audio:
            mp3 = extract_audio(mp4, ffmpeg, args.duration)
            if mp3:
                print(f'音频已保存: {mp3}')

    print('\n完成。')


if __name__ == '__main__':
    main()
