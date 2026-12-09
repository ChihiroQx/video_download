# -*- coding: utf-8 -*-
"""提取编排:yt-dlp、体积估算、多集嗅探。"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from download_engine import extract_metadata, probe_media_info
from site_rules import SiteProfile
from sniffer import BrowserPool, sniff_page
from stream_utils import (
    DEFAULT_UA,
    dedupe_stream_records,
    first_stream_url,
    fmt_filesize,
)


def thumb_url(record):
    thumb = record.get('thumbnail') if record else None
    if thumb:
        return thumb
    for item in (record.get('thumbnails') or []):
        if item.get('url'):
            return item['url']
    return None


def extract_via_ytdlp(url, *, should_cancel=None, log=None):
    cancelled = should_cancel or (lambda: False)
    headers = {'Referer': 'https://www.bilibili.com/'} if (
        'bilibili' in url or 'b23.tv' in url) else None
    records = extract_metadata(
        url, headers=headers, should_cancel=cancelled, log=log)
    items = []
    for record in records:
        if cancelled():
            break
        if record.get('_type') == 'playlist':
            continue
        filesize = record.get('filesize') or record.get('filesize_approx')
        estimated = not bool(record.get('filesize'))
        if not filesize and record.get('duration') and record.get('tbr'):
            filesize = float(record['duration']) * float(record['tbr']) * 1000 / 8
            estimated = True
        height = record.get('height')
        items.append({
            'title': record.get('title') or record.get('id') or '未知',
            'url': (record.get('webpage_url') or record.get('original_url') or
                    record.get('url') or url),
            'thumbnail': thumb_url(record),
            'duration': record.get('duration'),
            'filesize': filesize,
            'filesize_estimated': estimated,
            'quality': f'{int(height)}P' if height else None,
            'source_label': None,
            'is_m3u8': False,
            'is_episode': False,
            'referer': None,
            'selected': True,
        })
    return items


def item_headers(item):
    headers = {'User-Agent': DEFAULT_UA}
    referer = item.get('referer') if item else None
    if referer:
        headers['Referer'] = referer
        origin = re.match(r'(https?://[^/]+)', referer)
        if origin:
            headers['Origin'] = origin.group(1)
    return headers


def enrich_media_sizes(items, *, should_cancel=None, log=None, status=None):
    """用 yt-dlp 探测每个播放源的时长/体积,供列表展示。"""
    cancelled = should_cancel or (lambda: False)
    log = log or (lambda _m: None)
    status = status or (lambda _m: None)
    pending = [
        (index, item) for index, item in enumerate(items)
        if item.get('url') and not item.get('is_episode')
    ]
    if not pending:
        return items
    status(f'正在估算大小 (0/{len(pending)})...')
    log(f'正在估算 {len(pending)} 个播放源的体积...\n')
    done = [0]

    def probe_one(index_item):
        index, item = index_item
        if cancelled():
            return index, {}
        info = probe_media_info(
            item['url'],
            headers=item_headers(item),
            should_cancel=cancelled,
        )
        return index, info

    with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
        futures = [pool.submit(probe_one, task) for task in pending]
        for future in as_completed(futures):
            index, info = future.result()
            item = items[index]
            if info.get('duration') and not item.get('duration'):
                item['duration'] = info['duration']
            if info.get('filesize'):
                item['filesize'] = info['filesize']
                item['filesize_estimated'] = bool(info.get('filesize_estimated', True))
            if info.get('quality') and not item.get('quality'):
                item['quality'] = info['quality']
            done[0] += 1
            size_text = fmt_filesize(item.get('filesize'), item.get('filesize_estimated'))
            log(
                f'  · {item.get("source_label") or item.get("title")}: '
                f'{size_text or "未知大小"}\n'
            )
            status(f'正在估算大小 ({done[0]}/{len(pending)})...')
    return items


def series_title(title):
    text = (title or '').split('|')[0].strip()
    text = text.split('-')[0].strip()
    return text or title


def make_video_item(
    *,
    title,
    url,
    referer=None,
    source_label=None,
    is_m3u8=False,
    is_episode=False,
    thumbnail=None,
    duration=None,
    filesize=None,
    filesize_estimated=True,
    quality=None,
    selected=True,
):
    return {
        'title': title,
        'url': url,
        'thumbnail': thumbnail,
        'duration': duration,
        'filesize': filesize,
        'filesize_estimated': filesize_estimated,
        'quality': quality,
        'source_label': source_label,
        'is_m3u8': is_m3u8,
        'is_episode': is_episode,
        'referer': referer,
        'selected': selected,
    }


def ep_item(series, ep_num, ep_url, streams, fallback_referer):
    stream_url = first_stream_url(streams)
    if stream_url:
        return make_video_item(
            title=f'{series} 第{ep_num}集',
            url=stream_url,
            is_m3u8=True,
            referer=ep_url,
        )
    return make_video_item(
        title=f'{series} 第{ep_num}集',
        url=ep_url,
        is_episode=True,
        referer=fallback_referer,
    )


def items_from_streams(title, streams, page_url):
    streams = streams or []
    result = []
    for index, stream in enumerate(streams, 1):
        stream_url = stream.get('url') if isinstance(stream, dict) else stream
        label = stream.get('label') if isinstance(stream, dict) else None
        if len(streams) > 1:
            label = label or f'源{index}'
        display_title = title
        if len(streams) > 1:
            display_title = f'{title} · {label}'
        result.append(make_video_item(
            title=display_title,
            url=stream_url,
            source_label=label,
            is_m3u8='.m3u8' in (stream_url or '').lower(),
            referer=page_url,
        ))
    return result


def sniff_via_playwright(
    url,
    *,
    profile=None,
    check_all=False,
    start_after_current=False,
    pool=None,
    concurrency=2,
    should_cancel=None,
    log=None,
    status=None,
    set_progress=None,
):
    cancelled = should_cancel or (lambda: False)
    log = log or (lambda _m: None)
    status = status or (lambda _m: None)
    set_progress = set_progress or (lambda *_a, **_k: None)
    profile = profile or SiteProfile.generic()
    own_pool = pool is None
    if own_pool:
        pool = BrowserPool(log_fn=log)
    try:
        title, streams, episodes = sniff_page(
            url,
            pool,
            profile,
            collect_episodes=check_all,
            should_cancel=cancelled,
            log=log,
        )
        if cancelled():
            return []

        if episodes and len(episodes) > 1:
            if start_after_current:
                try:
                    current_match = re.search(profile.url_pattern, url or '')
                    current_ep = int(current_match.group(2)) if current_match else 0
                except (AttributeError, IndexError, TypeError, ValueError, re.error):
                    current_ep = 0
                if current_ep > 0:
                    episodes = [(ep_num, ep_url) for ep_num, ep_url in episodes if ep_num >= current_ep]
                    log(f'从当前输入集数开始:跳过第1-{current_ep - 1}集,剩余 {len(episodes)} 集。\n')
            if not episodes:
                log('当前输入集数及之后没有可提取的剧集。\n')
                return []
            series = series_title(title)
            total = len(episodes)
            workers = max(1, min(int(concurrency or 1), 4))
            log(f'发现 {total} 集,嗅探视频源(并发={workers})...\n')
            result = [None] * total
            done_count = [0]
            lock = threading.Lock()

            def sniff_batch(batch, worker_pool):
                for idx, ep_num, ep_url in batch:
                    if cancelled():
                        break
                    _t, _s, _ = sniff_page(
                        ep_url,
                        worker_pool,
                        profile,
                        collect_episodes=False,
                        should_cancel=cancelled,
                        log=log,
                    )
                    item = ep_item(series, ep_num, ep_url, _s, url)
                    with lock:
                        result[idx] = item
                        done_count[0] += 1
                        n = done_count[0]
                    status(f'嗅探剧集 {n}/{total}...')
                    set_progress(n, total, f'{n}/{total}')
                    log(
                        f'[剧集 {n}/{total}] {series} 第{ep_num}集'
                        f' -> {"OK" if _s else "失败"}\n')

            jobs = [(i, ep_num, ep_url)
                    for i, (ep_num, ep_url) in enumerate(episodes)]

            if workers == 1:
                sniff_batch(jobs, pool)
            else:
                chunks = [jobs[i::workers] for i in range(workers)]
                threads = []

                def run_chunk(chunk):
                    wp = BrowserPool(log_fn=log)
                    try:
                        sniff_batch(chunk, wp)
                    finally:
                        wp.close()

                for ch in chunks:
                    if not ch:
                        continue
                    t = threading.Thread(target=run_chunk, args=(ch,), daemon=True)
                    threads.append(t)
                    t.start()
                for t in threads:
                    t.join()

            result = [item for item in result if item is not None]
            ok = sum(1 for item in result if item.get('is_m3u8'))
            log(f'剧集嗅探完成:{ok}/{len(result)} 集已就绪。\n')
            return result

        streams = dedupe_stream_records(streams)
        log(f'嗅探到 {len(streams)} 个播放源。\n')
        return items_from_streams(title, streams, url)
    finally:
        if own_pool:
            pool.close()
