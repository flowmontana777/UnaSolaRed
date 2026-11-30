"""Pure callback routing helpers for the private UnaRed admin panel."""

PREFIX_ROUTES = (
    (("admin_customers:", "admin_customers_filter:"), "admin_customers"),
    (("admin_delivery_reviews:",), "admin_delivery_reviews"),
    (("admin_paid_undelivered:",), "admin_paid_undelivered"),
    (("admin_notification_history:",), "admin_notification_history"),
    (("admin_invoice_reconciliation:",), "admin_invoice_reconciliation"),
)


def resolve_admin_route(callback_data):
    """Resolve paginated/filter callback payloads to their registered screen."""
    if not isinstance(callback_data, str) or not callback_data:
        return None
    for prefixes, route_name in PREFIX_ROUTES:
        if callback_data.startswith(prefixes):
            return route_name
    return callback_data
