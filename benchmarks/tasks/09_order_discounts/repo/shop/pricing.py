from shop.catalog import PRICES, TAX_RATE
from shop.errors import UnknownProductError


def subtotal(items):
    total = 0
    for name, quantity in items.items():
        if name not in PRICES:
            raise UnknownProductError(name)
        total += PRICES[name] * quantity
    return total


def order_total(items):
    return round(subtotal(items) * (1 + TAX_RATE), 2)
