"""Две партии одного магазина делят лимит Озона: общий счётчик частоты на магазин (4.7.1)."""
from ozon_api import OzonClient

PATH = "/v1/draft/crossdock/create"


class Demo:
    def handle(self, path, body):
        return 200, {}


def test_same_shop_shares_limit():
    a = OzonClient("shop-pacer-1", "k")
    b = OzonClient("shop-pacer-1", "k")
    a._wait_turn(PATH)                      # первая партия создала черновик
    assert b.time_until(PATH) > 25          # вторая того же магазина ждёт ~31 с, а не шлёт сразу


def test_other_shop_independent():
    a = OzonClient("shop-pacer-2", "k")
    c = OzonClient("shop-pacer-3", "k")
    a._wait_turn(PATH)
    assert c.time_until(PATH) == 0


def test_demo_shop_shared_by_mock():
    d = Demo()
    a = OzonClient("", "", demo=d, speed=0.01)
    b = OzonClient("", "", demo=d, speed=0.01)
    a.post(PATH, {})
    assert b.time_until(PATH) > 0
    assert OzonClient("", "", demo=Demo(), speed=0.01).time_until(PATH) == 0
