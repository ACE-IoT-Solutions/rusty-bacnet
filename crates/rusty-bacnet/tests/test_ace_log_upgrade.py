"""A stopped ACE 0.18 server's actual pre-journal images survive two starts."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import rusty_bacnet as rb


BACKUP = Path(__file__).parent / "fixtures" / "ace-0.18-log-backup"
P = rb.PropertyIdentifier


class PublishedLogUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_starts_preserve_old_records_settings_and_sequence(self):
        manifest = json.loads((BACKUP / "manifest.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            for name, saved in manifest["slots"].items():
                source = BACKUP / name
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), saved["sha256"])
                shutil.copyfile(source, state / name)
            previous = {
                name: bytes.fromhex(page["item_data_hex"])
                for name, page in manifest["before_pages"].items()
            }
            async with rb.BACnetClient(interface="127.0.0.1", port=0) as client:
                for start in (1, 2):
                    server = rb.BACnetServer(manifest["device_instance"], interface="127.0.0.1", port=0)
                    server.add_analog_input(1, "AI-1", present_value=21.5)
                    server.add_trend_log(1, "TL-1", 20, log_interval=500, storage_path=str(state / "tl-1"))
                    server.add_trend_log_multiple(
                        1, "TLM-1", 20, members=[(rb.ObjectIdentifier(rb.ObjectType.ANALOG_INPUT, 1), P.PRESENT_VALUE)],
                        logging_type="triggered", storage_path=str(state / "tlm-1"))
                    server.add_event_log(1, "EL-1", 20, storage_path=str(state / "el-1"))
                    await server.start()
                    try:
                        address = await server.local_address()
                        for name, saved in manifest["before_pages"].items():
                            oid = rb.ObjectIdentifier(rb.ObjectType.from_raw(saved["object_type"]), saved["instance"])
                            page = await client.read_range(
                                address, oid, P.LOG_BUFFER, range_type="sequence", reference_seq=1, count=50)
                            count = saved["item_count"] + start
                            self.assertEqual((page["object_id"], page["first_sequence_number"], page["item_count"]),
                                             (oid, saved["first_sequence_number"], count))
                            self.assertTrue(page["item_data"].startswith(previous[name]), name)
                            records = rb.decode_log_records(page)
                            self.assertEqual(len(records), count)
                            self.assertEqual(records[-1]["datum"]["kind"], "log_status")
                            self.assertTrue(records[-1]["datum"]["log_status"].bits[2])
                            previous[name] = page["item_data"]
                            for key, expected in saved["settings"].items():
                                value = await server.read_property(oid, getattr(P, key.upper()))
                                self.assertEqual(value.value, count if key == "total_record_count" else expected)
                    finally:
                        await server.stop()
                    for name in previous:
                        self.assertGreater((state / f"{name}.journal").stat().st_size, 0)
                        snapshots = [(state / f"{name}.slot{i}").read_bytes() for i in (0, 1)]
                        newest = max(snapshots, key=lambda data: int.from_bytes(data[14:22], "big"))
                        self.assertEqual(int.from_bytes(newest[8:10], "big"), 4)
