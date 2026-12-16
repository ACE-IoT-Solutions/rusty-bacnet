"""Remote broadcast through an explicitly selected B/IP next hop."""
import asyncio
import unittest

import rusty_bacnet as rb
from bvll_peer import RawPeer, mac
from test_endpoint_routed import i_am


class DirectedNetworkTests(unittest.IsolatedAsyncioTestCase):
    async def owner(self, shared):
        if shared:
            owner = rb.BipEndpoint(19001, interface="127.0.0.1", port=0,
                                   broadcast_address="127.0.0.1", network_number=7)
            await owner.start()
            async def close():
                await owner.close()
            self.addAsyncCleanup(close)
            return await owner.client()
        owner = rb.BACnetClient(interface="127.0.0.1", port=0,
                               broadcast_address="127.0.0.1")
        await owner.__aenter__()
        async def stop():
            await owner.stop()
        self.addAsyncCleanup(stop)
        return owner

    async def test_selected_next_hop_and_alternate_return_path(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                client = await self.owner(shared)
                loop = asyncio.get_running_loop()
                packets = asyncio.Queue()
                alternate = RawPeer(lambda data, source: ())
                self.addCleanup(alternate.close)

                def handle(data, source):
                    if data[:2] == b"\x81\x0a" and data[-2:] == b"\x10\x08":
                        loop.call_soon_threadsafe(packets.put_nowait, data)
                    if data[:2] == b"\x81\x0a" and data[10:12] == b"\x10\x08":
                        for network, instance, station in ((5, 22, b"\x02"),
                                                           (6, 22, b"\x03"),
                                                           (5, 23, b"\x04")):
                            alternate.send(i_am(network, station, instance), source)
                    return ()

                router = RawPeer(handle)
                self.addCleanup(router.close)
                await client.who_is(scope=5, router=router.address)
                packet = await asyncio.wait_for(packets.get(), 5)
                self.assertEqual(packet, bytes.fromhex("810a000c0120000500ff1008"))
                found = await client.discover(scope=5, router=mac(router.address),
                                              low=22, high=22, wait=0.5)
                self.assertEqual([(r.network, r.instance) for r in found], [(5, 22)])
                rows = await client.discovered_devices()
                self.assertTrue(any(r.source_network == 6 and
                                    r.object_identifier.instance == 22 for r in rows))
                # The return-path peer receives no outbound discovery.
                self.assertEqual(alternate.received, [])
                queries = [data for data, _ in router.received if data[:2] == b"\x81\x0a"]
                self.assertEqual(queries[-1][4:], bytes.fromhex("0120000500ff100809161916"))

    async def test_bad_combinations_and_router_forms_send_nothing(self):
        client = await self.owner(False)
        router = RawPeer(lambda data, source: ())
        self.addCleanup(router.close)
        for method in (client.who_is, client.discover):
            for scope in (None, "local", "global", "127.0.0.1:47808", True, 0, 65535):
                with self.subTest(method=method.__name__, scope=scope):
                    with self.assertRaises((TypeError, ValueError)):
                        method(scope=scope, router=router.address)
            for address in (b"", b"\xff", "255.255.255.255:47808", "224.0.0.1:47808"):
                with self.subTest(method=method.__name__, address=address):
                    with self.assertRaises(ValueError):
                        await method(scope=5, router=address)
        self.assertEqual(router.received, [])
