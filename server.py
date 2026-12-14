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
DATA_DB_PATH = Path('restaurant_orders.db')
DEFAULT_CATEGORIES = [
    {'id': 'grillades', 'name': 'GRILLADES', 'sort_order': 0},
    {'id': 'entrees-chaudes', 'name': 'ENTRÉES CHAUDES', 'sort_order': 1},
    {'id': 'viandes-fumees', 'name': 'VIANDES FUMÉES', 'sort_order': 2},
    {'id': 'salades', 'name': 'SALADES', 'sort_order': 3},
    {'id': 'boissons', 'name': 'BOISSONS', 'sort_order': 4},
]
DEFAULT_PRODUCT_WEIGHTS = {
    'product-001': '250g',
    'product-002': '250g',
    'product-003': '250g',
    'product-004': '200g',
    'product-005': '200g',
}
DAILY_DISH_CATALOG = {
    1: ('كبدة مشرملة', 'Kebda Mecherrmla'),
    2: ('مثوم', 'Mthom'),
    3: ('طاجين زيتون باللحم', 'Tajine Zitoune Bil Lahm'),
    4: ('دوارة الخروف', 'Dawara Kharuf'),
    5: ('طاجين شطيطحة لحم', 'Tajine Chtitha Lahm'),
    6: ('طاجين شطيطحة لسان', 'Tajine Chtitha Lsan'),
    7: ('لوبية بالكرعين', "Loubia Bil Kra'in"),
    8: ('لوبية قرينية', 'Loubia Grinia'),
    9: ('قناوية باللحم الخروف', 'Gnaouia Bil Lahm Kharuf'),
}


def default_category_for_product(product_id):
    product_number = int(product_id.rsplit('-', 1)[-1])
    if product_number in {*range(1, 11), 26, 43}:
        return 'grillades'
    if product_number in range(11, 23):
        return 'entrees-chaudes'
    if product_number in range(23, 26):
        return 'viandes-fumees'
    if product_number in range(27, 37):
        return 'salades'
    return 'boissons'


