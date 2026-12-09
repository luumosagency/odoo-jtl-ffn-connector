# -*- coding: utf-8 -*-
from odoo import fields, models


class JTLConnectorToken(models.Model):
    """OAuth tokens of a JTL connector, one row per connector.

    The tokens live in their own table so a token refresh can commit in its
    own transaction without touching the luumos.jtl.connector row: a cron that
    writes the connector row later in the same run would otherwise fail
    with a serialization error. Only the token refresh writes here, always
    under the per-connector lock (luumos.jtl.connector._jtl_refresh_access_token).
    """
    _name = 'luumos.jtl.connector.token'
    _description = 'JTL Connector OAuth Tokens'
    _rec_name = 'connector_id'

    connector_id = fields.Many2one(
        'luumos.jtl.connector', required=True, ondelete='cascade', index=True)
    access_token = fields.Char()
    refresh_token = fields.Char()
    token_date = fields.Datetime(string='Last Token Refresh Date')
    expiry_date = fields.Datetime(string='Token Expiry Date')
    last_error = fields.Char(string='Last Refresh Error')
    last_error_date = fields.Datetime(string='Last Refresh Error Date')
    last_error_email_sent = fields.Datetime(string='Last Error Email Sent')
    refresh_rejected = fields.Boolean(
        help='JTL refused the refresh token: the instance needs a new authorization.')

    _sql_constraints = [
        ('connector_uniq', 'unique(connector_id)',
         'A JTL connector has exactly one token record.'),
    ]
