# -*- coding: utf-8 -*-
from markupsafe import Markup

from odoo import _, api, models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    # ------------------------------------------------------------------
    # JTL connector extension points
    # ------------------------------------------------------------------

    def _luumos_jtl_outbound_held(self):
        """Hold a delivery while its Shopify order may still be edited."""
        self.ensure_one()
        return bool(super()._luumos_jtl_outbound_held()
                    or self._luumos_shopify_order_edit_held())

    @api.model
    def _luumos_jtl_outbound_exclusion_domain(self):
        """A delivery Shopify already fulfilled is never sent to JTL."""
        return super()._luumos_jtl_outbound_exclusion_domain() + [
            ('luumos_shopify_fulfillment_id', '=', False)]

    # ------------------------------------------------------------------
    # Shopify connector extension points (external warehouse)
    # ------------------------------------------------------------------

    def _luumos_shopify_3pl_applies(self):
        self.ensure_one()
        return self._jtl_outbound_cancel_applies() or super()._luumos_shopify_3pl_applies()

    def _luumos_shopify_3pl_cancel_blockers(self):
        blockers = dict(super()._luumos_shopify_3pl_cancel_blockers())
        blockers.update(self._jtl_outbound_cancel_blockers())
        return blockers

    def _luumos_shopify_3pl_try_cancel(self, reason=None):
        self.ensure_one()
        if not self._jtl_outbound_cancel_applies():
            return super()._luumos_shopify_3pl_try_cancel(reason=reason)
        result = self._jtl_try_cancel_outbound(reason=reason)
        # Nothing at JTL to cancel: in the connector's terms, skipped.
        return 'skipped' if result == 'not_synced' else result

    def _luumos_shopify_3pl_resend(self):
        super()._luumos_shopify_3pl_resend()
        return self._jtl_resend_outbound()

    def _luumos_shopify_3pl_skip_cancel_context(self):
        """While the Shopify connector drives the cancel at JTL, the JTL
        connector's own cancel on picking cancel and on line changes stays
        off, so JTL is asked once."""
        context = dict(super()._luumos_shopify_3pl_skip_cancel_context())
        context['jtl_skip_outbound_cancel'] = True
        return context

    def _luumos_shopify_3pl_blocked_message(self, blocked):
        jtl = {p: r for p, r in blocked.items() if p._jtl_outbound_cancel_applies()}
        rest = {p: r for p, r in blocked.items() if p not in jtl}
        lines = [self._jtl_blocked_message(jtl)] if jtl else []
        if rest:
            lines.append(super()._luumos_shopify_3pl_blocked_message(rest))
        return '\n'.join(lines)

    def _luumos_shopify_tag_replacement_delivery(self, reason):
        """Put the reason of a free replacement in the delivery's note, which
        reaches the fulfiller as the outbound's note."""
        result = super()._luumos_shopify_tag_replacement_delivery(reason)
        label = getattr(reason, 'display_name', None) or (reason if isinstance(reason, str) else '')
        if label:
            for picking in self:
                text = _('Replacement: %(reason)s', reason=label)
                if text not in (picking.note or ''):
                    picking.note = (picking.note or Markup('')) + Markup('<p>%s</p>') % text
        return result

    # ------------------------------------------------------------------
    # Returns: orders paid outside Odoo never reach Shopify
    # ------------------------------------------------------------------

    def _luumos_shopify_maybe_enqueue_return(self, trigger_source='hook'):
        """An order billed by a marketplace is refunded there, not by
        Shopify; its return is not created in Shopify either."""
        own = self.filtered(lambda p: not (p.sale_id and p.sale_id._luumos_jtl_is_marketplace_order()))
        return super(StockPicking, own)._luumos_shopify_maybe_enqueue_return(
            trigger_source=trigger_source)
