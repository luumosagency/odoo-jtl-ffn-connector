# -*- coding: utf-8 -*-
"""JTL -> Odoo return import.

* replaying a return against a picking stamped with either JTL id
  (returnId / merchantReturnNumber), on any incoming type, in any state,
  creates nothing;
* every imported return leaves the sale order with a negative line and
  *to invoice*, and no second picking;
* a return on an order paid outside Odoo schedules the customer-care
  activity;
* the import pages the JTL list down to the watermark and advances it
  only on a completed walk.
"""
import base64
import csv
import io
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase


class _FakeResponse:
    def __init__(self, status_code, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def _channel_adjacent_service_lines(order, all_order_lines, order_line):
    """Stand-in for a sales channel connector that books an item's discount
    as the service line right after it (shipping is charged once per order
    and never belongs to an item)."""
    if order_line not in all_order_lines:
        return []
    index = all_order_lines.index(order_line)
    services = []
    for line in all_order_lines[index + 1:index + 3]:
        if line.product_id.type != 'service' or line.product_id.default_code == 'SHIPPING':
            break
        services.append(line)
    return services


class JtlReturnImportCase(TransactionCase):
    """Fixtures for the return tests: a JTL instance, a stocked product with
    a discount line and a shipping line on its orders, a customer."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.startClassPatcher(patch.object(
            type(cls.env['sale.order']), '_luumos_jtl_adjacent_service_lines',
            _channel_adjacent_service_lines))
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.customer_loc = env.ref('stock.stock_location_customers')
        cls.return_type = cls.wh.in_type_id
        cls.other_return_type = env['stock.picking.type'].create({
            'name': 'Other Returns',
            'code': 'incoming',
            'sequence_code': 'DRET',
            'warehouse_id': cls.wh.id,
            'default_location_src_id': cls.customer_loc.id,
            'default_location_dest_id': cls.wh.lot_stock_id.id,
        })
        # The data file ships a placeholder instance; the sync looks up the
        # first active one, so park everything that is not ours.
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL',
            'jtl_return_operation_types_ids': [(6, 0, [cls.return_type.id])],
        })
        cls.product = env['product.product'].create({
            'name': 'Dance Shoe 38',
            'type': 'consu',
            'is_storable': True,
            'invoice_policy': 'order',
            'list_price': 100.0,
            'luumos_jtl_external_id': 'JF-SHOE',
            'taxes_id': [(5, 0, 0)],
        })
        cls.discount_product = env['product.product'].create({
            'name': 'Discount',
            'type': 'service',
            'default_code': 'DISCOUNT',
            'invoice_policy': 'order',
            'taxes_id': [(5, 0, 0)],
        })
        cls.shipping_product = env['product.product'].create({
            'name': 'Shipping',
            'type': 'service',
            'default_code': 'SHIPPING',
            'invoice_policy': 'order',
            'taxes_id': [(5, 0, 0)],
        })
        env['stock.quant']._update_available_quantity(
            cls.product, cls.wh.lot_stock_id, 10)
        cls.partner = env['res.partner'].create({'name': 'Return Customer'})
        cls.cc_user = env['res.users'].create({
            'name': 'Customer Care', 'login': 'cc_test_jtl_returns',
            'groups_id': [(6, 0, [env.ref('base.group_user').id])],
        })
        cls.Line = env['luumos.jtl.return.data.queue.line']
        cls.Picking = env['stock.picking']
        cls._ensure_invoicing_setup()

    @classmethod
    def _ensure_invoicing_setup(cls):
        """Give the credit note somewhere to post: a bare template has no
        accounts and no sale journal, and validating a JTL return raises its
        credit note."""
        env = cls.env
        company = env.company
        if env['account.journal'].search(
                [('type', '=', 'sale'), ('company_id', '=', company.id)], limit=1):
            return
        Account = env['account.account']
        income = Account.create({
            'name': 'Test Income', 'code': 'TI3000',
            'account_type': 'income', 'company_ids': [(6, 0, [company.id])],
        })
        receivable = Account.create({
            'name': 'Test Receivable', 'code': 'TR1100',
            'account_type': 'asset_receivable', 'reconcile': True,
            'company_ids': [(6, 0, [company.id])],
        })
        env['account.journal'].create({
            'name': 'Test Sales', 'type': 'sale', 'code': 'TSJ16',
            'company_id': company.id, 'default_account_id': income.id,
        })
        (cls.product | cls.discount_product | cls.shipping_product).categ_id \
            .property_account_income_categ_id = income
        cls.partner.property_account_receivable_id = receivable

    def _make_delivered_order(self, jtl_outbound_id='AKV-TEST-1'):
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [
                (0, 0, {'product_id': self.product.id, 'product_uom_qty': 1,
                        'price_unit': 100.0}),
                (0, 0, {'product_id': self.discount_product.id,
                        'product_uom_qty': 1, 'price_unit': -20.0}),
                (0, 0, {'product_id': self.shipping_product.id,
                        'product_uom_qty': 1, 'price_unit': 7.0}),
            ],
        })
        so.action_confirm()
        delivery = so.picking_ids
        self.assertEqual(len(delivery), 1)
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()
        self.assertEqual(delivery.state, 'done')
        delivery.luumos_jtl_outbound_inbound_id = jtl_outbound_id
        return so, delivery

    def _invoice_order(self, so):
        """Post the customer invoice. The credit-note leg only runs when
        there is a posted `out_invoice` to credit, so a test that expects a
        refund has to invoice first."""
        invoice = so._create_invoices()
        invoice.action_post()
        return invoice

    @staticmethod
    def _return_data(return_id='RET-T1', merchant='Return#T1', outbound_id='AKV-TEST-1',
                     state='Announced', qty=1, **extra):
        item = {'jfsku': 'JF-SHOE', 'quantity': qty, 'reason': 'TooSmall'}
        if outbound_id:
            item['outboundId'] = outbound_id
        data = {
            'returnId': return_id,
            'merchantReturnNumber': merchant,
            'state': state,
            'items': [item],
            'internalNote': '', 'externalNote': '', 'contact': '',
        }
        data.update(extra)
        return data



    def _fake_api(self, pages, calls, fail_on=None):
        def fake(inst, endpoint, method="GET", payload=None, headers=None):
            calls.append(endpoint)
            if fail_on and fail_on in endpoint:
                return _FakeResponse(500, text='boom')
            for key, payload_ in pages.items():
                if key in endpoint:
                    return _FakeResponse(200, payload_)
            return _FakeResponse(404, text='no such page')
        return fake

    def _paged_returns(self):
        def ret(rid, created):
            return {
                'returnId': rid, 'merchantReturnNumber': 'Return#' + rid,
                'state': 'Announced',
                'modificationInfo': {'createdAt': created},
                'items': [{'jfsku': 'JF-SHOE', 'quantity': 1}],
                'internalNote': '', 'externalNote': '', 'contact': '',
            }
        return {
            '$top=50': {
                'items': [ret('R3', '2026-09-22T10:00:00Z'), ret('R2', '2026-09-21T10:00:00Z')],
                'nextPageLink': '?$orderBy=modificationInfo/createdAt desc&$top=50&$skip=50',
            },
            '$skip=50': {
                'items': [ret('R1', '2026-09-20T10:00:00Z'), ret('R0', '2026-09-10T10:00:00Z')],
            },
        }


class TestJtlReturnImport(JtlReturnImportCase):

    def test_assigned_import_creates_negative_lines_and_no_second_picking(self):
        so, delivery = self._make_delivered_order()
        status, logs = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs)

        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(len(ret), 1)
        self.assertEqual(ret.picking_type_code, 'incoming')
        self.assertTrue(ret.luumos_jtl_sync)
        self.assertEqual(ret.origin, 'Return of %s' % delivery.name)
        # delivery + exactly one return: the negative lines spawned nothing
        self.assertEqual(len(so.picking_ids), 2)

        neg = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty < 0)
        self.assertEqual(len(neg), 1)
        self.assertEqual(neg.product_uom_qty, -1)
        self.assertEqual(neg.price_unit, 100.0)
        self.assertEqual(neg.luumos_jtl_return_picking_id, ret)
        neg_disc = so.order_line.filtered(
            lambda l: l.product_id == self.discount_product and l.product_uom_qty < 0)
        self.assertEqual(len(neg_disc), 1)
        self.assertEqual(neg_disc.price_unit, -20.0)
        self.assertEqual(neg_disc.luumos_jtl_return_picking_id, ret)
        # shipping is a once-per-order charge: never credited
        self.assertFalse(so.order_line.filtered(
            lambda l: l.product_id == self.shipping_product and l.product_uom_qty < 0))

        move = ret.move_ids
        self.assertEqual(len(move), 1)
        self.assertEqual(move.sale_line_id, neg)
        self.assertTrue(move.to_refund)
        self.assertEqual(move.origin_returned_move_id, delivery.move_ids)
        # positive line untouched: delivered 1
        pos = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty > 0)
        self.assertEqual(pos.qty_delivered, 1)
        self.assertEqual(so.invoice_status, 'to invoice')
        self.assertFalse(so.activity_ids)
        self.assertTrue(so.message_ids.filtered(lambda m: 'RET-T1' in (m.body or '')))

    def test_import_links_each_return_line_to_its_origin_and_reason(self):
        """The product line records the positive line it is credited from
        and the reason JTL reported; the pro rata service line records
        neither. Sales channel bridges read these to report the return."""
        so, delivery = self._make_delivered_order()
        pos = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty > 0)

        status, logs = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs)

        neg = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty < 0)
        neg_disc = so.order_line.filtered(
            lambda l: l.product_id == self.discount_product and l.product_uom_qty < 0)
        self.assertEqual(len(neg), 1)
        self.assertEqual(len(neg_disc), 1)
        self.assertEqual(neg.luumos_jtl_return_origin_line_id, pos)
        self.assertEqual(neg.luumos_jtl_return_reason, 'TooSmall')
        self.assertFalse(neg_disc.luumos_jtl_return_origin_line_id)
        self.assertFalse(neg_disc.luumos_jtl_return_reason)

    def test_without_a_channel_only_the_product_is_credited(self):
        """The default adjacency is empty: an Odoo discount sits in the
        line's discount field, so no service line is credited."""
        patcher = patch.object(
            type(self.env['sale.order']), '_luumos_jtl_adjacent_service_lines',
            lambda order, all_lines, line: [])
        patcher.start()
        self.addCleanup(patcher.stop)
        so, delivery = self._make_delivered_order()
        status, logs = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        negatives = so.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(negatives.product_id, self.product)

    def test_validated_return_posts_the_credit_note_dated_today(self):
        """Validating a JTL return raises its credit note, dated today even
        when a sales channel dates invoices on the order date (that would
        post a refund into the month of the sale)."""
        order_date = datetime(2026, 7, 15, 9, 0, 0)
        prepare = type(self.env['sale.order'])._prepare_invoice

        def prepare_on_order_date(order):
            vals = prepare(order)
            vals['date'] = order_date.date()
            return vals

        patcher = patch.object(type(self.env['sale.order']), '_prepare_invoice',
                               prepare_on_order_date)
        so, delivery = self._make_delivered_order()
        self._invoice_order(so)
        so.date_order = order_date

        patcher.start()
        self.addCleanup(patcher.stop)
        status, logs = self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs)
        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(ret.state, 'done')

        credit_note = so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')
        # product 100 credited, discount line 20 deducted → 80 back
        self.assertEqual(credit_note.amount_untaxed, 80.0)
        # the returned unit comes back as a POSITIVE quantity on the refund
        refund_line = credit_note.invoice_line_ids.filtered(
            lambda l: l.product_id == self.product)
        self.assertEqual(refund_line.quantity, 1)

        today = fields.Date.context_today(so)
        self.assertEqual(credit_note.invoice_date, today)
        self.assertEqual(credit_note.date, today,
                         "credit note posted into the month of the sale")

        # every line it covered is now invoiced — the duplicate guard
        self.assertFalse(so.order_line.filtered(
            lambda l: l.luumos_jtl_return_picking_id == ret and l.qty_to_invoice != 0))
        self.assertTrue(ret.message_ids.filtered(
            lambda m: credit_note.name in (m.body or '')))

        # idempotent: validation happens more than once in practice (a
        # re-validated backorder, a human pressing the button after the
        # importer already did)
        ret._jtl_create_return_credit_note()
        self.assertEqual(
            len(so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')), 1)

    def test_return_on_an_uninvoiced_order_creates_no_credit_note(self):
        """Orders paid outside Odoo (marketplaces) are never invoiced in
        Odoo, so the marketplace owns the money leg: stock back plus the
        negative line is the whole Odoo-side return, no credit note.
        """
        so, delivery = self._make_delivered_order()
        self.assertFalse(so.invoice_ids)

        status, logs = self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')
        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(ret.state, 'done')
        self.assertFalse(so.invoice_ids, "credit note raised with nothing to credit")
        # the stock and the sale order are still finished off properly
        self.assertTrue(so.order_line.filtered(
            lambda l: l.luumos_jtl_return_picking_id == ret))

    def test_validating_a_plain_receipt_creates_no_credit_note(self):
        """The hook fires on every done incoming picking, so the helper's own
        gate is what keeps purchase receipts and inbound transfers out of it.
        """
        Move = self.env['stock.move']
        receipt = self.Picking.create({
            'picking_type_id': self.return_type.id,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.wh.lot_stock_id.id,
            'partner_id': self.partner.id,
        })
        Move.create({
            'name': self.product.name,
            'product_id': self.product.id,
            'product_uom_qty': 3,
            'picking_id': receipt.id,
            'location_id': receipt.location_id.id,
            'location_dest_id': receipt.location_dest_id.id,
        })
        receipt.action_confirm()
        refunds_before = self.env['account.move'].search_count(
            [('move_type', '=', 'out_refund')])
        receipt.move_ids.write({'quantity': 3, 'picked': True})
        receipt.button_validate()
        self.assertEqual(receipt.state, 'done')
        self.assertEqual(
            self.env['account.move'].search_count([('move_type', '=', 'out_refund')]),
            refunds_before)

    def test_dedup_both_ids_any_type_any_state(self):
        so, delivery = self._make_delivered_order()
        status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        lines_before = len(so.order_line)

        # replay on the returnId stamp
        status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'skipped')
        # stamp carries the merchant number instead (manual bridge shape)
        ret.luumos_jtl_outbound_inbound_id = 'Return#T1'
        status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'skipped')
        # another incoming type (re-typed while still open), then cancelled
        ret.picking_type_id = self.other_return_type
        ret.action_cancel()
        status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(so.order_line), lines_before)
        self.assertEqual(len(so.picking_ids), 2)

    def test_done_return_already_covering_the_delivery_move_is_not_booked_again(self):
        so, delivery = self._make_delivered_order()
        status, _ = self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')
        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(ret.state, 'done')
        neg = so.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty < 0)
        self.assertEqual(neg.qty_delivered, -1)
        # stamp lost, same return announced again under a new id
        ret.luumos_jtl_outbound_inbound_id = False
        status, _ = self.Line._import_jtl_return(
            self._return_data(return_id='RET-T1-again', merchant='Return#T1b'),
            self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(so.picking_ids), 2)

    def test_two_partial_returns_of_one_line_then_over_return_is_skipped(self):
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
        delivery.luumos_jtl_outbound_inbound_id = 'AKV-TEST-2'

        status, _ = self.Line._import_jtl_return(
            self._return_data(return_id='RA', merchant='Return#A', outbound_id='AKV-TEST-2',
                              state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')
        status, _ = self.Line._import_jtl_return(
            self._return_data(return_id='RB', merchant='Return#B', outbound_id='AKV-TEST-2',
                              state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')
        negs = so.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(len(negs), 2)
        self.assertEqual(sum(negs.mapped('product_uom_qty')), -2)
        self.assertEqual(len(so.picking_ids), 3)
        # both units are back: a third return of the same delivery is covered
        status, _ = self.Line._import_jtl_return(
            self._return_data(return_id='RC', merchant='Return#C', outbound_id='AKV-TEST-2'),
            self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(so.picking_ids), 3)

    def test_marketplace_order_gets_customer_care_activity(self):
        so, delivery = self._make_delivered_order()
        self.instance.jtl_return_activity_user_id = self.cc_user
        with patch.object(type(self.env['sale.order']), '_luumos_jtl_is_marketplace_order',
                          lambda order: order == so):
            status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        activity = so.activity_ids
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity.user_id, self.cc_user)
        self.assertTrue(activity.summary.startswith('Return received'))
        self.assertIn('Return#T1', activity.note)
        self.assertIn('80.00', activity.note)

    def test_order_paid_in_odoo_gets_no_customer_care_activity(self):
        so, delivery = self._make_delivered_order()
        status, _ = self.Line._import_jtl_return(self._return_data(), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(so.activity_ids)

    def test_note_refs_recognise_odoo_native_order_numbers(self):
        """Without an outbound link the order is found from the notes, by
        the names the sale order sequence hands out."""
        so, delivery = self._make_delivered_order()
        refs = self.Line._extract_note_refs({
            'internalNote': 'Parcel without return number, order %s' % so.name,
            'externalNote': '', 'contact': '',
        })
        self.assertIn(so.name, refs)
        matched_so, matched_out = self.Line._resolve_sale_order_from_note(
            {'internalNote': so.name, 'externalNote': '', 'contact': ''})
        self.assertEqual(matched_so, so)
        self.assertEqual(matched_out, delivery)

    def test_arrived_return_without_outbound_link_is_booked_from_the_note(self):
        """No outbound id on the JTL return: the order named in the note gets
        the credit lines, and the return is booked from the customer into
        the operation's stock when no return location is configured."""
        so, delivery = self._make_delivered_order()
        self.instance.write({'jtl_return_arrived_location_id': False,
                             'jtl_stock_location_id': False})
        status, logs = self.Line._import_jtl_return(self._return_data(
            outbound_id=None, state='Arrived',
            internalNote='No slip, order %s' % so.name), self.instance)
        self.assertEqual(status, 'imported', logs)
        picking = self.env['stock.picking'].search(
            [('luumos_jtl_outbound_inbound_id', '=', 'RET-T1')])
        self.assertEqual(picking.state, 'done')
        self.assertEqual(picking.sale_id, so)
        self.assertEqual(picking.location_id, self.env.ref('stock.stock_location_customers'))
        self.assertEqual(picking.move_ids.location_id, picking.location_id)
        self.assertEqual(picking.location_dest_id,
                         self.instance.jtl_return_operation_types_ids[:1].default_location_dest_id)

    def test_note_refs_always_recognise_jtl_outbound_ids(self):
        refs = self.Line._extract_note_refs({
            'internalNote': 'Slip AKV000EXAMPLE00 in the box',
            'externalNote': '', 'contact': '',
        })
        self.assertIn('AKV000EXAMPLE00', refs)

    # ------------------------------------------------------------------
    def test_sync_pages_down_to_the_watermark_and_advances_it(self):
        self.instance.jtl_return_import_watermark = datetime(2026, 9, 15, 0, 0, 0)
        calls = []
        pages = self._paged_returns()
        # '$top=50' also matches the skip page's URL — order the dict so the
        # skip page wins when '$skip=50' is present
        ordered = {'$skip=50': pages['$skip=50'], '$top=50': pages['$top=50']}
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(ordered, calls)):
            summary = self.Line.sync_return_from_jtl()
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary['pages'], 2)
        self.assertEqual(summary['fetched'], 3)          # R3, R2, R1 — R0 is below the watermark
        self.assertEqual(summary['failed'], 3)           # no outbound, no note → logged, nothing created
        self.assertEqual(self.instance.jtl_return_import_watermark, datetime(2026, 9, 22, 10, 0, 0))
        self.assertTrue(self.instance.jtl_last_returns_sync)

    def test_sync_first_run_seeds_watermark_from_newest_page_only(self):
        self.instance.jtl_return_import_watermark = False
        calls = []
        pages = self._paged_returns()
        ordered = {'$skip=50': pages['$skip=50'], '$top=50': pages['$top=50']}
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(ordered, calls)):
            summary = self.Line.sync_return_from_jtl()
        self.assertEqual(len(calls), 1)
        self.assertEqual(summary['fetched'], 2)
        self.assertEqual(self.instance.jtl_return_import_watermark, datetime(2026, 9, 22, 10, 0, 0))

    def test_sync_since_backfills_below_the_watermark_without_lowering_it(self):
        self.instance.jtl_return_import_watermark = datetime(2026, 9, 21, 12, 0, 0)
        calls = []
        pages = self._paged_returns()
        ordered = {'$skip=50': pages['$skip=50'], '$top=50': pages['$top=50']}
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(ordered, calls)):
            summary = self.Line.sync_return_from_jtl(since=datetime(2026, 9, 1))
        self.assertEqual(summary['fetched'], 4)
        self.assertEqual(summary['pages'], 2)
        self.assertEqual(self.instance.jtl_return_import_watermark, datetime(2026, 9, 22, 10, 0, 0))

    def test_sync_api_error_mid_walk_does_not_advance_the_watermark(self):
        start = datetime(2026, 9, 15, 0, 0, 0)
        self.instance.jtl_return_import_watermark = start
        calls = []
        pages = self._paged_returns()
        ordered = {'$skip=50': pages['$skip=50'], '$top=50': pages['$top=50']}
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(ordered, calls, fail_on='$skip=50')):
            summary = self.Line.sync_return_from_jtl()
        self.assertEqual(summary['fetched'], 2)
        self.assertEqual(self.instance.jtl_return_import_watermark, start)
        self.assertTrue(self.env['luumos.jtl.log.lines'].search(
            [('message', 'ilike', 'JTL to Odoo Return Sync Failed: 500')]))

    def test_backfill_button_posts_summary_with_a_csv_per_return(self):
        """The five counters alone said "1 failed" over a 26-return run and
        left the which-one to luumos.jtl.log.lines archaeology. The button now
        attaches a row per fetched return and hands the CSV back for
        download, like the stock reconcile dry-run.
        """
        self.instance.jtl_return_backfill_from = datetime(2026, 9, 1)
        calls = []
        pages = self._paged_returns()
        ordered = {'$skip=50': pages['$skip=50'], '$top=50': pages['$top=50']}
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(ordered, calls)):
            action = self.instance.action_backfill_jtl_returns()
        message = self.instance.message_ids.filtered(
            lambda m: '4 return(s) fetched' in (m.body or ''))
        self.assertEqual(len(message), 1)

        attachment = message.attachment_ids
        self.assertEqual(len(attachment), 1)
        self.assertEqual(attachment.mimetype, 'text/csv')
        self.assertTrue(attachment.name.startswith('jtl_return_import_'))
        self.assertIn(attachment.name, message.body)
        self.assertEqual(attachment.res_model, 'luumos.jtl.connector')
        self.assertEqual(attachment.res_id, self.instance.id)
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertIn(f'/web/content/{attachment.id}', action['url'])

        rows = list(csv.DictReader(io.StringIO(
            base64.b64decode(attachment.datas).decode('utf-8'))))
        self.assertEqual([r['returnId'] for r in rows], ['R3', 'R2', 'R1', 'R0'])
        self.assertEqual([r['merchantReturnNumber'] for r in rows[:1]], ['Return#R3'])
        # none of them matches an outbound, so every row says why
        self.assertEqual({r['status'] for r in rows}, {'failed'})
        self.assertTrue(all(r['jfskus'] == 'JF-SHOE' for r in rows))
        self.assertTrue(all(r['log_messages'] for r in rows))
        self.assertTrue(all(r['createdAt'] for r in rows))