def is_admin():
    return bool(session.get('admin_authenticated'))


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_local_db():
    conn = sqlite3.connect(str(DATA_DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS local_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            '''
        )
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS restaurant_categories (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            '''
        )
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS restaurant_products (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                price INTEGER NOT NULL CHECK(price >= 0),
                category_id TEXT NOT NULL REFERENCES restaurant_categories(id) ON DELETE CASCADE,
                weight TEXT,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            '''
        )
        product_columns = {
            row['name']
            for row in conn.execute('PRAGMA table_info(restaurant_products)').fetchall()
        }
        if 'sort_order' not in product_columns:
            conn.execute(
                'ALTER TABLE restaurant_products ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0'
            )
            conn.execute(
                '''
                UPDATE restaurant_products
                SET sort_order = CAST(SUBSTR(id, 9) AS INTEGER)
                WHERE id LIKE 'product-%'
                '''
            )
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_products_category ON restaurant_products (category_id, name)'
        )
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
                address TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                items_json TEXT NOT NULL,
                total INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                source TEXT NOT NULL DEFAULT 'table_qr',
                created_at TEXT NOT NULL
            )
            '''
        )
        order_columns = {
            row['name']
            for row in conn.execute('PRAGMA table_info(restaurant_orders)').fetchall()
        }
        if 'address' not in order_columns:
            conn.execute(
                "ALTER TABLE restaurant_orders ADD COLUMN address TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_orders_created_at ON restaurant_orders (created_at DESC)'
        )
        seed_local_catalog(conn)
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


def seed_local_catalog(conn):
    seeded = conn.execute(
        'SELECT value FROM local_settings WHERE key = ?',
        ('catalog_seeded',),
    ).fetchone()
    if seeded:
        return

    saved_prices = {}
    if JSONBIN_BIN_ID and JSONBIN_API_KEY:
        try:
            record = read_jsonbin_record()
            saved_prices = record.get('prices', {})
            if not isinstance(saved_prices, dict):
                raise ValueError('Saved prices must be an object')
        except (requests.RequestException, ValueError) as error:
            log_jsonbin_failure(error, 'local catalog migration')
            raise RuntimeError(
                'Could not migrate existing product prices from JSONBin'
            ) from error

    now = utc_now_iso()
    for category in DEFAULT_CATEGORIES:
        conn.execute(
            'INSERT OR IGNORE INTO restaurant_categories (id, name, sort_order, created_at) VALUES (?, ?, ?, ?)',
            (category['id'], category['name'], category['sort_order'], now),
        )
    for sort_order, product in enumerate(PRODUCTS, start=1):
        price = saved_prices.get(product['id'], product['price'])
        if isinstance(price, bool) or not isinstance(price, int) or price < 0:
            raise ValueError('Saved product price is invalid')
        conn.execute(
            '''
            INSERT OR IGNORE INTO restaurant_products
                    (id, name, price, category_id, weight, sort_order, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                product['id'],
                product['name'],
                price,
                default_category_for_product(product['id']),
                DEFAULT_PRODUCT_WEIGHTS.get(product['id']),
                sort_order,
                now,
            ),
        )
    conn.execute(
        'INSERT INTO local_settings (key, value) VALUES (?, ?)',
        ('catalog_seeded', '1'),
    )


def list_local_products(conn):
    rows = conn.execute(
        '''
        SELECT p.id, p.name, p.price, p.category_id AS categoryId, p.weight,
               c.name AS categoryName
        FROM restaurant_products p
        JOIN restaurant_categories c ON c.id = p.category_id
        ORDER BY c.sort_order ASC, p.sort_order ASC, p.name COLLATE NOCASE ASC
        '''
    ).fetchall()
    return [dict(row) for row in rows]


def list_local_categories(conn):
    rows = conn.execute(
        '''
        SELECT c.id, c.name, c.sort_order AS sortOrder,
               COUNT(p.id) AS productCount
        FROM restaurant_categories c
        LEFT JOIN restaurant_products p ON p.category_id = c.id
        GROUP BY c.id
        ORDER BY c.sort_order ASC, c.name COLLATE NOCASE ASC
        '''
    ).fetchall()
    return [dict(row) for row in rows]


def get_order_products(conn):
    return {
        product['id']: product
        for product in list_local_products(conn)
    }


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
    if request.method == 'GET':
        try:
            with get_local_db() as conn:
                return jsonify({
                    'products': list_local_products(conn),
                    'categories': list_local_categories(conn),
                    'configured': True,
                    'storage': 'local',
                })
        except Exception as error:
            app.logger.error('Local catalog read failed (%s)', type(error).__name__)
            return jsonify({
                'ok': False,
                'error': 'The local menu could not be loaded. Check the existing saved prices and try again.',
            }), 503

    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401

    data = request.get_json(silent=True)
    prices = data.get('prices') if isinstance(data, dict) else None
    if not isinstance(prices, dict) or not prices:
        return jsonify({'ok': False, 'error': 'A prices object is required'}), 400
    if any(
        isinstance(price, bool) or not isinstance(price, int) or price < 0
        for price in prices.values()
    ):
        return jsonify({'ok': False, 'error': 'Prices must be non-negative whole numbers'}), 400

    try:
        with get_local_db() as conn:
            product_ids = {
                row['id']
                for row in conn.execute('SELECT id FROM restaurant_products').fetchall()
            }
            if any(product_id not in product_ids for product_id in prices):
                return jsonify({'ok': False, 'error': 'Unknown product'}), 400
            conn.executemany(
                'UPDATE restaurant_products SET price = ? WHERE id = ?',
                [(price, product_id) for product_id, price in prices.items()],
            )
        return jsonify({'ok': True, 'updated': len(prices)})
    except Exception as error:
        app.logger.error('Local product price save failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Product prices could not be saved locally'}), 503


@app.route('/api/admin/products', methods=['POST'])
def create_product_api():
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'Product details are required'}), 400
    name = payload.get('name')
    price = payload.get('price')
    category_id = payload.get('categoryId')
    weight = payload.get('weight', '')
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 100:
        return jsonify({'ok': False, 'error': 'Product name must contain 2 to 100 characters'}), 400
    if isinstance(price, bool) or not isinstance(price, int) or not 0 <= price <= 1_000_000_000:
        return jsonify({'ok': False, 'error': 'Enter a non-negative whole-number price'}), 400
    if not isinstance(category_id, str) or not category_id:
        return jsonify({'ok': False, 'error': 'Choose a product category'}), 400
    if not isinstance(weight, str) or len(weight.strip()) > 20:
        return jsonify({'ok': False, 'error': 'Weight must be 20 characters or fewer'}), 400

    product_id = f'product-{uuid4().hex}'
    try:
        with get_local_db() as conn:
            category = conn.execute(
                'SELECT id FROM restaurant_categories WHERE id = ?',
                (category_id,),
            ).fetchone()
            if category is None:
                return jsonify({'ok': False, 'error': 'Category not found'}), 404
            sort_order = conn.execute(
                'SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order FROM restaurant_products WHERE category_id = ?',
                (category_id,),
            ).fetchone()['next_order']
            conn.execute(
                '''
                INSERT INTO restaurant_products
                    (id, name, price, category_id, weight, sort_order, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    product_id,
                    name.strip(),
                    price,
                    category_id,
                    weight.strip() or None,
                    sort_order,
                    utc_now_iso(),
                ),
            )
        return jsonify({
            'ok': True,
            'product': {
                'id': product_id,
                'name': name.strip(),
                'price': price,
                'categoryId': category_id,
                'weight': weight.strip() or None,
            },
        }), 201
    except Exception as error:
        app.logger.error('Local product create failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Product could not be saved locally'}), 503


