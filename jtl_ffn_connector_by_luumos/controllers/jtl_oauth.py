# -*- coding: utf-8 -*-
import hmac
import logging

import requests

from odoo import http
from odoo.http import request

from ..models.jtl_connector import JTL_OAUTH_TOKEN_URL

_logger = logging.getLogger(__name__)


class JtlOAuthController(http.Controller):

    @http.route('/luumos_jtl/oauth/callback', type='http', auth='public', csrf=False)
    def jtl_oauth_callback(self, **kwargs):
        code = kwargs.get('code')
        state = kwargs.get('state') or ''
        if not code:
            return request.redirect('/web?error=authorization_code_missing')
        # The state is the one-time secret the connector stored when the
        # user started the sign-in. Without it anyone could hand us a code.
        if len(state) < 16:
            return request.redirect('/web?error=connector_not_found')

        connector = request.env['luumos.jtl.connector'].sudo().search([
            ('jtl_state_secret', '=', state)
        ], limit=1)
        if not connector or not hmac.compare_digest(connector.jtl_state_secret or '', state):
            return request.redirect('/web?error=connector_not_found')
        # One use only.
        connector.jtl_state_secret = False

        try:
            response = requests.post(JTL_OAUTH_TOKEN_URL, data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": connector.jtl_redirect_uri,
                "client_id": connector.jtl_client_id,
                "client_secret": connector.jtl_client_secret
            }, headers={
                "Content-Type": "application/x-www-form-urlencoded"
            }, timeout=30)
        except requests.RequestException:
            _logger.exception("JTL token exchange failed")
            return request.redirect('/web?error=token_exchange_failed')

        if response.status_code == 200:
            tokens = response.json()
            connector._jtl_store_new_tokens(tokens)
            connector.write({'state': 'connected'})
            return request.redirect(f'/odoo/action-jtl_ffn_connector_by_luumos.jtl_connector_action/{connector.id}')
        _logger.error("Failed to exchange code for token: %s", response.status_code)
        return request.redirect('/web?error=token_exchange_failed')
