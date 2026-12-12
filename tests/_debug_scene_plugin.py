"""Local retained-resource fixture; no browser or external system."""
import asyncio
from tests._plugin_fixture import FixturePlugin, Echo
from taskweave.plugins.registry import Registry
from taskweave.core.capability_contracts import CapabilitySpec


class CounterProvider:
    async def open(self, ctx, role): return {'count': 0}
    async def close(self, resource): pass


class Counter(Echo):
    spec = CapabilitySpec('fixture.counter', 'Retained local counter', {'type': 'object'}, {'type': 'object'}, 'READ')

    async def execute(self, ctx, inputs):
        resource = await ctx.resources.acquire('fixture.scene', 'main')
        resource['count'] += 1
        await asyncio.sleep(inputs.get('seconds', 0))
        return {'count': resource['count']}


class Plugin(FixturePlugin):
    def actions(self): return {**super().actions(), 'fixture.counter': Counter()}
    def resource_providers(self): return {'fixture.scene': CounterProvider()}


def build_registry(): return Registry([Plugin()])
