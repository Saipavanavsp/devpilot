import pytest
from shop.checkout import checkout
from shop.errors import UnknownProductError
from shop.pricing import order_total


def test_order_total_includes_tax():
    assert order_total({"apple": 4, "bread": 1}) == 5.1


def test_unknown_product():
    with pytest.raises(UnknownProductError):
        order_total({"unicorn": 1})


def test_checkout():
    result = checkout({"cheese": 1})
    assert result["total"] == 9.59
    assert result["items"] == {"cheese": 1}
