# -*- coding: utf-8 -*-
"""A return on an order paid outside Odoo is refunded on that journal.

Orders billed by a marketplace carry a posted invoice paid on the
marketplace's journal. The credit note is paid on the same journal (or the
connector's fallback journal), with a note for customer care, who refund
the customer on the marketplace itself.
"""
from unittest.mock import patch

from .test_return_import import JtlReturnImportCase


class TestMarketplaceReturnRefund(JtlReturnImportCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        company = env.company
        Account = env['account.account']
        outstanding = Account.create({
            'name': 'Test Marketplace Clearing', 'code': 'TA1151',
            'account_type': 'asset_current', 'reconcile': True,
            'company_ids': [(6, 0, [company.id])],
        })
        cash = Account.create({
            'name': 'Test Marketplace Cash', 'code': 'TA1021',
            'account_type': 'asset_cash',
            'company_ids': [(6, 0, [company.id])],
        })
        cls.marketplace_journal = env['account.journal'].create({
            'name': 'Test Marketplace', 'type': 'cash', 'code': 'TMKT',
            'company_id': company.id, 'default_account_id': cash.id,
        })
        # Odoo 18 books a payment's journal entry only when its payment
        # method carries an outstanding account.
        (cls.marketplace_journal.inbound_payment_method_line_ids
         | cls.marketplace_journal.outbound_payment_method_line_ids
         ).payment_account_id = outstanding

    def setUp(self):
        super().setUp()
        self.marketplace_orders = self.env['sale.order']
        patcher = patch.object(
            type(self.env['sale.order']), '_luumos_jtl_is_marketplace_order',
            lambda order: order in self.marketplace_orders)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------
    def _make_marketplace_order(self, pay_on=None):
        """Delivered, invoiced order the sales channel marks as paid outside
        Odoo; paid on ``pay_on`` when given."""
        so, delivery = self._make_delivered_order()
        self.marketplace_orders |= so
        invoice = self._invoice_order(so)
        if pay_on is not None:
            self._pay_invoice(invoice, pay_on)
        return so, delivery, invoice

    def _pay_invoice(self, invoice, journal):
        payment = self.env['account.payment'].create({
            'payment_type': 'inbound', 'partner_type': 'customer',
            'partner_id': invoice.commercial_partner_id.id,
            'amount': invoice.amount_residual,
            'currency_id': invoice.currency_id.id,
            'journal_id': journal.id, 'memo': invoice.name,
        })
        payment.action_post()
        self.assertTrue(payment.move_id, 'fixture: payment without a journal entry')
        (payment.move_id.line_ids + invoice.line_ids).filtered(
            lambda l: l.account_id.account_type == 'asset_receivable'
            and not l.reconciled).reconcile()
        self.assertIn(invoice.payment_state, ('paid', 'in_payment'))
        return payment

    def _import_arrived(self):
        status, _logs = self.Line._import_jtl_return(
            self._return_data(state='Arrived'), self.instance)
        self.assertEqual(status, 'imported')

    @staticmethod
    def _credit_note(so):
        return so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')

    def _notes(self, so, text):
        return so.message_ids.filtered(lambda m: text in (m.body or ''))

    # ------------------------------------------------------------------
    def test_marketplace_return_pays_the_credit_note_on_the_invoice_journal(self):
        so, _delivery, _invoice = self._make_marketplace_order(
            pay_on=self.marketplace_journal)
        self._import_arrived()

        credit_note = self._credit_note(so)
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')

        refund = credit_note.matched_payment_ids
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.payment_type, 'outbound')
        self.assertEqual(refund.partner_type, 'customer')
        self.assertEqual(refund.journal_id, self.marketplace_journal)
        self.assertEqual(refund.partner_id, credit_note.commercial_partner_id)
        self.assertEqual(refund.amount, credit_note.amount_total)
        self.assertEqual(refund.currency_id, credit_note.currency_id)
        self.assertEqual(refund.memo, credit_note.name)
        self.assertIn(refund.state, ('paid', 'reconciled'))
        self.assertIn(refund, credit_note._get_reconciled_payments())
        self.assertEqual(credit_note.amount_residual, 0.0)
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))

        note = self._notes(so, 'Marketplace return: refund payment')
        self.assertEqual(len(note), 1)
        self.assertIn(refund.display_name, note.body)
        self.assertIn(self.marketplace_journal.display_name, note.body)
        self.assertIn('refund the customer on the marketplace', note.body)
        # the importer's To-Do for customer care is untouched
        self.assertTrue(so.activity_ids.filtered(
            lambda a: a.summary.startswith('Return received')))

    def test_marketplace_return_falls_back_to_the_connector_journal(self):
        so, _delivery, invoice = self._make_marketplace_order()
        self.assertEqual(invoice.payment_state, 'not_paid')
        self.assertEqual(
            self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1),
            self.instance, 'fixture: the connector the gate resolves')
        self.instance.jtl_external_refund_journal_id = self.marketplace_journal
        self._import_arrived()

        credit_note = self._credit_note(so)
        refund = credit_note.matched_payment_ids
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.journal_id, self.marketplace_journal)
        self.assertEqual(credit_note.amount_residual, 0.0)
        self.assertEqual(len(self._notes(so, 'Marketplace return: refund payment')), 1)

    def test_marketplace_return_without_a_journal_leaves_the_credit_note_open(self):
        so, _delivery, _invoice = self._make_marketplace_order()
        self.instance.jtl_external_refund_journal_id = False
        self._import_arrived()

        credit_note = self._credit_note(so)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertEqual(credit_note.amount_residual, credit_note.amount_total)
        self.assertFalse(credit_note.matched_payment_ids)
        self.assertFalse(self.env['account.payment'].search(
            [('memo', '=', credit_note.name)]))
        note = self._notes(so, 'no marketplace journal could be resolved')
        self.assertEqual(len(note), 1)
        self.assertIn(credit_note.name, note.body)
        self.assertFalse(self._notes(so, 'Marketplace return: refund payment'))

    def test_order_paid_in_odoo_is_not_refunded_on_the_fallback_journal(self):
        so, _delivery = self._make_delivered_order()
        self._invoice_order(so)
        # a configured fallback must not pull an ordinary order onto the
        # marketplace path
        self.instance.jtl_external_refund_journal_id = self.marketplace_journal
        self._import_arrived()

        credit_note = self._credit_note(so)
        self.assertEqual(credit_note.state, 'posted')
        self.assertFalse(credit_note.matched_payment_ids)
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertFalse(self._notes(so, 'Marketplace return'))
