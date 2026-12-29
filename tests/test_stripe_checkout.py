"""Stripe checkout journeys against an in-memory stand-in for Stripe's session API."""
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
import stripe
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from shop.models import Order, StockMovement
from tests.test_commerce import make_variant


class FakeStripe:
    """Mimics idempotent create, retrieve and expire, returning real StripeObjects."""
    def __init__(self):
        self.sessions, self.keys, self.fail = {}, {}, None
        self.v1 = SimpleNamespace(checkout=SimpleNamespace(sessions=self))

    def answer(self, session):
        return stripe.checkout.Session.construct_from(dict(session), 'sk_test_fake')

    def check(self):
        if self.fail:
            raise self.fail

    def create(self, params, options):
        self.check()
        key = options['idempotency_key']
        if key not in self.keys:
            number = f'cs_test_{len(self.sessions) + 1}'
            self.sessions[number] = {
                'id': number, 'object': 'checkout.session', 'livemode': False, 'status': 'open', 'payment_status': 'unpaid',
                'url': f'https://checkout.stripe.com/c/pay/{number}', 'currency': 'usd', 'client_reference_id': params['client_reference_id'],
                'amount_total': sum(i['quantity'] * i['price_data']['unit_amount'] for i in params['line_items'])}
            self.keys[key] = number
        return self.answer(self.sessions[self.keys[key]])

    def retrieve(self, session_id):
        self.check()
        return self.answer(self.sessions[session_id])

    def expire(self, session_id):
        self.check()
        if self.sessions[session_id]['status'] != 'open':
            raise stripe.InvalidRequestError('Only open sessions can be expired.', None)
        self.sessions[session_id].update(status='expired', url=None)
        return self.answer(self.sessions[session_id])

    def pay(self, session_id):
        self.sessions[session_id].update(status='complete', payment_status='paid', url=None, customer_details={'email': 'buyer@example.com'},
                                         collected_information={'shipping_details': {'name': 'Buyer', 'address': {'country': 'US'}}})


@override_settings(PRIVATE_ACCESS_REQUIRED=False, CHECKOUT_MODE='stripe_test', STRIPE_SECRET_KEY='sk_test_fake_not_a_credential')
class StripeJourneyTests(TestCase):
    def setUp(self):
        self.variant = make_variant()
        self.stripe = FakeStripe()
        patcher = patch('stripe.StripeClient', return_value=self.stripe)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fill_bag(2)

    def fill_bag(self, quantity):
        session = self.client.session
        session['cart'] = {str(self.variant.pk): quantity}
        session.save()

    def start(self):
        return self.client.post('/checkout/start/', secure=True)

    def get(self, path):
        return self.client.get(path, secure=True)

    def stock(self):
        self.variant.refresh_from_db()
        return self.variant.stock

    def test_paid_return_is_confirmed_with_stripe_before_the_webhook_arrives(self):
        self.assertEqual(self.start().url, 'https://checkout.stripe.com/c/pay/cs_test_1')
        back = '/checkout/complete/?session_id=cs_test_1'
        self.assertEqual(self.get(back).status_code, 202)
        self.stripe.pay('cs_test_1')
        self.assertContains(self.get(back), '$56.00')
        order = Order.objects.get()
        self.assertEqual((order.status, order.email), ('paid', 'buyer@example.com'))
        self.assertEqual(order.shipping_details['address']['country'], 'US')
        self.assertEqual(self.client.session['cart'], {})
        self.assertEqual(self.stock(), 3)

    def test_return_with_wrong_amount_or_outage_never_confirms(self):
        self.start()
        self.stripe.pay('cs_test_1')
        self.stripe.sessions['cs_test_1']['amount_total'] = 1
        self.assertEqual(self.get('/checkout/complete/?session_id=cs_test_1').status_code, 202)
        self.stripe.fail = stripe.APIConnectionError('offline')
        self.assertEqual(self.get('/checkout/complete/?session_id=cs_test_1').status_code, 202)
        self.assertEqual(Order.objects.get().status, 'pending')

    def test_cancel_expires_the_stripe_session_and_restores_stock(self):
        self.start()
        self.assertEqual(self.get('/checkout/cancel/').status_code, 200)
        self.assertEqual(self.stripe.sessions['cs_test_1']['status'], 'expired')
        self.assertEqual((Order.objects.get().status, self.stock()), ('cancelled', 5))
        self.assertEqual(self.start().url, 'https://checkout.stripe.com/c/pay/cs_test_2')

    def test_cancel_after_paying_shows_the_confirmation(self):
        self.start()
        self.stripe.pay('cs_test_1')
        response = self.get('/checkout/cancel/')
        self.assertEqual(response.url, '/checkout/complete/?session_id=cs_test_1')
        self.assertEqual((Order.objects.get().status, self.stock()), ('paid', 3))

    def test_cancel_during_outage_keeps_stock_reserved(self):
        self.start()
        self.stripe.fail = stripe.APIConnectionError('offline')
        self.assertEqual(self.get('/checkout/cancel/').status_code, 200)
        self.assertEqual((Order.objects.get().status, self.stock()), ('pending', 3))

    def test_changed_bag_replaces_the_earlier_checkout(self):
        self.start()
        self.fill_bag(1)
        self.assertEqual(self.start().url, 'https://checkout.stripe.com/c/pay/cs_test_2')
        self.assertEqual(self.stripe.sessions['cs_test_1']['status'], 'expired')
        self.assertCountEqual(Order.objects.values_list('status', flat=True), ['cancelled', 'pending'])
        self.assertEqual(self.stock(), 4)

    def test_retry_reuses_open_session_and_replaces_an_expired_one(self):
        first = self.start().url
        self.assertEqual(self.start().url, first)
        self.assertEqual(Order.objects.count(), 1)
        self.stripe.expire('cs_test_1')
        self.assertEqual(self.start().url, 'https://checkout.stripe.com/c/pay/cs_test_2')
        self.assertEqual(self.stock(), 3)

    def test_retry_after_paying_does_not_buy_twice(self):
        self.start()
        self.stripe.pay('cs_test_1')
        for _ in range(2):
            self.assertEqual(self.start().url, '/checkout/complete/?session_id=cs_test_1')
        self.assertEqual(Order.objects.count(), 1)

    def test_rejected_key_releases_stock_but_lost_response_keeps_it(self):
        self.stripe.fail = stripe.AuthenticationError('bad key')
        self.assertContains(self.start(), 'Nothing was reserved', status_code=502)
        self.assertEqual(self.stock(), 5)
        self.stripe.fail = stripe.APIConnectionError('timeout')
        self.assertContains(self.start(), 'reservation is saved', status_code=502)
        self.assertEqual(self.stock(), 3)
        self.stripe.fail = None
        self.assertEqual(self.start().status_code, 302)
        self.assertEqual(Order.objects.filter(status='pending').count(), 1)

    def test_scheduled_job_settles_overdue_orders_from_stripes_answer(self):
        self.start()
        paid = Order.objects.get()
        self.client.cookies.clear()
        self.fill_bag(1)
        self.start()
        self.stripe.pay('cs_test_1')
        Order.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.stripe.fail = stripe.APIConnectionError('offline')
        call_command('expire_reservations', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Order.objects.filter(status='pending').count(), 2)
        self.stripe.fail = None
        call_command('expire_reservations', stdout=StringIO())
        paid.refresh_from_db()
        self.assertEqual(paid.status, 'paid')
        self.assertEqual(Order.objects.exclude(pk=paid.pk).get().status, 'expired')
        self.assertEqual(self.stock(), 3)
        self.assertEqual(StockMovement.objects.count(), 3)
