"""PM2 market collector. All displayed timestamps use Asia/Shanghai."""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from threading import Lock, local
from urllib.parse import urlsplit
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytz
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib3.exceptions import InvalidHeader

from atomic_json import collection_lock, write_json, write_latest_report
from index_data_source import IndexDataSource
from index_trend_analyzer import IndexTrendAnalyzer
from instrument_catalog import GROUP_NAMES, METRIC_NOTES
from main_trend import load_index_config

BJ = pytz.timezone('Asia/Shanghai')
ROOT = Path('data/trend_status')
STATE = ROOT / 'market_schedule.json'
LATEST = ROOT / 'latest_trend_result.json'
# Intraday times are Beijing time except XNYS, which uses New York time.
SLOTS = {
    'XSHG': (['09:40', '10:30', '11:35', '13:30', '14:30', '14:55'], 5),
    'XHKG': (['12:05'], 15), 'XTKS': (['10:35'], 10),
    'XTAI': (['11:10'], 10), 'XKRX': (['11:10'], 10), 'XNYS': (['11:40'], 15),
}
MARKETS = {'HSCEI': 'XHKG', 'HSI': 'XHKG', 'HS2083': 'XHKG', 'N225': 'XTKS',
           'TWII': 'XTAI', 'KS11': 'XKRX', 'SPX': 'XNYS', 'NDX': 'XNYS',
           'AUUSDO': 'spot', 'AGUSDO': 'spot'}


def equity_slots(now, market, calendar):
    local = now.astimezone(calendar.tz)
    session = pd.Timestamp(local.date())
    if not calendar.is_session(session):
        return []
    opened, closed = calendar.session_open(session), calendar.session_close(session)
    hours, delay = SLOTS[market]
    slots = []
    for hour in hours:
        zone = calendar.tz if market == 'XNYS' else BJ
        at = pd.Timestamp(f'{session.date()} {hour}', tz=zone)
        if opened <= at < closed:
            slots.append((at, False, str(session.date())))
    slots.append((closed + timedelta(minutes=delay), True, str(session.date())))
    return slots


@lru_cache(maxsize=1)
def default_metal_calendar():
    import exchange_calendars as xc
    return xc.get_calendar('CMES')


def spot_slots(now):
    path = Path(os.getenv('FISHBOWL_SPOT_CALENDAR', 'config/spot_sessions.json'))
    if path.exists():
        intervals = json.loads(path.read_text(encoding='utf-8'))
    elif os.getenv('FISHBOWL_SPOT_CALENDAR'):
        raise FileNotFoundError(path)
    else:
        intervals = None
    slots = []
    for hour in ['02:10', '08:10', '14:10', '20:10']:
        at = pd.Timestamp(f'{now.date()} {hour}', tz=BJ)
        if intervals is None:
            active = default_metal_calendar().is_open_on_minute(at.tz_convert('UTC'))
        else:
            active = any(pd.Timestamp(start) <= at < pd.Timestamp(end) for start, end in intervals)
        if active:
            slots.append((at, False, str(now.date())))
    return slots


GRACE = timedelta(minutes=5)


def expected_date(market, at, session):
    if market != 'spot':
        return session
    # A Beijing 02:10 observation still belongs to the preceding New York day.
    local_time = at.astimezone(pytz.timezone('America/New_York'))
    day = local_time.date()
    if local_time.hour >= 17:
        day += timedelta(days=1)
    return day.isoformat()


@lru_cache(maxsize=96)
def read_bar_file(path, modified_ns, size, start, end):
    # Atomic CSV replacement invalidates the key. The analyzer copies before mutation.
    return IndexDataSource._normalize_quote(pd.read_csv(path), start, end)


def quote_time(row):
    stamp = pd.to_datetime(row.get('quote_as_of'), errors='coerce')
    if pd.isna(stamp) or stamp.tzinfo is None:
        return None
    return stamp.tz_convert(BJ)


