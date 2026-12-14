import unittest
from unittest.mock import patch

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


if __name__ == '__main__':
    unittest.main()
