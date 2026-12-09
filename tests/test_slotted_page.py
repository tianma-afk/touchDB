"""JSON 行编解码器与 4KB 槽页的单元测试。"""

import struct
import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import (
    HEADER_SIZE,
    MAX_RECORD_SIZE,
    PAGE_SIZE,
    SLOT_SIZE,
    SlottedPage,
)


class TestRowCodec(unittest.TestCase):
    """验证基于 JSON 的行编解码器类型校验与异常处理。"""

    def setUp(self) -> None:
        self.schema = TableSchema(
            name="records",
            columns=(
                Column("id", DataType.INTEGER, nullable=True),
                Column("score", DataType.REAL, nullable=True),
                Column("title", DataType.TEXT, nullable=True),
                Column("active", DataType.BOOLEAN, nullable=True),
            ),
        )

    def test_roundtrip_all_types_chinese_and_empty_text(self) -> None:
        rows = [
            (1, 95.5, "你好，TouchDB！", True),
            (-42, 0.0, "", False),
            (10**18, -1.25, "测试🚀Emoji与多字节UTF-8", False),
            (7, 100, "int coerced to real", True),
        ]
        for row in rows:
            encoded = encode_row(self.schema, row)
            decoded = decode_row(self.schema, encoded)
            expected = (row[0], float(row[1]), row[2], row[3])
            self.assertEqual(decoded, expected)
            self.assertIsInstance(decoded[1], float)

    def test_null_values_roundtrip(self) -> None:
        all_null = (None, None, None, None)
        self.assertEqual(decode_row(self.schema, encode_row(self.schema, all_null)), all_null)

        partial_null = (7, None, "中", None)
        self.assertEqual(decode_row(self.schema, encode_row(self.schema, partial_null)), partial_null)

    def test_encode_validation(self) -> None:
        strict_schema = TableSchema(
            name="strict",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("score", DataType.REAL, nullable=False),
            ),
        )
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (None, 1.0))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (True, 1.0))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (1, float("nan")))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (1,))

    def test_decode_corrupted_bytes_raises(self) -> None:
        for bad_payload in (b"", b"not-json", b'{"a":1}', b"[1, 2]", b"\xff\xfe", b'["bad",1.0,"x",true]'):
            with self.subTest(bad_payload=bad_payload):
                with self.assertRaises(DatabaseError):
                    decode_row(self.schema, bad_payload)

        not_null_schema = TableSchema(
            name="nn", columns=(Column("id", DataType.INTEGER, nullable=False),)
        )
        with self.assertRaises(DatabaseError):
            decode_row(not_null_schema, b"[null]")


