# -*- coding: utf-8 -*-
import re

from odoo import api, fields, models


class JTLExecutionLog(models.Model):
    _name = 'luumos.jtl.execution.log'
    _description = 'JTL Execution Log'
    _order = 'id desc'
    _rec_name = 'endpoint'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance', ondelete='cascade', index=True)
    http_method = fields.Char(string='Method', readonly=True)
    endpoint = fields.Char(string='Endpoint', readonly=True, index=True)
    operation = fields.Selection([
        ('product', 'Product'),
        ('stock', 'Stock'),
        ('outbound', 'Outbound'),
        ('inbound', 'Inbound'),
        ('return', 'Return'),
        ('auth', 'Authentication'),
        ('other', 'Other'),
    ], string='Operation', readonly=True, index=True)
    object_ref = fields.Char(string='Object', readonly=True, index=True,
                             help='JTL object id (jfsku for products/stock; '
                                  'outboundId / inboundId / returnId for '
                                  'outbounds, inbounds, returns and internal '
                                  'transfers).')
    status_code = fields.Integer(string='Status Code', readonly=True)
    success = fields.Boolean(string='Success', readonly=True, index=True)
    duration_ms = fields.Integer(string='Duration (ms)', readonly=True)
    message = fields.Char(string='Summary', readonly=True)

    @api.model
    def _operation_from_endpoint(self, endpoint):
        url = (endpoint or '').lower()
        if '/outbounds' in url:
            return 'outbound'
        if '/inbounds' in url:
            return 'inbound'
        if '/returns' in url:
            return 'return'
        if '/products' in url or 'jfsku' in url:
            return 'product'
        if '/stocks' in url or '/stock' in url:
            return 'stock'
        if 'oauth' in url or 'token' in url:
            return 'auth'
        return 'other'

    @api.model
    def _extract_object_ref(self, endpoint, response=None):
        """Pull the JTL object id from the URL path; fall back to the response
        body for POST creates where the id only exists in the response."""
        if endpoint:
            match = re.search(r'/(outbounds|inbounds|returns|stocks|products)/([^/?]+)', endpoint)
            if match:
                return match.group(2)
        if response is not None and getattr(response, 'content', None):
            try:
                data = response.json()
                for key in ('outboundId', 'inboundId', 'returnId', 'jfsku'):
                    value = data.get(key)
                    if value:
                        return value
            except Exception:
                pass
        return ''

    @api.model
    def _record_call(self, instance, method, endpoint, status_code, duration_ms, message=None, response=None):
        """Create an execution log entry for a single JTL API call. Never raises."""
        try:
            self.sudo().create({
                'jtl_instance_id': instance.id if instance else False,
                'http_method': (method or '').upper(),
                'endpoint': endpoint,
                'operation': self._operation_from_endpoint(endpoint),
                'object_ref': self._extract_object_ref(endpoint, response),
                'status_code': status_code or 0,
                'success': bool(status_code and 200 <= status_code < 400),
                'duration_ms': duration_ms or 0,
                'message': (message or '')[:255],
            })
        except Exception:
            # Logging must never break the actual sync
            pass
