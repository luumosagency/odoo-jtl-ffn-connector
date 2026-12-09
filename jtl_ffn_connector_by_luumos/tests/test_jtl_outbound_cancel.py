# -*- coding: utf-8 -*-
"""A JTL-synced delivery is cancelled at JTL before Odoo cancels it, and
only while the fulfiller has not started picking."""
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


class _Resp:
    def __init__(self, status, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode() if payload is not None else b''
        self.text = text if text is not None else self.content.decode()

    def json(self):
        return self._payload


@tagged('post_install', '-at_install')
class TestJtlOutboundCancel(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({'name': 'Test JTL T19352'})
        cls.product = env['product.product'].create({
            'name': 'Cancel Shoe T19352', 'type': 'consu', 'is_storable': True,
            'luumos_jtl_external_id': 'JF-T19352',
        })
        env['stock.quant']._update_available_quantity(
            cls.product, cls.wh.lot_stock_id, 10)
        cls.Connector = type(cls.instance)

    def _delivery(self, synced=True):
        out_type = self.wh.out_type_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': out_type.id,
            'location_id': self.wh.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'move_ids': [(0, 0, {
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'product_uom': self.product.uom_id.id,
                'location_id': self.wh.lot_stock_id.id,
                'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        if synced:
            picking.write({'luumos_jtl_sync': True, 'luumos_jtl_outbound_inbound_id': 'OUT-T19352'})
        return picking

    def _jtl(self, statuses, put=None, calls=None):
        """Fake JTL: each GET answers the next status in ``statuses`` (a
        status string, or an int HTTP code); PUT answers ``put``."""
        statuses = list(statuses)
        calls = calls if calls is not None else []

        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint, payload))
            if method == 'PUT':
                return put
            answer = statuses.pop(0)
            if isinstance(answer, int):
                return _Resp(answer, {'errorCode': {'code': 'X'}})
            return _Resp(200, {'outboundId': 'OUT-T19352', 'status': answer})
        return patch.object(self.Connector, '_make_jtl_api_call', fake), calls

    def _try(self, statuses, put=None):
        picking = self._delivery()
        patcher, calls = self._jtl(statuses, put)
        with patcher:
            result = picking._jtl_try_cancel_outbound()
        return picking, result, calls

    # ------------------------------------------------------------------
    def test_cancellable_statuses_are_cancelled(self):
        for status in ('Preparation', 'Pending', 'Acknowledged'):
            picking, result, calls = self._try([status, 'Canceled'], put=_Resp(204))
            self.assertEqual(result, 'cancelled', status)
            self.assertEqual(picking.luumos_jtl_shipping_status, 'Canceled')
            put = [c for c in calls if c[0] == 'PUT']
            self.assertEqual(len(put), 1)
            self.assertEqual(put[0][1], '/api/v1/merchant/outbounds/OUT-T19352/status')
            self.assertEqual(put[0][2]['status'], 'Canceled')

    def test_started_statuses_are_too_late_without_put(self):
        for status in ('Pickprocess', 'Locked', 'PartiallyShipped', 'Shipped',
                       'PartiallyCanceled'):
            picking, result, calls = self._try([status])
            self.assertEqual(result, 'too_late', status)
            self.assertEqual(picking.luumos_jtl_shipping_status, status)
            self.assertFalse([c for c in calls if c[0] == 'PUT'])

    def test_already_canceled_is_cancelled_without_put(self):
        _picking, result, calls = self._try(['Canceled'])
        self.assertEqual(result, 'cancelled')
        self.assertFalse([c for c in calls if c[0] == 'PUT'])

    def test_put_accepted_but_still_picking_is_too_late(self):
        _picking, result, _calls = self._try(['Acknowledged', 'Pickprocess'], put=_Resp(204))
        self.assertEqual(result, 'too_late')

    def test_put_refused_is_too_late(self):
        refused = _Resp(403, {'errorCode': {'code': 'Outbounds_OutboundStatusChangeForbidden'}})
        picking, result, _calls = self._try(['Pending'], put=refused)
        self.assertEqual(result, 'too_late')
        self.assertIn('Outbounds_OutboundStatusChangeForbidden',
                      picking.message_ids[:1].body)

    def test_jtl_down_is_error_and_picking_untouched(self):
        picking, result, _calls = self._try([503])
        self.assertEqual(result, 'error')
        self.assertEqual(picking.state, 'assigned')
        _picking, result, _calls = self._try(['Pending'], put=_Resp(503))
        self.assertEqual(result, 'error')

    def test_not_synced_makes_no_call(self):
        picking = self._delivery(synced=False)
        patcher, calls = self._jtl([])
        with patcher:
            self.assertEqual(picking._jtl_try_cancel_outbound(), 'not_synced')
            picking.action_cancel()
        self.assertFalse(calls)
        self.assertEqual(picking.state, 'cancel')

    def test_cancel_goes_through_when_jtl_cancelled(self):
        picking = self._delivery()
        patcher, _calls = self._jtl(['Acknowledged', 'Canceled'], put=_Resp(204))
        with patcher:
            picking.action_cancel()
        self.assertEqual(picking.state, 'cancel')

    def test_manual_cancel_too_late_raises(self):
        picking = self._delivery()
        patcher, _calls = self._jtl(['Pickprocess'])
        with patcher, self.assertRaisesRegex(UserError, 'Pickprocess'):
            picking.action_cancel()
        self.assertEqual(picking.state, 'assigned')

    def test_automated_cancel_gets_too_late_back(self):
        picking = self._delivery()
        results = {}
        patcher, _calls = self._jtl(['Shipped'])
        with patcher:
            picking.with_context(jtl_outbound_cancel_results=results).action_cancel()
        self.assertEqual(results, {picking.id: 'too_late'})
        self.assertEqual(picking.state, 'assigned')

    def test_jtl_started_cancel_does_not_call_jtl(self):
        picking = self._delivery()
        patcher, calls = self._jtl([])
        with patcher:
            picking.with_context(jtl_skip_outbound_cancel=True).action_cancel()
        self.assertFalse(calls)
        self.assertEqual(picking.state, 'cancel')
