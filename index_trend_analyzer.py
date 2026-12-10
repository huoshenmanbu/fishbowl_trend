# -*- coding: utf-8 -*-
"""
渔盆趋势模型 - 指数趋势分析核心模块
基于20日均线判断指数YES/NO状态，计算偏离率和状态转换；
并基于 MA5/MA10 给出金叉、死叉或当前多空排列信号。
"""
import os
import json
import logging
import pandas as pd
from atomic_json import write_json
from datetime import datetime, timedelta

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler('logs/trend_analyzer.log'), logging.StreamHandler()]
)
logger = logging.getLogger('index_trend_analyzer')


def _compute_ma5_ma10_signal(quote_df):
    """
    基于相邻两个交易日的 MA5、MA10 判定金叉/死叉；否则给出当前多头/空头排列。
    quote_df 须已含 ma5、ma10 列，且按交易日升序。
    """
    if quote_df is None or len(quote_df) < 2:
        return ''
    if 'ma5' not in quote_df.columns or 'ma10' not in quote_df.columns:
        return ''
    prev = quote_df.iloc[-2]
    curr = quote_df.iloc[-1]
    if pd.isna(prev['ma5']) or pd.isna(prev['ma10']) or pd.isna(curr['ma5']) or pd.isna(curr['ma10']):
        return ''
    p5, p10 = float(prev['ma5']), float(prev['ma10'])
    c5, c10 = float(curr['ma5']), float(curr['ma10'])
    if p5 <= p10 and c5 > c10:
        return '金叉'
    if p5 >= p10 and c5 < c10:
        return '死叉'
    if c5 > c10:
        return '多头'
    if c5 < c10:
        return '空头'
    # MA5 与 MA10 重合（极少）：归入空头
    return '空头'


