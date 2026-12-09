# -*- coding: utf-8 -*-
"""JTL token refresh: one job at a time, reuse a token another job just
refreshed, record JTL's real error, mail only when the refresh token is
dead."""
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.tests import TransactionCase, tagged

POST = 'odoo.addons.jtl_ffn_connector_by_luumos.models.jtl_connector.requests.post'


def _response(status, payload=None, text=''):
    resp = MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 400
    resp.text = text
    resp.reason = ''
    if payload is None:
        resp.json.side_effect = ValueError('no json')
    else:
        resp.json.return_value = payload
    return resp


@tagged('post_install', '-at_install')
class TestJtlTokenRefresh(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The refresh runs in its own cursor; in test mode that cursor
        # shares the test transaction.
        cls.registry.enter_test_mode(cls.cr)
        cls.addClassCleanup(cls.registry.leave_test_mode)
        env = cls.env
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.alert_user = env['res.users'].create({
            'name': 'JTL Alert', 'login': 'jtl_alert_token', 'email': 'alert@example.com',
        })
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL Token',
            'jtl_client_id': 'cid',
            'jtl_client_secret': 'secret',
            'jtl_mail_alert_users_ids': [(6, 0, cls.alert_user.ids)],
        })

    def setUp(self):
        super().setUp()
        self.env.cr.cache.pop(self.instance._jtl_token_cache_key(), None)
        self.store = self.instance._jtl_token_store()
        self._set_store({
            'access_token': 'old-access',
            'refresh_token': 'old-refresh',
            'expiry_date': fields.Datetime.now() - timedelta(minutes=1),
        })
        patcher = patch.object(type(self.env['mail.mail']), 'send', lambda self, *a, **k: True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _set_store(self, vals):
        # The refresh reads the store in its own cursor: flush first.
        self.store.write(vals)
        self.env.flush_all()

    def _mails(self):
        return self.env['mail.mail'].search([
            ('subject', '=', 'JTL token refresh failed for instance Test JTL Token')])

    def _auth_logs(self):
        return self.env['luumos.jtl.execution.log'].search([
            ('jtl_instance_id', '=', self.instance.id), ('operation', '=', 'auth')])

    def test_expired_token_is_refreshed_and_saved(self):
        ok = _response(200, {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                             'expires_in': 1800})
        with patch(POST, return_value=ok) as post:
            self.assertEqual(self.instance._jtl_get_access_token(), 'new-access')
            # Second call in the same transaction: no second refresh.
            self.assertEqual(self.instance._jtl_get_access_token(), 'new-access')
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['data']['refresh_token'], 'old-refresh')
        self.env.invalidate_all()
        self.assertEqual(self.store.refresh_token, 'new-refresh')
        self.assertGreater(self.store.expiry_date, fields.Datetime.now() + timedelta(minutes=25))
        self.assertEqual(self.instance.jtl_access_token, 'new-access')
        log = self._auth_logs()
        self.assertEqual(log.mapped('status_code'), [200])
        self.assertNotIn('new-access', log.message or '')

    def test_token_refreshed_by_another_job_is_reused(self):
        # Another job refreshed while this one waited for the lock.
        self._set_store({'access_token': 'other-job-access',
                          'expiry_date': fields.Datetime.now() + timedelta(minutes=20)})
        with patch(POST) as post:
            token = self.instance._jtl_refresh_access_token(rejected_token='old-access')
        self.assertEqual(token, 'other-job-access')
        post.assert_not_called()
        self.assertFalse(self._mails())

    def test_rejected_token_is_refreshed_again(self):
        # JTL answered 401 to a token that is not expired yet.
        self._set_store({'expiry_date': fields.Datetime.now() + timedelta(minutes=20)})
        ok = _response(200, {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                             'expires_in': 1800})
        with patch(POST, return_value=ok) as post:
            token = self.instance._jtl_refresh_access_token(rejected_token='old-access')
        self.assertEqual(token, 'new-access')
        self.assertEqual(post.call_count, 1)

    def test_dead_refresh_token_mails_once_with_jtl_error(self):
        refused = _response(400, {'error': 'invalid_grant',
                                  'error_description': 'Token is not active'})
        with patch(POST, return_value=refused) as post:
            self.assertFalse(self.instance._jtl_get_access_token())
            # The next calls neither ask JTL again nor mail again.
            self.assertFalse(self.instance._jtl_get_access_token())
        self.assertEqual(post.call_count, 1)
        self.assertEqual(len(self._mails()), 1)
        self.assertIn('invalid_grant: Token is not active', self._mails().body_html)
        self.env.invalidate_all()
        self.assertTrue(self.store.refresh_rejected)
        self.assertEqual(self.store.last_error, 'HTTP 400 invalid_grant: Token is not active')
        self.assertEqual(self.store.refresh_token, 'old-refresh')
        line = self.env['luumos.jtl.log.lines'].search([
            ('jtl_instance_id', '=', self.instance.id), ('log_line_type', '=', 'fail')])
        self.assertEqual(len(line), 1)
        self.assertIn('invalid_grant', line.message)
        self.assertEqual(self._auth_logs().mapped('status_code'), [400])

    def test_retry_after_wait_and_success_resets_alert(self):
        refused = _response(400, {'error': 'invalid_grant'})
        with patch(POST, return_value=refused):
            self.instance._jtl_get_access_token()
        self._set_store({'last_error_date': fields.Datetime.now() - timedelta(minutes=6)})
        ok = _response(200, {'access_token': 'new-access', 'expires_in': 1800})
        with patch(POST, return_value=ok):
            self.assertEqual(self.instance._jtl_get_access_token(), 'new-access')
        self.env.invalidate_all()
        self.assertFalse(self.store.refresh_rejected)
        self.assertFalse(self.store.last_error)
        self.assertFalse(self.store.last_error_email_sent)
        # No new refresh token in the answer: the current one stays.
        self.assertEqual(self.store.refresh_token, 'old-refresh')

    def test_network_error_does_not_mail(self):
        with patch(POST, side_effect=requests.exceptions.ConnectionError('boom')):
            self.assertFalse(self.instance._jtl_get_access_token())
        self.assertFalse(self._mails())
        self.env.invalidate_all()
        self.assertFalse(self.store.refresh_rejected)
        self.assertIn('Network error', self.store.last_error)
        self.assertEqual(self._auth_logs().mapped('status_code'), [0])

    def test_server_error_does_not_mail(self):
        with patch(POST, return_value=_response(503, text='Service Unavailable')):
            self.assertFalse(self.instance._jtl_get_access_token())
        self.assertFalse(self._mails())
        self.env.invalidate_all()
        self.assertEqual(self.store.last_error, 'HTTP 503 Service Unavailable')

    def test_api_call_retries_401_with_new_token(self):
        self._set_store({'access_token': 'stale-access',
                          'expiry_date': fields.Datetime.now() + timedelta(minutes=20)})
        answers = [_response(401, {}), _response(200, {'items': []})]
        sent = []

        def fake_get(url, headers=None):
            sent.append(headers['Authorization'])
            return answers.pop(0)
        session = MagicMock()
        session.get.side_effect = fake_get
        ok = _response(200, {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                             'expires_in': 1800})
        with patch.object(type(self.instance), '_get_requests_session', return_value=session), \
                patch(POST, return_value=ok):
            response = self.instance._make_jtl_api_call('/api/v1/merchant/fulfillers')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sent, ['Bearer stale-access', 'Bearer new-access'])

    def test_refresh_button_reports_jtl_error(self):
        self._set_store({'expiry_date': fields.Datetime.now() + timedelta(minutes=20)})
        refused = _response(401, {'error': 'invalid_client'})
        with patch(POST, return_value=refused) as post:
            action = self.instance.action_jtl_refresh_token()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(action['params']['type'], 'danger')
        self.assertIn('HTTP 401 invalid_client', action['params']['message'])

    def test_new_authorization_clears_failure(self):
        self._set_store({'refresh_rejected': True, 'last_error': 'HTTP 400 invalid_grant',
                          'last_error_email_sent': fields.Datetime.now()})
        self.instance._jtl_store_new_tokens({'access_token': 'auth-access',
                                             'refresh_token': 'auth-refresh',
                                             'expires_in': 1800})
        self.assertFalse(self.store.refresh_rejected)
        self.assertFalse(self.store.last_error_email_sent)
        with patch(POST) as post:
            self.assertEqual(self.instance._jtl_get_access_token(), 'auth-access')
        post.assert_not_called()
