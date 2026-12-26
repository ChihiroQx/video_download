# -*- coding: utf-8 -*-
"""追剧来源：以站点档案识别播放页，只读取剧集目录，不解析播放源。"""
from __future__ import annotations

from gettext import gettext as _
from html.parser import HTMLParser
from http.client import HTTPException
import re
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from sniffer import BrowserPool
from stream_utils import DEFAULT_UA


def identify(url, profile) -> tuple[str, int] | None:
    """与现有播放页规则一致：首组为剧集 ID，第二组为集号。"""
    if not (profile and profile.url_pattern and profile.episode_pattern and profile.url_template):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        # 档案查找采用子串匹配，不能直接拿命中的档案信任任意来源的链接。
        domains = [d.lower() for d in [profile.domain, *profile.domains] if d]
        if (parts.scheme not in ('http', 'https') or not host or parts.username is not None
                or not any(host == d or host.endswith('.' + d) for d in domains)):
            return None
        match = re.search(profile.url_pattern, parts._replace(query='', fragment='').geturl())
        if not match or not match.group(1) or not match.group(2):
            return None
        vid, number = match.group(1, 2)
        if not re.fullmatch(r'[0-9]{1,5}', number) or not int(number):
            return None
        # 要求模板能还原原始路径，避免把带有播放页后缀的媒体直链当成剧集。
        origin = f'{parts.scheme}://{parts.netloc}'
        canonical = urlsplit(profile.url_template.format(origin=origin, vid=vid, ep=number))
        if canonical.netloc != parts.netloc or canonical.path != parts.path:
            return None
        site = profile.name if profile.name not in ('', 'generic') else host
        return f'{site}:{vid}', int(number)
    except (ValueError, IndexError, AttributeError, KeyError, TypeError, re.error):
        # 一条失效的自定义站点规则不应中断整个历史记录导入。
        return None


def task_source(task, profile_lookup, *, allow_single=False):
    """未嗅探的任务保留当前集 URL；已经嗅探出的媒体地址需回查 referer。"""
    if (task.get('options') or {}).get('want_audio'):
        return None
    title = (task.get('title') or '').strip()
    marker = re.search(r'第\s*([0-9]{1,5})\s*[集话期]|\bEP\s*([0-9]{1,5})\b', title, re.I)
    for url in (task.get('url'), task.get('referer')):
        if not url:
            continue
        source = identify(url, profile_lookup(url))
        if not source:
            continue
        sid, episode = source
        if marker:
            if int(marker.group(1) or marker.group(2)) != episode:
                return None
            title = title[:marker.start()].rstrip(' -·_|：:')
        elif episode == 1 and not task.get('is_episode') and not allow_single:
            # 电影和第一集常用同一种地址；没有其他证据时不自动创建订阅。
            return None
        return sid, episode, url, title or sid
    return None


class _EpisodeLinks(HTMLParser):
    """优先使用实际链接，防止把相关推荐的集号拼进当前剧集。"""

    def __init__(self, url, profile, sid):
        super().__init__()
        self.url, self.profile, self.sid = url, profile, sid
        self.episodes = {}
        self.has_links = False

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get('href') if tag == 'a' else None
        if not href or href.startswith(('#', 'javascript:')):
            return
        try:
            link = urljoin(self.url, href)
            if not re.search(self.profile.url_pattern, urlsplit(link).path):
                return
        except ValueError:
            return
        self.has_links = True
        source = identify(link, self.profile)
        if source and source[0] == self.sid and urlsplit(link).netloc == urlsplit(self.url).netloc:
            self.episodes[source[1]] = link


def _episodes(html, url, profile, sid):
    parser = _EpisodeLinks(url, profile, sid)
    parser.feed(html)
    episodes = parser.episodes
    if not parser.has_links:
        # 部分站点使用 JS 按钮而非链接。只构造真实出现的集号，不用最大集号补齐空档。
        parts = urlsplit(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        vid = sid.partition(':')[2]
        for match in re.finditer(profile.episode_pattern, html):
            number = match.group(1)
            if number and re.fullmatch(r'[0-9]{1,5}', number):
                link = profile.url_template.format(origin=origin, vid=vid, ep=int(number))
                if identify(link, profile) == (sid, int(number)) and urlsplit(link).netloc == parts.netloc:
                    episodes[int(number)] = link
    return dict(sorted(episodes.items()))


def fetch_episodes(url, profile, cancelled) -> dict[int, str]:
    """在调用方的工作线程运行；失败抛异常，由调用方保留上次成功的目录。"""
    source = identify(url, profile)
    if not source:
        raise ValueError(_('不支持此播放页，请检查站点剧集规则。'))
    sid, current = source

    def check():
        if cancelled():
            raise InterruptedError(_('已取消检查更新。'))

    def parse(page_url, html):
        check()
        if identify(page_url, profile) != source:
            raise ValueError(_('播放页已跳转，无法确认剧集。'))
        episodes = _episodes(html, page_url, profile, sid)
        return episodes if len(episodes) > 1 and current in episodes else None

    check()
    try:
        with urlopen(Request(url, headers={'User-Agent': DEFAULT_UA}), timeout=6) as response:
            encoding = response.headers.get_content_charset() or 'utf-8'
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) <= 4 * 1024 * 1024:
                result = parse(response.url, data.decode(encoding, errors='replace'))
                if result:
                    return result
    except (OSError, HTTPException, LookupError) as error:
        # HTTP 错误、编码不兼容或空白 JS 外壳均交由本地浏览器渲染。
        check()
        reason = f'HTTP {error.code}' if hasattr(error, 'code') else type(error).__name__
    else:
        reason = _('静态页面无完整剧集列表')

    check()
    pool = BrowserPool()
    try:
        page = pool.new_page()
        if not page:
            raise RuntimeError(_('无法启动浏览器检查剧集。'))

        def route_request(route):
            request = route.request
            # 不触发播放、不嗅探分片。拦截可能由播放器自行发起的清单与媒体请求。
            if (cancelled() or request.resource_type in ('media', 'image', 'font')
                    or re.search(r'\.(?:m3u8|mpd|m4s|ts|mp4|mkv|webm|aac)\b', request.url, re.I)):
                route.abort()
            else:
                route.continue_()

        check()
        page.route('**/*', route_request)
        try:
            response = page.goto(url, timeout=max(1000, min(profile.goto_timeout_ms, 15000)),
                                 wait_until='domcontentloaded')
        except Exception as error:
            check()
            # 仅显示错误类型，不在 UI 中泄露可能包含临时参数的完整页面 URL。
            raise RuntimeError(_('播放页访问失败：{}；浏览器 {}。').format(
                reason, type(error).__name__)) from error
        if response and isinstance(response.status, int) and response.status >= 400:
            raise RuntimeError(_('播放页访问失败：HTTP {}。').format(response.status))
        deadline = time.monotonic() + min(10, profile.load_wait_ms / 1000)
        while True:
            check()
            result = parse(page.url, page.content())
            if result:
                return result
            if time.monotonic() >= deadline:
                raise ValueError(_('未找到可确认的多集列表。'))
            page.wait_for_timeout(300)
    finally:
        # Playwright 同步对象不能跨线程关闭。池在此工作线程创建并销毁，连同所属页面。
        pool.close()