class IndexTrendAnalyzer:
    """指数趋势分析器"""
    
    def __init__(self, data_source, ma_period=20):
        """
        初始化趋势分析器
        :param data_source: 数据源实例
        :param ma_period: 均线周期，默认20日
        """
        self.data_source = data_source
        self.ma_period = ma_period
        self.status_path = 'data/trend_status'
        os.makedirs(self.status_path, exist_ok=True)
        
        # 加载历史状态
        self.history_status = self._load_history_status()
    
    def _load_history_status(self):
        """加载历史状态记录"""
        status_file = os.path.join(self.status_path, 'trend_status_history.json')
        if os.path.exists(status_file):
            try:
                with open(status_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"加载历史状态失败: {str(e)}")
                return {}
        return {}
    
    def _save_history_status(self):
        """保存历史状态记录"""
        status_file = os.path.join(self.status_path, 'trend_status_history.json')
        try:
            write_json(status_file, self.history_status)
            logger.info(f"历史状态已保存")
        except Exception as e:
            logger.error(f"保存历史状态失败: {str(e)}")
    
    def analyze_index_trend(self, index_code, index_name, rank=None, force_refresh=False, as_of=None):
        """Compute from trading history, independently of when the program last ran."""
        end = pd.Timestamp(as_of or datetime.now().date()).normalize()
        result = {
            'rank': None, 'index_code': index_code, 'index_name': index_name,
            'status': 'MISSING', 'price_change_pct': None, 'current_price': None,
            'threshold': None, 'deviation_rate': None, 'volume_ratio': None,
            'rank_change': None, 'status_change_time': None, 'status_change_price': None,
            'interval_change_pct': None, 'ma5_ma10_signal': '', 'trade_date': None,
            'source': '', 'data_quality': 'missing', 'error_reason': '',
            'is_status_change': False, 'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        try:
            frame = self.data_source.get_index_quote(
                index_code, (end - pd.Timedelta(days=730)).strftime('%Y-%m-%d'),
                end.strftime('%Y-%m-%d'), force_refresh=force_refresh, min_rows=max(2, self.ma_period))
            meta = self.data_source.get_last_fetch_meta(index_code) if hasattr(self.data_source, 'get_last_fetch_meta') else {}
            result.update({k: (meta or {}).get(k, result[k]) for k in ('source', 'data_quality', 'error_reason')})
            if frame is None or frame.empty or not {'trade_date', 'close'}.issubset(frame.columns):
                result.update(data_quality='missing', error_reason=result['error_reason'] or 'no_history')
                return result
            frame = frame.copy()
            frame['trade_date'] = pd.to_datetime(frame['trade_date'], errors='coerce').dt.normalize()
            frame['close'] = pd.to_numeric(frame['close'], errors='coerce')
            frame = frame.dropna(subset=['trade_date', 'close'])
            frame = frame[(frame['trade_date'] <= end) & (frame['close'] > 0) & (frame['close'] < float('inf'))]
            frame = frame.sort_values('trade_date').drop_duplicates('trade_date', keep='last').reset_index(drop=True)
            if frame.empty:
                result.update(data_quality='missing', error_reason='no_history_before_report_date')
                return result
            result['trade_date'] = frame.iloc[-1]['trade_date'].strftime('%Y-%m-%d')
            if len(frame) < self.ma_period:
                result.update(data_quality='missing', error_reason=f'insufficient_history:{len(frame)}/{self.ma_period}')
                return result
            # Calculate every rolling indicator on the complete series before filtering.
            frame['ma20'] = frame['close'].rolling(self.ma_period).mean()
            frame['ma5'] = frame['close'].rolling(5).mean()
            frame['ma10'] = frame['close'].rolling(10).mean()
            frame['deviation'] = (frame['close'] / frame['ma20'] - 1) * 100
            valid = frame[frame['ma20'].notna()].copy()
            states = valid['close'] >= valid['ma20']
            transitions = valid.index[states.ne(states.shift()) & states.shift().notna()]
            latest = frame.iloc[-1]
            price = float(latest['close'])
            status = 'YES' if price >= latest['ma20'] else 'NO'
            change_date = None
            base_price = None
            if len(transitions):
                change_index = transitions[-1]
                change_date = frame.loc[change_index, 'trade_date'].strftime('%Y-%m-%d')
                base_price = float(frame.loc[change_index - 1, 'close'])
            volume_ratio = None
            if 'volume' in frame:
                volumes = pd.to_numeric(frame['volume'], errors='coerce')
                prior = volumes.iloc[-6:-1]
                if len(prior) == 5 and prior.gt(0).all() and prior.lt(float('inf')).all() and pd.notna(volumes.iloc[-1]) and 0 < volumes.iloc[-1] < float('inf'):
                    volume_ratio = round(float(volumes.iloc[-1] / prior.mean()), 2)
            quality = (meta or {}).get('data_quality', 'fresh')
            # Calendar age only flags clearly old quotes, not ordinary weekend/holiday gaps.
            if quality != 'cache_stale' and (end - latest['trade_date']).days > 7:
                quality = 'lagging'
            result.update({
                'rank': rank, 'status': status,
                'price_change_pct': round((price / float(frame.iloc[-2]['close']) - 1) * 100, 2),
                'current_price': round(price, 2), 'threshold': round(float(latest['ma20']), 2),
                'deviation_rate': round(float(latest['deviation']), 2),
                'volume_ratio': volume_ratio, 'ma5_ma10_signal': _compute_ma5_ma10_signal(frame),
                'status_change_time': change_date, 'status_change_price': base_price,
                'interval_change_pct': round((price / base_price - 1) * 100, 2) if base_price else None,
                'is_status_change': change_date == result['trade_date'], 'data_quality': quality,
                'history_note': '' if change_date else '历史窗口内未找到状态转换，区间收益未知',
            })
            if not hasattr(self, '_rank_frames'):
                self._rank_frames = {}
            self._rank_frames[index_code] = valid[['trade_date', 'deviation']].copy()
            if as_of is None:
                self.history_status[index_code] = {
                    'status': status, 'status_change_time': change_date,
                    'status_change_price': base_price, 'trade_date': result['trade_date'],
                    'basis': 'previous_close_before_transition',
                }
            return result
        except Exception as exc:
            logger.exception('分析 %s 失败', index_code)
            result.update(data_quality='missing', error_reason=type(exc).__name__ + ':' + str(exc))
            return result

    def analyze_all_indices(self, index_list, force_refresh=False, as_of=None):
        """Rank each configured group independently on a shared report-date calendar."""
        self._rank_frames = {}
        results = []
        for info in index_list:
            result = self.analyze_index_trend(info['code'], info['name'], force_refresh=force_refresh, as_of=as_of)
            result['group'] = info.get('group', 'market')
            results.append(result)
        if as_of is None:
            self._save_history_status()
        end = pd.Timestamp(as_of or datetime.now().date()).strftime('%Y-%m-%d')
        # Report comparison dates are the two latest observed trading dates, not two program runs.
        all_dates = sorted({day.strftime('%Y-%m-%d') for frame in self._rank_frames.values() for day in frame['trade_date']})
        report_date = all_dates[-1] if all_dates else end
        previous_date = all_dates[-2] if len(all_dates) > 1 else None
        groups = list(dict.fromkeys(r['group'] for r in results))
        ordered = []
        for group in groups:
            rows = [r for r in results if r['group'] == group]
            current, previous = {}, {}
            for row in rows:
                code = row['index_code']
                frame = self._rank_frames.get(code)
                if frame is not None:
                    current[code] = float(frame.iloc[-1]['deviation'])
                    before = frame[frame['trade_date'] <= pd.Timestamp(previous_date)] if previous_date else frame.iloc[:0]
                    if not before.empty:
                        previous[code] = float(before.iloc[-1]['deviation'])
            # Stable tie-breaker by code, identical on both dates.
            current_ranks = {code: i for i, code in enumerate(sorted(current, key=lambda c: (-current[c], c)), 1)}
            previous_ranks = {code: i for i, code in enumerate(sorted(previous, key=lambda c: (-previous[c], c)), 1)}
            comparable = len(current) == len(previous) == len(rows) and all(r['data_quality'] not in ('cache_stale', 'lagging', 'missing') for r in rows)
            for row in rows:
                code = row['index_code']
                row.update(rank=current_ranks.get(code), report_date=report_date,
                           rank_reference_date=previous_date, ranking_complete=len(current) == len(rows))
                row['rank_change'] = previous_ranks[code] - current_ranks[code] if comparable else None
                row['is_status_change'] = bool(row['status_change_time'] and row['status_change_time'] == report_date)
            rows.sort(key=lambda row: (row['rank'] is None, row['rank'] or 0, row['index_code']))
            ordered.extend(rows)
            # Re-running a date replaces that date's snapshot without shifting its baseline.
            folder = os.path.join(self.status_path, 'rank_history', group)
            os.makedirs(folder, exist_ok=True)
            write_json(os.path.join(folder, report_date + '.json'), {
                'report_date': report_date, 'reference_date': previous_date,
                'ranks': current_ranks, 'previous_ranks': previous_ranks,
                'complete': comparable, 'members': [r['index_code'] for r in rows],
            })
        return ordered

    def get_status_change_summary(self, results):
        return {
            'total': len(results),
            'yes_count': sum(r['status'] == 'YES' for r in results),
            'no_count': sum(r['status'] == 'NO' for r in results),
            'missing_count': sum(r['status'] == 'MISSING' for r in results),
            'new_yes': [r['index_name'] for r in results if r.get('is_status_change') and r['status'] == 'YES'],
            'new_no': [r['index_name'] for r in results if r.get('is_status_change') and r['status'] == 'NO'],
        }
