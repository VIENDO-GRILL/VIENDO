import json
import unittest
from unittest.mock import MagicMock, patch

import requests
import server


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self.original = {
            'secret_key': server.app.secret_key,
            'admin_password': server.ADMIN_PASSWORD,
            'bin_id': server.JSONBIN_BIN_ID,
            'api_key': server.JSONBIN_API_KEY,
            'auth_header': server.JSONBIN_AUTH_HEADER,
            'firebase_service_account': server.FIREBASE_SERVICE_ACCOUNT_JSON,
            'firestore_client': server._firestore_client,
        }
        server.app.config['TESTING'] = True
        server.app.secret_key = 'test-session-secret'
        server.ADMIN_PASSWORD = 'test-admin-password'
        server.JSONBIN_BIN_ID = 'test-bin'
        server.JSONBIN_API_KEY = 'test-key'
        server.JSONBIN_AUTH_HEADER = 'X-Master-Key'
        self.client = server.app.test_client()
        self.base_url = 'https://localhost'

    def tearDown(self):
        server.app.secret_key = self.original['secret_key']
        server.ADMIN_PASSWORD = self.original['admin_password']
        server.JSONBIN_BIN_ID = self.original['bin_id']
        server.JSONBIN_API_KEY = self.original['api_key']
        server.JSONBIN_AUTH_HEADER = self.original['auth_header']
        server.FIREBASE_SERVICE_ACCOUNT_JSON = self.original['firebase_service_account']
        server._firestore_client = self.original['firestore_client']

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
        db = MagicMock()
        table_ref = MagicMock()
        table_ref.get.return_value.exists = False
        db.collection.return_value.document.return_value = table_ref
        with patch.object(server, 'get_firestore_client', return_value=db):
            created = self.client.post(
                '/api/admin/tables',
                json={'number': 12},
                base_url=self.base_url,
            )
            table_ref.get.return_value.exists = True
            duplicate = self.client.post(
                '/api/admin/tables',
                json={'number': 12},
                base_url=self.base_url,
            )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()['table']['number'], 12)
        self.assertEqual(duplicate.status_code, 409)

    def test_public_table_lookup_only_accepts_active_tables(self):
        db = MagicMock()
        table_ref = db.collection.return_value.document.return_value
        snapshot = MagicMock()
        snapshot.exists = True
        snapshot.to_dict.return_value = {'number': 7, 'active': True}
        table_ref.get.return_value = snapshot
        with patch.object(server, 'get_firestore_client', return_value=db):
            active = self.client.get('/api/public/tables/7', base_url=self.base_url)
            snapshot.to_dict.return_value = {'number': 7, 'active': False}
            inactive = self.client.get('/api/public/tables/7', base_url=self.base_url)
        self.assertEqual(active.status_code, 200)
        self.assertEqual(active.get_json()['table']['number'], 7)
        self.assertEqual(inactive.status_code, 404)

    def test_table_order_uses_server_prices_and_saves_customer_and_table(self):
        db = MagicMock()
        tables = MagicMock()
        orders = MagicMock()
        table_snapshot = MagicMock()
        table_snapshot.exists = True
        table_snapshot.to_dict.return_value = {'number': 4, 'active': True}
        tables.document.return_value.get.return_value = table_snapshot
        order_ref = orders.document.return_value
        order_ref.id = 'order-test'
        db.collection.side_effect = lambda name: (
            tables if name == server.TABLES_COLLECTION else orders
        )
        products = {
            'product-001': {'id': 'product-001', 'name': "Côte d'agneau", 'price': 250}
        }
        with patch.object(server, 'get_firestore_client', return_value=db):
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
        saved = order_ref.set.call_args.args[0]
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['total'], 500)
        self.assertEqual(saved['tableNumber'], 4)
        self.assertEqual(saved['customerName'], 'Client Test')
        self.assertEqual(saved['phone'], '0550000000')
        self.assertEqual(saved['items'][0]['unitPrice'], 250)
        self.assertEqual(saved['items'][0]['lineTotal'], 500)
        self.assertEqual(saved['notes'], 'Sans sauce')

    def test_order_rejects_missing_or_inactive_table(self):
        db = MagicMock()
        snapshot = MagicMock()
        snapshot.exists = False
        db.collection.return_value.document.return_value.get.return_value = snapshot
        with patch.object(server, 'get_firestore_client', return_value=db):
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
        db = MagicMock()
        snapshot = MagicMock()
        snapshot.exists = True
        snapshot.to_dict.return_value = {'number': 3, 'active': True}
        db.collection.return_value.document.return_value.get.return_value = snapshot
        with patch.object(server, 'get_firestore_client', return_value=db):
            response = self.client.get('/api/admin/tables/3/qr.svg', base_url=self.base_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/svg+xml')
        self.assertIn(b'<svg', response.data[:1000])

    def test_standalone_menu_page_is_served(self):
        response = self.client.get('/menu?table=3', base_url=self.base_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="tableNumber"', response.data)
        response.close()

    def test_firestore_not_configured_returns_clear_admin_error(self):
        self.authenticate()
        server.FIREBASE_SERVICE_ACCOUNT_JSON = ''
        server._firestore_client = None
        response = self.client.get('/api/admin/tables', base_url=self.base_url)
        self.assertEqual(response.status_code, 503)
        self.assertIn('Add the Firebase service-account JSON secret', response.get_json()['error'])

    def test_firebase_service_account_parser_accepts_json_and_fenced_json(self):
        account = {'type': 'service_account', 'project_id': 'test-project'}
        raw = json.dumps(account)
        self.assertEqual(server.parse_firebase_service_account(raw), account)
        self.assertEqual(server.parse_firebase_service_account(json.dumps(raw)), account)
        self.assertEqual(server.parse_firebase_service_account(f'```json\n{raw}\n```'), account)

    def test_firestore_not_found_explains_database_setup(self):
        error_type = type('NotFound', (Exception,), {})
        message = server.firestore_error_message(error_type())
        self.assertIn('default Firestore database was not found', message)


if __name__ == '__main__':
    unittest.main()