class SnapshotSource:
    """Read the best available bar per symbol and check it against its own market."""
    def __init__(self, cache, expected, latest, due=None, now=None):
        self.due = due or {}
        self.now = now or datetime.now(BJ)
        self.stamps = {}
        self.cache = Path(cache)
        self.expected = expected
        self.latest = latest
        self.meta = {}
        self.collected = {}

    def get_index_quote(self, code, start, end, force_refresh=False, min_rows=1):
        best = None
        paths = sorted(self.cache.glob(f'v3_{code}_*.csv'), key=lambda path: path.stem[-10:], reverse=True)
        for path in paths:
            # The filename's end date bounds the newest possible bar.
            if best and path.stem[-10:] < best[0][0].date().isoformat():
                break
            try:
                stat = path.stat()
                frame = read_bar_file(path, stat.st_mtime_ns, stat.st_size, start, end)
                if len(frame) < min_rows:
                    continue
                score = (frame.trade_date.iloc[-1], stat.st_mtime)
                if best is None or score > best[0]:
                    best = (score, frame)
            except (OSError, ValueError):
                logging.warning('Ignoring unreadable cache %s', path, exc_info=True)
        if best is None:
            return pd.DataFrame()
        (trade_date, collected), frame = best
        market = MARKETS.get(code, 'XSHG')
        expected = self.expected.get(market)
        session = trade_date.date().isoformat()
        collected_at = datetime.fromtimestamp(collected, BJ)
        stamp = quote_time(frame.iloc[-1])
        if stamp is not None:
            self.stamps[code] = stamp.isoformat()
        slot = self.due.get(market)
        reason = ''
        if expected and session < expected:
            reason = '行情日期早于预期交易日 ' + expected
        elif self.latest.get(code, {}).get('fresh') is False:
            reason = '最近一次采集未取得新行情'
        elif slot and self.now >= slot[0] + GRACE:
            at, closing, _ = slot
            if collected_at < at:
                reason = '已错过本轮采集'
            elif not closing and stamp is not None and stamp < at - GRACE:
                reason = '行情时间早于预期'
        elif self.due and not slot:
            reason = '交易日历不可用'
        self.meta[code] = {
            'source': str(frame['__source'].iloc[-1]) if '__source' in frame else 'cache',
            'data_quality': 'lagging' if reason else 'cache_fresh',
            'error_reason': reason,
        }
        self.collected[code] = collected_at.strftime('%Y-%m-%d %H:%M:%S')
        return frame

    def get_last_fetch_meta(self, code):
        return self.meta.get(code, {})


def publish(config, members, cache, state, due, now):
    latest = {}
    for key in sorted(state, key=lambda key: pd.Timestamp(key.split('/', 1)[1])):
        latest.update(state[key])
    expected = {market: expected_date(market, slot[0], slot[2]) for market, slot in due.items()}
    snapshots = SnapshotSource(cache, expected, latest, due, now)
    analyzer = IndexTrendAnalyzer(snapshots, config['ma_period'])
    rows = analyzer.analyze_all_indices(members)
    for row in rows:
        code = row['index_code']
        row['collected_at'] = snapshots.collected.get(code)
        row['market'] = MARKETS.get(code, 'XSHG')
        slot = due.get(row['market'])
        row['expected_at'] = slot[0].astimezone(BJ).isoformat() if slot else None
        row['quote_as_of'] = snapshots.stamps.get(code)
        row['is_stale'] = row['data_quality'] in ('lagging', 'cache_stale', 'missing')
        entry = latest.get(code, {})
        if not row['is_stale'] and 'close_status' in entry and entry.get('session') == row.get('trade_date'):
            row['close_status'] = entry['close_status']
    if rows:
        write_latest_report(LATEST, dict(schema_version=3, results=rows, report_date=rows[0]['report_date'],
                                requested_date=str(now.date()), update_time=now.strftime('%Y-%m-%d %H:%M:%S'),
                                groups=[{'id': g, 'name': GROUP_NAMES[g]} for g in ('market','sector')],
                                metric_notes=METRIC_NOTES, summary=analyzer.get_status_change_summary(rows)))


def due_slots(now, calendars):
    due = {}
    for market in (*SLOTS, 'spot'):
        try:
            if market == 'spot':
                slots = spot_slots(now)
                for days in range(1, 8):
                    if any(slot[0] <= now for slot in slots):
                        break
                    slots.extend(spot_slots(now - timedelta(days=days)))
            else:
                calendar = calendars[market]
                slots = equity_slots(now, market, calendar)
                if not any(at <= now for at, _, _ in slots):
                    day = pd.Timestamp(now.astimezone(calendar.tz).date()) - pd.Timedelta(days=1)
                    session = calendar.date_to_session(day, direction='previous')
                    closed = calendar.session_close(session)
                    slots = [(closed + timedelta(minutes=SLOTS[market][1]), True, str(session.date()))]
            elapsed = [slot for slot in slots if slot[0] <= now]
            if elapsed:
                due[market] = max(elapsed, key=lambda slot: slot[0])
        except Exception:
            logging.exception('Could not read %s calendar', market)
    return due


