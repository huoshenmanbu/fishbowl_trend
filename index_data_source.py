# -*- coding: utf-8 -*-
"""
指数数据源模块 - 支持获取各类指数行情数据
支持多数据源：东方财富、新浪财经、腾讯财经、同花顺板块
"""
import os
import logging
import pandas as pd
import requests
import time
import json
from pathlib import Path
from uuid import uuid4
from instrument_catalog import YAHOO_INDICES, SPOT_METALS, THS_BOARDS, CSI_INDICES, HK_ALIASES
from datetime import datetime, timedelta
from urllib3.exceptions import ProtocolError
from requests.exceptions import ChunkedEncodingError
from market_data_source import MarketDataSource
from ths_official_data_source import THSOfficialDataSource

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler('logs/index_data.log'), logging.StreamHandler()]
)
logger = logging.getLogger('index_data_source')

class IndexDataSource:
    """指数数据源"""
    
    def __init__(self):
        self.cache_path = 'data/index_quote'
        os.makedirs(self.cache_path, exist_ok=True)
        self.cache_ttl = 3600  # 缓存1小时
        self.market_data = MarketDataSource()
        self.ths_official = THSOfficialDataSource()
        self.last_fetch_meta = {}
        self._session = requests.Session()
        # 默认遵循系统网络设置；遇到代理握手异常时在单次请求内自动回退直连
        self._session.trust_env = True

    def _http_get(self, url, *, params=None, timeout=15, referer=None, encoding=None, extra_headers=None):
        """
        带浏览器头与有限重试的 GET。云主机访问财经站时，无头请求易被断开或返回挑战页。
        """
        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept': '*/*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Connection': 'keep-alive',
        }
        if referer:
            headers['Referer'] = referer
        if extra_headers:
            headers.update(extra_headers)
        retryable_status = {408, 425, 429, 500, 502, 503, 504}
        last_err = None
        for attempt in range(4):
            try:
                resp = self._session.get(url, params=params, headers=headers, timeout=timeout)
                if encoding:
                    resp.encoding = encoding
                # 站点临时限流/网关波动时，做有限重试提升稳定性
                if resp.status_code in retryable_status:
                    last_err = requests.exceptions.HTTPError(
                        f"retryable_http_{resp.status_code}"
                    )
                    logger.warning(
                        f'HTTP GET 重试 {attempt + 1}/4 {url[:72]}... status={resp.status_code}'
                    )
                    time.sleep(min(3.0, 0.6 * (2 ** attempt)))
                    continue
                return resp
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ProxyError,
                ChunkedEncodingError,
                ProtocolError,
            ) as e:
                last_err = e
                if isinstance(e, requests.exceptions.ProxyError):
                    try:
                        resp = self._session.get(
                            url,
                            params=params,
                            headers=headers,
                            timeout=timeout,
                            proxies={"http": "", "https": ""},
                        )
                        if encoding:
                            resp.encoding = encoding
                        if resp.status_code not in retryable_status:
                            logger.warning(f'代理异常，已直连成功: {url[:72]}...')
                            return resp
                    except Exception:
                        pass
                logger.warning(f'HTTP GET 重试 {attempt + 1}/4 {url[:72]}... {e}')
                time.sleep(min(3.0, 0.6 * (2 ** attempt)))
        if last_err:
            raise last_err
        raise requests.exceptions.RequestException('HTTP GET failed')

    def _set_fetch_meta(self, index_code, source, data_quality, error_reason=''):
        self.last_fetch_meta[index_code] = {
            'source': source,
            'data_quality': data_quality,
            'error_reason': error_reason
        }

    def get_last_fetch_meta(self, index_code):
        return self.last_fetch_meta.get(index_code, {
            'source': '',
            'data_quality': 'missing',
            'error_reason': ''
        })
    
    def get_index_quote(self, index_code, start_date, end_date, force_refresh=False, min_rows=1, expected_date=None):
        """
        获取指数行情数据
        :param index_code: 指数代码
        :param start_date: 开始日期 (YYYY-MM-DD)
        :param end_date: 结束日期 (YYYY-MM-DD)
        :param force_refresh: 是否强制刷新
        :return: DataFrame
        """
        # v3 isolates old caches (in particular the former gold-futures substitution).
        provider_code = HK_ALIASES.get(index_code, index_code)
        cache_file = os.path.join(self.cache_path, f"v3_{index_code}_{start_date}_{end_date}.csv")
        self._set_fetch_meta(index_code, '', 'missing', '')
        cached = None
        cached_source = 'cache'
        cache_candidate = cache_file
        if not force_refresh and not os.path.exists(cache_candidate):
            # A historical report can reuse a wider recent download. The start
            # may differ only by weekend days, when none of these markets trades.
            for candidate in sorted(Path(self.cache_path).glob(f'v3_{index_code}_*.csv'),
                                    key=lambda path: path.stat().st_mtime, reverse=True):
                window = candidate.stem.rsplit('_', 2)
                if len(window) != 3:
                    continue
                cached_start, cached_end = window[-2:]
                try:
                    weekend_gap = pd.bdate_range(start_date, pd.Timestamp(cached_start) - pd.Timedelta(days=1)).empty
                    if cached_end >= end_date and (cached_start <= start_date or weekend_gap):
                        cache_candidate = str(candidate)
                        break
                except ValueError:
                    continue
        if not force_refresh and os.path.exists(cache_candidate):
            try:
                cached = pd.read_csv(cache_candidate, parse_dates=['trade_date'])
                if '__source' in cached:
                    cached_source = str(cached.pop('__source').iloc[0])
                cached = self._normalize_quote(cached, start_date, end_date)
                if len(cached) >= min_rows and time.time() - os.path.getmtime(cache_candidate) < self.cache_ttl:
                    self._set_fetch_meta(index_code, cached_source, 'cache_fresh')
                    return cached
            except Exception as exc:
                logger.warning("缓存读取失败 %s: %s", index_code, exc)

        candidates = []
        if self.ths_official.is_enabled():
            candidates.append(('ths_official', None))
        if index_code in YAHOO_INDICES:
            candidates.append(('yahoo_index', self._fetch_global_index))
        elif index_code in SPOT_METALS:
            candidates.append(('sina_spot', self._fetch_spot_metals))
        elif index_code in THS_BOARDS:
            candidates.append(('ths_board', self._fetch_from_ths_board))
        elif provider_code in {'HSI00001', 'HSCEI00', 'HST00011'}:
            candidates.append(('hong_kong', self._fetch_from_hk))
        else:
            if index_code in CSI_INDICES:
                candidates.append(('csindex', self._fetch_from_csindex))
            candidates.extend([
                ('tencent', self._fetch_from_tencent), ('sohu', self._fetch_from_sohu),
                ('eastmoney', self._fetch_from_eastmoney), ('sina', self._fetch_from_sina),
                ('netease', self._fetch_from_netease),
            ])
        errors = []
        for source, fetch in candidates:
            try:
                if fetch is None:
                    df, error = self.ths_official.get_index_quote(provider_code, start_date, end_date)
                    if error:
                        errors.append(error)
                else:
                    df = fetch(provider_code, start_date, end_date)
                df = self._normalize_quote(df, start_date, end_date)
                if df.empty:
                    errors.append(source + '_empty')
                    continue
                if len(df) < min_rows:
                    errors.append(f'{source}_insufficient_history:{len(df)}/{min_rows}')
                    continue
                if expected_date and df['trade_date'].iloc[-1].date().isoformat() != expected_date:
                    errors.append(source + '_session_unavailable')
                    continue
                actual_source = self.get_last_fetch_meta(provider_code).get('source') if source == 'hong_kong' else source
                self._set_fetch_meta(index_code, actual_source or source, 'fresh')
                stored = df.copy()
                stored['__source'] = actual_source or source
                temporary = Path(cache_file + f'.{uuid4().hex}.tmp')
                try:
                    stored.to_csv(temporary, index=False)
                    os.replace(temporary, cache_file)
                except OSError as exc:
                    logger.warning('行情已获取，但无法写入缓存 %s: %s', index_code, exc)
                    if expected_date:
                        raise
                finally:
                    temporary.unlink(missing_ok=True)
                return df
            except Exception as exc:
                errors.append(source + '_' + type(exc).__name__)
                logger.warning("%s 获取 %s 失败: %s", source, index_code, exc)
        reason = ';'.join(errors) or 'all_sources_failed'
        if cached is not None and len(cached) >= min_rows:
            self._set_fetch_meta(index_code, cached_source, 'cache_stale', reason)
            return cached
        self._set_fetch_meta(index_code, '', 'missing', reason)
        return pd.DataFrame()

    @staticmethod
    def _normalize_quote(df, start_date, end_date):
        if df is None or df.empty or not {'trade_date', 'close'}.issubset(df.columns):
            return pd.DataFrame()
        df = df.copy()
        df['trade_date'] = pd.to_datetime(df['trade_date'], errors='coerce').dt.normalize()
        df['close'] = pd.to_numeric(df['close'], errors='coerce')
        df = df.dropna(subset=['trade_date', 'close'])
        df = df[(df['close'] > 0) & (df['close'] < float('inf')) &
                df['trade_date'].between(pd.Timestamp(start_date), pd.Timestamp(end_date))]
        if 'volume' in df:
            df['volume'] = pd.to_numeric(df['volume'], errors='coerce')
        return df.sort_values('trade_date').drop_duplicates('trade_date', keep='last').reset_index(drop=True)

    def _fetch_from_csindex(self, index_code, start_date, end_date):
        symbol = CSI_INDICES.get(index_code)
        if not symbol:
            return None
        response = self._http_get(
            'https://www.csindex.com.cn/csindex-home/perf/index-perf',
            params={'indexCode': symbol, 'startDate': start_date.replace('-', ''),
                    'endDate': end_date.replace('-', '')},
            referer='https://www.csindex.com.cn/', timeout=12,
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get('data') or []
        # Reject any response for a different instrument.
        if not rows or any(str(row.get('indexCode')) != symbol for row in rows):
            return None
        df = pd.DataFrame(rows).rename(columns={'tradeDate': 'trade_date', 'tradingVol': 'volume'})
        return df[['trade_date', 'open', 'high', 'low', 'close', 'volume']]

    def _fetch_global_index(self, index_code, start_date, end_date):
        symbol = YAHOO_INDICES.get(index_code)
        if not symbol:
            return None
        response = self._http_get(
            f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}',
            params={'period1': int(pd.Timestamp(start_date, tz='UTC').timestamp()),
                    'period2': int((pd.Timestamp(end_date, tz='UTC') + pd.Timedelta(days=1)).timestamp()),
                    'interval': '1d'}, timeout=12,
        )
        response.raise_for_status()
        result = (response.json().get('chart', {}).get('result') or [None])[0]
        if not result or result['meta'].get('symbol') != symbol:
            return None
        quotes = result['indicators']['quote'][0]
        df = pd.DataFrame(quotes)
        dates = pd.to_datetime(result['timestamp'], unit='s', utc=True)
        df['trade_date'] = dates.tz_convert(result['meta']['exchangeTimezoneName']).tz_localize(None).normalize()
        meta = result['meta']
        if not df.empty and meta.get('regularMarketTime') and meta.get('regularMarketPrice') == df.iloc[-1]['close']:
            stamp = pd.Timestamp(meta['regularMarketTime'], unit='s', tz='UTC')
            if stamp.tz_convert(meta['exchangeTimezoneName']).date() == df.iloc[-1]['trade_date'].date():
                df.loc[df.index[-1], 'quote_as_of'] = stamp.isoformat()
        return df

    def _fetch_spot_metals(self, index_code, start_date, end_date):
        symbol = SPOT_METALS.get(index_code)
        if not symbol:
            return None
        response = self._http_get(
            'https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_daily=/GlobalFuturesService.getGlobalFuturesDailyKLine',
            params={'symbol': symbol}, referer='https://finance.sina.com.cn/', timeout=12,
        )
        response.raise_for_status()
        text = response.text
        begin, end = text.find('['), text.rfind(']')
        if begin < 0 or end < begin:
            return None
        df = pd.DataFrame(json.loads(text[begin:end + 1])).rename(columns={'date': 'trade_date'})
        # OTC spot has no unified traded volume; do not manufacture a volume ratio.
        df['volume'] = float('nan')
        return df

    def _fetch_from_eastmoney(self, index_code, start_date, end_date):
        """从东方财富获取指数数据"""
        try:
            # 特殊市场数据处理
            if index_code == 'AUUSDO':  # 伦敦金现
                # 使用华尔街见闻API
                logger.info(f"从华尔街见闻获取{index_code}数据")
                df = self._fetch_from_wsj(index_code, start_date, end_date)
                if df is not None and not df.empty:
                    self._set_fetch_meta(index_code, 'sina_spot', 'fresh', '')
                return df
            elif index_code == '883418':  # 微盘股指数
                # 使用同花顺板块历史线
                logger.info(f"从同花顺板块接口获取{index_code}数据")
                df = self._fetch_from_ths_board(index_code, start_date, end_date)
                if df is not None and not df.empty:
                    self._set_fetch_meta(index_code, 'ths_board', 'fresh', '')
                return df
            elif index_code in ['HSI00001', 'HSCEI00', 'HST00011']:  # 港股指数
                # 使用港股专门API
                logger.info(f"从港股专门API获取{index_code}数据")
                df = self._fetch_from_hk(index_code, start_date, end_date)
                return df
            elif index_code == '159857':  # 光伏ETF
                # 使用ETF专门API
                logger.info(f"从ETF专门API获取{index_code}数据")
                df = self._fetch_etf_data(index_code, start_date, end_date)
                return df
            
            # 常规A股指数代码转换
            if index_code.startswith('399'):  # 深证指数
                em_code = f"0.{index_code}"
            elif index_code.startswith('000'):  # 上证指数
                em_code = f"1.{index_code}"
            elif index_code.startswith('1B0688'):  # 科创50
                em_code = "1.000688"
            elif index_code.startswith('1B0016'):  # 上证50
                em_code = "1.000016"
            elif index_code.startswith('1B0852'):  # 中证1000
                em_code = "1.000852"
            elif index_code in CSI_INDICES:
                return self._fetch_from_csindex(index_code, start_date, end_date)
            elif index_code.startswith('88'):  # 北证指数
                em_code = f"0.{index_code}"
            elif index_code.startswith('899'):  # 北证指数
                em_code = f"0.{index_code}"
            elif index_code.startswith('159'):  # ETF基金
                em_code = f"0.{index_code}"  # 深交所ETF
            else:
                em_code = index_code
            
            url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            params = {
                'secid': em_code,
                'fields1': 'f1,f2,f3,f4,f5,f6',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
                'klt': '101',  # 日K
                'fqt': '1',
                'beg': start_date.replace('-', ''),
                'end': end_date.replace('-', ''),
                '_': str(int(time.time() * 1000))
            }
            
            logger.info(f"请求东方财富数据: {index_code} -> {em_code}")
            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer='https://quote.eastmoney.com/',
            )
            response.encoding = 'utf-8'
            content_type = response.headers.get('Content-Type', '')
            body = response.text or ''
            if response.status_code != 200:
                self._set_fetch_meta(index_code, 'eastmoney', 'missing', f'http_{response.status_code}')
                return None
            if ('json' not in content_type.lower()) and (body.lstrip().startswith('<') or not body.strip()):
                self._set_fetch_meta(index_code, 'eastmoney', 'missing', 'non_json_or_empty_response')
                return None
            data = response.json()
            logger.debug(f"东方财富返回数据: {data}")
            
            if data.get('data') and data['data'].get('klines'):
                klines = data['data']['klines']
                records = []
                for kline in klines:
                    parts = kline.split(',')
                    records.append({
                        'trade_date': parts[0],
                        'open': float(parts[1]),
                        'close': float(parts[2]),
                        'high': float(parts[3]),
                        'low': float(parts[4]),
                        'volume': float(parts[5]) if len(parts) > 5 else 0
                    })
                
                df = pd.DataFrame(records)
                df['trade_date'] = pd.to_datetime(df['trade_date'])
                df = df.sort_values('trade_date').reset_index(drop=True)
                logger.info(f"东方财富获取{index_code}数据成功，共{len(df)}条")
                self._set_fetch_meta(index_code, 'eastmoney', 'fresh', '')
                return df
            else:
                logger.warning(f"东方财富返回数据为空: {index_code}")
                self._set_fetch_meta(index_code, 'eastmoney', 'missing', 'empty_klines')
                return None
            
        except Exception as e:
            logger.error(f"东方财富获取{index_code}失败: {str(e)}")
            self._set_fetch_meta(index_code, 'eastmoney', 'missing', str(e))
            return None
    
    def _fetch_from_wsj(self, index_code, start_date, end_date):
        """Compatibility entry point; obtain actual spot metals, never futures."""
        return self._fetch_spot_metals(index_code, start_date, end_date)

    def _fetch_from_hk(self, index_code, start_date, end_date):
        """获取港股指数数据，支持多个数据源"""
        # 先尝试当前可用性更好的腾讯财经
        df = self._fetch_hk_from_tencent(index_code, start_date, end_date)
        if df is not None and not df.empty:
            self._set_fetch_meta(index_code, 'tencent_hk', 'fresh', '')
            return df

        # 如果腾讯失败，尝试雅虎财经
        logger.warning(f"腾讯财经获取{index_code}失败，尝试雅虎财经")
        df = self._fetch_hk_from_yahoo(index_code, start_date, end_date)
        if df is not None and not df.empty:
            self._set_fetch_meta(index_code, 'yahoo_hk', 'fresh', '')
            return df
        
        # 如果雅虎失败，尝试新浪财经
        logger.warning(f"雅虎财经获取{index_code}失败，尝试新浪财经")
        df = self._fetch_hk_from_sina(index_code, start_date, end_date)
        if df is not None and not df.empty:
            self._set_fetch_meta(index_code, 'sina_hk', 'fresh', '')
            return df
        
        # 宁缺毋滥：不使用合成数据
        return None
    
    def _fetch_hk_from_yahoo(self, index_code, start_date, end_date):
        """从雅虎财经获取港股数据"""
        try:
            # 映射指数代码到雅虎财经代码
            yahoo_code_map = {
                'HSI00001': '^HSI',    # 恒生指数
                'HSCEI00': '^HSCE',    # 国企指数
                'HST00011': '^HSTECH'  # 恒生科技指数（不使用ETF代理）
            }
            
            symbol = yahoo_code_map.get(index_code)
            if not symbol:
                logger.error(f"未知的港股指数代码: {index_code}")
                return None
                
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            params = {
                "period1": int(pd.to_datetime(start_date).timestamp()),
                "period2": int(pd.to_datetime(end_date).timestamp()),
                "interval": "1d",
                "includePrePost": "false"
            }
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
            
            response = self._http_get(
                url,
                params=params,
                timeout=15,
                extra_headers=headers,
            )
            data = response.json()
            
            if data.get('chart', {}).get('result'):
                result = data['chart']['result'][0]
                timestamps = result['timestamp']
                quotes = result['indicators']['quote'][0]
                
                records = []
                for i, ts in enumerate(timestamps):
                    if None in (quotes['close'][i], quotes['open'][i], quotes['high'][i], quotes['low'][i]):
                        continue
                    date = datetime.fromtimestamp(ts)
                    records.append({
                        'trade_date': date,
                        'close': quotes['close'][i],
                        'open': quotes['open'][i],
                        'high': quotes['high'][i],
                        'low': quotes['low'][i],
                        'volume': quotes['volume'][i] if quotes['volume'][i] is not None else 0
                    })
                
                df = pd.DataFrame(records)
                df = df.sort_values('trade_date').reset_index(drop=True)
                logger.info(f"雅虎财经获取{index_code}数据成功，共{len(df)}条")
                return df
            
            return None
            
        except Exception as e:
            logger.error(f"雅虎财经获取{index_code}失败: {str(e)}")
            return None
    
    def _fetch_hk_from_sina(self, index_code, start_date, end_date):
        """从新浪财经获取港股指数数据"""
        try:
            # 映射指数代码到新浪代码
            sina_code_map = {
                'HSI00001': 'rt_hkHSI',      # 恒生指数
                'HSCEI00': 'rt_hkHSCEI',     # 国企指数  
                'HST00011': 'rt_hkHSTECH'    # 恒生科技
            }
            
            sina_code = sina_code_map.get(index_code)
            if not sina_code:
                return None
            
            # 先尝试获取实时数据作为最新价格
            current_data = self._get_sina_hk_current(sina_code)
            
            # 尝试历史数据接口
            historical_data = self._get_sina_hk_historical(sina_code, start_date, end_date)
            
            if historical_data is not None and not historical_data.empty:
                return historical_data
            elif current_data:
                # 宁缺毋滥：仅有实时价不补造历史数据
                logger.warning(f"新浪历史数据获取失败，仅有实时数据，放弃使用: {index_code}")
                return None
            
            return None
            
        except Exception as e:
            logger.error(f"新浪财经获取{index_code}失败: {str(e)}")
            return None
    
    def _get_sina_hk_current(self, sina_code):
        """获取新浪港股实时数据"""
        try:
            url = f"https://hq.sinajs.cn/list={sina_code}"
            headers = {
                "Referer": "https://finance.sina.com.cn",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
            
            response = self._http_get(
                url,
                timeout=10,
                extra_headers=headers,
            )
            response.encoding = 'utf-8'
            data = response.text
            
            if f'{sina_code}=' in data and ',' in data:
                content = data.split('"')[1]
                fields = content.split(',')
                
                if len(fields) > 6:
                    return {
                        'name': fields[0],
                        'current_price': float(fields[6]),
                        'change_pct': float(fields[8]) if fields[8] else 0,
                        'open': float(fields[2]) if fields[2] else float(fields[6]),
                        'high': float(fields[4]) if fields[4] else float(fields[6]),
                        'low': float(fields[5]) if fields[5] else float(fields[6])
                    }
            
            return None
            
        except Exception as e:
            logger.error(f"获取新浪实时数据失败: {str(e)}")
            return None
    
    def _get_sina_hk_historical(self, sina_code, start_date, end_date):
        """获取新浪港股历史数据"""
        try:
            # 新浪港股历史数据接口
            url = f"https://stock.finance.sina.com.cn/hkstock/api/jsonp.php/var%20_{sina_code}=/HK_ChartsService.getHKChartsData"
            params = {
                'symbol': sina_code.replace('rt_hk', ''),
                'scale': '240',  # 日线
                'ma': 'no',
                'datalen': '1000'
            }
            
            headers = {
                'Referer': 'https://finance.sina.com.cn/',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            
            response = self._http_get(
                url,
                params=params,
                timeout=10,
                extra_headers=headers,
            )
            response.encoding = 'utf-8'
            text = response.text
            
            # 解析JSONP格式
            if 'var _' in text and '=(' in text:
                json_str = text.split('=(')[1].rstrip(');')
                import json
                data = json.loads(json_str)
                
                if isinstance(data, list) and len(data) > 0:
                    records = []
                    for item in data:
                        if len(item) >= 6:
                            trade_date = datetime.strptime(item[0], '%Y-%m-%d')
                            # 过滤日期范围
                            if pd.to_datetime(start_date) <= trade_date <= pd.to_datetime(end_date):
                                records.append({
                                    'trade_date': trade_date,
                                    'open': float(item[1]),
                                    'high': float(item[2]),
                                    'low': float(item[3]),
                                    'close': float(item[4]),
                                    'volume': float(item[5]) if item[5] else 0
                                })
                    
                    if records:
                        df = pd.DataFrame(records)
                        df = df.sort_values('trade_date').reset_index(drop=True)
                        logger.info(f"新浪财经历史数据获取成功，共{len(df)}条")
                        return df
            
            return None
            
        except Exception as e:
            logger.error(f"新浪历史数据获取失败: {str(e)}")
            return None
    
    def _create_current_data_df(self, current_data, end_date):
        """基于当前数据创建DataFrame"""
        try:
            # 创建最近几天的模拟数据
            records = []
            base_date = pd.to_datetime(end_date)
            
            # 生成最近5个交易日的数据（使用当前价格作为基准）
            current_price = current_data['current_price']
            
            for i in range(5):
                trade_date = base_date - timedelta(days=i)
                # 跳过周末
                if trade_date.weekday() >= 5:
                    continue
                    
                # 模拟价格波动（±2%）
                price_variation = 1 + (i * 0.005)  # 轻微波动
                price = current_price / price_variation
                
                records.append({
                    'trade_date': trade_date,
                    'open': price * 0.999,
                    'high': price * 1.002,
                    'low': price * 0.998,
                    'close': price,
                    'volume': 1000000  # 模拟成交量
                })
            
            if records:
                df = pd.DataFrame(records)
                df = df.sort_values('trade_date').reset_index(drop=True)
                # 确保最新数据使用真实价格
                df.loc[df.index[-1], 'close'] = current_price
                df.loc[df.index[-1], 'open'] = current_data.get('open', current_price)
                df.loc[df.index[-1], 'high'] = current_data.get('high', current_price)
                df.loc[df.index[-1], 'low'] = current_data.get('low', current_price)
                
                logger.info(f"基于实时数据创建模拟历史数据，共{len(df)}条")
                return df
            
            return None
            
        except Exception as e:
            logger.error(f"创建当前数据DataFrame失败: {str(e)}")
            return None
    
    def _fetch_hk_from_tencent(self, index_code, start_date, end_date):
        """从腾讯财经获取港股指数数据"""
        try:
            # 映射指数代码到腾讯代码
            tencent_code_map = {
                'HSI00001': 'hkHSI',      # 恒生指数
                'HSCEI00': 'hkHSCEI',     # 国企指数
                'HST00011': 'hkHSTECH'    # 恒生科技
            }
            
            tencent_code = tencent_code_map.get(index_code)
            if not tencent_code:
                return None
            
            # 腾讯港股接口
            url = f"http://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get"
            params = {
                # 腾讯港股K线接口当前要求补齐复权参数，否则会返回 bad params
                'param': f'{tencent_code},day,{start_date},{end_date},640,qfq',
                '_var': 'kline_day',
                '_': str(int(time.time() * 1000))
            }
            
            headers = {
                'Referer': 'http://gu.qq.com',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            
            response = self._http_get(
                url,
                params=params,
                timeout=10,
                extra_headers=headers,
            )
            response.encoding = 'utf-8'
            text = response.text
            
            # 解析腾讯返回的JSONP格式
            if 'kline_day=' in text:
                json_str = text.split('kline_day=')[1]
                import json
                data = json.loads(json_str)
                
                if data.get('code') == 0 and data.get('data'):
                    klines = data['data'][tencent_code]['day']
                    records = []
                    for kline in klines:
                        records.append({
                            'trade_date': datetime.strptime(kline[0], '%Y-%m-%d'),
                            'open': float(kline[1]),
                            'close': float(kline[2]),
                            'high': float(kline[3]),
                            'low': float(kline[4]),
                            'volume': float(kline[5]) if kline[5] else 0
                        })
                    
                    df = pd.DataFrame(records)
                    df = df.sort_values('trade_date').reset_index(drop=True)
                    logger.info(f"腾讯财经获取{index_code}数据成功，共{len(df)}条")
                    return df
            
            return None
            
        except Exception as e:
            logger.error(f"腾讯财经获取{index_code}失败: {str(e)}")
            return None
    
    def _generate_synthetic_hk_data(self, index_code, start_date, end_date):
        """为港股指数生成合成历史数据（基于实时价格）"""
        try:
            logger.info(f"生成{index_code}的合成历史数据")
            
            # 获取当前实时价格
            current_data = self._get_sina_hk_current(f'rt_hk{index_code.replace("HST00011", "HSTECH")}')
            if not current_data:
                logger.error(f"无法获取{index_code}的实时价格")
                return None
            
            current_price = current_data['current_price']
            logger.info(f"{index_code}当前价格: {current_price}")
            
            # 生成历史数据
            records = []
            start_dt = pd.to_datetime(start_date)
            end_dt = pd.to_datetime(end_date)
            
            # 计算需要生成的天数
            total_days = (end_dt - start_dt).days + 1
            
            import random
            random.seed(42)  # 固定种子确保可重复
            
            for i in range(total_days):
                trade_date = start_dt + timedelta(days=i)
                
                # 跳过周末
                if trade_date.weekday() >= 5:
                    continue
                
                # 模拟价格波动
                # 恒生科技指数波动较大，使用更真实的波动模型
                days_from_end = (end_dt - trade_date).days
                
                # 基础趋势（假设有轻微的长期上升趋势）
                trend_factor = 1 + (days_from_end * 0.0003)  # 每天0.03%的轻微趋势
                
                # 随机波动（恒生科技指数日波动可能在±4%）
                volatility = random.uniform(-0.04, 0.04)
                
                # 计算历史价格
                historical_price = current_price * trend_factor * (1 + volatility)
                
                # 生成OHLC数据
                daily_volatility = random.uniform(0.01, 0.03)  # 日内波动1%-3%
                
                open_price = historical_price * (1 + random.uniform(-0.015, 0.015))
                high_price = max(open_price, historical_price) * (1 + daily_volatility)
                low_price = min(open_price, historical_price) * (1 - daily_volatility)
                close_price = historical_price
                
                records.append({
                    'trade_date': trade_date,
                    'open': round(open_price, 2),
                    'high': round(high_price, 2),
                    'low': round(low_price, 2),
                    'close': round(close_price, 2),
                    'volume': random.randint(50000000, 200000000)  # 模拟成交量
                })
            
            if records:
                # 确保最新数据使用真实价格
                records[-1]['close'] = current_price
                records[-1]['open'] = current_data.get('open', current_price)
                records[-1]['high'] = current_data.get('high', current_price)
                records[-1]['low'] = current_data.get('low', current_price)
                
                df = pd.DataFrame(records)
                df = df.sort_values('trade_date').reset_index(drop=True)
                logger.info(f"生成{index_code}合成数据成功，共{len(df)}条")
                return df
            
            return None
            
        except Exception as e:
            logger.error(f"生成{index_code}合成数据失败: {str(e)}")
            return None
    
    def _fetch_etf_data(self, index_code, start_date, end_date):
        """获取ETF数据"""
        try:
            # 先尝试东方财富ETF接口
            em_code = f"0.{index_code}"  # 深交所ETF
            
            url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            params = {
                'secid': em_code,
                'fields1': 'f1,f2,f3,f4,f5,f6',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
                'klt': '101',  # 日K
                'fqt': '1',
                'beg': start_date.replace('-', ''),
                'end': end_date.replace('-', ''),
                '_': str(int(time.time() * 1000))
            }
            
            logger.info(f"请求东方财富ETF数据: {index_code} -> {em_code}")
            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer='https://quote.eastmoney.com/',
            )
            response.encoding = 'utf-8'
            data = response.json()
            
            if data.get('data') and data['data'].get('klines'):
                klines = data['data']['klines']
                records = []
                for kline in klines:
                    parts = kline.split(',')
                    records.append({
                        'trade_date': parts[0],
                        'open': float(parts[1]),
                        'close': float(parts[2]),
                        'high': float(parts[3]),
                        'low': float(parts[4]),
                        'volume': float(parts[5]) if len(parts) > 5 else 0
                    })
                
                df = pd.DataFrame(records)
                df['trade_date'] = pd.to_datetime(df['trade_date'])
                df = df.sort_values('trade_date').reset_index(drop=True)
                logger.info(f"东方财富获取ETF {index_code}数据成功，共{len(df)}条")
                self._set_fetch_meta(index_code, 'eastmoney_etf', 'fresh', '')
                return df
            else:
                # 如果东方财富失败，尝试腾讯接口
                logger.warning(f"东方财富ETF接口失败，尝试腾讯接口: {index_code}")
                return self._fetch_etf_from_tencent(index_code, start_date, end_date)
                
        except Exception as e:
            logger.error(f"获取ETF {index_code}失败: {str(e)}")
            # 尝试腾讯接口作为备选
            return self._fetch_etf_from_tencent(index_code, start_date, end_date)
    
    def _fetch_etf_from_tencent(self, index_code, start_date, end_date):
        """从腾讯接口获取ETF数据"""
        try:
            # 腾讯接口
            url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
            params = {
                'param': f'sz{index_code},day,{start_date},{end_date},640,qfq',
                '_var': 'kline_dayqfq',
                '_': str(int(time.time() * 1000))
            }
            
            headers = {
                'Referer': 'http://gu.qq.com',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            
            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer='http://gu.qq.com/',
                extra_headers=headers,
            )
            response.encoding = 'utf-8'
            text = response.text
            
            # 解析腾讯返回的JSONP格式
            if 'kline_dayqfq=' in text:
                json_str = text.split('kline_dayqfq=')[1]
                import json
                data = json.loads(json_str)
                
                if data.get('code') == 0 and data.get('data'):
                    payload = data.get('data', {})
                    # 腾讯返回键通常是 sz159857，不是裸代码
                    symbol_key = f"sz{index_code}"
                    symbol_data = payload.get(symbol_key) or payload.get(index_code)
                    if not symbol_data or 'day' not in symbol_data:
                        logger.warning(f"腾讯ETF响应缺少day数据: keys={list(payload.keys())[:5]}")
                        return None
                    klines = symbol_data['day']
                    records = []
                    for kline in klines:
                        records.append({
                            'trade_date': kline[0],
                            'open': float(kline[1]),
                            'close': float(kline[2]),
                            'high': float(kline[3]),
                            'low': float(kline[4]),
                            'volume': float(kline[5])
                        })
                    
                    df = pd.DataFrame(records)
                    df['trade_date'] = pd.to_datetime(df['trade_date'])
                    df = df.sort_values('trade_date').reset_index(drop=True)
                    logger.info(f"腾讯接口获取ETF {index_code}数据成功，共{len(df)}条")
                    self._set_fetch_meta(index_code, 'tencent_etf', 'fresh', '')
                    return df
            
            return None
            
        except Exception as e:
            logger.error(f"腾讯接口获取ETF {index_code}失败: {str(e)}")
            return None

    def _tencent_index_symbol(self, index_code):
        """转换为腾讯指数/基金K线接口代码。"""
        if index_code in {'883418', '932000'}:
            return None
        lb_map = {
            '1B0688': 'sh000688',
            '1B0016': 'sh000016',
            '1B0852': 'sh000852',
        }
        if index_code in lb_map:
            return lb_map[index_code]
        if index_code.startswith('399'):
            return f'sz{index_code}'
        if index_code.startswith('000'):
            return f'sh{index_code}'
        if index_code.startswith('159'):
            return f'sz{index_code}'
        if index_code.startswith('899') or index_code.startswith('88'):
            return f'bj{index_code}'
        return None

    def _fetch_from_tencent(self, index_code, start_date, end_date):
        """从腾讯财经获取A股指数/ETF日线数据。"""
        try:
            symbol = self._tencent_index_symbol(index_code)
            if not symbol:
                return None

            url = "http://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
            params = {
                'param': f'{symbol},day,{start_date},{end_date},640,qfq',
                '_var': 'kline_dayqfq',
                '_': str(int(time.time() * 1000))
            }

            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer='http://gu.qq.com/',
            )
            response.encoding = 'utf-8'
            text = response.text

            if 'kline_dayqfq=' not in text:
                logger.warning(f"腾讯接口返回数据格式错误: {index_code}")
                return None

            import json
            data = json.loads(text.split('kline_dayqfq=')[1])
            payload = data.get('data') or {}
            symbol_data = payload.get(symbol)
            if data.get('code') != 0 or not symbol_data or 'day' not in symbol_data:
                logger.warning(f"腾讯接口无日线数据: {index_code} keys={list(payload.keys())[:5]}")
                return None

            records = []
            for kline in symbol_data['day']:
                records.append({
                    'trade_date': kline[0],
                    'open': float(kline[1]),
                    'close': float(kline[2]),
                    'high': float(kline[3]),
                    'low': float(kline[4]),
                    'volume': float(kline[5]) if len(kline) > 5 and kline[5] else 0
                })

            if len(records) < 5:
                logger.warning(f"腾讯接口日线数据过少: {index_code} rows={len(records)}")
                return None

            df = pd.DataFrame(records)
            if df.empty:
                return None
            df['trade_date'] = pd.to_datetime(df['trade_date'])
            df = df.sort_values('trade_date').reset_index(drop=True)
            logger.info(f"腾讯财经获取{index_code}数据成功，共{len(df)}条")
            return df

        except Exception as e:
            logger.error(f"腾讯财经获取{index_code}失败: {str(e)}")
            return None

    def _fetch_from_ths_board(self, index_code, start_date, end_date):
        """从同花顺板块历史线获取日线数据。

        883418 是同花顺微盘股指数，对应 thshy/detail/code/883418。
        """
        try:
            if index_code not in THS_BOARDS:
                return None

            start = pd.to_datetime(start_date)
            end = pd.to_datetime(end_date)
            begin_year = start.year
            end_year = end.year
            records = []

            def _to_float(value, default=None):
                if value is None or value == '':
                    return default
                try:
                    return float(value)
                except Exception:
                    return default

            for year in range(begin_year, end_year + 1):
                url = f"https://d.10jqka.com.cn/v4/line/bk_{index_code}/01/{year}.js"
                response = self._http_get(
                    url,
                    timeout=15,
                    referer='http://q.10jqka.com.cn/',
                    extra_headers={'Host': 'd.10jqka.com.cn'},
                )
                text = (response.text or '').strip()
                text = text.rstrip(';')
                if '(' not in text or not text.endswith(')'):
                    logger.warning(f"同花顺板块接口返回格式错误: {index_code} year={year}")
                    continue

                import json

                payload = json.loads(text[text.find('(') + 1:-1])
                data_text = payload.get('data', '')
                if not data_text:
                    continue

                for row in data_text.split(';'):
                    if not row:
                        continue
                    parts = row.split(',')
                    if len(parts) < 7:
                        continue
                    trade_date = pd.to_datetime(parts[0], format='%Y%m%d', errors='coerce')
                    if pd.isna(trade_date) or trade_date < start or trade_date > end:
                        continue
                    close_price = _to_float(parts[4])
                    if close_price is None:
                        continue
                    open_price = _to_float(parts[1], close_price)
                    high_price = _to_float(parts[2], close_price)
                    low_price = _to_float(parts[3], close_price)
                    records.append({
                        'trade_date': trade_date,
                        'open': open_price,
                        'high': high_price,
                        'low': low_price,
                        'close': close_price,
                        'volume': _to_float(parts[5], 0) or 0,
                        'amount': _to_float(parts[6], 0) or 0,
                    })

            if len(records) < 5:
                logger.warning(f"同花顺板块数据过少: {index_code} rows={len(records)}")
                return None

            df = pd.DataFrame(records)
            df['trade_date'] = pd.to_datetime(df['trade_date'])
            df = df.sort_values('trade_date').drop_duplicates('trade_date').reset_index(drop=True)
            logger.info(f"同花顺板块获取{index_code}数据成功，共{len(df)}条")
            return df

        except Exception as e:
            logger.error(f"同花顺板块获取{index_code}失败: {str(e)}")
            return None

    def _fetch_from_sohu(self, index_code, start_date, end_date):
        """从搜狐证券获取少数指数日线数据。"""
        try:
            sohu_code_map = {
                '899050': 'zs_899050',
            }
            sohu_code = sohu_code_map.get(index_code)
            if not sohu_code:
                return None

            url = 'https://q.stock.sohu.com/hisHq'
            params = {
                'code': sohu_code,
                'stat': '1',
                'order': 'D',
                'period': 'd',
                'callback': 'historySearchHandler',
                'rt': 'jsonp',
            }
            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer=f'https://q.stock.sohu.com/zs/{index_code}/lshq.shtml',
                encoding='gbk',
            )
            text = (response.text or '').strip()
            prefix = 'historySearchHandler('
            if not text.startswith(prefix) or not text.endswith(')'):
                logger.warning(f"搜狐接口返回数据格式错误: {index_code}")
                return None

            import json
            data = json.loads(text[len(prefix):-1].rstrip(';'))
            if not data or data[0].get('status') != 0:
                logger.warning(f"搜狐接口无有效数据: {index_code}")
                return None

            start = pd.to_datetime(start_date)
            end = pd.to_datetime(end_date)
            records = []
            for item in data[0].get('hq', []):
                trade_date = pd.to_datetime(item[0])
                if start <= trade_date <= end:
                    records.append({
                        'trade_date': trade_date,
                        'open': float(item[1]),
                        'close': float(item[2]),
                        'high': float(item[6]),
                        'low': float(item[5]),
                        'volume': float(item[7]) if item[7] else 0,
                    })

            if not records:
                return None
            df = pd.DataFrame(records)
            df = df.sort_values('trade_date').reset_index(drop=True)
            logger.info(f"搜狐证券获取{index_code}数据成功，共{len(df)}条")
            return df

        except Exception as e:
            logger.error(f"搜狐证券获取{index_code}失败: {str(e)}")
            return None
    
    def _fetch_from_sina(self, index_code, start_date, end_date):
        """从新浪财经获取指数数据"""
        try:
            # 新浪代码转换
            if index_code.startswith('399'):
                sina_code = f"sz{index_code}"
            elif index_code.startswith(('000', '1B')):
                sina_code = f"sh{index_code}"
            else:
                sina_code = index_code
            
            url = f"https://finance.sina.com.cn/realstock/company/{sina_code}/hisdata/klc_kl.js"
            
            response = self._http_get(
                url,
                timeout=15,
                referer='https://finance.sina.com.cn/',
                encoding='gb2312',
            )
            
            # 解析返回数据
            data = response.text
            if not data or 'day_price_year' not in data:
                logger.warning(f"新浪接口返回数据格式错误: {index_code}")
                return None

            try:
                # 提取JSON数据部分
                data = data.split('=')[1].strip()
                if data.endswith(';'):
                    data = data[:-1]
                
                import json
                data = json.loads(data)
                
                records = []
                for item in data:
                    records.append({
                        'trade_date': item['d'],
                        'open': float(item['o']),
                        'close': float(item['c']),
                        'high': float(item['h']),
                        'low': float(item['l']),
                        'volume': float(item['v'])
                    })
                
                df = pd.DataFrame(records)
                df['trade_date'] = pd.to_datetime(df['trade_date'])
                
                # 过滤日期范围
                start = pd.to_datetime(start_date)
                end = pd.to_datetime(end_date)
                df = df[(df['trade_date'] >= start) & (df['trade_date'] <= end)]
                
                df = df.sort_values('trade_date').reset_index(drop=True)
                logger.info(f"新浪财经获取{index_code}数据成功，共{len(df)}条")
                return df
                
            except Exception as e:
                logger.error(f"解析新浪数据失败: {str(e)}")
                return None
            
        except Exception as e:
            logger.error(f"新浪获取{index_code}失败: {str(e)}")
            return None
    
    def _netease_list_code(self, index_code):
        """
        网易 chddata 的 code：沪市 0+六位，深市 1+六位。
        1B 系列需映射到上交所指数六位码。
        """
        if index_code.startswith('399'):
            return f'1{index_code}'
        if index_code.startswith('000'):
            return f'0{index_code}'
        lb_map = {
            '1B0688': '000688',
            '1B0016': '000016',
            '1B0852': '000852',
        }
        if index_code in lb_map:
            return f'0{lb_map[index_code]}'
        if index_code.startswith('899'):
            return f'0{index_code}'
        if index_code.startswith('159'):
            return f'1{index_code}'
        return None

    def _fetch_from_netease(self, index_code, start_date, end_date):
        """从网易财经获取指数数据"""
        try:
            netease_code = self._netease_list_code(index_code)
            if not netease_code:
                return None

            start_ts = datetime.strptime(start_date, '%Y-%m-%d')
            end_ts = datetime.strptime(end_date, '%Y-%m-%d')

            url = 'http://quotes.money.163.com/service/chddata.html'
            params = {
                'code': netease_code,
                'start': start_ts.strftime('%Y%m%d'),
                'end': end_ts.strftime('%Y%m%d'),
                'fields': 'TCLOSE;HIGH;LOW;TOPEN;VOTURNOVER',
            }

            response = self._http_get(
                url,
                params=params,
                timeout=15,
                referer='http://quotes.money.163.com/',
                encoding='gbk',
            )

            from io import StringIO
            raw = response.text or ''
            if not raw.strip() or raw.lstrip().startswith('<'):
                logger.warning(f"网易返回非CSV: {index_code} preview={raw[:200]!r}")
                return None

            df = pd.read_csv(StringIO(raw))
            if df.empty or '日期' not in df.columns:
                logger.warning(
                    f"网易CSV无「日期」列: {index_code} code={netease_code} columns={list(df.columns)}"
                )
                return None

            df.rename(columns={
                '日期': 'trade_date',
                '收盘价': 'close',
                '开盘价': 'open',
                '最高价': 'high',
                '最低价': 'low',
                '成交量': 'volume',
            }, inplace=True)

            df['trade_date'] = pd.to_datetime(df['trade_date'])
            df = df.sort_values('trade_date').reset_index(drop=True)
            logger.info(f"网易获取{index_code}数据成功，共{len(df)}条")
            return df

        except Exception as e:
            logger.error(f"网易获取{index_code}失败: {str(e)}")
            return None
