class ShopError(Exception):
    pass


class UnknownProductError(ShopError):
    pass


class InvalidDiscountError(ShopError):
    pass
