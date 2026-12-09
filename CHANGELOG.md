# Changelog

## 20.0.1.0.0 (unreleased)

First public version of the JTL Fulfillment Network Connector by Luumos for
Odoo 20. Same features as 18.0.1.0.0.

## 19.0.1.0.0 (unreleased)

First public version of the JTL Fulfillment Network Connector by Luumos for
Odoo 19. Same features as 18.0.1.0.0.

## 18.0.1.0.0 (unreleased)

First public version of the JTL Fulfillment Network Connector by Luumos.

- OAuth sign-in with a one-time state, locked token refresh, configurable API
  host.
- Products created and updated in JTL with identifiers, dimensions, customs
  data and the main picture.
- Deliveries sent as JTL outbounds with mapped shipping methods, prices,
  discounts and an optional invoice PDF; tracking and validation from JTL's
  shipping notifications; hold, cancel and resend from Odoo.
- Purchase receipts sent as JTL inbounds, one per receipt or one per supplier
  per night, with a vendor overage review and a purchase order cutoff
  warning in the fulfiller's time zone.
- Stock and stock changes imported from JTL, reserved quantities protected,
  reconcile report in the company currency.
- Customer returns booked on the right order with negative lines, reason,
  return label and credit note; wrong delivery slips, late scans and
  return-to-sender parcels handled.
- Orders paid outside Odoo refunded on their own journal, with a To-Do for
  the assigned user.
- Queues with retries, API call log, alerts; all scheduled jobs ship
  inactive.
- Extension points (`_luumos_jtl_*`) for sales channels; see EXTENDING.md.
- Translations: German, French and Italian, plus Swiss German (`ss`
  instead of `ß`).
- Odoo's own product, stock and purchase menus keep their defaults; the
  connector changes none of them.
- Shopify bridge `jtl_ffn_shopify_by_luumos` (installs with Shopify
  Connector by Luumos): edit-window hold, cancel and resend at JTL driven by
  Shopify, discount lines credited with the item, JTL returns created in
  Shopify with mapped reasons and refunded once the return exists there,
  marketplace orders kept out of Shopify.