@app.route('/api/admin/products/<product_id>', methods=['DELETE'])
def delete_product_api(product_id):
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    try:
        with get_local_db() as conn:
            result = conn.execute(
                'DELETE FROM restaurant_products WHERE id = ?',
                (product_id,),
            )
            if result.rowcount == 0:
                return jsonify({'ok': False, 'error': 'Product not found'}), 404
        return jsonify({'ok': True, 'deleted': product_id})
    except Exception as error:
        app.logger.error('Local product delete failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Product could not be removed'}), 503


@app.route('/api/admin/categories', methods=['POST'])
def create_category_api():
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    payload = request.get_json(silent=True)
    name = payload.get('name') if isinstance(payload, dict) else None
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 40:
        return jsonify({'ok': False, 'error': 'Category name must contain 2 to 40 characters'}), 400

    category_id = f'category-{uuid4().hex}'
    try:
        with get_local_db() as conn:
            sort_order = conn.execute(
                'SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM restaurant_categories'
            ).fetchone()['next_order']
            conn.execute(
                '''
                INSERT INTO restaurant_categories (id, name, sort_order, created_at)
                VALUES (?, ?, ?, ?)
                ''',
                (category_id, name.strip(), sort_order, utc_now_iso()),
            )
        return jsonify({
            'ok': True,
            'category': {'id': category_id, 'name': name.strip(), 'sortOrder': sort_order, 'productCount': 0},
        }), 201
    except sqlite3.IntegrityError:
        return jsonify({'ok': False, 'error': 'A category with that name already exists'}), 409
    except Exception as error:
        app.logger.error('Local category create failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Category could not be saved locally'}), 503


@app.route('/api/admin/categories/<category_id>', methods=['DELETE'])
def delete_category_api(category_id):
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    try:
        with get_local_db() as conn:
            category = conn.execute(
                'SELECT id FROM restaurant_categories WHERE id = ?',
                (category_id,),
            ).fetchone()
            if category is None:
                return jsonify({'ok': False, 'error': 'Category not found'}), 404
            product_count = conn.execute(
                'SELECT COUNT(*) AS count FROM restaurant_products WHERE category_id = ?',
                (category_id,),
            ).fetchone()['count']
            conn.execute('DELETE FROM restaurant_categories WHERE id = ?', (category_id,))
        return jsonify({'ok': True, 'deleted': category_id, 'deletedProducts': product_count})
    except Exception as error:
        app.logger.error('Local category delete failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'Category and its products could not be removed'}), 503


@app.route('/api/dish', methods=['GET', 'PUT'])
def dish_api():
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        return jsonify({'ok': False, 'error': 'JSONBin is not configured'}), 503
    if request.method == 'GET':
        try:
            record = read_jsonbin_record()
            if not isinstance(record.get('dishes'), list):
                legacy_dish = record.get('dish')
                record['dishes'] = [legacy_dish] if isinstance(legacy_dish, dict) else []
            return jsonify({'record': record})
        except (requests.RequestException, ValueError) as error:
            log_jsonbin_failure(error, 'daily dish read')
            return jsonify({
                'ok': False,
                'error': jsonbin_failure_message(error),
            }), 502
    if not is_admin():
        return jsonify({'ok': False, 'error': 'Authentication required'}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'A dishes list is required'}), 400
    if 'dishes' in payload:
        requested_dishes = payload.get('dishes')
    elif 'dish' in payload:
        legacy_dish = payload.get('dish')
        requested_dishes = [legacy_dish] if isinstance(legacy_dish, dict) else []
    else:
        return jsonify({'ok': False, 'error': 'A dishes list is required'}), 400
    if not isinstance(requested_dishes, list) or len(requested_dishes) > len(DAILY_DISH_CATALOG):
        return jsonify({'ok': False, 'error': 'Choose between zero and nine daily dishes'}), 400

    normalized_dishes = []
    seen_ids = set()
    today = datetime.now().date().isoformat()
    for item in requested_dishes:
        if not isinstance(item, dict):
            return jsonify({'ok': False, 'error': 'Invalid daily dish'}), 400
        dish_id = item.get('id')
        price = item.get('price')
        if (
            isinstance(dish_id, bool)
            or not isinstance(dish_id, int)
            or dish_id not in DAILY_DISH_CATALOG
            or dish_id in seen_ids
        ):
            return jsonify({'ok': False, 'error': 'Choose each valid dish only once'}), 400
        if (
            isinstance(price, bool)
            or not isinstance(price, int)
            or not 0 <= price <= 1_000_000_000
        ):
            return jsonify({'ok': False, 'error': 'Enter a valid price for every selected dish'}), 400
        seen_ids.add(dish_id)
        name_ar, name_fr = DAILY_DISH_CATALOG[dish_id]
        normalized_dishes.append({
            'id': dish_id,
            'name_ar': name_ar,
            'name_fr': name_fr,
            'price': price,
            'updated': today,
        })
    try:
        record = read_jsonbin_record()
        record['dishes'] = normalized_dishes
        record['dish'] = normalized_dishes[0] if normalized_dishes else None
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


