from contextlib import contextmanager
import hmac
import io
import json
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from uuid import uuid4

import qrcode
import requests
from qrcode.image.svg import SvgPathImage
from flask import Flask, Response, jsonify, request, send_from_directory, session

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
DATA_DB_PATH = Path('restaurant_orders.db')


def is_admin():
    return bool(session.get('admin_authenticated'))


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_local_db():
    conn = sqlite3.connect(str(DATA_DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS restaurant_tables (
                number INTEGER PRIMARY KEY,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT
            )
            '''
        )
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS restaurant_orders (
                id TEXT PRIMARY KEY,
                table_number INTEGER NOT NULL,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                items_json TEXT NOT NULL,
                total INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                source TEXT NOT NULL DEFAULT 'table_qr',
                created_at TEXT NOT NULL
            )
            '''
        )
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_orders_created_at ON restaurant_orders (created_at DESC)'
        )
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def parse_table_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    if isinstance(value, str) and not value.strip().isdigit():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 1 <= number <= 9999 else None


def get_order_products():
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        raise RuntimeError('Product prices are not configured')
    record = read_jsonbin_record()
    saved_prices = record.get('prices', {})
    if not isinstance(saved_prices, dict):
        raise ValueError('Saved product prices are invalid')
    products = {}
    for product in PRODUCTS:
        item = dict(product)
        price = saved_prices.get(item['id'])
        if price is not None:
            if isinstance(price, bool) or not isinstance(price, int) or price < 0:
                raise ValueError('Saved product price is invalid')
            item['price'] = price
        products[item['id']] = item
    return products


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


@app.route('/api/admin/tables', methods=['GET', 'POST'])
def admin_tables_api():
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    try:
        with get_local_db() as conn:
            if request.method == 'GET':
                rows = conn.execute(
                    'SELECT number, active, created_at FROM restaurant_tables ORDER BY number ASC'
                ).fetchall()
                results = [
                    {
                        'number': row['number'],
                        'active': bool(row['active']),
                        'createdAt': row['created_at'],
                    }
                    for row in rows
                ]
                return jsonify({'tables': results})

            payload = request.get_json(silent=True)
            number = parse_table_number(payload.get('number') if isinstance(payload, dict) else None)
            if number is None:
                return jsonify({'ok': False, 'error': 'Enter a table number from 1 to 9999'}), 400
            existing = conn.execute(
                'SELECT number FROM restaurant_tables WHERE number = ?',
                (number,),
            ).fetchone()
            if existing is not None:
                return jsonify({'ok': False, 'error': 'That table number already exists'}), 409
            now = utc_now_iso()
            conn.execute(
                'INSERT INTO restaurant_tables (number, active, created_at) VALUES (?, 1, ?)',
                (number, now),
            )
            return jsonify({'ok': True, 'table': {'number': number, 'active': True, 'createdAt': now}}), 201
    except Exception as error:
        app.logger.error('Local table request failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Table storage is temporarily unavailable'}), 503


@app.route('/api/admin/tables/<int:table_number>', methods=['PATCH'])
def admin_table_api(table_number):
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    payload = request.get_json(silent=True)
    active = payload.get('active') if isinstance(payload, dict) else None
    if not isinstance(active, bool):
        return jsonify({'ok': False, 'error': 'An active boolean is required'}), 400
    try:
        with get_local_db() as conn:
            existing = conn.execute(
                'SELECT number FROM restaurant_tables WHERE number = ?',
                (table_number,),
            ).fetchone()
            if existing is None:
                return jsonify({'ok': False, 'error': 'Table not found'}), 404
            conn.execute(
                'UPDATE restaurant_tables SET active = ?, updated_at = ? WHERE number = ?',
                (1 if active else 0, utc_now_iso(), table_number),
            )
            return jsonify({'ok': True, 'table': {'number': table_number, 'active': active}})
    except Exception as error:
        app.logger.error('Local table update failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Table could not be updated'}), 503


@app.route('/api/public/tables/<int:table_number>', methods=['GET'])
def public_table_api(table_number):
    try:
        with get_local_db() as conn:
            row = conn.execute(
                'SELECT number, active FROM restaurant_tables WHERE number = ?',
                (table_number,),
            ).fetchone()
        if row is None or not bool(row['active']):
            return jsonify({'ok': False, 'error': 'This table is unavailable'}), 404
        return jsonify({'table': {'number': table_number, 'active': True}})
    except Exception as error:
        app.logger.error('Public table check failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Table ordering is temporarily unavailable'}), 503


