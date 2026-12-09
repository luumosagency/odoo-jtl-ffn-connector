# -*- coding: utf-8 -*-
"""A returned free replacement is not credited.

The customer got a free replacement line at 0.00 next to the paid original
and sent the replacement back. The return must be priced from the line the
returned parcel actually shipped on, and a return that comes to 0.00 posts
a 0.00 credit note: the order is settled, no money moves, and the
after-credit-note hook still runs so a sales channel can close its return.
"""
from unittest.mock import patch

from .test_return_import import JtlReturnImportCase


class TestReplacementReturnPricing(JtlReturnImportCase):

    def _deliver(self, picking, jtl_outbound_id):
        picking.action_assign()
        for move in picking.move_ids:
            move.write({'quantity': move.product_uom_qty, 'picked': True})
        picking.button_validate()
        self.assertEqual(picking.state, 'done')
        picking.luumos_jtl_outbound_inbound_id = jtl_outbound_id
        return picking

    def _make_replacement_order(self):
        """A paid line shipped, then a free replacement of the same product
        shipped in its own outbound.

        Two outbounds rather than two lines on one: a replacement is added
        to an order that is already delivered, and Odoo would otherwise
        merge two moves of the same product onto one picking line and the
        test would prove nothing.
        """
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [
                (0, 0, {'product_id': self.product.id, 'product_uom_qty': 1,
                        'price_unit': 100.0}),
            ],
        })
        so.action_confirm()
        paid_out = self._deliver(so.picking_ids, 'AKV-PAID')
        paid_line = so.order_line
        self.assertEqual(paid_line.price_unit, 100.0)

        so.write({'order_line': [(0, 0, {
            'product_id': self.product.id,
            'product_uom_qty': 1,
            'price_unit': 0.0,
            'name': '[Replacement] Dance Shoe 38',
        })]})
        repl_line = so.order_line - paid_line
        self.assertEqual(len(repl_line), 1)
        # A free line is only a fixture if it is actually free: price_unit is
        # computed-but-writable, so a pricelist could have re-priced it.
        repl_line.price_unit = 0.0
        self.assertEqual(repl_line.price_unit, 0.0)
        repl_out = self._deliver(so.picking_ids - paid_out, 'AKV-REPL')
        return so, paid_line, repl_line, paid_out, repl_out

    def _negative_product_line(self, so):
        neg = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty < 0)
        self.assertEqual(len(neg), 1)
        return neg

    def _assert_source_line(self, negative_line, expected):
        self.assertEqual(negative_line.luumos_jtl_return_origin_line_id, expected)

    def _record_after_credit_note(self):
        """Record every call of the after-credit-note hook."""
        calls = []
        patcher = patch.object(
            type(self.env['stock.picking']), '_luumos_jtl_after_return_credit_note',
            lambda picking, credit_note: calls.append(credit_note))
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    # ------------------------------------------------------------------
    def test_return_of_the_replacement_is_priced_at_zero(self):
        so, paid_line, repl_line, _paid_out, _repl_out = \
            self._make_replacement_order()

        status, logs = self.Line._import_jtl_return(
            self._return_data(outbound_id='AKV-REPL'), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs)

        neg = self._negative_product_line(so)
        self.assertEqual(neg.price_unit, 0.0)
        self._assert_source_line(neg, repl_line)
        # The paid line keeps its delivered quantity: nothing came back on it.
        self.assertEqual(paid_line.qty_delivered, 1)

    def test_return_of_the_paid_line_keeps_the_paid_price(self):
        """The same import against the other outbound, unchanged behaviour."""
        so, paid_line, _repl_line, _paid_out, _repl_out = \
            self._make_replacement_order()

        status, logs = self.Line._import_jtl_return(
            self._return_data(outbound_id='AKV-PAID'), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs)

        neg = self._negative_product_line(so)
        self.assertEqual(neg.price_unit, 100.0)
        self._assert_source_line(neg, paid_line)

    def test_free_return_posts_a_zero_credit_note_and_still_reaches_the_hook(self):
        """A 0.00 credit note still settles the order and still reaches the
        after-credit-note hook, so a sales channel can close its return."""
        so, _paid_line, _repl_line, _paid_out, _repl_out = \
            self._make_replacement_order()
        self._invoice_order(so)
        calls = self._record_after_credit_note()

        status, _logs = self.Line._import_jtl_return(
            self._return_data(outbound_id='AKV-REPL', state='Arrived'),
            self.instance)
        self.assertEqual(status, 'imported')

        ret = self.Picking.search(
            [('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(ret.state, 'done')
        credit_note = so.invoice_ids.filtered(
            lambda m: m.move_type == 'out_refund')
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.amount_untaxed, 0.0)
        # The credit note clears the invoicing status …
        self.assertEqual(so.invoice_status, 'invoiced')
        # … and the hook runs for it.
        self.assertEqual(calls, [credit_note])
        self.assertTrue(ret.message_ids.filtered(
            lambda m: 'is 0.00' in (m.body or '')))
        self.assertFalse(ret.message_ids.filtered(
            lambda m: 'Free replacement returned, no refund' in (m.body or '')))

    def test_paid_return_reaches_the_hook_with_the_full_amount(self):
        """The guard is about a zero total, not about replacements existing."""
        so, _paid_line, _repl_line, _paid_out, _repl_out = \
            self._make_replacement_order()
        self._invoice_order(so)
        calls = self._record_after_credit_note()

        status, _logs = self.Line._import_jtl_return(
            self._return_data(outbound_id='AKV-PAID', state='Arrived'),
            self.instance)
        self.assertEqual(status, 'imported')

        credit_note = so.invoice_ids.filtered(
            lambda m: m.move_type == 'out_refund')
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.amount_untaxed, 100.0)
        self.assertEqual(calls, [credit_note])
        self.assertFalse(so.message_ids.filtered(
            lambda m: 'is 0.00' in (m.body or '')))
