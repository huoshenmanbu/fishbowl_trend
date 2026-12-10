# -*- coding: utf-8 -*-
"""
同花顺官方数据接口适配层（可选启用）。

默认关闭；开启后会尝试使用配置的 HTTP 接口获取指数日线数据。
输出字段统一为：
trade_date, open, high, low, close, volume, amount
"""
import json
import logging
import os
import time

import pandas as pd
import requests

logger = logging.getLogger('ths_official_data_source')


class THSOfficialDataSource:
    """同花顺官方数据源（HTTP 适配）"""

    REQUIRED_COLUMNS = ['trade_date', 'open', 'high', 'low', 'close', 'volume', 'amount']

    def __init__(self, config_path='config/ths_official.json'):
        self.config_path = config_path
        self._session = requests.Session()
        self.config = self._load_config()
        self._consecutive_failures = 0
        self._cooldown_until_ts = 0.0

    def _load_config(self):
        default_config = {
            'enabled': False,
            'base_url': '',
            'token': '',
            'token_env': 'THS_OFFICIAL_TOKEN',
            'timeout': 12,
            'symbol_map': {}
        }
        if not os.path.exists(self.config_path):
            return default_config
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            default_config.update(loaded or {})
        except Exception as e:
            logger.warning(f'加载同花顺配置失败，回退默认配置: {e}')
        return default_config

    def is_enabled(self):
        return bool(self.config.get('enabled')) and bool(self.config.get('base_url'))

    def _breaker_is_open(self):
        return time.time() < self._cooldown_until_ts

    def _mark_success(self):
        self._consecutive_failures = 0
        self._cooldown_until_ts = 0.0

    def _mark_failure(self):
        threshold = int(self.config.get('circuit_breaker_failures', 5))
        cooldown = int(self.config.get('circuit_breaker_cooldown_seconds', 1800))
        self._consecutive_failures += 1
        if self._consecutive_failures >= threshold:
            self._cooldown_until_ts = time.time() + cooldown

    def _token(self):
        env_key = self.config.get('token_env', 'THS_OFFICIAL_TOKEN')
        return os.environ.get(env_key) or self.config.get('token', '')

    def _symbol(self, index_code):
        mapping = self.config.get('symbol_map') or {}
        return mapping.get(index_code, index_code)

    def health_check(self):
        return {
            'enabled': self.is_enabled(),
            'base_url_set': bool(self.config.get('base_url')),
            'token_set': bool(self._token()),
        }

    def _normalize_df(self, df):
        if df is None or df.empty:
            return pd.DataFrame()

        rename_map = {
            'date': 'trade_date',
            'datetime': 'trade_date',
            'open_price': 'open',
            'high_price': 'high',
            'low_price': 'low',
            'close_price': 'close',
            'turnover': 'amount',
        }
        df = df.rename(columns=rename_map)
        missing = [c for c in self.REQUIRED_COLUMNS if c not in df.columns]
        if missing:
            logger.warning(f'同花顺官方返回缺列: {missing}')
            return pd.DataFrame()

        out = df[self.REQUIRED_COLUMNS].copy()
        out['trade_date'] = pd.to_datetime(out['trade_date'], errors='coerce')
        out = out.dropna(subset=['trade_date'])
        for c in ['open', 'high', 'low', 'close', 'volume', 'amount']:
            out[c] = pd.to_numeric(out[c], errors='coerce')
        out = out.dropna(subset=['open', 'high', 'low', 'close'])
        out = out.sort_values('trade_date').drop_duplicates(subset=['trade_date'], keep='last')
        return out.reset_index(drop=True)

    def get_index_quote(self, index_code, start_date, end_date):
        """
        获取指数日线数据。

        约定请求格式（可通过网关兼容）：
        GET {base_url}?symbol=xxx&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD
        Header: Authorization: Bearer <token>（若配置了 token）
        """
        if not self.is_enabled():
            return pd.DataFrame(), 'ths_official_disabled'
        if self._breaker_is_open():
            return pd.DataFrame(), 'ths_official_circuit_open'

        base_url = self.config.get('base_url', '').strip()
        if not base_url:
            return pd.DataFrame(), 'ths_official_base_url_empty'

        headers = {
            'User-Agent': 'fishbowl-trend/ths-official-adapter',
            'Accept': 'application/json',
        }
        token = self._token()
        if token:
            headers['Authorization'] = f'Bearer {token}'

        params = {
            'symbol': self._symbol(index_code),
            'start_date': start_date,
            'end_date': end_date,
        }
        timeout = int(self.config.get('timeout', 12))

        try:
            resp = self._session.get(base_url, params=params, headers=headers, timeout=timeout)
            if resp.status_code == 401:
                self._mark_failure()
                return pd.DataFrame(), 'ths_official_auth_failed'
            if resp.status_code in (402, 403, 429):
                self._mark_failure()
                return pd.DataFrame(), f'ths_official_quota_or_forbidden_{resp.status_code}'
            if resp.status_code >= 400:
                self._mark_failure()
                return pd.DataFrame(), f'ths_official_http_{resp.status_code}'

            payload = resp.json()
            # 兼容两种返回：{"data":[...]} 或 [...]
            rows = payload.get('data') if isinstance(payload, dict) else payload
            if not isinstance(rows, list) or not rows:
                self._mark_failure()
                return pd.DataFrame(), 'ths_official_empty'

            df = pd.DataFrame(rows)
            df = self._normalize_df(df)
            if df.empty:
                self._mark_failure()
                return pd.DataFrame(), 'ths_official_invalid_payload'
            self._mark_success()
            return df, ''
        except requests.exceptions.Timeout:
            self._mark_failure()
            return pd.DataFrame(), 'ths_official_timeout'
        except Exception as e:
            self._mark_failure()
            return pd.DataFrame(), f'ths_official_error_{type(e).__name__}'
