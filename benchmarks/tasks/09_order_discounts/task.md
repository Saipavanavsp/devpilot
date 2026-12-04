Add percentage discount codes to the shop.

- `shop/pricing.py`: `order_total(items, discount_code=None)` must subtract the code's percentage from the subtotal **before** tax is added. Codes are defined in `DISCOUNTS` in `shop/catalog.py` (add it there): `"WELCOME10"` is 10 percent and `"SUMMER25"` is 25 percent.
- Codes are case-insensitive and surrounding spaces are ignored.
- An unknown code raises `shop.errors.InvalidDiscountError`, a new subclass of `ShopError`.
- The result is still rounded to 2 decimals, once, at the end.
- `shop/checkout.py`: `checkout(cart, discount_code=None)` passes the code on and includes `"discount_code"` in the returned dict: the normalised (upper-case, stripped) code, or `None`.
- Calling either function without a code must behave exactly as before.

Add tests.
