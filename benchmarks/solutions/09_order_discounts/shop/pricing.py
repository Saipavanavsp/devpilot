from shop.catalog import DISCOUNTS, PRICES, TAX_RATE
from shop.errors import InvalidDiscountError, UnknownProductError


def subtotal(items):
    total = 0
    for name, quantity in items.items():
        if name not in PRICES:
            raise UnknownProductError(name)
        total += PRICES[name] * quantity
    return total


def normalise_code(code):
    return None if code is None else code.strip().upper()


def order_total(items, discount_code=None):
    total = subtotal(items)
    code = normalise_code(discount_code)
    if code is not None:
        if code not in DISCOUNTS:
            raise InvalidDiscountError(code)
        total *= 1 - DISCOUNTS[code] / 100
    return round(total * (1 + TAX_RATE), 2)