def bar_signature(row):
    return [None if pd.isna(row.get(field)) else float(row[field])
            for field in ('open', 'high', 'low', 'close', 'volume')]


def close_result(frame, previous, cutoff):
    row = frame.iloc[-1]
    if str(row.get('bar_final', '')).lower() == 'true':
        return '已确认', None
    raw_stamp = row.get('quote_as_of')
    if pd.notna(raw_stamp):
        stamp = pd.to_datetime(raw_stamp, errors='coerce')
        if pd.notna(stamp) and stamp.tzinfo is not None and cutoff <= stamp <= datetime.now(BJ) and (
                stamp.tz_convert(cutoff.tzinfo).date() == cutoff.date()):
            return '已确认', None
        return '待确认', None
    # A second matching post-close response is corroboration, not an official final bar.
    signature = bar_signature(row)
    status = '收盘后已复核' if signature == previous else '待确认'
    return status, signature


class ProviderAdapter(HTTPAdapter):
    """Throttle each actual send, including retries and direct proxy fallback."""
    lock = Lock()
    next_request = {}

    def send(self, request, **kwargs):
        host = urlsplit(request.url).hostname
        while True:
            with self.lock:
                now = time.monotonic()
                wait = self.next_request.get(host, now) - now
                if wait <= 0:
                    self.next_request[host] = now + 0.5
                    break
            time.sleep(wait)
        response = super().send(request, **kwargs)
        if response.status_code == 429:
            try:
                delay = Retry().get_retry_after(response) or 5
            except (InvalidHeader, ValueError):
                delay = 5
            with self.lock:
                self.next_request[host] = max(self.next_request[host], time.monotonic() + max(5, delay))
        return response


class CollectorSource(IndexDataSource):
    def __init__(self):
        super().__init__()
        for session in (self._session, self.ths_official._session):
            for prefix in ('http://', 'https://'):
                session.mount(prefix, ProviderAdapter())


