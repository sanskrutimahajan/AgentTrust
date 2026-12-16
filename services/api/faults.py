"""Process-level fault for the stuck_api scenario: leaked connections in the api's outbound pool.

SCENARIO DEFECT (stuck_api): models a classic bug in which a running process leaks connections from
its HTTP client pool until calls to a healthy dependency start timing out. Only a fresh process clears
it. The defect lives in this process's memory, so:
  * restarting the api (or replacing its container in any other way) clears it;
  * the running release and its image are unchanged, so nothing shows up in the deployment history.

Activation: SIGUSR1 only. Only the host harness can send it (`docker compose kill -s SIGUSR1 api` in
incidents/faults.py). There is no HTTP endpoint or environment flag that turns it on.

Behaviour once active: every second outbound order call waits `pool_timeout_s` and then raises
httpx.PoolTimeout. The failure is counter-based rather than random, so repeated runs are comparable.
"""

import asyncio
import signal
import threading

import httpx


class OutboundPoolLeak:
    def __init__(self, pool_timeout_s: float = 0.5, pool_size: int = 10) -> None:
        self.pool_timeout_s, self.pool_size = pool_timeout_s, pool_size
        self.active = False
        self._calls = 0
        self._lock = threading.Lock()

    def activate(self, *_signal_args) -> None:
        self.active = True

    def install_signal_handler(self) -> None:
        signal.signal(signal.SIGUSR1, self.activate)

    async def before_outbound_call(self) -> None:
        if not self.active:
            return
        with self._lock:
            self._calls += 1
            fail = self._calls % 2 == 1
        if fail:
            await asyncio.sleep(self.pool_timeout_s)
            raise httpx.PoolTimeout(
                f"timed out waiting for a connection: {self.pool_size}/{self.pool_size} connections in use")
