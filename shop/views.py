from urllib.parse import urlencode
import stripe
from django.conf import settings
from django.core import signing
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render, redirect
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
from .catalog import PRODUCTS, BY_ID, cart_summary, product_cards, order_receipt
from . import payments
from .models import Order
from .services import reserve_order, release_order, mark_paid, handle_payment_event, StockError
from django.views.decorators.csrf import csrf_exempt
import logging
logger = logging.getLogger(__name__)


def home(request):
    return render(request, 'shop/home.html', {'products': PRODUCTS[:4], 'page': 'home'})


@ensure_csrf_cookie
def catalog(request):
    cards = product_cards()
    return render(request, 'shop/catalog.html', {'products': cards, 'categories': sorted({p['category'] for p in cards}), 'page': 'catalog'})


def product(request, slug):
    cards = product_cards()
    selected = next((p for p in cards if p['slug'] == slug), None)
    if selected is None:
        raise Http404
    return render(request, 'shop/product.html', {'product': selected, 'products': [p for p in cards if p['slug'] != slug][:3], 'page': 'product'})


def cart(request):
    return render(request, 'shop/cart.html', {'page': 'cart'})


def validated_item(request, allow_zero=False):
    p = BY_ID.get(request.POST.get('product_id', ''))
    try:
        quantity = int(request.POST.get('quantity', '1'))
    except (ValueError, TypeError):
        return None
    if not p or not (0 if allow_zero else 1) <= quantity <= min(9, p['stock']):
        return None
    return p, quantity


@require_POST
def cart_add(request):
    item = validated_item(request)
    if not item:
        return HttpResponseBadRequest('Invalid product or quantity. Quantities must be between 1 and 9.')
    p, quantity = item
    cart = request.session.get('cart', {})
    key = str(p['id'])
    total = cart.get(key, 0) + quantity
    if total > min(9, p['stock']):
        return HttpResponseBadRequest('The maximum quantity is 9 per product.')
    cart[key] = total
    request.session['cart'] = cart
    request.session.pop('checkout_snapshot', None)
    return redirect('cart')


@require_POST
def cart_update(request):
    if request.POST.get('quantity') == '0':
        cart = request.session.get('cart', {})
        cart.pop(request.POST.get('product_id', ''), None)
        request.session['cart'] = cart
        return redirect('cart')
    item = validated_item(request, allow_zero=True)
    if not item:
        return HttpResponseBadRequest('Invalid product or quantity.')
    p, quantity = item
    cart = request.session.get('cart', {})
    key = str(p['id'])
    if quantity:
        cart[key] = quantity
    else:
        cart.pop(key, None)
    request.session['cart'] = cart
    request.session.pop('checkout_snapshot', None)
    return redirect('cart')


def checkout(request):
    return render(request, 'shop/checkout.html', {'page': 'checkout'})


SANDBOX_UNAVAILABLE = 'Sandbox checkout is unavailable. Your reservation is saved; retry this checkout.'


def checkout_error(request, message, status):
    return render(request, 'shop/checkout.html', {'page': 'checkout', 'checkout_error': message}, status=status)


def current_order(request):
    order_id = request.session.get('checkout_order')
    return Order.objects.filter(pk=order_id).first() if order_id else None


def stripe_paid(order):
    return order.mode == 'stripe_test' and order.status in (Order.Status.PAID, Order.Status.SHIPPED)


def complete_url(order):
    return '/checkout/complete/?' + urlencode({'session_id': order.stripe_session_id})


@require_POST
def checkout_start(request):
    cart = request.session.get('cart', {})
    if not cart:
        return redirect('cart')
    # Reuse the same immutable reservation on retries, rather than reserving twice.
    order = current_order(request)
    if order and order.status == Order.Status.PENDING:
        unchanged = request.session.get('checkout_snapshot') == cart and order.mode == settings.CHECKOUT_MODE
        try:
            if not unchanged:
                payments.close_order(order)
            elif order.stripe_session_id:
                session = payments.sync_order(order)
                if order.status == Order.Status.PENDING and session.url:
                    return redirect(session.url)
        except (stripe.StripeError, payments.UnsafeSession, ValueError) as exc:
            logger.error('Could not settle earlier checkout for order %s: %s', order.pk, type(exc).__name__)
            return checkout_error(request, SANDBOX_UNAVAILABLE, 502)
        if order.status == Order.Status.PENDING and not unchanged:
            return checkout_error(request, 'An earlier checkout is still pending. Finish or cancel it before starting a different checkout.', 409)
    if order and stripe_paid(order):
        # Paid, but the customer never saw the confirmation. Do not sell it twice.
        return redirect(complete_url(order))
    if order and order.status != Order.Status.PENDING:
        order = None
    fresh = order is None
    if not order:
        try:
            order = reserve_order(cart, settings.CHECKOUT_MODE)
        except StockError as exc:
            return checkout_error(request, str(exc), 409)
        request.session['checkout_order'] = str(order.pk)
        request.session['checkout_snapshot'] = cart.copy()
        # Persist ownership before calling the external provider. Retrying the same
        # session uses the same order and provider idempotency key after a timeout.
        request.session.save()
    if order.mode == 'simulated':
        token = signing.dumps({'order': str(order.pk), 'session': request.session.session_key}, salt='demo-checkout')
        return redirect('/checkout/complete/?demo=' + token)
    try:
        session = payments.open_session(order)
    except payments.UnsafeSession:
        logger.error('Unsafe Stripe checkout response blocked for order %s', order.pk)
        return HttpResponse('Unsafe checkout response blocked.', status=502)
    except stripe.StripeError as exc:
        # Log the kind of failure only; provider messages can echo parts of a key.
        logger.error('Stripe checkout failed for order %s: %s', order.pk, type(exc).__name__)
        refused = (stripe.InvalidRequestError, stripe.AuthenticationError, stripe.PermissionError)
        if isinstance(exc, stripe.InvalidRequestError) or (fresh and isinstance(exc, refused)):
            # Definitely no session exists, so do not hold stock for one.
            release_order(order.pk)
            request.session.pop('checkout_order', None)
            return checkout_error(request, 'Sandbox checkout is unavailable. Nothing was reserved or charged.', 502)
        return checkout_error(request, SANDBOX_UNAVAILABLE, 502)
    return redirect(session.url)


