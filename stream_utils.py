# -*- coding: utf-8 -*-
"""播放源 URL 规范化、去重、挑选与列表展示。"""

from __future__ import annotations

import re
from typing import Any


DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/126.0.0.0 Safari/537.36'
)

MEDIA_EXTENSIONS = ('.m3u8', '.mp4', '.mpd', '.flv')
_AD_MARKERS = ('ads', 'analytics', 'tracking')

_GENERIC_HTML_PATTERNS = [
    r'''["'](https?://[^"']+\.m3u8[^"']*)["']''',
    r'''["'](https?://[^"']+\.mpd[^"']*)["']''',
    r'''["'](https?://[^"']+\.mp4[^"']*)["']''',
    r'''["'](https?://[^"']+\.flv[^"']*)["']''',
    r'src=["\'](https?://[^"\']+\.(?:m3u8|mp4|mpd|flv)[^"\']*)["\']',
    r'"(?:url|src|file|video_url|play_url)"\s*:\s*"(https?://[^"]+)"',
]


def fmt_duration(sec):
    if sec is None:
        return ''
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def fmt_bytes(value):
    if value is None:
        return '--'
    size = float(value)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if size < 1024 or unit == 'TiB':
            return f'{size:.1f} {unit}' if unit != 'B' else f'{size:.0f} {unit}'
        size /= 1024
    return f'{size:.1f} TiB'


def fmt_filesize(value, estimated=False):
    if value is None:
        return ''
    text = fmt_bytes(value)
    return f'约 {text}' if estimated else text


def normalize_stream_url(url):
    if not url:
        return ''
    cleaned = str(url).strip().strip('\'"').replace('\\/', '/')
    cleaned = cleaned.split('#', 1)[0]
    return cleaned


def stream_dedupe_key(url):
    cleaned = normalize_stream_url(url)
    return cleaned.split('?', 1)[0].rstrip('/').lower()


def format_item_tag(item):
    if item.get('is_episode'):
        return '剧集(下载时嗅探)'
    parts = []
    duration = fmt_duration(item.get('duration'))
    if duration:
        parts.append(duration)
    size_text = fmt_filesize(item.get('filesize'), item.get('filesize_estimated'))
    if size_text:
        parts.append(size_text)
    if item.get('quality'):
        parts.append(item['quality'])
    if item.get('source_label'):
        parts.append(item['source_label'])
    if item.get('is_m3u8'):
        parts.append('m3u8')
    elif not parts:
        parts.append('视频')
    return ' · '.join(parts)


def clean_page_title(title, strip_patterns=None):
    """去掉站点后缀;有剔除词时再切掉营销文案与短横线后缀。"""
    text = (title or '').strip()
    if not text:
        return text
    text = re.split(r'\s*[|｜]\s*', text, maxsplit=1)[0].strip()
    patterns = [p for p in (strip_patterns or []) if p]
    if patterns:
        combined = '|'.join(re.escape(p) for p in patterns)
        text = re.split(combined, text, maxsplit=1)[0].strip(' _-–—')
        text = re.split(r'\s*-\s*', text, maxsplit=1)[0].strip()
    return text or title


def is_candidate_media_url(url):
    if not url:
        return False
    low = str(url).lower()
    if not any(ext in low for ext in MEDIA_EXTENSIONS):
        return False
    if any(marker in low for marker in _AD_MARKERS):
        return False
    if low.endswith('.ts') or '.ts?' in low or '/ts/' in low:
        return False
    return True


def collect_request_url(url, found):
    if not is_candidate_media_url(url):
        return
    if url not in found:
        found.append(url)


def extract_streams_from_html(html):
    """从 HTML 文本中提取通用 m3u8/mp4 等地址,不含站点私有函数名。"""
    if not html:
        return []
    text = html.replace('\\/', '/')
    found = []
    for pat in _GENERIC_HTML_PATTERNS:
        for match in re.finditer(pat, text, re.I):
            candidate = normalize_stream_url(match.group(1))
            low = candidate.lower()
            if not any(ext in low for ext in MEDIA_EXTENSIONS):
                continue
            if any(marker in low for marker in _AD_MARKERS):
                continue
            if candidate not in found:
                found.append(candidate)
    return found


def extract_hook_sources_from_html(html, hooks):
    """不依赖浏览器,从 HTML 应用 onclick_fn / js_global / css_src 钩子。"""
    if not html:
        return []
    text = html.replace('\\/', '/')
    found: list[dict[str, Any]] = []
    for hook in hooks or []:
        if not isinstance(hook, dict):
            continue
        htype = hook.get('type')
        if htype == 'onclick_fn':
            found.extend(_hook_onclick_fn(text, hook))
        elif htype == 'js_global':
            found.extend(_hook_js_global(text, hook))
        elif htype == 'css_src':
            found.extend(_hook_css_src(text))
    cleaned = []
    seen = set()
    for item in found:
        url = normalize_stream_url(item.get('url'))
        if not url:
            continue
        key = (url, item.get('label') or '')
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({'url': url, 'label': item.get('label') or None})
    return cleaned


