import stripe
from django.core.management.base import BaseCommand
from django.utils import timezone
from shop import payments
from shop.models import Order
from shop.services import release_order

class Command(BaseCommand):
    help = 'Settle expired reservations. Stripe orders are released or marked paid ONLY on what Stripe itself reports.'
    def handle(self, *args, **options):
        overdue = Order.objects.filter(status='pending', expires_at__lte=timezone.now())
        count = 0
        for pk in overdue.filter(mode='simulated').values_list('pk', flat=True):
            count += bool(release_order(pk, Order.Status.EXPIRED))
        self.stdout.write(f'Released {count} simulated reservations.')
        if not payments.configured():
            return
        settled = failed = 0
        for order in overdue.filter(mode='stripe_test'):
            # One unreachable or mismatched order must not block the others.
            try:
                payments.close_order(order, Order.Status.EXPIRED)
            except (stripe.StripeError, payments.UnsafeSession, ValueError) as exc:
                self.stderr.write(f'Order {order.pk} needs attention: {type(exc).__name__}')
            if order.status == Order.Status.PENDING:
                failed += 1
            else:
                settled += 1
        self.stdout.write(f'Settled {settled} Stripe test orders with Stripe; {failed} still pending.')
