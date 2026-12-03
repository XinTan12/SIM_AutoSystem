from __future__ import annotations

import unittest

from sim_control.adapters import KopinSlmAdapter, SlmTestPatternUnsupported, _R11CommLib
from sim_control.errors import HardwareError
from sim_control.sim_adapters import SimulatedSlmAdapter


class FakeR11Dll:
    def __init__(self, value: int, *, ignore_writes: bool = False):
        self.value = value
        self.ignore_writes = ignore_writes
        self.writes: list[int] = []

    def R11_RpcFlipTpGet(self, result):
        result._obj.value = self.value
        return 0

    def R11_RpcFlipTpSet(self, value):
        self.writes.append(value.value)
        if not self.ignore_writes:
            self.value = value.value
        return 0


class SlmTestPatternAdapterTests(unittest.TestCase):
    @staticmethod
    def _connected_adapter(dll):
        sdk = _R11CommLib.__new__(_R11CommLib)
        sdk.dll = dll
        adapter = KopinSlmAdapter()
        adapter._initialized = True
        adapter._device_open = True
        adapter._sdk = sdk
        return adapter

    def test_white_uses_metrocon_value_and_keeps_flip_bits(self):
        dll = FakeR11Dll(0x87)
        adapter = self._connected_adapter(dll)

        adapter.set_white_test_pattern(True)
        adapter.set_white_test_pattern(False)

        self.assertEqual(dll.writes, [0x9B, 0x8B])

    def test_both_transitions_require_matching_readback(self):
        for enabled, initial_value in ((True, 0x03), (False, 0x1B)):
            with self.subTest(enabled=enabled):
                dll = FakeR11Dll(initial_value, ignore_writes=True)
                adapter = self._connected_adapter(dll)

                with self.assertRaisesRegex(HardwareError, "readback"):
                    adapter.set_white_test_pattern(enabled)

    def test_missing_readback_export_rejects_without_writing(self):
        dll = FakeR11Dll(0x00)
        no_readback_dll = type("NoReadbackDll", (), {"R11_RpcFlipTpSet": dll.R11_RpcFlipTpSet})
        adapter = self._connected_adapter(no_readback_dll())

        with self.assertRaisesRegex(SlmTestPatternUnsupported, "test pattern"):
            adapter.set_white_test_pattern(True)

        self.assertEqual(dll.writes, [])

    def test_disconnected_adapter_requires_explicit_connection(self):
        for adapter in (KopinSlmAdapter(), SimulatedSlmAdapter()):
            with self.subTest(adapter=type(adapter).__name__):
                with self.assertRaisesRegex(HardwareError, "Connect"):
                    adapter.set_white_test_pattern(True)

    def test_simulation_tracks_white_without_selecting_a_running_order(self):
        adapter = SimulatedSlmAdapter(mask_radius_mm=2.7)
        adapter.connect()
        original = adapter.prepared_summary()

        adapter.set_white_test_pattern(True)
        self.assertTrue(adapter.white_test_pattern_enabled)
        self.assertEqual(adapter.prepared_summary(), original)
        adapter.set_white_test_pattern(False)
        self.assertFalse(adapter.white_test_pattern_enabled)
