from flask import Flask, send_from_directory, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix
from pathlib import Path
import json
import subprocess
import threading
import os
import sys
import secrets
from contextlib import ExitStack
from functools import wraps
from time import time
from datetime import datetime

# Server sits in fishvowl_trend/web, project root is parent
WEB_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = WEB_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from itertools import islice
from atomic_json import collection_lock, write_json, deviation_history

DATA_PATH = PROJECT_ROOT / 'data' / 'trend_status' / 'latest_trend_result.json'

print(f'''
[STARTUP] Server configuration:
  - WEB_DIR: {WEB_DIR}
  - PROJECT_ROOT: {PROJECT_ROOT}
  - DATA_PATH: {DATA_PATH}
  - DATA_PATH exists: {DATA_PATH.exists()}
''')

app = Flask(__name__, static_folder='.')
app.config['ALLOW_MANUAL_REFRESH'] = False
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)  # 支持代理服务器

# 生成随机密钥
app.config['SECRET_KEY'] = secrets.token_hex(32)

# 设置安全相关的响应头
@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'"
    return response

# 限制请求频率
request_history = {}
request_history_lock = threading.Lock()
def refresh_status():
    path = DATA_PATH.with_name('refresh_status.json')
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return dict(running=False, started_at=None, finished_at=None, last_error='')


def refresh_lock():
    return collection_lock(DATA_PATH.parent, name='refresh.lock')


def rate_limit(max_requests=10, window=60):  # 每分钟最多10次请求
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            now = time()
            remote_addr = (request.remote_addr, request.endpoint)

            with request_history_lock:
                # 清理过期的请求记录
                if remote_addr in request_history:
                    request_history[remote_addr] = [t for t in request_history[remote_addr] if t > now - window]

                # 检查请求频率
                if remote_addr in request_history and len(request_history[remote_addr]) >= max_requests:
                    return jsonify({'error': 'Too many requests'}), 429

                # 记录新请求
                request_history.setdefault(remote_addr, []).append(now)
            return f(*args, **kwargs)
        return wrapped
    return decorator


@app.route('/')
def index():
    return send_from_directory(str(WEB_DIR), 'index.html')


@app.route('/<path:filename>')
def static_files(filename):
    return send_from_directory(str(WEB_DIR), filename)


@app.route('/api/latest')
def api_latest():
    try:
        print(f'[DEBUG] Trying to read data from: {DATA_PATH}')
        if not DATA_PATH.exists():
            error_msg = f'latest_trend_result.json not found at {DATA_PATH}'
            print(f'[ERROR] {error_msg}')
            return jsonify({'ok': False, 'error': error_msg}), 404
        try:
            with DATA_PATH.open('r', encoding='utf-8') as f:
                data = json.load(f)
            
            if data.get('report_date'):
                history = deviation_history(DATA_PATH.parent, data['report_date'])
                # The current report supplies the twentieth point.
                data['history'] = list(islice(history, 19))[::-1]
                data['previous'] = data['history'][-1] if data['history'] else None
            
            print(f'[DEBUG] Successfully read data, update_time: {data.get("update_time")}')
            return jsonify({'ok': True, 'data': data})
        except json.JSONDecodeError as je:
            error_msg = f'JSON parse error: {str(je)}'
            print(f'[ERROR] {error_msg}')
            return jsonify({'ok': False, 'error': error_msg}), 500
        except IOError as io:
            error_msg = f'File read error: {str(io)}'
            print(f'[ERROR] {error_msg}')
            return jsonify({'ok': False, 'error': error_msg}), 500
    except Exception as e:
        error_msg = f'Unexpected error: {str(e)}'
        print(f'[ERROR] {error_msg}')
        return jsonify({'ok': False, 'error': error_msg}), 500


def manual_refresh_only(view):
    @wraps(view)
    def guarded(*args, **kwargs):
        if not app.config['ALLOW_MANUAL_REFRESH']:
            return jsonify(ok=False, error='手动更新已关闭'), 403
        return view(*args, **kwargs)
    return guarded


@app.route('/api/refresh', methods=['POST'])
@manual_refresh_only
@rate_limit(max_requests=5, window=60)
def api_refresh():
    """If JSON payload has {"run":true} run the market collector in the background, then return latest JSON if available."""
    payload = request.get_json(silent=True) or {}
    run = bool(payload.get('run'))
    result = {'ok': True, 'triggered_run': run}

    if run:
        collector_py = PROJECT_ROOT / 'market_scheduler.py'
        if not collector_py.exists():
            return jsonify({'ok': False, 'error': 'market_scheduler.py not found', 'path': str(collector_py)}), 404

        def run_main():
            error = ''
            try:
                # Keep the server's virtual environment unless explicitly overridden.
                python_exe = os.environ.get('PYTHON', sys.executable)
                # Set PYTHONIOENCODING to ensure correct character encoding
                my_env = os.environ.copy()
                my_env['PYTHONIOENCODING'] = 'utf-8'
                # Windows CRT does not interpret IANA TZ names correctly.
                if os.name == 'nt':
                    my_env.pop('TZ', None)
                else:
                    my_env['TZ'] = 'Asia/Shanghai'
                completed = subprocess.run(
                    [python_exe, str(collector_py), '--refresh'],
                    cwd=str(PROJECT_ROOT),
                    timeout=600,
                    env=my_env
                )
                if completed.returncode != 0:
                    error = f'market_scheduler.py exited with code {completed.returncode}'
            except Exception as exc:
                error = str(exc)
            finally:
                try:
                    status.update(running=False, last_error=error,
                                  finished_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                    write_json(status_path, status)
                finally:
                    owner.close()

        # Keep the OS lock until the background thread publishes its final status.
        with ExitStack() as stack:
            if not stack.enter_context(refresh_lock()):
                result['triggered_run'] = False
                result['message'] = 'market_scheduler.py is already running'
            else:
                status_path = DATA_PATH.with_name('refresh_status.json')
                status = dict(running=True, started_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                              finished_at=None, last_error='')
                write_json(status_path, status)
                owner = stack.pop_all()
                try:
                    threading.Thread(target=run_main, daemon=True).start()
                except Exception:
                    owner.close()
                    raise
                result['message'] = 'started background run of market_scheduler.py'

    # Return latest data if available
    try:
        if DATA_PATH.exists():
            with DATA_PATH.open('r', encoding='utf-8') as f:
                data = json.load(f)
            result['data'] = data
        else:
            result['data'] = None
    except Exception as e:
        result['ok'] = False
        result['error'] = str(e)

    return jsonify(result)


@app.route('/api/refresh/status')
@manual_refresh_only
@rate_limit(max_requests=30, window=60)
def api_refresh_status():
    with refresh_lock() as idle:
        status = refresh_status()
        if idle and status['running']:
            status['last_error'] = '上次刷新意外中断'
        status['running'] = not idle
        return jsonify(ok=True, **status)


if __name__ == '__main__':
    host = os.environ.get('WEB_HOST', '0.0.0.0')
    port = int(os.environ.get('WEB_PORT', '5000'))
    # 根据环境变量决定是否开启调试模式
    debug = os.environ.get('FLASK_DEBUG', '').lower() == 'true'
    app.run(host=host, port=port, debug=debug)