def _hook_onclick_fn(html, hook):
    name = hook.get('name') or ''
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
        return []
    try:
        url_arg = int(hook.get('url_arg', 1) or 0)
    except (TypeError, ValueError):
        url_arg = 1
    skip = r'(?:[^,]+,\s*)' * max(url_arg, 0)
    call_pat = re.escape(name) + r'\s*\(\s*' + skip + r'''['"](https?://[^'"]+)['"]'''
    tagged_pat = (
        rf'<[^>]+onclick=["\'][^"\']*{re.escape(name)}[^"\']*["\'][^>]*>'
        r'(.*?)<'
    )
    labels_by_url = {}
    for match in re.finditer(tagged_pat, html, re.I | re.S):
        inner = re.sub(r'\s+', ' ', match.group(1)).strip()
        call = re.search(call_pat, match.group(0), re.I)
        if call and inner:
            labels_by_url[normalize_stream_url(call.group(1))] = inner
    records = []
    for match in re.finditer(call_pat, html, re.I):
        url = normalize_stream_url(match.group(1))
        if url:
            records.append({'url': url, 'label': labels_by_url.get(url)})
    return records


def _hook_js_global(html, hook):
    path = hook.get('path') or ''
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', path):
        return []
    url_key = hook.get('url_key') or 'url'
    label_keys = hook.get('label_keys') or ['name', 'quality']
    match = re.search(
        rf'{re.escape(path)}\s*=\s*(\{{.*?\}})',
        html,
        re.I | re.S,
    )
    if not match:
        return []
    blob = match.group(1)
    url_match = re.search(
        rf'["\']{re.escape(url_key)}["\']\s*:\s*["\'](https?://[^"\']+)["\']',
        blob,
        re.I,
    )
    if not url_match:
        return []
    label = None
    for key in label_keys:
        label_match = re.search(
            rf'["\']{re.escape(str(key))}["\']\s*:\s*["\']([^"\']+)["\']',
            blob,
            re.I,
        )
        if label_match:
            label = label_match.group(1).strip()
            break
    return [{'url': normalize_stream_url(url_match.group(1)), 'label': label}]


def _hook_css_src(html):
    records = []
    for match in re.finditer(
            r'<(?:video|source)\b[^>]*\bsrc=["\'](https?://[^"\']+)["\']',
            html,
            re.I,
    ):
        url = normalize_stream_url(match.group(1))
        if url:
            records.append({'url': url, 'label': None})
    return records


def merge_stream_candidates(found, extras):
    for item in extras or []:
        if item and item not in found:
            found.append(item)
    return found


def first_stream_url(streams):
    if not streams:
        return None
    first = streams[0]
    if isinstance(first, dict):
        return first.get('url')
    return first


def pick_streams(urls):
    records = pick_stream_records(urls, [])
    return [record['url'] for record in records]


def pick_stream_records(urls, labeled=None):
    records = []
    for item in labeled or []:
        url = normalize_stream_url(item.get('url') if isinstance(item, dict) else item)
        if not url:
            continue
        records.append({
            'url': url,
            'label': (item.get('label') if isinstance(item, dict) else None) or None,
        })
    for url in urls or []:
        if isinstance(url, dict):
            cleaned = normalize_stream_url(url.get('url'))
            label = url.get('label')
        else:
            cleaned = normalize_stream_url(url)
            label = None
        if cleaned:
            records.append({'url': cleaned, 'label': label})
    deduped = dedupe_stream_records(records)
    m3u8 = [item for item in deduped if '.m3u8' in item['url'].lower()]
    if not m3u8:
        others = [item for item in deduped
                  if any(ext in item['url'].lower() for ext in ('.mp4', '.mpd', '.flv'))]
        return others or deduped
    masters = [item for item in m3u8 if 'master' in item['url'].lower()]
    if masters:
        return masters
    filtered = []
    for item in m3u8:
        low = item['url'].lower()
        name = low.rsplit('/', 1)[-1].split('?', 1)[0]
        if name.startswith('index.m3u8'):
            filtered.append(item)
            continue
        if any(marker in low for marker in ('seg-', 'fragment')):
            continue
        if re.search(r'(?:^|/)(?:index-\d+|v1-|a1-)[^/]*\.m3u8', low):
            continue
        filtered.append(item)
    return filtered or m3u8


def dedupe_stream_records(records):
    seen = set()
    unique = []
    for item in records or []:
        if isinstance(item, str):
            item = {'url': item, 'label': None}
        url = normalize_stream_url(item.get('url'))
        if not url:
            continue
        key = stream_dedupe_key(url)
        if key in seen:
            if item.get('label'):
                for existing in unique:
                    if stream_dedupe_key(existing['url']) == key and not existing.get('label'):
                        existing['label'] = item['label']
                        break
            continue
        seen.add(key)
        unique.append({'url': url, 'label': item.get('label')})
    return unique


def select_preferred_sources(items):
    """同一部片子的多个线路默认只勾选体积最大的一个。"""
    groups = {}
    for item in items:
        key = re.split(r'\s*[·]\s*', item.get('title') or '', maxsplit=1)[0].strip()
        groups.setdefault(key or item.get('title'), []).append(item)
    for group in groups.values():
        if len(group) == 1:
            group[0]['selected'] = True
            continue
        ranked = sorted(
            group,
            key=lambda item: (item.get('filesize') or 0, item.get('duration') or 0),
            reverse=True,
        )
        best = ranked[0]
        for item in group:
            item['selected'] = item is best
    return items
