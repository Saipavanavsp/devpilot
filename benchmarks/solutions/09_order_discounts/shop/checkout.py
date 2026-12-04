from shop.pricing import normalise_code, order_total


def checkout(cart, discount_code=None):
    return {
        "items": dict(cart),
        "total": order_total(cart, discount_code),
        "discount_code": normalise_code(discount_code),
    }
