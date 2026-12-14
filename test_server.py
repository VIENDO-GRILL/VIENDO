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
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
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

    def test_price_write_preserves_other_jsonbin_data(self):
        self.authenticate()
        existing = {'dish': {'id': 3}, 'prices': {'product-002': 900}, 'other': 'kept'}
        with patch.object(server, 'read_jsonbin_record', return_value=existing.copy()):
            with patch.object(server, 'write_jsonbin_record') as write_record:
                response = self.client.put(
                    '/api/products',
                    json={'prices': {'product-001': 1250}},
                    base_url=self.base_url,
                )
        self.assertEqual(response.status_code, 200)
        saved = write_record.call_args.args[0]
        self.assertEqual(saved['dish'], {'id': 3})
        self.assertEqual(saved['other'], 'kept')
        self.assertEqual(saved['prices'], {'product-002': 900, 'product-001': 1250})

    def test_invalid_price_updates_are_rejected(self):
        self.authenticate()
        with patch.object(server, 'read_jsonbin_record') as read_record:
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
        read_record.assert_not_called()

    def test_product_catalog_has_all_current_menu_items(self):
        server.JSONBIN_BIN_ID = ''
        server.JSONBIN_API_KEY = ''
        response = self.client.get('/api/products', base_url=self.base_url)
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(data['configured'])
        self.assertEqual(len(data['products']), 43)

    def test_bad_jsonbin_read_keeps_catalog_visible_but_disables_saving(self):
        upstream_response = requests.Response()
        upstream_response.status_code = 400
        error = requests.HTTPError(response=upstream_response)
        with patch.object(server, 'read_jsonbin_record', side_effect=error):
            response = self.client.get('/api/products', base_url=self.base_url)
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(data['configured'])
        self.assertEqual(len(data['products']), 43)
        self.assertIn('HTTP 400', data['error'])

    def test_jsonbin_invalid_bin_id_error_is_sanitized_for_admin(self):
        upstream_response = requests.Response()
        upstream_response.status_code = 400
        upstream_response.headers['Content-Type'] = 'application/json'
        upstream_response._content = b'{"message":"Invalid Bin ID"}'
        error = requests.HTTPError(response=upstream_response)
        with patch.object(server, 'read_jsonbin_record', side_effect=error):
            response = self.client.get('/api/products', base_url=self.base_url)
        data = response.get_json()
        self.assertIn('Bin ID is invalid', data['error'])
        self.assertNotIn('test-bin', data['error'])

    def test_jsonbin_read_supports_access_keys(self):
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

    def test_daily_dish_write_preserves_product_prices(self):
        self.authenticate()
        existing = {'dish': None, 'prices': {'product-001': 1250}}
        with patch.object(server, 'read_jsonbin_record', return_value=existing.copy()):
            with patch.object(server, 'write_jsonbin_record') as write_record:
                response = self.client.put(
                    '/api/dish',
                    json={'dish': {'id': 4}},
                    base_url=self.base_url,
                )
        self.assertEqual(response.status_code, 200)
        saved = write_record.call_args.args[0]
        self.assertEqual(saved['dish'], {'id': 4})
        self.assertEqual(saved['prices'], {'product-001': 1250})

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

    def test_table_order_uses_server_prices_and_saves_customer_and_table(self):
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
                    'phone': '0550000000',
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
        self.assertEqual(saved['phone'], '0550000000')
        self.assertEqual(saved['items'][0]['unitPrice'], 250)
        self.assertEqual(saved['items'][0]['lineTotal'], 500)
        self.assertEqual(saved['notes'], 'Sans sauce')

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
