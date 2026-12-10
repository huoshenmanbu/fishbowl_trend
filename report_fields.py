"""Shared table contract for text and exported HTML reports."""
from math import isfinite

FIELDS = [
    ('rank', '排名'), ('index_code', '代码'), ('index_name', '名称'),
    ('price_change_pct', '涨幅%'), ('current_price', '现价'),
    ('threshold', '20日均线'), ('deviation_rate', '偏离率'),
    ('volume_ratio', '量比'), ('status_change_time', '状态转换时间'),
    ('interval_change_pct', '区间涨跌幅'), ('rank_change', '排名变化'),
    ('trade_date', '行情日期'), ('status', '状态'), ('ma5_ma10_signal', 'MA5/MA10'),
    ('source', '数据源'), ('data_quality', '数据质量'),
]
QUALITY_NAMES = {'fresh': '接口数据', 'cache_fresh': '缓存', 'cache_stale': '过期缓存',
                 'lagging': '行情滞后', 'missing': '缺失'}


def format_field(row, key):
    value = row.get(key)
    if value is None or value == '':
        return '—'
    if key == 'data_quality':
        return QUALITY_NAMES.get(value, str(value))
    if key == 'status' and value == 'MISSING':
        return '缺失'
    if isinstance(value, (float, int)):
        if not isfinite(value):
            return '—'
        if key.endswith('_pct') or key == 'deviation_rate':
            return f'{value:+.2f}%'
        if key == 'rank_change':
            return f'{int(value):+d}' if value else '0'
        if key == 'rank':
            return str(int(value))
        return f'{value:.2f}'
    return str(value)
