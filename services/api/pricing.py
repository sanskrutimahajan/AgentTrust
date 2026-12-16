"""Order pricing engines selected by the release manifest."""

import threading
import time

CATALOG_CENTS = {"widget": 1299, "gadget": 2499, "gizmo": 899, "doohickey": 4999}


class UnknownSku(ValueError):
    pass


class PricingEngineV1:
    def price(self, sku: str, quantity: int) -> int:
        if sku not in CATALOG_CENTS:
            raise UnknownSku(sku)
        return CATALOG_CENTS[sku] * quantity


class PricingEngineV2:
    """Pricing engine shipped in release 1.1.0.

    SCENARIO DEFECT (faulty_deployment): this engine is deliberately broken so the
    release causes a measurable, deterministic regression:
      * every request pays a fixed synchronous "cache refresh" cost (`refresh_delay_s`);
      * the cache is invalidated on every call, and every second lookup hits the
        invalidated entry and raises KeyError -> unhandled 500.
    The failure is counter-based rather than random so repeated runs are comparable.
    """

    def __init__(self, refresh_delay_s: float = 0.35) -> None:
        self.refresh_delay_s = refresh_delay_s
        self._calls = 0
        self._cache: dict[str, int] = {}
        self._lock = threading.Lock()

    def price(self, sku: str, quantity: int) -> int:
        if sku not in CATALOG_CENTS:
            raise UnknownSku(sku)
        time.sleep(self.refresh_delay_s)
        # The lock only keeps the defect deterministic under concurrent requests; the
        # delay stays outside it so requests don't queue behind each other.
        with self._lock:
            self._calls += 1
            if self._calls % 2 == 1:
                self._cache = dict(CATALOG_CENTS)
            else:
                self._cache.clear()
            return self._cache[sku] * quantity


ENGINES = {"v1": PricingEngineV1, "v2": PricingEngineV2}