class JtlCrossOrderCase(JtlReturnImportCase):
    """A parcel returned with the wrong delivery slip.

    A customer with two orders returns order A's item using order B's
    delivery slip. The fulfiller scans the slip, so JTL names B's outbound
    while the shoe inside came from A. Without cross-order matching no move
    is found on B's delivery and the whole arrival would be dropped.

    The wrong slip is still one of the customer's OWN orders, so the outbound
    names the wrong order but the right customer. Every assertion below keys
    on that: ``commercial_partner_id``, never the payload.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        # Each sales-channel order may spawn its own res.partner; the pair shares one
        # commercial parent, which is the cascade's join key.
        cls.household = env['res.partner'].create({
            'name': 'Example Household', 'is_company': True,
        })
        cls.partner_a = env['res.partner'].create({
            'name': 'Alex Example (order A)', 'parent_id': cls.household.id,
            'email': 'cross.order@example.com',
        })
        cls.partner_b = env['res.partner'].create({
            'name': 'Alex Example (order B)', 'parent_id': cls.household.id,
            'email': 'cross.order@example.com',
        })
        receivable = cls.partner.property_account_receivable_id
        if receivable:
            (cls.partner_a | cls.partner_b | cls.household) \
                .property_account_receivable_id = receivable
        # Two sizes of the same shoe: different jfsku, which is what makes the
        # real cases unambiguous.
        cls.product_365 = env['product.product'].create({
            'name': 'Fuego Pink 36.5', 'type': 'consu', 'is_storable': True,
            'invoice_policy': 'order', 'list_price': 135.0,
            'luumos_jtl_external_id': 'JF-FUEGO-365',
        })
        cls.product_405 = env['product.product'].create({
            'name': 'Fuego Pink 40.5', 'type': 'consu', 'is_storable': True,
            'invoice_policy': 'order', 'list_price': 135.0,
            'luumos_jtl_external_id': 'JF-FUEGO-405',
        })
        income = cls.product.categ_id.property_account_income_categ_id
        if income:
            (cls.product_365 | cls.product_405).categ_id \
                .property_account_income_categ_id = income
        for product in (cls.product_365, cls.product_405):
            env['stock.quant']._update_available_quantity(
                product, cls.wh.lot_stock_id, 10)

    # ------------------------------------------------------------------
    def _deliver(self, partner, product, jtl_outbound_id):
        """One confirmed, delivered order of a single product."""
        so = self.env['sale.order'].create({
            'partner_id': partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {
                'product_id': product.id, 'product_uom_qty': 1,
                'price_unit': 135.0,
            })],
        })
        so.action_confirm()
        delivery = so.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()
        self.assertEqual(delivery.state, 'done')
        delivery.luumos_jtl_outbound_inbound_id = jtl_outbound_id
        return so, delivery

    @staticmethod
    def _cross_return(jfsku, outbound_id, state='Announced',
                      return_id='RET-CROSS', merchant='Return#CROSS'):
        return {
            'returnId': return_id,
            'merchantReturnNumber': merchant,
            'state': state,
            'items': [{'jfsku': jfsku, 'quantity': 1, 'reason': 'TooSmall',
                       'outboundId': outbound_id}],
            'internalNote': '', 'externalNote': '', 'contact': '',
        }

    # ------------------------------------------------------------------

class TestJtlCrossOrderReturn(JtlCrossOrderCase):

    def test_wrong_slip_books_on_the_order_that_actually_shipped_it(self):
        """Case 1: nothing was announced anywhere.

        The 36.5 came back carrying order B's slip. The return belongs on
        order A, which is the only order that ever shipped that jfsku.
        """
        so_a, delivery_a = self._deliver(
            self.partner_a, self.product_365, 'AKV-OUT-A')
        so_b, delivery_b = self._deliver(
            self.partner_b, self.product_405, 'AKV-OUT-B')

        status, logs = self.Line._import_jtl_return(
            self._cross_return('JF-FUEGO-365', 'AKV-OUT-B'), self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs, logs.mapped('message'))

        ret = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'RET-CROSS')])
        self.assertEqual(len(ret), 1)
        # Booked against A — the order that shipped the shoe, not the order
        # whose slip was in the box.
        self.assertEqual(ret.origin, 'Return of %s' % delivery_a.name)
        self.assertEqual(ret.sale_id, so_a)
        self.assertEqual(ret.move_ids.product_id, self.product_365)

        neg = so_a.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(len(neg), 1)
        self.assertEqual(neg.product_id, self.product_365)
        self.assertEqual(neg.product_uom_qty, -1)
        self.assertEqual(neg.price_unit, 135.0)
        self.assertEqual(neg.luumos_jtl_return_picking_id, ret)
        # Order B is untouched: its slip was the only thing involved.
        self.assertFalse(so_b.order_line.filtered(lambda l: l.product_uom_qty < 0))
        self.assertEqual(len(so_b.picking_ids), 1)

    def test_wrong_slip_completes_the_already_announced_return(self):
        """Case 2: the return WAS announced on order A.

        The goods belong on that announcement — its negative sale line
        already exists — so it is completed, not duplicated.
        """
        so_a, delivery_a = self._deliver(
            self.partner_a, self.product_365, 'AKV-OUT-A')
        so_b, _delivery_b = self._deliver(
            self.partner_b, self.product_405, 'AKV-OUT-B')
        self._invoice_order(so_a)

        # The announcement: return-app RMA → negative sale line → return
        # picking, waiting for goods that never arrive against this order.
        announced_lines = so_a._jtl_create_return_order_lines(
            [(self.product_365, 1)])
        announced = (so_a.picking_ids - delivery_a)
        self.assertEqual(len(announced), 1)
        self.assertEqual(announced.picking_type_code, 'incoming')
        self.assertNotIn(announced.state, ('done', 'cancel'))
        announced.luumos_jtl_outbound_inbound_id = 'AKV-ANNOUNCED-A'
        announced_lines.write({'luumos_jtl_return_picking_id': announced.id})
        picking_count_before = self.Picking.search_count([])

        status, logs = self.Line._import_jtl_return(
            self._cross_return('JF-FUEGO-365', 'AKV-OUT-B', state='Arrived'),
            self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs, logs.mapped('message'))

        # Nothing new was created — the announcement absorbed the arrival.
        self.assertEqual(self.Picking.search_count([]), picking_count_before)
        self.assertFalse(self.Picking.search(
            [('luumos_jtl_outbound_inbound_id', '=', 'RET-CROSS')]))
        announced.invalidate_recordset()
        self.assertEqual(announced.state, 'done')
        self.assertEqual(announced.luumos_jtl_shipping_status, 'Arrived')
        # The announcement keeps its own marker; the arrival's ids go beside it.
        self.assertEqual(announced.luumos_jtl_outbound_inbound_id, 'AKV-ANNOUNCED-A')
        self.assertIn(',RET-CROSS,', announced.luumos_jtl_absorbed_return_ids)
        self.assertIn(',Return#CROSS,', announced.luumos_jtl_absorbed_return_ids)
        # Validating is what makes the return creditable.
        neg = so_a.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(neg.qty_delivered, -1)
        self.assertFalse(so_b.order_line.filtered(lambda l: l.product_uom_qty < 0))

    def test_absorbed_arrival_is_not_imported_twice(self):
        """The absorbed markers are the dedup for the next sync tick."""
        so_a, delivery_a = self._deliver(
            self.partner_a, self.product_365, 'AKV-OUT-A')
        self._deliver(self.partner_b, self.product_405, 'AKV-OUT-B')
        self._invoice_order(so_a)
        so_a._jtl_create_return_order_lines([(self.product_365, 1)])
        (so_a.picking_ids - delivery_a).luumos_jtl_outbound_inbound_id = 'AKV-ANNOUNCED-A'

        payload = self._cross_return('JF-FUEGO-365', 'AKV-OUT-B', state='Arrived')
        self.Line._import_jtl_return(payload, self.instance)
        picking_count = self.Picking.search_count([])

        status, logs = self.Line._import_jtl_return(payload, self.instance)
        self.assertEqual(status, 'skipped')
        self.assertFalse(logs, logs.mapped('message'))
        self.assertEqual(self.Picking.search_count([]), picking_count)

    def test_two_candidate_orders_are_reported_not_guessed(self):
        """Same jfsku on two other orders of one customer: JTL carries no
        per-unit identifier, so there is nothing to choose with. Report."""
        self._deliver(self.partner_a, self.product_365, 'AKV-OUT-A1')
        second = self.env['res.partner'].create({
            'name': 'Alex Example (order A2)', 'parent_id': self.household.id,
        })
        receivable = self.partner.property_account_receivable_id
        if receivable:
            second.property_account_receivable_id = receivable
        self._deliver(second, self.product_365, 'AKV-OUT-A2')
        self._deliver(self.partner_b, self.product_405, 'AKV-OUT-B')

        status, logs = self.Line._import_jtl_return(
            self._cross_return('JF-FUEGO-365', 'AKV-OUT-B'), self.instance)
        self.assertEqual(status, 'failed')
        self.assertTrue(logs)
        self.assertIn('refusing to guess', logs[0].message)
        self.assertFalse(self.Picking.search(
            [('luumos_jtl_outbound_inbound_id', '=', 'RET-CROSS')]))

    def test_outbound_id_is_read_per_item(self):
        """The JTL schema puts outboundId on ReturnItem. Two items naming two
        outbounds must both be placed; the old code took the first and applied
        it to every item."""
        so_a, delivery_a = self._deliver(
            self.partner_a, self.product_365, 'AKV-OUT-A')
        so_b, delivery_b = self._deliver(
            self.partner_b, self.product_405, 'AKV-OUT-B')

        payload = {
            'returnId': 'RET-CROSS-MULTI',
            'merchantReturnNumber': 'Return#CROSSM',
            'state': 'Announced',
            'items': [
                {'jfsku': 'JF-FUEGO-405', 'quantity': 1, 'reason': 'TooSmall',
                 'outboundId': 'AKV-OUT-B'},
                {'jfsku': 'JF-FUEGO-365', 'quantity': 1, 'reason': 'TooSmall',
                 'outboundId': 'AKV-OUT-A'},
            ],
            'internalNote': '', 'externalNote': '', 'contact': '',
        }
        status, logs = self.Line._import_jtl_return(payload, self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs, logs.mapped('message'))

        # One return picking per resolved delivery, each on its own order.
        self.assertEqual(
            (so_a.picking_ids - delivery_a).move_ids.product_id,
            self.product_365)
        self.assertEqual(
            (so_b.picking_ids - delivery_b).move_ids.product_id,
            self.product_405)
        for so, product in ((so_a, self.product_365), (so_b, self.product_405)):
            neg = so.order_line.filtered(lambda l: l.product_uom_qty < 0)
            self.assertEqual(len(neg), 1)
            self.assertEqual(neg.product_id, product)

    def test_unrelated_customer_is_never_matched(self):
        """The cascade only ever looks inside one commercial entity."""
        stranger = self.env['res.partner'].create({'name': 'Someone Else'})
        receivable = self.partner.property_account_receivable_id
        if receivable:
            stranger.property_account_receivable_id = receivable
        self._deliver(stranger, self.product_365, 'AKV-OUT-STRANGER')
        self._deliver(self.partner_b, self.product_405, 'AKV-OUT-B')

        status, logs = self.Line._import_jtl_return(
            self._cross_return('JF-FUEGO-365', 'AKV-OUT-B'), self.instance)
        self.assertEqual(status, 'failed')
        self.assertTrue(logs)
        self.assertIn('was not delivered', logs[0].message)
        self.assertFalse(self.Picking.search(
            [('luumos_jtl_outbound_inbound_id', '=', 'RET-CROSS')]))


class TestJtlReturnTopUp(JtlCrossOrderCase):
    """The fulfiller scans the shoes of one parcel into the same JTL return
    one at a time. A sync between two scans must not import the first shoe
    only and then skip the return because its id is already stamped."""

    @staticmethod
    def _jtl_stamp(moment):
        return moment.strftime('%Y-%m-%dT%H:%M:%S+00:00')

    def _deliver_pair(self):
        so = self.env['sale.order'].create({
            'partner_id': self.partner_a.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {
                'product_id': product.id, 'product_uom_qty': 1,
                'price_unit': 150.0,
            }) for product in (self.product_365, self.product_405)],
        })
        so.action_confirm()
        delivery = so.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()
        self.assertEqual(delivery.state, 'done')
        delivery.luumos_jtl_outbound_inbound_id = 'AKV-OUT-PAIR'
        return so, delivery

    def _parcel(self, delivery, jfskus, updated):
        moves = {m.product_id.luumos_jtl_external_id: m for m in delivery.move_ids}
        return {
            'returnId': 'KQ2L-TOPUP',
            'merchantReturnNumber': 'Return#TOPUP',
            'state': 'Arrived',
            'items': [{
                'jfsku': jfsku, 'quantity': 1,
                'reason': 'TooSmall',
                'outboundId': 'AKV-OUT-PAIR',
                'outboundItemId': str(moves[jfsku].id),
            } for jfsku in jfskus],
            'modificationInfo': {
                'createdAt': self._jtl_stamp(updated - timedelta(hours=1)),
                'updatedAt': self._jtl_stamp(updated),
            },
            'internalNote': '', 'externalNote': '', 'contact': '',
        }

    def test_item_scanned_after_the_import_is_booked_on_its_own_return(self):
        so, delivery = self._deliver_pair()
        now = fields.Datetime.now()
        status, _ = self.Line._import_jtl_return(
            self._parcel(delivery, ['JF-FUEGO-365'], now - timedelta(hours=1)),
            self.instance)
        self.assertEqual(status, 'imported')
        first = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'KQ2L-TOPUP')])
        self.assertEqual(first.move_ids.product_id, self.product_365)

        both = self._parcel(delivery, ['JF-FUEGO-365', 'JF-FUEGO-405'],
                            now + timedelta(minutes=1))
        status, logs = self.Line._import_jtl_return(both, self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(logs, logs.mapped('message'))
        pickings = self.Picking.search([('luumos_jtl_outbound_inbound_id', '=', 'KQ2L-TOPUP')])
        self.assertEqual(len(pickings), 2)
        second = pickings - first
        self.assertEqual(second.move_ids.product_id, self.product_405)
        self.assertEqual(second.state, 'done')
        self.assertEqual(second.move_ids.origin_returned_move_id,
                         delivery.move_ids.filtered(
                             lambda m: m.product_id == self.product_405))
        neg = so.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(neg.product_id, self.product_365 | self.product_405)
        self.assertEqual(sum(neg.mapped('product_uom_qty')), -2)

        # Both shoes are on a return now: the next tick books nothing.
        status, _ = self.Line._import_jtl_return(both, self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(so.picking_ids), 3)

    def test_no_top_up_without_a_jtl_change_after_the_booking(self):
        """A picking customer care trimmed by hand stays trimmed while JTL
        has not changed since it was booked."""
        so, delivery = self._deliver_pair()
        now = fields.Datetime.now()
        self.Line._import_jtl_return(
            self._parcel(delivery, ['JF-FUEGO-365'], now - timedelta(hours=1)),
            self.instance)
        status, _ = self.Line._import_jtl_return(
            self._parcel(delivery, ['JF-FUEGO-365', 'JF-FUEGO-405'],
                         now - timedelta(minutes=30)),
            self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(so.picking_ids), 2)

    def test_top_up_never_doubles_a_return_booked_by_hand(self):
        """The missing shoe was already returned through the delivery's
        Return button and not validated yet: nothing is booked, the gap is
        reported once."""
        so, delivery = self._deliver_pair()
        now = fields.Datetime.now()
        self.Line._import_jtl_return(
            self._parcel(delivery, ['JF-FUEGO-365'], now - timedelta(hours=1)),
            self.instance)
        move_405 = delivery.move_ids.filtered(
            lambda m: m.product_id == self.product_405)
        wizard = self.env['stock.return.picking'].create({
            'picking_id': delivery.id,
            'product_return_moves': [(0, 0, {
                'product_id': self.product_405.id, 'quantity': 1,
                'move_id': move_405.id, 'to_refund': True,
            })],
        })
        wizard._create_return()
        pickings_before = len(so.picking_ids)

        both = self._parcel(delivery, ['JF-FUEGO-365', 'JF-FUEGO-405'],
                            now + timedelta(minutes=1))
        status, logs = self.Line._import_jtl_return(both, self.instance)
        self.assertEqual(status, 'skipped')
        self.assertEqual(len(logs), 1)
        self.assertIn('check by hand', logs.message)
        self.assertEqual(len(so.picking_ids), pickings_before)
        status, logs = self.Line._import_jtl_return(both, self.instance)
        self.assertFalse(logs)

    def test_sync_holds_a_return_the_fulfiller_is_still_scanning(self):
        now = fields.Datetime.now().replace(microsecond=0)
        start = now - timedelta(days=1)
        self.instance.jtl_return_import_watermark = start

        def ret(rid, created, updated):
            return {
                'returnId': rid, 'merchantReturnNumber': 'Return#' + rid,
                'state': 'Arrived',
                'modificationInfo': {'createdAt': self._jtl_stamp(created),
                                     'updatedAt': self._jtl_stamp(updated)},
                'items': [{'jfsku': 'JF-SHOE', 'quantity': 1}],
                'internalNote': '', 'externalNote': '', 'contact': '',
            }
        settled = now - timedelta(minutes=30)
        scanning = now - timedelta(hours=1)
        pages = {'$top=50': {'items': [
            ret('R-SETTLED', settled, settled),
            # created before R-SETTLED, but the fulfiller added an item a minute ago
            ret('R-SCANNING', scanning, now - timedelta(minutes=1)),
        ]}}
        calls = []
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(pages, calls)):
            summary = self.Line.sync_return_from_jtl()
        self.assertEqual(summary['held'], 1)
        self.assertEqual(summary['fetched'], 1)
        self.assertEqual([r['returnId'] for r in summary['rows']], ['R-SETTLED'])
        # Watermark stops at the held return so the next tick sees it again.
        self.assertEqual(self.instance.jtl_return_import_watermark, scanning)

        self.env['ir.config_parameter'].sudo().set_param(
            'jtl_ffn_connector_by_luumos.return_settle_minutes', '0')
        self.instance.jtl_return_import_watermark = start
        with patch.object(type(self.instance), '_make_jtl_api_call',
                          self._fake_api(pages, calls)):
            summary = self.Line.sync_return_from_jtl()
        self.assertEqual(summary['held'], 0)
        self.assertEqual(summary['fetched'], 2)
