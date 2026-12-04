from shop.pricing import order_total


def checkout(cart):
    return {"items": dict(cart), "total": order_total(cart)}
