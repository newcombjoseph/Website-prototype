from django.conf import settings
from .models import StorefrontTheme
from .catalog import cart_summary, product_cards

def store(request):
    theme = StorefrontTheme.objects.values_list('theme', flat=True).filter(pk=1).first()
    return {'store_theme': theme or 'classic', 'bag': cart_summary(request.session.get('cart', {})), 'catalog_data': product_cards(),
            'checkout_mode': settings.CHECKOUT_MODE, 'preview': False}
