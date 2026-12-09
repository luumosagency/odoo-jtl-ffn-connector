# Extending the JTL FFN Connector

The core module `jtl_ffn_connector_by_luumos` works on plain Odoo: products,
deliveries, purchase receipts, stock and customer returns between Odoo and
the JTL Fulfillment Network. Everything that depends on *where* an order was
sold (a web shop, a marketplace, a point of sale) goes through extension
points.

An extension point is one of the methods listed below: it has a safe
default, and the core works unchanged when nothing overrides it. Each starts
with `_luumos_jtl_`, so a bridge never collides with methods of Odoo or of
other connectors; only the methods listed here are meant to be overridden.
Override one in your own module with `_inherit` and call `super()` when you
want to keep the default as a fallback:

```python
from odoo import models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _luumos_jtl_outbound_held(self):
        return self.my_channel_order_editable or super()._luumos_jtl_outbound_held()
```

The module `jtl_ffn_shopify_by_luumos` in this repository is a complete
example: it connects the core to
[Shopify Connector by Luumos](https://github.com/luumosagency/odoo-shopify-connector).

## Deliveries (outbounds)

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_jtl_outbound_held()` | `stock.picking` | the delivery's *Hold from JTL* box | keep a delivery from JTL while it may still change (an order the customer can edit, an exchange waiting for the returned item); checked on every path that sends a delivery |
| `_luumos_jtl_outbound_exclusion_domain()` | `stock.picking` (model method) | `[('luumos_jtl_outbound_hold', '=', False)]` | keep deliveries out of the scheduled export with a search domain; extend the default, don't replace it |
| `_luumos_jtl_ensure_carrier()` | `stock.picking` | nothing | choose a shipping method for a delivery that has none before it is sent |
| `_luumos_jtl_move_discount()` | `stock.move` | the negative amounts of the adjacent service lines, scaled to the move | compute an item's discount another way |

## Products and stock

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_jtl_product_identifiers(supplierinfo)` | `product.product` | `{}` | send `asin`, `isbn`, `upc`, `unNumber`, `fnsku` or `hazardIdentifier` |
| `_luumos_jtl_origin_country(instance)` | `product.product` | the product's country, then the JTL warehouse's, then the company's | send another country of origin |
| `_luumos_jtl_periodic_stock_domain()` | `product.product` (model method) | active, sellable products JTL knows | choose which products the periodic stock re-sync covers |

## Returns

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_jtl_adjacent_service_lines(all_lines, line)` | `sale.order` | `[]` | link per-item service lines (a discount line) to a product line; a return credits them pro rata and outbounds send them as the item's discount |
| `_luumos_jtl_return_allocation(line, qty, consumed)` | `sale.order` | `[(line, qty)]` | credit a return from another line (for example a free replacement) |
| `_luumos_jtl_return_line_vals(credit_line, qty, is_service, reason)` | `sale.order` | `{}` | add values to each negative return line |
| `_luumos_jtl_is_free_line()` | `sale.order.line` | `False` | mark lines that were given away; a return credited from one refunds nothing |
| `_luumos_jtl_is_marketplace_order()` | `sale.order` | `False` | mark orders paid outside Odoo; their returns get a To-Do and the credit note is paid on the journal the money came in on |
| `_luumos_jtl_note_ref_patterns()` | `luumos.jtl.return.data.queue.line` (model method) | sale order and delivery sequence names, JTL outbound ids | find your channel's order names in the notes of a return that came without an outbound link |
| `_luumos_jtl_return_to_sender_task_vals(sale, return_data)` | `luumos.jtl.return.data.queue.line` | `{}` | add your own fields to a return-to-sender task |

Every negative return line records the positive line it was credited from
(`luumos_jtl_return_origin_line_id`) and the reason JTL reported
(`luumos_jtl_return_reason`), so a bridge can report the return without matching
lines again.

## Credit notes and refunds

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_jtl_after_return_credit_note(credit_note)` | `stock.picking` | nothing | report the return or start the refund on a sales channel once the credit note is posted (also for 0.00 notes) |

## Guidelines

- Keep overrides fast and free of network calls inside warehouse validation
  (`after_return_credit_note`) and inside the outbound checks
  (`outbound_held`, `outbound_exclusion_domain`). Write a queue line and let a
  cron do the work.
- Never raise from these hooks for a recoverable problem: the return is
  already booked. Log it and post a note on the picking.
- Return the documented types. `None` and `False` are not interchangeable
  where a recordset or a list is expected.
