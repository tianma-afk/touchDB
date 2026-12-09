"""JSON 行编解码器与 4KB 槽页的单元测试。"""

import struct
import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage import (
    MAX_RECORD_SIZE,
    PAGE_SIZE,
    SlottedPage,
    decode_row,
    encode_row,
)
from touchdb.storage.slotted_page import HEADER_SIZE, SLOT_SIZE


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
    """验证 4KB 槽页的插入、空槽复用、逻辑删除与序列化。"""

    def test_create_header_and_boundaries(self) -> None:
        page = SlottedPage.create(0)
        self.assertEqual(page.page_id, 0)
        self.assertEqual(page.slot_count, 0)
        self.assertEqual(page.free_space(), PAGE_SIZE - HEADER_SIZE)

        with self.assertRaises(DatabaseError):
            page.insert_record(b"")
        with self.assertRaises(DatabaseError):
            page.insert_record(b"x" * (MAX_RECORD_SIZE + 1))

        max_page = SlottedPage.create(1)
        max_rec = b"M" * MAX_RECORD_SIZE
        self.assertEqual(max_page.insert_record(max_rec), 0)
        self.assertEqual(max_page.free_space(), 0)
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

        # 剩余空间足够时优先复用空槽 3，且不增加 slot_count
        new_slot = page.insert_record(b"B" * 40)
        self.assertEqual(new_slot, 3)
        self.assertEqual(page.slot_count, 8)
        self.assertEqual(page.get_record(3), b"B" * 40)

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
