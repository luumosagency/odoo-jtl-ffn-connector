# -*- coding: utf-8 -*-
"""One return picking per return, and a booked return that owes a credit
note always has a To-Do on its order.

When another return app has already booked a return picking for the items
JTL then receives, the importer adopts that picking instead of building a
second one from the delivery, so the negative line and the credit note
follow.
"""
from unittest.mock import patch

from odoo.tests import tagged

from .test_return_import import JtlReturnImportCase


@tagged('post_install', '-at_install', 'jtl_adopt_open_return')
class TestJtlAdoptOpenReturn(JtlReturnImportCase):

    SUMMARY = 'JTL return booked: create the credit note'

    def _announce(self, so, qty=1):
        """An announcement made by another return app: negative line, return picking,
        no JTL marker."""
        so._jtl_create_return_order_lines([(self.product, qty)])
        so.invalidate_recordset(['picking_ids'])
        announced = so.picking_ids.filtered(
            lambda p: p.picking_type_code == 'incoming'
            and p.state not in ('done', 'cancel'))
        self.assertEqual(len(announced), 1)
        self.assertFalse(announced.luumos_jtl_outbound_inbound_id)
        return announced

    def _use_other_return_type(self):
        self.instance.jtl_return_operation_types_ids = [
            (6, 0, [self.other_return_type.id])]

    def test_arrived_return_is_booked_on_the_open_announcement(self):
        so, _delivery = self._make_delivered_order()
        self._invoice_order(so)
        announced = self._announce(so)
        self._use_other_return_type()
        pickings_before = self.Picking.search_count([])

        status, logs = self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)

        self.assertEqual(status, 'imported')
        self.assertFalse(logs, logs.mapped('message'))
        self.assertEqual(self.Picking.search_count([]), pickings_before,
                         'no second return picking')
        announced.invalidate_recordset()
        self.assertEqual(announced.state, 'done')
        self.assertEqual(announced.luumos_jtl_outbound_inbound_id, 'RET-T1')
        self.assertEqual(announced.picking_type_id, self.other_return_type)
        self.assertEqual(announced.luumos_jtl_shipping_status, 'Arrived')
        self.assertEqual(len(so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty < 0)), 1,
            'the announcement already negated the item; nothing is added')

    def test_announced_return_is_adopted_and_waits_for_the_arrival(self):
        so, _delivery = self._make_delivered_order()
        announced = self._announce(so)
        self._use_other_return_type()

        status, _logs = self.Line._import_jtl_return(
            self._return_data(state='Announced'), self.instance)

        self.assertEqual(status, 'imported')
        announced.invalidate_recordset()
        self.assertNotIn(announced.state, ('done', 'cancel'))
        self.assertEqual(announced.luumos_jtl_outbound_inbound_id, 'RET-T1')
        self.assertTrue(announced.luumos_jtl_sync,
                        'the arrival poller picks it up from here')
        self.assertEqual(announced.picking_type_id, self.other_return_type)
        # The replay is a no-op.
        status, _logs = self.Line._import_jtl_return(
            self._return_data(state='Announced'), self.instance)
        self.assertEqual(status, 'skipped')

    def test_reserved_move_lines_follow_the_new_return_type(self):
        """The picking write moves the picking and its moves to the new
        type's destination; the reserved move lines must follow, or the
        arrival books the goods into the old location."""
        returns_loc = self.env['stock.location'].create({
            'name': 'JTL Returns', 'usage': 'internal',
            'location_id': self.wh.lot_stock_id.id,
        })
        self.other_return_type.default_location_dest_id = returns_loc
        so, _delivery = self._make_delivered_order()
        announced = self._announce(so)
        announced.action_assign()
        self.assertTrue(announced.move_line_ids)
        self.assertNotEqual(announced.move_line_ids.location_dest_id, returns_loc)
        self._use_other_return_type()

        self.Line._import_jtl_return(
            self._return_data(state='Announced'), self.instance)

        announced.invalidate_recordset()
        self.assertEqual(announced.picking_type_id, self.other_return_type)
        self.assertEqual(announced.move_ids.location_dest_id, returns_loc)
        self.assertEqual(announced.move_line_ids.location_dest_id, returns_loc)

    def test_a_failing_validation_leaves_the_announcement_adoptable(self):
        """A validation hook that raises must not leave the picking stamped
        as JTL's but open: stamped, the replay would never adopt it."""
        so, _delivery = self._make_delivered_order()
        announced = self._announce(so)
        self._use_other_return_type()
        Picking = type(self.env['stock.picking'])
        original = Picking.button_validate

        def boom(self):
            if announced in self:
                raise ValueError('validation hook exploded')
            return original(self)

        with patch.object(Picking, 'button_validate', boom):
            _status, logs = self.Line._import_jtl_return(
                self._return_data(state='Arrived'), self.instance)

        self.assertTrue(any('could not book it on the open return' in m
                            for m in logs.mapped('message')), logs.mapped('message'))
        announced.invalidate_recordset()
        self.assertFalse(announced.luumos_jtl_outbound_inbound_id)
        self.assertNotEqual(announced.picking_type_id, self.other_return_type)
        self.assertNotIn(announced.state, ('done', 'cancel'))

    def test_a_partial_match_is_not_adopted(self):
        """The announcement expects two; JTL received one. Validating it
        would book a pair that has not arrived."""
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {'product_id': self.product.id,
                                   'product_uom_qty': 2, 'price_unit': 100.0})],
        })
        so.action_confirm()
        delivery = so.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 2, 'picked': True})
        delivery.button_validate()
        delivery.luumos_jtl_outbound_inbound_id = 'AKV-TEST-1'
        announced = self._announce(so, qty=2)

        self.Line._import_jtl_return(
            self._return_data(state='Arrived', qty=1), self.instance)

        announced.invalidate_recordset()
        self.assertFalse(announced.luumos_jtl_outbound_inbound_id)
        self.assertNotEqual(announced.state, 'done')

    def test_a_return_without_credit_note_gets_exactly_one_todo(self):
        so, _delivery = self._make_delivered_order()
        self._invoice_order(so)
        Picking = type(self.env['stock.picking'])
        with patch.object(Picking, '_jtl_create_return_credit_note',
                          lambda self: None):
            self.Line._import_jtl_return(
                self._return_data(state='Arrived'), self.instance)
            # The next sync replays the same return.
            status, _logs = self.Line._import_jtl_return(
                self._return_data(state='Arrived'), self.instance)
        self.assertEqual(status, 'skipped')
        todos = so.activity_ids.filtered(lambda a: a.summary == self.SUMMARY)
        self.assertEqual(len(todos), 1)
        self.assertIn('Dance Shoe 38', todos.note)

    def test_a_credited_return_gets_no_todo(self):
        so, _delivery = self._make_delivered_order()
        self._invoice_order(so)
        self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertTrue(so.invoice_ids.filtered(
            lambda m: m.move_type == 'out_refund'))
        self.assertFalse(so.activity_ids.filtered(
            lambda a: a.summary == self.SUMMARY))

    def test_an_uninvoiced_order_gets_no_todo(self):
        """Orders paid outside Odoo (marketplaces) are never invoiced in Odoo, so
        no credit note is owed."""
        so, _delivery = self._make_delivered_order()
        self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertFalse(so.activity_ids.filtered(
            lambda a: a.summary == self.SUMMARY))


# The parent's own tests run in test_return_import; don't run them twice.
for _name in dir(JtlReturnImportCase):
    if _name.startswith('test_') and _name not in vars(TestJtlAdoptOpenReturn):
        setattr(TestJtlAdoptOpenReturn, _name, None)
