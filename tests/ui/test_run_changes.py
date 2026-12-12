import asyncio
import unittest
from contextlib import nullcontext

from taskweave.infrastructure.run_changes import RunChanges


class DesktopRunFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_delivers_one_resync_and_keeps_changes_during_delivery(self):
        from taskweave.desktop.run_changes import DesktopRunFeed
        source = RunChanges()
        feed = DesktopRunFeed(source, nullcontext(), asyncio.get_running_loop())
        self.addCleanup(feed.close)
        received, started, release, finished = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def callback(changes):
            received.append(changes)
            if len(received) == 1:
                started.set()
                await release.wait()
            else:
                finished.set()
        feed.subscribe(callback)
        feed.set_connected(False)
        source.publish({('log', 'offline')})
        feed.set_connected(True)
        await asyncio.wait_for(started.wait(), 1)
        source.publish({('result', 'current')})
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        self.assertEqual(received, [{('resync', '')}, {('result', 'current')}])

    async def test_batches_worker_notifications_and_resyncs_after_becoming_visible(self):
        from taskweave.desktop.run_changes import DesktopRunFeed
        source = RunChanges()
        feed = DesktopRunFeed(source, nullcontext(), asyncio.get_running_loop())
        self.addCleanup(feed.close)
        received, delivered = [], asyncio.Event()
        async def callback(changes):
            received.append(changes)
            delivered.set()
        stop = feed.subscribe(callback)
        await asyncio.to_thread(source.publish, {('run', '1'), ('log', '1')})
        source.publish({('run', '1'), ('result', '1')})
        await asyncio.wait_for(delivered.wait(), 1)
        self.assertEqual(received, [{('run', '1'), ('log', '1'), ('result', '1')}])
        feed.set_visible(False)
        source.publish({('run', '2')})
        await asyncio.sleep(.1)
        self.assertEqual(len(received), 1)
        delivered.clear()
        feed.set_visible(True)
        await asyncio.wait_for(delivered.wait(), 1)
        self.assertEqual(received[-1], {('resync', '')})
        stop()
        source.publish({('sequence', '3')})
        await asyncio.sleep(.1)
        self.assertEqual(len(received), 2)
