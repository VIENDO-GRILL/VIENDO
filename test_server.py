import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests
import server


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original = {
            'secret_key': server.app.secret_key,
            'admin_password': server.ADMIN_PASSWORD,
            'bin_id': server.JSONBIN_BIN_ID,
            'api_key': server.JSONBIN_API_KEY,
            'auth_header': server.JSONBIN_AUTH_HEADER,
            'db_path': server.DATA_DB_PATH,
        }
        server.app.config['TESTING'] = True
        server.app.secret_key = 'test-session-secret'
        server.ADMIN_PASSWORD = 'test-admin-password'
        server.JSONBIN_BIN_ID = ''
        server.JSONBIN_API_KEY = ''
        server.JSONBIN_AUTH_HEADER = 'X-Master-Key'
        server.DATA_DB_PATH = Path(self.temp_dir.name) / 'test_orders.db'
        self.client = server.app.test_client()
        self.base_url = 'https://localhost'

    def tearDown(self):
        server.app.secret_key = self.original['secret_key']
        server.ADMIN_PASSWORD = self.original['admin_password']
        server.JSONBIN_BIN_ID = self.original['bin_id']
        server.JSONBIN_API_KEY = self.original['api_key']
        server.JSONBIN_AUTH_HEADER = self.original['auth_header']
        server.DATA_DB_PATH = self.original['db_path']
        self.temp_dir.cleanup()

    def authenticate(self):
        with self.client.session_transaction(base_url=self.base_url) as session:
            session['admin_authenticated'] = True

    def test_price_and_daily_dish_updates_require_login(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        price_response = self.client.put(
            '/api/products',
            json={'prices': {'product-001': 1200}},
            base_url=self.base_url,
        )
        dish_response = self.client.put(
            '/api/dish',
            json={'dish': None},
            base_url=self.base_url,
        )
        self.assertEqual(price_response.status_code, 401)
        self.assertEqual(dish_response.status_code, 401)

    def test_login_sets_secure_session_cookie(self):
        response = self.client.post(
            '/api/admin/login',
            json={'password': 'test-admin-password'},
            base_url=self.base_url,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Secure', response.headers['Set-Cookie'])
        self.assertIn('HttpOnly', response.headers['Set-Cookie'])

    def test_price_write_saves_to_local_catalog(self):
        self.authenticate()
        self.client.get('/api/products', base_url=self.base_url)
        with patch.object(server, 'write_jsonbin_record') as write_record:
            response = self.client.put(
                '/api/products',
                json={'prices': {'product-001': 1250}},
                base_url=self.base_url,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['updated'], 1)
        write_record.assert_not_called()
        products = self.client.get('/api/products', base_url=self.base_url).get_json()['products']
        self.assertEqual(next(item for item in products if item['id'] == 'product-001')['price'], 1250)

    def test_invalid_price_updates_are_rejected(self):
        self.authenticate()
        unknown = self.client.put(
            '/api/products',
            json={'prices': {'unknown-product': 100}},
            base_url=self.base_url,
        )
        negative = self.client.put(
            '/api/products',
            json={'prices': {'product-001': -10}},
            base_url=self.base_url,
        )
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(negative.status_code, 400)

    def test_product_catalog_has_all_current_menu_items(self):
        server.JSONBIN_BIN_ID = ''
        server.JSONBIN_API_KEY = ''
        response = self.client.get('/api/products', base_url=self.base_url)
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data['configured'])
        self.assertEqual(len(data['products']), 43)
        self.assertEqual(len(data['categories']), 5)
        self.assertEqual(data['products'][0]['id'], server.PRODUCTS[0]['id'])

    def test_existing_local_catalog_gets_product_order_column(self):
        conn = server.sqlite3.connect(str(server.DATA_DB_PATH))
        conn.execute(
            'CREATE TABLE restaurant_categories (id TEXT PRIMARY KEY, name TEXT NOT NULL, sort_order INTEGER NOT NULL, created_at TEXT NOT NULL)'
        )
        conn.execute(
            '''
            CREATE TABLE restaurant_products (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                category_id TEXT NOT NULL,
                weight TEXT,
                created_at TEXT NOT NULL
            )
            '''
        )
        conn.execute(
            'INSERT INTO restaurant_categories VALUES (?, ?, ?, ?)',
            ('grillades', 'GRILLADES', 0, '2026-01-01T00:00:00+00:00'),
        )
        conn.execute(
            'INSERT INTO restaurant_products VALUES (?, ?, ?, ?, ?, ?)',
            ('product-001', "Côte d'agneau", 1050, 'grillades', '250g', '2026-01-01T00:00:00+00:00'),
        )
        conn.commit()
        conn.close()
        with server.get_local_db() as local:
            row = local.execute(
                'SELECT sort_order FROM restaurant_products WHERE id = ?',
                ('product-001',),
            ).fetchone()
        self.assertEqual(row['sort_order'], 1)

    def test_local_catalog_migrates_saved_prices_once(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        with patch.object(server, 'read_jsonbin_record', return_value={
            'dish': {'id': 1},
            'prices': {'product-001': 1475},
        }) as read_record:
            response = self.client.get('/api/products', base_url=self.base_url)
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data['configured'])
        self.assertEqual(len(data['products']), 43)
        self.assertEqual(
            next(item for item in data['products'] if item['id'] == 'product-001')['price'],
            1475,
        )
        self.client.get('/api/products', base_url=self.base_url)
        read_record.assert_called_once()

    def test_catalog_migration_failure_does_not_mark_catalog_seeded(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        with patch.object(server, 'read_jsonbin_record', side_effect=requests.RequestException):
            failed = self.client.get('/api/products', base_url=self.base_url)
        self.assertEqual(failed.status_code, 503)
        with patch.object(server, 'read_jsonbin_record', return_value={'prices': {}}):
            retry = self.client.get('/api/products', base_url=self.base_url)
        self.assertEqual(retry.status_code, 200)

    def test_jsonbin_invalid_bin_id_error_is_sanitized_for_admin(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        upstream_response = requests.Response()
        upstream_response.status_code = 400
        upstream_response.headers['Content-Type'] = 'application/json'
        upstream_response._content = b'{"message":"Invalid Bin ID"}'
        error = requests.HTTPError(response=upstream_response)
        with patch.object(server, 'read_jsonbin_record', side_effect=error):
            response = self.client.get('/api/dish', base_url=self.base_url)
        data = response.get_json()
        self.assertIn('Bin ID is invalid', data['error'])
        self.assertNotIn('test-bin', data['error'])

    def test_jsonbin_read_supports_access_keys(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        rejected = requests.Response()
        rejected.status_code = 400
        accepted = requests.Response()
        accepted.status_code = 200
        accepted.headers['Content-Type'] = 'application/json'
        accepted._content = b'{"record":{"prices":{"product-001":1200}}}'
        with patch.object(server.requests, 'get', side_effect=[rejected, accepted]) as get:
            record = server.read_jsonbin_record()
        self.assertEqual(record['prices']['product-001'], 1200)
        self.assertEqual(server.JSONBIN_AUTH_HEADER, 'X-Access-Key')
        self.assertEqual(get.call_args_list[0].kwargs['headers'], {'X-Master-Key': 'test-key'})
        self.assertEqual(get.call_args_list[1].kwargs['headers'], {'X-Access-Key': 'test-key'})

    def test_product_and_category_changes_require_admin(self):
        product = self.client.post(
            '/api/admin/products',
            json={'name': 'Dessert test', 'price': 500, 'categoryId': 'grillades'},
            base_url=self.base_url,
        )
        category = self.client.post(
            '/api/admin/categories',
            json={'name': 'Desserts'},
            base_url=self.base_url,
        )
        product_delete = self.client.delete(
            '/api/admin/products/product-001',
            base_url=self.base_url,
        )
        category_delete = self.client.delete(
            '/api/admin/categories/grillades',
            base_url=self.base_url,
        )
        self.assertEqual(product.status_code, 401)
        self.assertEqual(category.status_code, 401)
        self.assertEqual(product_delete.status_code, 401)
        self.assertEqual(category_delete.status_code, 401)

    def test_admin_can_add_and_delete_product(self):
        self.authenticate()
        category = self.client.post(
            '/api/admin/categories',
            json={'name': 'Desserts'},
            base_url=self.base_url,
        )
        self.assertEqual(category.status_code, 201)
        category_id = category.get_json()['category']['id']
        created = self.client.post(
            '/api/admin/products',
            json={
                'name': 'Crème brûlée',
                'price': 650,
                'categoryId': category_id,
                'weight': '150g',
            },
            base_url=self.base_url,
        )
        self.assertEqual(created.status_code, 201)
        product = created.get_json()['product']
        self.assertEqual(product['name'], 'Crème brûlée')
        self.assertEqual(product['weight'], '150g')
        self.assertEqual(
            next(
                item for item in self.client.get('/api/products', base_url=self.base_url).get_json()['products']
                if item['id'] == product['id']
            )['categoryId'],
            category_id,
        )
        deleted = self.client.delete(
            f"/api/admin/products/{product['id']}",
            base_url=self.base_url,
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertNotIn(
            product['id'],
            {
                item['id']
                for item in self.client.get('/api/products', base_url=self.base_url).get_json()['products']
            },
        )

    def test_deleting_category_removes_products_but_preserves_order_history(self):
        self.authenticate()
        category = self.client.post(
            '/api/admin/categories',
            json={'name': 'Desserts'},
            base_url=self.base_url,
        ).get_json()['category']
        product = self.client.post(
            '/api/admin/products',
            json={'name': 'Crème brûlée', 'price': 650, 'categoryId': category['id']},
            base_url=self.base_url,
        ).get_json()['product']
        self.client.post('/api/admin/tables', json={'number': 18}, base_url=self.base_url)
        order = self.client.post(
            '/api/orders',
            json={
                'tableNumber': 18,
                'customerName': 'Client Test',
                'phone': '0550000000',
                'items': [{'productId': product['id'], 'quantity': 1}],
            },
            base_url=self.base_url,
        )
        self.assertEqual(order.status_code, 201)
        deleted = self.client.delete(
            f"/api/admin/categories/{category['id']}",
            base_url=self.base_url,
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.get_json()['deletedProducts'], 1)
        products = self.client.get('/api/products', base_url=self.base_url).get_json()['products']
        self.assertNotIn(product['id'], {item['id'] for item in products})
        saved_orders = self.client.get('/api/admin/orders', base_url=self.base_url).get_json()['orders']
        self.assertEqual(saved_orders[0]['items'][0]['name'], 'Crème brûlée')
        self.assertEqual(saved_orders[0]['items'][0]['unitPrice'], 650)

    def test_daily_dish_write_preserves_product_prices(self):
        self.authenticate()
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        existing = {'dish': None, 'prices': {'product-001': 1250}}
        with patch.object(server, 'read_jsonbin_record', return_value=existing.copy()):
            with patch.object(server, 'write_jsonbin_record') as write_record:
                response = self.client.put(
                    '/api/dish',
                    json={'dish': {'id': 4, 'price': 1100}},
                    base_url=self.base_url,
                )
        self.assertEqual(response.status_code, 200)
        saved = write_record.call_args.args[0]
        self.assertEqual(saved['dish']['id'], 4)
        self.assertEqual(saved['dish']['price'], 1100)
        self.assertEqual(len(saved['dishes']), 1)
        self.assertEqual(saved['prices'], {'product-001': 1250})

    def test_daily_dish_accepts_multiple_dishes_with_separate_prices(self):
        self.authenticate()
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        existing = {'prices': {'product-001': 1250}, 'other': 'preserved'}
        with patch.object(server, 'read_jsonbin_record', return_value=existing.copy()):
            with patch.object(server, 'write_jsonbin_record') as write_record:
                response = self.client.put(
                    '/api/dish',
                    json={'dishes': [{'id': 1, 'price': 1200}, {'id': 2, 'price': 850}]},
                    base_url=self.base_url,
                )
        self.assertEqual(response.status_code, 200)
        saved = write_record.call_args.args[0]
        self.assertEqual(
            [(dish['id'], dish['price']) for dish in saved['dishes']],
            [(1, 1200), (2, 850)],
        )
        self.assertEqual(saved['dish']['id'], 1)
        self.assertEqual(saved['prices'], {'product-001': 1250})
        self.assertEqual(saved['other'], 'preserved')

    def test_daily_dish_rejects_duplicate_selection(self):
        self.authenticate()
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        with patch.object(server, 'read_jsonbin_record') as read_record:
            response = self.client.put(
                '/api/dish',
                json={'dishes': [{'id': 1, 'price': 1200}, {'id': 1, 'price': 900}]},
                base_url=self.base_url,
            )
        self.assertEqual(response.status_code, 400)
        read_record.assert_not_called()

    def test_daily_dish_get_normalizes_legacy_single_dish(self):
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        legacy = {'dish': {'id': 2, 'price': 900}}
        with patch.object(server, 'read_jsonbin_record', return_value=legacy):
            response = self.client.get('/api/dish', base_url=self.base_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['record']['dishes'], [legacy['dish']])

    def test_table_and_order_dashboard_endpoints_require_admin(self):
        tables = self.client.get('/api/admin/tables', base_url=self.base_url)
        orders = self.client.get('/api/admin/orders', base_url=self.base_url)
        qr = self.client.get('/api/admin/tables/1/qr.svg', base_url=self.base_url)
        self.assertEqual(tables.status_code, 401)
        self.assertEqual(orders.status_code, 401)
        self.assertEqual(qr.status_code, 401)

    def test_admin_can_create_unique_table_numbers(self):
        self.authenticate()
        created = self.client.post(
            '/api/admin/tables',
            json={'number': 12},
            base_url=self.base_url,
        )
        duplicate = self.client.post(
            '/api/admin/tables',
            json={'number': 12},
            base_url=self.base_url,
        )
        listed = self.client.get('/api/admin/tables', base_url=self.base_url)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()['table']['number'], 12)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([t['number'] for t in listed.get_json()['tables']], [12])

    def test_public_table_lookup_only_accepts_active_tables(self):
        self.authenticate()
        self.client.post('/api/admin/tables', json={'number': 7}, base_url=self.base_url)
        active = self.client.get('/api/public/tables/7', base_url=self.base_url)
        self.client.patch(
            '/api/admin/tables/7',
            json={'active': False},
            base_url=self.base_url,
        )
        inactive = self.client.get('/api/public/tables/7', base_url=self.base_url)
        self.assertEqual(active.status_code, 200)
        self.assertEqual(active.get_json()['table']['number'], 7)
        self.assertEqual(inactive.status_code, 404)

    def test_table_order_does_not_require_phone_and_uses_server_prices(self):
        self.authenticate()
        self.client.post('/api/admin/tables', json={'number': 4}, base_url=self.base_url)
        products = {
            'product-001': {'id': 'product-001', 'name': "Côte d'agneau", 'price': 250}
        }
        with patch.object(server, 'get_order_products', return_value=products):
            response = self.client.post(
                '/api/orders',
                json={
                    'tableNumber': '4',
                    'customerName': 'Client Test',
                    'notes': 'Sans sauce',
                    'items': [{'productId': 'product-001', 'quantity': 2, 'price': 1}],
                },
                base_url=self.base_url,
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['total'], 500)
        orders_resp = self.client.get('/api/admin/orders', base_url=self.base_url)
        self.assertEqual(orders_resp.status_code, 200)
        orders = orders_resp.get_json()['orders']
        self.assertEqual(len(orders), 1)
        saved = orders[0]
        self.assertEqual(saved['tableNumber'], 4)
        self.assertEqual(saved['customerName'], 'Client Test')
        self.assertEqual(saved['phone'], '')
        self.assertEqual(saved['items'][0]['unitPrice'], 250)
        self.assertEqual(saved['items'][0]['lineTotal'], 500)
        self.assertEqual(saved['notes'], 'Sans sauce')

    def test_qr_order_does_not_store_legacy_phone_input(self):
        self.authenticate()
        self.client.post('/api/admin/tables', json={'number': 5}, base_url=self.base_url)
        products = {
            'product-001': {'id': 'product-001', 'name': "Côte d'agneau", 'price': 250}
        }
        with patch.object(server, 'get_order_products', return_value=products):
            response = self.client.post(
                '/api/orders',
                json={
                    'tableNumber': 5,
                    'customerName': 'Client Test',
                    'phone': '0550000000',
                    'items': [{'productId': 'product-001', 'quantity': 1}],
                },
                base_url=self.base_url,
            )
        self.assertEqual(response.status_code, 201)
        order = self.client.get('/api/admin/orders', base_url=self.base_url).get_json()['orders'][0]
        self.assertEqual(order['phone'], '')

    def test_main_website_order_is_saved_to_dashboard(self):
        self.authenticate()
        product = server.PRODUCTS[0]
        response = self.client.post(
            '/api/website-orders',
            json={
                'customerName': 'Client Web',
                'phone': '0550000011',
                'address': 'Centre-ville, Biskra',
                'notes': 'Appeler à l’arrivée',
                'items': [
                    {
                        'productId': product['id'],
                        'name': product['name'],
                        'quantity': 2,
                        'price': 1,
                    },
                    {'name': 'Plat spécial', 'quantity': 1, 'price': None},
                ],
            },
            base_url=self.base_url,
        )
        self.assertEqual(response.status_code, 201)
        saved = self.client.get('/api/admin/orders', base_url=self.base_url).get_json()['orders'][0]
        self.assertEqual(saved['source'], 'website')
        self.assertIsNone(saved['tableNumber'])
        self.assertEqual(saved['customerName'], 'Client Web')
        self.assertEqual(saved['address'], 'Centre-ville, Biskra')
        self.assertEqual(saved['items'][0]['unitPrice'], product['price'])
        self.assertEqual(saved['items'][0]['lineTotal'], product['price'] * 2)
        self.assertIsNone(saved['items'][1]['lineTotal'])
        self.assertEqual(saved['total'], product['price'] * 2)

    def test_website_order_rejects_unknown_catalog_id(self):
        response = self.client.post(
            '/api/website-orders',
            json={
                'customerName': 'Client Web',
                'phone': '0550000011',
                'items': [{'productId': 'does-not-exist', 'name': 'Inconnu', 'quantity': 1, 'price': 100}],
            },
            base_url=self.base_url,
        )
        self.assertEqual(response.status_code, 400)

    def test_existing_orders_get_address_column_without_data_loss(self):
        conn = server.sqlite3.connect(str(server.DATA_DB_PATH))
        conn.execute(
            '''
            CREATE TABLE restaurant_orders (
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
            '''
            INSERT INTO restaurant_orders
                (id, table_number, customer_name, phone, items_json, total, created_at)
            VALUES ('existing-order', 7, 'Existing client', '0550000000', '[]', 0, '2026-01-01')
            '''
        )
        conn.commit()
        conn.close()
        with server.get_local_db() as local:
            columns = {row['name'] for row in local.execute('PRAGMA table_info(restaurant_orders)')}
            row = local.execute(
                'SELECT id, customer_name, address FROM restaurant_orders WHERE id = ?',
                ('existing-order',),
            ).fetchone()
        self.assertIn('address', columns)
        self.assertEqual(row['customer_name'], 'Existing client')
        self.assertEqual(row['address'], '')

    def test_order_rejects_missing_or_inactive_table(self):
        response = self.client.post(
            '/api/orders',
            json={
                'tableNumber': 99,
                'customerName': 'Client Test',
                'phone': '0550000000',
                'items': [{'productId': 'product-001', 'quantity': 1}],
            },
            base_url=self.base_url,
        )
        self.assertEqual(response.status_code, 404)

    def test_qr_route_returns_svg_for_authenticated_active_table(self):
        self.authenticate()
        self.client.post('/api/admin/tables', json={'number': 3}, base_url=self.base_url)
        response = self.client.get('/api/admin/tables/3/qr.svg', base_url=self.base_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/svg+xml')
        self.assertIn(b'<svg', response.data[:1000])

    def test_standalone_menu_page_is_served(self):
        response = self.client.get('/menu?table=3', base_url=self.base_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="tableNumber"', response.data)
        response.close()

    def test_parse_table_number_rejects_non_integral_floats(self):
        self.assertIsNone(server.parse_table_number(1.5))
        self.assertIsNone(server.parse_table_number('1.5'))
        self.assertIsNone(server.parse_table_number(True))
        self.assertEqual(server.parse_table_number(2.0), 2)
        self.assertEqual(server.parse_table_number('10'), 10)


if __name__ == '__main__':
    unittest.main()