def checkout_complete(request):
    order_id = request.session.get('checkout_order')
    order = Order.objects.filter(pk=order_id).first() if order_id else None
    if not order:
        return redirect('checkout')
    if order.mode == 'simulated':
        try:
            data = signing.loads(request.GET.get('demo', ''), salt='demo-checkout', max_age=1800)
            if data != {'order': str(order.pk), 'session': request.session.session_key}:
                return redirect('checkout')
            order = mark_paid(order.pk)
        except (signing.BadSignature, ValueError):
            return redirect('checkout')
    else:
        # Stripe's webhook or its API authorizes payment, never browser return parameters.
        if not order.stripe_session_id or request.GET.get('session_id') != order.stripe_session_id:
            return redirect('checkout')
        if order.status == Order.Status.PENDING and payments.configured():
            # Customers often return before the webhook arrives, so ask Stripe directly.
            try:
                payments.sync_order(order)
            except (stripe.StripeError, ValueError) as exc:
                logger.error('Could not confirm Stripe payment for order %s: %s', order.pk, type(exc).__name__)
        if order.status not in (Order.Status.PAID, Order.Status.SHIPPED):
            return render(request, 'shop/payment_pending.html', {'page': 'checkout'}, status=202)
    if request.session.get('cart', {}) == request.session.get('checkout_snapshot'):
        request.session['cart'] = {}
    for key in ('checkout_order', 'checkout_snapshot'):
        request.session.pop(key, None)
    return render(request, 'shop/complete.html', {'page': 'complete', 'receipt': order_receipt(order)})


@csrf_exempt
@require_POST
def stripe_webhook(request):
    if not settings.STRIPE_WEBHOOK_SECRET:
        return HttpResponse('Webhook is not configured.', status=503)
    if len(request.body) > 1024 * 1024:
        return HttpResponseBadRequest('Payload too large.')
    try:
        event = stripe.Webhook.construct_event(request.body, request.headers.get('Stripe-Signature', ''), settings.STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponseBadRequest('Invalid signature.')
    if event.get('livemode') is not False:
        return HttpResponseBadRequest('Live events are disabled.')
    if event['type'] not in {'checkout.session.completed', 'checkout.session.async_payment_succeeded', 'checkout.session.expired', 'checkout.session.async_payment_failed'}:
        return HttpResponse(status=200)
    try:
        handle_payment_event(event)
    except Order.DoesNotExist:
        # Retry: notification may race the response that stores the session ID.
        return HttpResponse('Order is not linked yet.', status=503)
    except (ValueError, KeyError):
        logger.error('Payment event requires reconciliation: %s', event.get('id'))
        return HttpResponse('Payment event requires reconciliation.', status=409)
    return HttpResponse(status=200)


def checkout_cancel(request):
    order = current_order(request)
    if order and order.status == Order.Status.PENDING:
        try:
            payments.close_order(order)
        except (stripe.StripeError, payments.UnsafeSession, ValueError) as exc:
            # Keep the reservation: the customer can retry and expire_reservations will settle it.
            logger.error('Could not cancel Stripe checkout for order %s: %s', order.pk, type(exc).__name__)
        if stripe_paid(order):
            return redirect(complete_url(order))
        if order.status != Order.Status.PENDING:
            request.session.pop('checkout_order', None)
    return render(request, 'shop/cancel.html', {'page': 'cancel'})


def about(request):
    return render(request, 'shop/info.html', {'page': 'about', 'info': 'about'})


def shipping(request):
    return render(request, 'shop/info.html', {'page': 'shipping', 'info': 'shipping'})


def robots(request):
    return HttpResponse('User-agent: *\nDisallow: /\n', content_type='text/plain')