class Collector:
    def __init__(self, executor, calendars, config, members, state):
        self.executor = executor
        self.calendars = calendars
        self.config = config
        self.members = members
        self.state = state
        self.workers = local()
        self.pending = {}
        self.cache = 'data/index_quote'
        self.dirty = False
        self.last_publish = None
        self.checked_slots = ()

    def fetch(self, code, end, expected):
        if not hasattr(self.workers, 'source'):
            self.workers.source = CollectorSource()
        return self.workers.source.get_index_quote(
            code, str(end - timedelta(days=730)), str(end), force_refresh=True,
            min_rows=self.config['ma_period'], expected_date=expected)

    def tick(self, now, manual_attempts=None):
        due = due_slots(now, self.calendars)
        for code, (future, market, at, closing, session, key) in list(self.pending.items()):
            if not future.done():
                continue
            del self.pending[code]
            record = self.state.setdefault(key, {})
            previous = record.get(code, {})
            fresh, status, signature = False, '待确认', None
            try:
                frame = future.result()
                if not frame.empty:
                    actual = frame.trade_date.iloc[-1].date()
                    minimum = pd.Timestamp(session).date()
                    fresh = actual == minimum
                    stamp = quote_time(frame.iloc[-1])
                    if not closing and stamp is not None and stamp < at - GRACE:
                        fresh = False
                    if fresh and closing:
                        cutoff = (at - timedelta(minutes=SLOTS[market][1])).tz_convert(self.calendars[market].tz)
                        if market == 'XHKG':
                            cutoff += timedelta(minutes=10)
                        signature = bar_signature(frame.iloc[-1])
                        prior = previous.get('signature')
                        eligible = time.time() >= previous.get('next', 0)
                        status, _ = close_result(frame, prior if eligible else None, cutoff)
                        if previous.get('done') and prior == signature and status != '已确认':
                            status = previous['close_status']
            except Exception:
                fresh = False
                logging.exception('Collection failed for %s', code)
            manual = manual_attempts is not None
            attempts = previous.get('attempts', 0)
            if manual and not fresh and previous.get('done'):
                continue
            changed = closing and fresh and signature and signature != previous.get('signature')
            if changed and (previous.get('done') or manual):
                attempts = 0
            entry = dict(done=fresh and (not closing or status != '待确认'),
                         fresh=fresh, attempts=attempts + int(not manual),
                         next=time.time()+(300 if closing else 120), session=session)
            if manual and not changed:
                entry['next'] = previous.get('next', entry['next'])
            if closing:
                entry.update(close_status=status, signature=signature)
                if not entry['done']:
                    if manual and changed:
                        entry['recheck_until'] = time.time() + 1200
                    elif previous.get('recheck_until'):
                        entry['recheck_until'] = previous['recheck_until']
            record[code] = entry
            self.dirty = True

        self.schedule(now, due, manual_attempts)
        expired = tuple((market, slot[0]) for market, slot in due.items() if now >= slot[0] + GRACE)
        check_due = bool(expired) and expired != self.checked_slots and LATEST.exists()
        if self.dirty or check_due:
            if self.dirty:
                write_json(STATE, self.state)
            if not self.pending or self.last_publish is None or now - self.last_publish >= timedelta(seconds=15):
                publish(self.config, self.members, self.cache, self.state, due, now)
                self.last_publish = now
                self.checked_slots = expired
                self.dirty = False

    def schedule(self, now, due, manual_attempts):
        # Reserve two workers for other markets when an A-share batch is active.
        active_china = sum(job[1] == 'XSHG' for job in self.pending.values())
        for market in (*[name for name in due if name != 'XSHG'], 'XSHG'):
            if market not in due:
                continue
            at, closing, session = due[market]
            outside_window = now - at >= timedelta(hours=1)
            key = f'{market}/{at.isoformat()}'
            session = expected_date(market, at, session)
            record = self.state.get(key, {})
            candidates = [member['code'] for member in self.members
                          if MARKETS.get(member['code'], 'XSHG') == market]
            candidates.sort(key=lambda code: record.get(code, {}).get('attempts', 0))
            for code in candidates:
                if len(self.pending) >= 4:
                    return
                if market == 'XSHG' and active_china >= 2:
                    break
                entry = record.get(code, {})
                if code in self.pending:
                    continue
                if manual_attempts is not None and code in manual_attempts:
                    continue
                if manual_attempts is None:
                    if outside_window and time.time() >= entry.get('recheck_until', 0):
                        continue
                    if entry.get('done') or entry.get('attempts', 0) >= 3 or time.time() < entry.get('next', 0):
                        continue
                end = pd.Timestamp(session).date()
                future = self.executor.submit(self.fetch, code, end, session)
                self.pending[code] = (future, market, at, closing, session, key)
                if manual_attempts is not None:
                    manual_attempts.add(code)
                active_china += market == 'XSHG'


def main(manual=False):
    import exchange_calendars as xc
    calendars = {name: xc.get_calendar(name) for name in SLOTS}
    config = load_index_config()
    if not config:
        raise RuntimeError('Invalid index configuration')
    members = [dict(item, group=group) for field, group in [('indices','market'), ('sectors','sector')]
               for item in config.get(field, [])]
    attempted = set() if manual else None
    with ThreadPoolExecutor(max_workers=4) as executor:
        collector = Collector(executor, calendars, config, members, {})
        while True:
            with collection_lock(ROOT, timeout=90 if manual else 0) as acquired:
                if acquired:
                    try:
                        state = json.loads(STATE.read_text(encoding='utf-8')) if STATE.exists() else {}
                    except (OSError, ValueError):
                        logging.exception('Could not read saved collection state')
                        state = {}
                    cutoff = str(datetime.now(BJ).date()-timedelta(days=10))
                    state = {key: value for key, value in state.items() if key.split('/')[1][:10] >= cutoff}
                    collector.state = state
                    while True:
                        try:
                            collector.tick(datetime.now(BJ), manual_attempts=attempted)
                        except Exception:
                            logging.exception('Could not complete collection tick')
                            if manual:
                                raise
                        if not collector.pending:
                            break
                        time.sleep(1 if manual else 2)
            if manual:
                if not acquired:
                    raise TimeoutError('Scheduled collection is still running')
                return
            time.sleep(15)


if __name__ == '__main__':
    import sys
    main(manual='--refresh' in sys.argv[1:])
