# -*- coding: utf-8 -*-
"""Playwright 通用嗅探管线:按站点档案注入差异。"""

from __future__ import annotations

import re
import threading
import time

from app_runtime import configure_playwright_browsers
from site_rules import GENERIC_PLAY_SELECTORS, SiteProfile
from stream_utils import (
    DEFAULT_UA,
    clean_page_title,
    collect_request_url,
    extract_hook_sources_from_html,
    extract_streams_from_html,
    merge_stream_candidates,
    normalize_stream_url,
    pick_stream_records,
    pick_streams,
)


class BrowserPool:
    """复用同一个 Playwright 浏览器,多集嗅探时避免反复冷启动。"""

    def __init__(self, log_fn=None):
        self._log = log_fn or (lambda _m: None)
        self._pw = None
        self._browser = None
        self._lock = threading.RLock()

    def _launch_args(self):
        return [
            '--disable-blink-features=AutomationControlled',
            '--disable-dev-shm-usage',
        ]

    def _ensure(self):
        if self._browser:
            return True
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._log('未安装 playwright,无法嗅探加密视频站。pip install playwright\n')
            return False
        try:
            self._pw = sync_playwright().start()
            launch_args = self._launch_args()
            if configure_playwright_browsers():
                try:
                    self._browser = self._pw.chromium.launch(
                        headless=True, args=launch_args)
                    self._log('内置 Chromium 已启动，后续嗅探将复用。\n')
                    return True
                except Exception as e:
                    self._log(f'内置 Chromium 启动失败: {e}\n')
            for channel in ('chrome', 'msedge'):
                try:
                    self._browser = self._pw.chromium.launch(
                        channel=channel, headless=True, args=launch_args)
                    self._log(f'浏览器已启动({channel}),后续嗅探将复用。\n')
                    return True
                except Exception:
                    continue
            self._log('未找到可用浏览器。\n')
            self.close()
            return False
        except Exception as e:
            self._log(f'启动浏览器失败: {e}\n')
            self.close()
            return False

    def new_page(self):
        with self._lock:
            if not self._ensure():
                return None
            page = self._browser.new_page(
                user_agent=DEFAULT_UA,
                locale='zh-CN',
                viewport={'width': 1400, 'height': 900},
                extra_http_headers={'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'},
            )
            try:
                page.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', "
                    '{get: () => undefined});'
                )
            except Exception:
                pass
            return page

    def close(self):
        with self._lock:
            try:
                if self._browser:
                    self._browser.close()
            except Exception:
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:
                pass
            self._browser = None
            self._pw = None


_HOOK_JS = '''(hooks) => {
  const out = [];
  const push = (url, label) => {
    if (typeof url !== 'string' || !url) return;
    const item = {url, label: (label || '').trim()};
    if (!out.some(x => x.url === item.url && x.label === item.label)) {
      out.push(item);
    }
  };
  for (const hook of hooks || []) {
    if (!hook || !hook.type) continue;
    if (hook.type === 'onclick_fn') {
      const name = String(hook.name || '');
      if (!name) continue;
      const urlArg = Number(hook.url_arg == null ? 1 : hook.url_arg);
      document.querySelectorAll('[onclick*="' + name + '"]').forEach(el => {
        const code = el.getAttribute('onclick') || '';
        const parts = code.split(',');
        if (parts.length <= urlArg) return;
        const m = String(parts[urlArg]).match(/https?:\\/\\/[^'"\\s)]+/);
        if (m) push(m[0], (el.textContent || '').replace(/\\s+/g, ' ').trim());
      });
    } else if (hook.type === 'js_global') {
      const path = String(hook.path || '');
      if (!path) continue;
      let cur = window;
      for (const part of path.split('.')) {
        if (!cur) break;
        cur = cur[part];
      }
      const urlKey = hook.url_key || 'url';
      if (cur && cur[urlKey]) {
        let label = '';
        for (const key of (hook.label_keys || ['name', 'quality'])) {
          if (cur[key]) { label = String(cur[key]); break; }
        }
        push(String(cur[urlKey]), label);
      }
    } else if (hook.type === 'css_src') {
      document.querySelectorAll('video[src], source[src]').forEach(el => {
        push(el.getAttribute('src'), '');
      });
    }
  }
  return out;
}'''