class TestSlottedPage(unittest.TestCase):
    """验证 4KB 槽页的插入、复用、碎片整理、原地更新与序列化。"""

    def test_create_header_and_boundaries(self) -> None:
        page = SlottedPage.create(0)
        self.assertEqual(page.page_id, 0)
        self.assertEqual(page.slot_count, 0)
        self.assertEqual(page.contiguous_free_space(), PAGE_SIZE - HEADER_SIZE)
        self.assertEqual(page.total_free_space(), PAGE_SIZE - HEADER_SIZE)

        with self.assertRaises(DatabaseError):
            page.insert_record(b"")
        with self.assertRaises(DatabaseError):
            page.insert_record(b"x" * (MAX_RECORD_SIZE + 1))

        max_page = SlottedPage.create(1)
        max_rec = b"M" * MAX_RECORD_SIZE
        self.assertEqual(max_page.insert_record(max_rec), 0)
        self.assertEqual(max_page.contiguous_free_space(), 0)
        self.assertEqual(max_page.get_record(0), max_rec)
        self.assertIsNone(max_page.insert_record(b"a"))

    def test_insert_until_full_and_slot_reuse(self) -> None:
        page = SlottedPage.create(3)
        payload = b"A" * 500
        inserted_slots: list[int] = []
        while (slot_id := page.insert_record(payload)) is not None:
            inserted_slots.append(slot_id)

        # 每条占 500 + 4 = 504 字节，4088 // 504 = 8 条
        self.assertEqual(inserted_slots, list(range(8)))
        self.assertEqual(page.slot_count, 8)
        self.assertIsNone(page.insert_record(payload))

        self.assertTrue(page.delete_record(3))
        self.assertFalse(page.delete_record(3))
        self.assertIsNone(page.get_record(3))

        # 插入新记录优先复用空槽 3
        new_slot = page.insert_record(b"B" * 400)
        self.assertEqual(new_slot, 3)
        self.assertEqual(page.slot_count, 8)
        self.assertEqual(page.get_record(3), b"B" * 400)

    def test_fragmentation_triggers_compact_and_preserves_slot_ids(self) -> None:
        page = SlottedPage.create(5)
        s0 = page.insert_record(b"0" * 1000)
        s1 = page.insert_record(b"1" * 1000)
        s2 = page.insert_record(b"2" * 1000)
        s3 = page.insert_record(b"3" * 900)
        self.assertEqual((s0, s1, s2, s3), (0, 1, 2, 3))

        self.assertTrue(page.delete_record(1))
        self.assertLess(page.contiguous_free_space(), 1100)
        self.assertGreaterEqual(page.total_free_space(), 1100)

        reused = page.insert_record(b"N" * 1100)
        self.assertEqual(reused, 1)
        self.assertEqual(page.slot_count, 4)
        self.assertEqual(
            list(page.iter_records()),
            [
                (0, b"0" * 1000),
                (1, b"N" * 1100),
                (2, b"2" * 1000),
                (3, b"3" * 900),
            ],
        )
        self.assertEqual(page.contiguous_free_space(), page.total_free_space())

    def test_update_inplace_and_overflow_returns_false(self) -> None:
        page = SlottedPage.create(7)
        s0 = page.insert_record(b"A" * 1000)
        s1 = page.insert_record(b"B" * 500)
        assert s0 is not None and s1 is not None

        # 新记录不长于旧记录时原地更新
        self.assertTrue(page.update_record(s0, b"a" * 400))
        self.assertEqual(page.get_record(s0), b"a" * 400)
        self.assertEqual(page.get_record(s1), b"B" * 500)

        # 新记录长于旧记录时返回 False 且不破坏原记录
        before_bytes = page.to_bytes()
        self.assertFalse(page.update_record(s0, b"X" * 401))
        self.assertEqual(page.to_bytes(), before_bytes)

        # 已删除或越界槽位报错
        self.assertTrue(page.delete_record(s1))
        with self.assertRaises(DatabaseError):
            page.update_record(s1, b"y")
        with self.assertRaises(DatabaseError):
            page.update_record(99, b"y")

    def test_serialization_and_codec_integration(self) -> None:
        schema = TableSchema(
            name="students",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("name", DataType.TEXT),
                Column("score", DataType.REAL),
                Column("active", DataType.BOOLEAN),
            ),
        )
        page = SlottedPage.create(2)
        s0 = page.insert_record(encode_row(schema, (1, "小明", 92.5, True)))
        s1 = page.insert_record(encode_row(schema, (2, None, 80, False)))
        self.assertEqual((s0, s1), (0, 1))

        raw = page.to_bytes()
        self.assertEqual(len(raw), PAGE_SIZE)

        restored = SlottedPage.from_bytes(raw)
        self.assertEqual(restored.page_id, 2)
        self.assertEqual(restored.slot_count, 2)
        self.assertEqual(decode_row(schema, restored.get_record(0)), (1, "小明", 92.5, True))
        self.assertEqual(decode_row(schema, restored.get_record(1)), (2, None, 80.0, False))

        with self.assertRaises(DatabaseError):
            SlottedPage.from_bytes(raw[:-1])
        with self.assertRaises(DatabaseError):
            restored.get_record(-1)
        with self.assertRaises(DatabaseError):
            restored.get_record(2)

        # 破坏页头 free_space_offset，验证 from_bytes 能识别损坏页
        corrupted = bytearray(raw)
        struct.pack_into("<H", corrupted, 6, 4)
        with self.assertRaises(DatabaseError):
            SlottedPage.from_bytes(corrupted)

        self.assertEqual(SLOT_SIZE, 4)


if __name__ == "__main__":
    unittest.main()
