import hmac
import json
import os
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory, session

app = Flask(__name__, static_folder='.')
app.secret_key = os.environ.get('SESSION_SECRET')
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=True,
)

JSONBIN_BIN_ID = os.environ.get('JSONBIN_BIN_ID', '')
JSONBIN_API_KEY = os.environ.get('JSONBIN_API_KEY', '')
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')
JSONBIN_AUTH_HEADER = 'X-Master-Key'
PRODUCTS = json.loads(Path('products.json').read_text(encoding='utf-8'))
PRODUCT_IDS = {product['id'] for product in PRODUCTS}


def is_admin():
    return bool(session.get('admin_authenticated'))


def read_jsonbin_record():
    global JSONBIN_AUTH_HEADER
    url = f'https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}/latest'
    alternate_header = 'X-Access-Key' if JSONBIN_AUTH_HEADER == 'X-Master-Key' else 'X-Master-Key'
    response = None
    for auth_header in (JSONBIN_AUTH_HEADER, alternate_header):
        candidate = requests.get(
            url,
            headers={auth_header: JSONBIN_API_KEY},
            timeout=10,
        )
        if candidate.ok:
            JSONBIN_AUTH_HEADER = auth_header
            response = candidate
            break
        response = candidate
        if candidate.status_code not in (400, 401, 403):
            candidate.raise_for_status()
    if response is None:
        raise ValueError('JSONBin returned no response')
    response.raise_for_status()
    record = response.json().get('record')
    if not isinstance(record, dict):
        raise ValueError('JSONBin record must be an object')
    return record


