"""Deliver committed execution changes to one NiceGUI client on its event loop."""

import logging
import threading


class DesktopRunFeed:
    def __init__(self, source, client, loop, *, connected=True):
        self.client, self.loop = client, loop
        self.connected, self.visible = connected, True
        self.closed = self.scheduled = False
        self.pending = set()
        self.listeners = set()
        self.lock = threading.Lock()
        self.unsubscribe = source.subscribe(self.offer)

    def subscribe(self, callback):
        self.listeners.add(callback)
        return lambda: self.listeners.discard(callback)

    def offer(self, changes):
        with self.lock:
            if self.closed or not self.visible or not self.connected:
                return
            self.pending.update(change for change in changes if change[0] != 'capacity')
            if not self.pending or self.scheduled:
                return
            self.scheduled = True
            self.loop.call_soon_threadsafe(self._schedule)

    def _schedule(self):
        # One short delay per burst. Nothing wakes while the application is idle.
        if not self.closed:
            self.loop.call_later(.04, self._start)

    def _start(self):
        if not self.closed:
            self.loop.create_task(self._deliver())

    async def _deliver(self):
        with self.lock:
            changes = frozenset(self.pending)
            self.pending.clear()
        try:
            with self.client:
                for callback in tuple(self.listeners):
                    if self.closed or not self.connected or not self.visible:
                        break
                    if changes and callback in self.listeners:
                        try:
                            await callback(changes)
                        except Exception:
                            logging.getLogger(__name__).exception('执行状态视图更新失败')
        finally:
            with self.lock:
                self.scheduled = bool(self.pending) and not self.closed
                if self.scheduled:
                    self._schedule()

    def set_visible(self, visible):
        with self.lock:
            if self.visible == visible:
                return
            self.visible = visible
            self.pending.clear()
        if visible:
            self.offer({('resync', '')})

    def set_connected(self, connected):
        with self.lock:
            self.connected = connected
            self.pending.clear()
        if connected:
            self.offer({('resync', '')})

    def close(self):
        self.unsubscribe()
        with self.lock:
            self.closed = True
            self.pending.clear()
        self.listeners.clear()