def send_telegram_order_notification(
    *,
    customer_name,
    items,
    total,
    source,
    table_number=None,
    phone='',
    address='',
    notes='',
):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    def escape_html(value):
        return (
            str(value)
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
        )

    item_lines = []
    for item in items:
        line_total = item.get('lineTotal')
        price_text = (
            f"{int(line_total):,} DA".replace(',', ' ')
            if line_total is not None
            else 'حسب الطلب'
        )
        item_lines.append(
            f"• {escape_html(item['name'])} × {item['quantity']} — {price_text}"
        )

    payment_label = 'الدفع عند الاستلام' if source == 'website' else 'الدفع في المطعم'
    lines = ['🛍️ <b>طلب جديد — VIENDO GRILL</b>']
    if table_number:
        lines.append(f'🍽️ <b>الطاولة:</b> {table_number}')
    lines.append(f'👤 <b>الاسم:</b> {escape_html(customer_name)}')
    if phone:
        lines.append(f'📞 <b>الهاتف:</b> {escape_html(phone)}')
    if address:
        lines.append(f'📍 <b>العنوان:</b> {escape_html(address)}')
    if notes:
        lines.append(f'📝 <b>ملاحظة:</b> {escape_html(notes)}')
    lines.append('')
    lines.append('<b>المنتجات:</b>')
    lines.extend(item_lines)
    lines.append(f"💰 <b>المجموع:</b> {int(total):,} DA".replace(',', ' '))
    lines.append(f'💳 <b>طريقة الدفع:</b> {payment_label}')

    try:
        response = requests.post(
            f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
            json={
                'chat_id': TELEGRAM_CHAT_ID,
                'text': '\n'.join(lines),
                'parse_mode': 'HTML',
            },
            timeout=10,
        )
        payload = response.json()
        return bool(response.ok and payload.get('ok') is True)
    except (requests.RequestException, ValueError):
        app.logger.warning('Telegram order notification failed')
        return False


@app.route('/api/orders', methods=['POST'])
def create_table_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'Order details are required'}), 400
    table_number = parse_table_number(payload.get('tableNumber'))
    customer_name = payload.get('customerName')
    # QR orders intentionally do not collect or retain a customer phone number.
    phone = ''
    notes = payload.get('notes', '')
    requested_items = payload.get('items')
    if table_number is None:
        return jsonify({'ok': False, 'error': 'A valid table number is required'}), 400
    if not isinstance(customer_name, str) or not 2 <= len(customer_name.strip()) <= 100:
        return jsonify({'ok': False, 'error': 'Enter a customer name'}), 400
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
            not isinstance(product_id, str)
            or not product_id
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
            products = get_order_products(conn)
            if any(product_id not in products for product_id in quantities):
                return jsonify({'ok': False, 'error': 'Invalid menu item'}), 400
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
        notification_sent = send_telegram_order_notification(
            customer_name=customer_name.strip(),
            items=saved_items,
            total=total,
            source='table_qr',
            table_number=table_number,
            notes=notes.strip(),
        )
        return jsonify({
            'ok': True,
            'orderId': order_id,
            'total': total,
            'items': saved_items,
            'notificationSent': notification_sent,
        }), 201
    except Exception as error:
        app.logger.error('Local order save failed (%s)', type(error).__name__)
        return jsonify({'ok': False, 'error': 'The order could not be saved. Please try again.'}), 503


