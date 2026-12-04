import pytest
from shop.catalog import DISCOUNTS
from shop.checkout import checkout
from shop.errors import InvalidDiscountError, ShopError
from shop.pricing import order_total


def test_without_a_code_nothing_changes():
    assert order_total({"cheese": 3}) == 28.76
    assert checkout({"apple": 2})["total"] == 1.2


def test_codes_are_in_the_catalog():
    assert set(DISCOUNTS) == {"WELCOME10", "SUMMER25"}


def test_discounts_apply():
    assert order_total({"bread": 4}, "WELCOME10") == 9.72
    assert order_total({"bread": 4}, discount_code="SUMMER25") == 8.1


def test_result_is_rounded_once():
    assert order_total({"cheese": 1, "apple": 1}, "SUMMER25") == 7.64


def test_codes_are_normalised():
    assert order_total({"bread": 4}, "  welcome10 ") == 9.72


def test_unknown_code():
    assert issubclass(InvalidDiscountError, ShopError)
    for code in ("NOPE", ""):
        with pytest.raises(InvalidDiscountError):
            order_total({"bread": 1}, code)


def test_checkout_reports_the_normalised_code():
    result = checkout({"bread": 4}, " summer25")
    assert result == {"items": {"bread": 4}, "total": 8.1, "discount_code": "SUMMER25"}
    assert checkout({"bread": 4})["discount_code"] is None


def test_cart_is_not_changed():
    cart = {"bread": 4}
    checkout(cart, "WELCOME10")
    assert cart == {"bread": 4}
