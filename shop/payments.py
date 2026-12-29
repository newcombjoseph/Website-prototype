"""Stripe test-mode Checkout calls. Stripe's own answer, never the browser, decides an order's state."""
import stripe
from django.conf import settings
from .models import Order
from .services import apply_session, link_session, release_order


class UnsafeSession(Exception):
    """Stripe returned something other than a hosted test-mode checkout."""


def configured():
    return bool(settings.STRIPE_SECRET_KEY)


def client():
    # Stay well inside Gunicorn's 30 second worker timeout, including one retry.
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY, max_network_retries=1,
                               http_client=stripe.new_default_http_client(timeout=8))


def session_params(order):
    items = [{'price_data': {'currency': order.currency, 'unit_amount': item.unit_price,
              'product_data': {'name': f'{item.product_name} / {item.size} / {item.style}'}}, 'quantity': item.quantity}
             for item in order.items.order_by('pk')]
    if order.shipping:
        items.append({'price_data': {'currency': order.currency, 'unit_amount': order.shipping,
                      'product_data': {'name': 'Demo shipping'}}, 'quantity': 1})
    return {'mode': 'payment', 'line_items': items, 'payment_method_types': ['card'],
            'shipping_address_collection': {'allowed_countries': ['US']},
            'expires_at': int(order.expires_at.timestamp()),
            'success_url': settings.PUBLIC_ORIGIN + '/checkout/complete/?session_id={CHECKOUT_SESSION_ID}',
            'cancel_url': settings.PUBLIC_ORIGIN + '/checkout/cancel/',
            'client_reference_id': str(order.pk)}


def open_session(order):
    """Create the order's session, or recover it after a lost response (same idempotency key)."""
    session = client().v1.checkout.sessions.create(
        params=session_params(order), options={'idempotency_key': 'fieldform-test-' + str(order.pk)})
    if session.livemode or not session.url or not session.url.startswith('https://checkout.stripe.com/'):
        raise UnsafeSession(order.pk)
    link_session(order.pk, session.id)
    return session


def sync_order(order):
    """Ask Stripe for the session's current state and record it. Returns the session."""
    session = client().v1.checkout.sessions.retrieve(order.stripe_session_id)
    apply_session(order.pk, session)
    order.refresh_from_db()
    return session


def close_order(order, status=Order.Status.CANCELLED):
    """End a pending checkout. Stock returns only once Stripe confirms it can no longer be paid.

    The order may come back paid, if the customer had already finished on Stripe,
    or still pending, if Stripe cannot currently be asked.
    """
    if order.mode == 'simulated':
        release_order(order.pk, status)
    elif configured():
        if not order.stripe_session_id:
            try:
                open_session(order)
            except stripe.InvalidRequestError:
                # Stripe holds no session for this order and refuses to open one.
                release_order(order.pk, status)
            order.refresh_from_db()
        if order.status == Order.Status.PENDING:
            try:
                session = client().v1.checkout.sessions.expire(order.stripe_session_id)
            except stripe.InvalidRequestError:
                sync_order(order)  # Already paid or already expired.
            else:
                apply_session(order.pk, session, status)
    order.refresh_from_db()
    return order