@app.route('/api/website-orders', methods=['POST'])
def create_website_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'Order details are required'}), 400
    customer_name = payload.get('customerName')
    phone = payload.get('phone')
    address = payload.get('address', '')
    notes = payload.get('notes', '')
    requested_items = payload.get('items')
    if not isinstance(customer_name, str) or not 2 <= len(customer_name.strip()) <= 100:
        return jsonify({'ok': False, 'error': 'Enter a customer name'}), 400
    if not isinstance(phone, str) or not 6 <= len(phone.strip()) <= 32:
        return jsonify({'ok': False, 'error': 'Enter a valid phone number'}), 400
    if not isinstance(address, str) or len(address) > 300:
        return jsonify({'ok': False, 'error': 'The delivery address is too long'}), 400
    if not isinstance(notes, str) or len(notes) > 500:
        return jsonify({'ok': False, 'error': 'Order notes are too long'}), 400
    if not isinstance(requested_items, list) or not 1 <= len(requested_items) <= 40:
        return jsonify({'ok': False, 'error': 'Add at least one menu item'}), 400

    try:
        with get_local_db() as conn:
            products = get_order_products(conn)
            products_by_name = {
                product['name'].strip().casefold(): product
                for product in products.values()
            }
            saved_items = []
            total = 0
            for item in requested_items:
                if not isinstance(item, dict):
                    return jsonify({'ok': False, 'error': 'Invalid menu item'}), 400
                name = item.get('name')
                quantity = item.get('quantity')
                product_id = item.get('productId')
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 180:
                    return jsonify({'ok': False, 'error': 'Invalid menu item'}), 400
                if (
                    isinstance(quantity, bool)
                    or not isinstance(quantity, int)
                    or not 1 <= quantity <= 99
                ):
                    return jsonify({'ok': False, 'error': 'Invalid menu item quantity'}), 400
                if product_id is not None and (
                    not isinstance(product_id, str) or product_id not in products
                ):
                    return jsonify({'ok': False, 'error': 'Unknown menu product'}), 400

                product = products.get(product_id) if product_id else products_by_name.get(name.strip().casefold())
                if product:
                    item_name = product['name']
                    unit_price = product['price']
                else:
                    item_name = name.strip()
                    unit_price = item.get('price')
                    if unit_price is not None and (
                        isinstance(unit_price, bool)
                        or not isinstance(unit_price, int)
                        or not 0 <= unit_price <= 1_000_000_000
                    ):
                        return jsonify({'ok': False, 'error': 'Invalid menu item price'}), 400

                line_total = unit_price * quantity if unit_price is not None else None
                if line_total is not None:
                    total += line_total
                saved_items.append({
                    'productId': product['id'] if product else None,
                    'name': item_name,
                    'quantity': quantity,
                    'unitPrice': unit_price,
                    'lineTotal': line_total,
                })

            order_id = uuid4().hex
            conn.execute(
                '''
                INSERT INTO restaurant_orders (
                    id, table_number, customer_name, phone, address, notes,
                    items_json, total, status, source, created_at
                ) VALUES (?, 0, ?, ?, ?, ?, ?, ?, 'new', 'website', ?)
                ''',
                (
                    order_id,
                    customer_name.strip(),
                    phone.strip(),
                    address.strip(),
                    notes.strip(),
                    json.dumps(saved_items, ensure_ascii=False),
                    total,
                    utc_now_iso(),
                ),
            )
        notification_sent = send_telegram_order_notification(
            customer_name=customer_name.strip(),
            items=saved_items,
            total=total,
            source='website',
            phone=phone.strip(),
            address=address.strip(),
            notes=notes.strip(),
        )
        return jsonify({
            'ok': True,
            'orderId': order_id,
            'total': total,
            'items': saved_items,
            'notificationSent': notification_sent,
        }), 201
    except Exception as error:
        app.logger.error('Website order save failed (%s)', type(error).__name__)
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
                SELECT id, table_number, customer_name, phone, address, notes,
                       items_json, total, status, source, created_at
                FROM restaurant_orders
                ORDER BY created_at DESC
                LIMIT ?
                ''',
                (limit,),
            ).fetchall()
        orders = [
            {
                'id': row['id'],
                'tableNumber': None if row['source'] == 'website' else row['table_number'],
                'source': row['source'],
                'customerName': row['customer_name'],
                'phone': row['phone'],
                'address': row['address'],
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
@app.route('/menu.html')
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