def write_jsonbin_record(record):
    response = requests.put(
        f'https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}',
        headers={JSONBIN_AUTH_HEADER: JSONBIN_API_KEY},
        json=record,
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


def log_jsonbin_failure(error, operation):
    response = getattr(error, 'response', None)
    if response is not None:
        app.logger.warning('JSONBin %s failed with HTTP %s', operation, response.status_code)
    else:
        app.logger.warning('JSONBin %s failed (%s)', operation, type(error).__name__)


def jsonbin_failure_message(error):
    response = getattr(error, 'response', None)
    status = getattr(response, 'status_code', None)
    if response is not None:
        try:
            payload = response.json()
            upstream_message = str(
                payload.get('message') or payload.get('error') or ''
            ).lower() if isinstance(payload, dict) else ''
        except ValueError:
            upstream_message = ''
        if 'invalid bin id' in upstream_message:
            return 'JSONBin says the Bin ID is invalid.'
        if any(term in upstream_message for term in (
            'missing authentication', 'invalid master key', 'invalid access key',
            'invalid x-master-key', 'invalid x-access-key',
        )):
            return 'JSONBin rejected the API key or its permissions.'
        if 'bin not found' in upstream_message or 'bin does not exist' in upstream_message:
            return 'JSONBin could not find this bin.'
    if status == 400:
        return 'JSONBin returned HTTP 400; check the bin ID and authentication settings.'
    if status in (401, 403):
        return 'JSONBin rejected the API key or its permissions.'
    if status == 404:
        return 'JSONBin could not find the requested bin or record.'
    if status == 429:
        return 'JSONBin rate limit reached; try again later.'
    return 'JSONBin could not be reached. Check its configuration and try again.'


@app.route('/api/admin/session', methods=['GET'])
def admin_session():
    return jsonify({'authenticated': is_admin()})


@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    if not app.secret_key or not ADMIN_PASSWORD:
        return jsonify({'ok': False, 'error': 'Admin login is not configured'}), 503

    data = request.get_json(silent=True)
    password = data.get('password') if isinstance(data, dict) else None
    if not isinstance(password, str) or not hmac.compare_digest(password, ADMIN_PASSWORD):
        return jsonify({'ok': False, 'error': 'Invalid password'}), 401

    session.clear()
    session['admin_authenticated'] = True
    return jsonify({'ok': True})


@app.route('/api/admin/logout', methods=['POST'])
def admin_logout():
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/products', methods=['GET', 'PUT'])
def products_api():
    configured = bool(JSONBIN_BIN_ID and JSONBIN_API_KEY)
    if request.method == 'GET':
        products = [dict(product) for product in PRODUCTS]
        if not configured:
            return jsonify({'products': products, 'configured': False})

        try:
            record = read_jsonbin_record()
            saved_prices = record.get('prices', {})
            if not isinstance(saved_prices, dict):
                raise ValueError('Saved prices must be an object')
            for product in products:
                price = saved_prices.get(product['id'])
                if isinstance(price, int) and not isinstance(price, bool) and price >= 0:
                    product['price'] = price
                elif price is not None:
                    raise ValueError('Saved product price is invalid')
            return jsonify({'products': products, 'configured': True})
        except (requests.RequestException, ValueError) as error:
            log_jsonbin_failure(error, 'product read')
            return jsonify({
                'products': products,
                'configured': False,
                'error': jsonbin_failure_message(error),
            })

    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    if not configured:
        return jsonify({'ok': False, 'error': 'JSONBin is not configured'}), 503

    data = request.get_json(silent=True)
    prices = data.get('prices') if isinstance(data, dict) else None
    if not isinstance(prices, dict) or not prices:
        return jsonify({'ok': False, 'error': 'A prices object is required'}), 400
    if any(product_id not in PRODUCT_IDS for product_id in prices):
        return jsonify({'ok': False, 'error': 'Unknown product'}), 400
    if any(
        isinstance(price, bool) or not isinstance(price, int) or price < 0
        for price in prices.values()
    ):
        return jsonify({'ok': False, 'error': 'Prices must be non-negative whole numbers'}), 400

    try:
        record = read_jsonbin_record()
        saved_prices = record.get('prices', {})
        if not isinstance(saved_prices, dict):
            return jsonify({'ok': False, 'error': 'Saved price data is invalid'}), 502
        record['prices'] = {**saved_prices, **prices}
        write_jsonbin_record(record)
        return jsonify({'ok': True, 'updated': len(prices)})
    except (requests.RequestException, ValueError) as error:
        log_jsonbin_failure(error, 'product save')
        return jsonify({'ok': False, 'error': 'Product prices could not be saved'}), 502


@app.route('/api/dish', methods=['GET', 'PUT'])
def dish_api():
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        return jsonify({'ok': False, 'error': 'JSONBin is not configured'}), 503
    if request.method == 'GET':
        try:
            return jsonify({'record': read_jsonbin_record()})
        except (requests.RequestException, ValueError) as error:
            log_jsonbin_failure(error, 'daily dish read')
            return jsonify({
                'ok': False,
                'error': jsonbin_failure_message(error),
            }), 502
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or 'dish' not in payload:
        return jsonify({'ok': False, 'error': 'A dish field is required'}), 400
    try:
        record = read_jsonbin_record()
        record['dish'] = payload['dish']
        write_jsonbin_record(record)
        return jsonify({'ok': True, 'record': record})
    except (requests.RequestException, ValueError) as error:
        log_jsonbin_failure(error, 'daily dish save')
        return jsonify({
            'ok': False,
            'error': jsonbin_failure_message(error),
        }), 502

@app.route('/send-telegram', methods=['POST'])
def send_telegram():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return jsonify({'ok': False, 'error': 'Telegram is not configured'}), 503

    data = request.get_json(silent=True)
    text = data.get('text', '') if isinstance(data, dict) else ''
    if not isinstance(text, str) or not text:
        return jsonify({'ok': False, 'error': 'no text'}), 400
    try:
        response = requests.post(
            f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
            json={'chat_id': TELEGRAM_CHAT_ID, 'text': text, 'parse_mode': 'HTML'},
            timeout=10
        )
        return jsonify(response.json()), response.status_code
    except (requests.RequestException, ValueError):
        return jsonify({'ok': False, 'error': 'Telegram request failed'}), 502

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    if path in ('', 'index.html', 'admin.html'):
        return send_from_directory('.', path or 'index.html')

    # Serve only public assets from the project root, never source or config files.
    if (
        path
        and '/' not in path
        and not path.startswith('.')
        and os.path.splitext(path)[1].lower()
        in {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg', '.ico', '.css', '.js'}
        and os.path.isfile(path)
    ):
        return send_from_directory('.', path)

    return jsonify({'ok': False, 'error': 'Not found'}), 404

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=False)