def sniff_page(
    url,
    pool,
    profile=None,
    *,
    collect_episodes=True,
    should_cancel=None,
    log=None,
):
    """打开页面,返回 (标题, 播放源列表, 剧集列表)。剧集为 [(集数, url)]。"""
    log = log or (lambda _m: None)
    cancelled = should_cancel or (lambda: False)
    profile = profile or SiteProfile.generic()
    if cancelled() and collect_episodes:
        return url, [], []

    found = []
    episodes = []
    labeled = []
    title = url
    page = None
    try:
        page = pool.new_page()
        if not page:
            return title, [], []
        page.on('request', lambda req: collect_request_url(req.url, found))
        page.goto(url, timeout=profile.goto_timeout_ms, wait_until='domcontentloaded')
        if profile.wait_cloudflare:
            _wait_cloudflare(page, cancelled)
        try:
            title = clean_page_title(page.title() or url, profile.title_strip_patterns)
        except Exception:
            title = url

        deadline = time.time() + profile.deadline_ms / 1000
        played = False
        while time.time() < deadline:
            if cancelled():
                break
            labeled = _merge_page_sources(page, profile, found, labeled)
            if pick_streams(found) or labeled:
                page.wait_for_timeout(800)
                labeled = _merge_page_sources(page, profile, found, labeled)
                break
            if not played and time.time() > deadline - (
                    profile.play_wait_ms + profile.extra_wait_ms) / 1000:
                played = True
                trigger_page_playback(page, profile.play_selectors)
            page.wait_for_timeout(400)

        labeled = _merge_page_sources(page, profile, found, labeled)
        if collect_episodes and not cancelled():
            episodes = extract_episodes(page, url, profile, log=log)
    except Exception as e:
        log(f'浏览器嗅探出错: {e}\n')
        return title, [], episodes
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass

    streams = pick_stream_records(found, labeled)
    return title, streams, episodes


def _wait_cloudflare(page, cancelled, timeout_s=25):
    deadline = time.time() + timeout_s
    while time.time() < deadline and not cancelled():
        try:
            cur_title = (page.title() or '').strip()
        except Exception:
            cur_title = ''
        low = cur_title.lower()
        if cur_title and 'just a moment' not in low and 'attention required' not in low:
            break
        page.wait_for_timeout(500)


def trigger_page_playback(page, extra_selectors=None):
    selectors = []
    for item in list(extra_selectors or []) + list(GENERIC_PLAY_SELECTORS):
        if item and item not in selectors:
            selectors.append(item)
    try:
        page.evaluate(
            """(selectors) => {
              const cover = document.getElementById('player-cover');
              if (cover) cover.click();
              document.querySelectorAll('video').forEach(v => {
                try { v.muted = true; v.play(); } catch (e) {}
              });
              for (const sel of selectors || []) {
                try {
                  const b = document.querySelector(sel);
                  if (b) b.click();
                } catch (e) {}
              }
            }""",
            selectors,
        )
    except Exception:
        pass


def _targets(page, profile):
    targets = [page]
    if not profile.scan_iframes:
        return targets
    try:
        for frame in page.frames:
            if frame is not page.main_frame and frame not in targets:
                targets.append(frame)
    except Exception:
        pass
    return targets


def extract_labeled_sources_from_page(page, profile):
    records = []
    for target in _targets(page, profile):
        try:
            records.extend(target.evaluate(_HOOK_JS, profile.hooks) or [])
        except Exception:
            pass
        try:
            html = target.content()
        except Exception:
            html = ''
        if html:
            records.extend(extract_hook_sources_from_html(html, profile.hooks))
    cleaned = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        url = normalize_stream_url(record.get('url'))
        if not url:
            continue
        key = (url, record.get('label') or '')
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({
            'url': url,
            'label': (record.get('label') or '').strip() or None,
        })
    return cleaned


def extract_streams_from_page(page, profile):
    found = []
    for source in extract_labeled_sources_from_page(page, profile):
        found.append(source.get('url'))
    for target in _targets(page, profile):
        try:
            html = target.content()
        except Exception:
            html = ''
        if html:
            merge_stream_candidates(found, extract_streams_from_html(html))
    return found


def _merge_page_sources(page, profile, found, labeled):
    extras = extract_streams_from_page(page, profile)
    merge_stream_candidates(found, extras)
    current = extract_labeled_sources_from_page(page, profile)
    if current:
        return current
    return labeled


def extract_episodes(page, current_url, profile, log=None):
    """按站点档案提取剧集列表,返回 [(集数, url)]。"""
    if not profile or not profile.url_pattern or not profile.url_template:
        return []
    try:
        html = page.content()
    except Exception:
        return []
    origin_match = re.match(r'(https?://[^/]+)', current_url or '')
    origin = origin_match.group(1) if origin_match else ''
    try:
        vm = re.search(profile.url_pattern, current_url or '')
    except re.error as error:
        if log:
            log(f'站点规则 url_pattern 无效: {error}\n')
        return []
    if not vm:
        return []
    vid = vm.group(1)
    max_ep = 0
    try:
        episode_iter = re.finditer(profile.episode_pattern, html)
    except re.error as error:
        if log:
            log(f'站点规则 episode_pattern 无效: {error}\n')
        return []
    for em in episode_iter:
        try:
            max_ep = max(max_ep, int(em.group(1)))
        except Exception:
            continue
    if max_ep <= 0:
        return []
    try:
        return [
            (ep, profile.url_template.format(origin=origin, vid=vid, ep=ep))
            for ep in range(1, max_ep + 1)
        ]
    except Exception as error:
        if log:
            log(f'站点规则 url_template 无效: {error}\n')
        return []