@app.route('/api/admin/tables/<int:table_number>/qr.svg', methods=['GET'])
def table_qr_api(table_number):
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    try:
        with get_local_db() as conn:
            row = conn.execute(
                'SELECT number, active FROM restaurant_tables WHERE number = ?',
                (table_number,),
            ).fetchone()
        if row is None or not bool(row['active']):
            return jsonify({'ok': False, 'error': 'Active table not found'}), 404
        menu_url = f'{request.host_url.rstrip("/")}/menu?table={table_number}'
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=3,
        )
        qr.add_data(menu_url)
        qr.make(fit=True)
        image = qr.make_image(image_factory=SvgPathImage)
        output = io.BytesIO()
        image.save(output)
        return Response(
            output.getvalue(),
            mimetype='image/svg+xml',
            headers={'Cache-Control': 'no-store'},
        )
    except Exception as error:
        app.logger.error('Table QR generation failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'QR code could not be generated'}), 503


@app.route('/api/orders', methods=['POST'])
def create_table_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'Order details are required'}), 400
    table_number = parse_table_number(payload.get('tableNumber'))
    customer_name = payload.get('customerName')
    phone = payload.get('phone')
    notes = payload.get('notes', '')
    requested_items = payload.get('items')
    if table_number is None:
        return jsonify({'ok': False, 'error': 'A valid table number is required'}), 400
    if not isinstance(customer_name, str) or not 2 <= len(customer_name.strip()) <= 100:
        return jsonify({'ok': False, 'error': 'Enter a customer name'}), 400
    if not isinstance(phone, str) or not 6 <= len(phone.strip()) <= 32:
        return jsonify({'ok': False, 'error': 'Enter a valid phone number'}), 400
    if not isinstance(notes, str) or len(notes) > 500:
        return jsonify({'ok': False, 'error': 'Order notes are too long'}), 400
    if not isinstance(requested_items, list) or not 1 <= len(requested_items) <= 40:
        return jsonify({'ok': False, 'error': 'Add at least one menu item'}), 400

    quantities = {}
    for item in requested_items:
        if not isinstance(item, dict):
            return jsonify({'ok': False, 'error': 'Invalid menu item'}), 400
        product_id = item.get('productId')
        quantity = item.get('quantity')
        if (
            product_id not in PRODUCT_IDS
            or isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or not 1 <= quantity <= 99
        ):
            return jsonify({'ok': False, 'error': 'Invalid menu item or quantity'}), 400
        quantities[product_id] = quantities.get(product_id, 0) + quantity
        if quantities[product_id] > 99:
            return jsonify({'ok': False, 'error': 'Item quantity is too high'}), 400

    try:
        with get_local_db() as conn:
            row = conn.execute(
                'SELECT number, active FROM restaurant_tables WHERE number = ?',
                (table_number,),
            ).fetchone()
            if row is None or not bool(row['active']):
                return jsonify({'ok': False, 'error': 'This table is unavailable'}), 404
            products = get_order_products()
            saved_items = []
            total = 0
            for product_id, quantity in quantities.items():
                product = products[product_id]
                unit_price = product['price']
                line_total = unit_price * quantity
                total += line_total
                saved_items.append({
                    'productId': product_id,
                    'name': product['name'],
                    'quantity': quantity,
                    'unitPrice': unit_price,
                    'lineTotal': line_total,
                })
            order_id = uuid4().hex
            conn.execute(
                '''
                INSERT INTO restaurant_orders (
                    id, table_number, customer_name, phone, notes,
                    items_json, total, status, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'new', 'table_qr', ?)
                ''',
                (
                    order_id,
                    table_number,
                    customer_name.strip(),
                    phone.strip(),
                    notes.strip(),
                    json.dumps(saved_items, ensure_ascii=False),
                    total,
                    utc_now_iso(),
                ),
            )
        return jsonify({'ok': True, 'orderId': order_id, 'total': total}), 201
    except Exception as error:
        app.logger.error('Local order save failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'The order could not be saved. Please try again.'}), 503


@app.route('/api/admin/orders', methods=['GET'])
def admin_orders_api():
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    try:
        limit = request.args.get('limit', default=100, type=int)
        limit = max(1, min(limit, 100))
        with get_local_db() as conn:
            rows = conn.execute(
                '''
                SELECT id, table_number, customer_name, phone, notes,
                       items_json, total, status, created_at
                FROM restaurant_orders
                ORDER BY created_at DESC
                LIMIT ?
                ''',
                (limit,),
            ).fetchall()
        orders = [
            {
                'id': row['id'],
                'tableNumber': row['table_number'],
                'customerName': row['customer_name'],
                'phone': row['phone'],
                'notes': row['notes'],
                'items': json.loads(row['items_json']),
                'total': row['total'],
                'status': row['status'],
                'createdAt': row['created_at'],
            }
            for row in rows
        ]
        return jsonify({'orders': orders})
    except Exception as error:
        app.logger.error('Local order list failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Orders could not be loaded'}), 503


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

@app.route('/menu')
def public_menu():
    return send_from_directory('.', 'menu.html')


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
