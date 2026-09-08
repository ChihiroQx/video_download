# -*- coding: utf-8 -*-
"""站点档案:通用缺省 + 用户/内置规则合并。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app_runtime import resource_path


GENERIC_PLAY_SELECTORS = [
    '.plyr__control--overlaid',
    '.dplayer-play-icon',
    '.art-icon-play',
    '.vjs-big-play-button',
    'button[aria-label*=play i]',
    '[class*=play i]',
    '#player-cover',
    '.player-cover',
]

GENERIC_HOOKS = [
    {'type': 'css_src'},
]

GENERIC_SNIFF = {
    'goto_timeout_ms': 30000,
    'load_wait_ms': 8000,
    'play_wait_ms': 4000,
    'extra_wait_ms': 3000,
    'wait_cloudflare': False,
    'scan_iframes': True,
    'play_selectors': list(GENERIC_PLAY_SELECTORS),
    'title_strip_patterns': [],
    'hooks': list(GENERIC_HOOKS),
}

BUILTIN_RULES: list[dict[str, Any]] = [
    {
        'name': 'olevod',
        'domain': 'olevod.com',
        'url_pattern': r'/player/vod/(.+)-(\d+)\.html',
        'episode_pattern': r'title="第(\d+)集"',
        'url_template': '{origin}/player/vod/{vid}-{ep}.html',
    },
    {
        'name': 'ddys',
        'domain': 'ddys',
        'domains': ['ddys.pro', 'ddys.art', 'ddys.mov'],
        'sniff': {
            'goto_timeout_ms': 60000,
            'load_wait_ms': 12000,
            'play_wait_ms': 5000,
            'extra_wait_ms': 4000,
            'wait_cloudflare': True,
            'scan_iframes': True,
            'play_selectors': ['#player-cover', '.dplayer-play-icon', '.player-cover'],
            'title_strip_patterns': ['免费在线观看', '在线观看', '高清网盘下载', '网盘下载'],
            'hooks': [
                {
                    'type': 'onclick_fn',
                    'name': 'switchSource',
                    'url_arg': 1,
                    'label_from': 'text',
                },
                {
                    'type': 'js_global',
                    'path': 'lastSource',
                    'url_key': 'url',
                    'label_keys': ['name', 'quality'],
                },
                {'type': 'css_src'},
            ],
        },
    },
]


def _as_int(value, default):
    try:
        if value is None or value == '':
            return int(default)
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _as_bool(value, default=False):
    if value is None or value == '':
        return bool(default)
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'y', 'on', '是'):
        return True
    if text in ('0', 'false', 'no', 'n', 'off', '否'):
        return False
    return bool(default)


def _as_str_list(value):
    if value is None or value == '':
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(',') if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _merge_sniff(raw):
    sniff = dict(GENERIC_SNIFF)
    sniff['play_selectors'] = list(GENERIC_PLAY_SELECTORS)
    sniff['title_strip_patterns'] = []
    sniff['hooks'] = [dict(hook) for hook in GENERIC_HOOKS]
    extra = raw if isinstance(raw, dict) else {}
    if 'goto_timeout_ms' in extra:
        sniff['goto_timeout_ms'] = _as_int(extra.get('goto_timeout_ms'), sniff['goto_timeout_ms'])
    if 'load_wait_ms' in extra:
        sniff['load_wait_ms'] = _as_int(extra.get('load_wait_ms'), sniff['load_wait_ms'])
    if 'play_wait_ms' in extra:
        sniff['play_wait_ms'] = _as_int(extra.get('play_wait_ms'), sniff['play_wait_ms'])
    if 'extra_wait_ms' in extra:
        sniff['extra_wait_ms'] = _as_int(extra.get('extra_wait_ms'), sniff['extra_wait_ms'])
    if 'wait_cloudflare' in extra:
        sniff['wait_cloudflare'] = _as_bool(extra.get('wait_cloudflare'), sniff['wait_cloudflare'])
    if 'scan_iframes' in extra:
        sniff['scan_iframes'] = _as_bool(extra.get('scan_iframes'), sniff['scan_iframes'])
    if extra.get('play_selectors'):
        sniff['play_selectors'] = _as_str_list(extra.get('play_selectors'))
    if extra.get('title_strip_patterns') is not None:
        sniff['title_strip_patterns'] = _as_str_list(extra.get('title_strip_patterns'))
    if extra.get('hooks'):
        hooks = extra.get('hooks')
        if isinstance(hooks, list):
            sniff['hooks'] = [dict(hook) for hook in hooks if isinstance(hook, dict)]
    return sniff


@dataclass
class SiteProfile:
    name: str = 'generic'
    domain: str = ''
    domains: list[str] = field(default_factory=list)
    url_pattern: str = ''
    episode_pattern: str = ''
    url_template: str = ''
    goto_timeout_ms: int = 30000
    load_wait_ms: int = 8000
    play_wait_ms: int = 4000
    extra_wait_ms: int = 3000
    wait_cloudflare: bool = False
    scan_iframes: bool = True
    play_selectors: list[str] = field(default_factory=lambda: list(GENERIC_PLAY_SELECTORS))
    title_strip_patterns: list[str] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=lambda: [dict(h) for h in GENERIC_HOOKS])
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def generic(cls) -> 'SiteProfile':
        return cls.from_dict({'name': 'generic'})

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> 'SiteProfile':
        data = dict(data or {})
        sniff = _merge_sniff(data.get('sniff'))
        domains = _as_str_list(data.get('domains'))
        domain = str(data.get('domain') or '').strip()
        if domain and domain not in domains:
            domains = [domain, *domains]
        return cls(
            name=str(data.get('name') or 'generic').strip() or 'generic',
            domain=domain,
            domains=domains,
            url_pattern=str(data.get('url_pattern') or ''),
            episode_pattern=str(data.get('episode_pattern') or ''),
            url_template=str(data.get('url_template') or ''),
            goto_timeout_ms=sniff['goto_timeout_ms'],
            load_wait_ms=sniff['load_wait_ms'],
            play_wait_ms=sniff['play_wait_ms'],
            extra_wait_ms=sniff['extra_wait_ms'],
            wait_cloudflare=sniff['wait_cloudflare'],
            scan_iframes=sniff['scan_iframes'],
            play_selectors=sniff['play_selectors'] or list(GENERIC_PLAY_SELECTORS),
            title_strip_patterns=sniff['title_strip_patterns'],
            hooks=sniff['hooks'] or [dict(h) for h in GENERIC_HOOKS],
            raw=data,
        )

    @property
    def deadline_ms(self) -> int:
        return self.load_wait_ms + self.play_wait_ms + self.extra_wait_ms

    def matches(self, url: str) -> bool:
        text = url or ''
        for item in self.domains:
            if item and item in text:
                return True
        return bool(self.domain and self.domain in text)

    def to_rule_dict(self) -> dict[str, Any]:
        rule = dict(self.raw) if self.raw else {}
        rule['name'] = self.name
        if self.domain:
            rule['domain'] = self.domain
        if self.domains:
            extra = [d for d in self.domains if d != self.domain]
            if extra:
                rule['domains'] = extra if self.domain else list(self.domains)
        if self.url_pattern:
            rule['url_pattern'] = self.url_pattern
        if self.episode_pattern:
            rule['episode_pattern'] = self.episode_pattern
        if self.url_template:
            rule['url_template'] = self.url_template
        sniff = dict(rule.get('sniff') or {})
        sniff.update({
            'goto_timeout_ms': self.goto_timeout_ms,
            'load_wait_ms': self.load_wait_ms,
            'play_wait_ms': self.play_wait_ms,
            'extra_wait_ms': self.extra_wait_ms,
            'wait_cloudflare': self.wait_cloudflare,
            'scan_iframes': self.scan_iframes,
            'play_selectors': list(self.play_selectors),
            'title_strip_patterns': list(self.title_strip_patterns),
            'hooks': [dict(hook) for hook in self.hooks],
        })
        rule['sniff'] = sniff
        return rule


def load_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:
        return default


def save_json(path, data):
    try:
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
    except Exception:
        pass


def builtin_rules() -> list[dict[str, Any]]:
    rules = load_builtin_file_rules()
    return merge_missing_rules(rules, BUILTIN_RULES)


def load_builtin_file_rules() -> list[dict[str, Any]]:
    path = resource_path('defaults', 'rules.json')
    data = load_json(path, None)
    if isinstance(data, dict) and isinstance(data.get('rules'), list):
        return [dict(rule) for rule in data['rules'] if isinstance(rule, dict)]
    return [dict(rule) for rule in BUILTIN_RULES]


def merge_missing_rules(user_rules, builtin=None):
    """按 name 补上缺失的内置规则,不覆盖用户已有条目。"""
    merged = [dict(rule) for rule in (user_rules or []) if isinstance(rule, dict)]
    names = {
        str(rule.get('name') or '').strip().lower()
        for rule in merged
        if str(rule.get('name') or '').strip()
    }
    for rule in builtin or BUILTIN_RULES:
        name = str(rule.get('name') or '').strip().lower()
        if not name or name in names:
            continue
        merged.append(dict(rule))
        names.add(name)
    return merged


def match_rule(url, rules) -> dict[str, Any] | None:
    text = url or ''
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        domains = _as_str_list(rule.get('domains'))
        domain = str(rule.get('domain') or '').strip()
        candidates = list(domains)
        if domain and domain not in candidates:
            candidates.insert(0, domain)
        for item in candidates:
            if item and item in text:
                return rule
    return None


def match_profile(url, rules) -> SiteProfile:
    rule = match_rule(url, rules)
    if rule:
        return SiteProfile.from_dict(rule)
    return SiteProfile.generic()


class RuleConfig:
    """站点规则配置,持久化到 JSON,并补齐缺失的内置站点。"""

    def __init__(self, path):
        self.path = path
        self.rules = self._load()

    def _load(self):
        data = load_json(self.path, None)
        if isinstance(data, dict) and isinstance(data.get('rules'), list):
            rules = [dict(rule) for rule in data['rules'] if isinstance(rule, dict)]
        else:
            rules = []
        merged = merge_missing_rules(rules, builtin_rules())
        old_names = {
            str(rule.get('name') or '').strip().lower()
            for rule in rules
            if str(rule.get('name') or '').strip()
        }
        new_names = {
            str(rule.get('name') or '').strip().lower()
            for rule in merged
            if str(rule.get('name') or '').strip()
        }
        if new_names - old_names:
            self.rules = merged
            self.save()
        return merged

    def save(self):
        save_json(self.path, {'rules': self.rules})

    def find_rule(self, url):
        return match_rule(url, self.rules)

    def find_profile(self, url) -> SiteProfile:
        return match_profile(url, self.rules)
