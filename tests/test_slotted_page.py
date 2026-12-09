"""RowConverter 行转换器与 Page 4KB 槽页的单元测试。"""

import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage import (
    HEADER_SIZE,
    MAX_RECORD_SIZE,
    PAGE_SIZE,
    SLOT_SIZE,
    Page,
    RowConverter,
)


class TestRowConverter(unittest.TestCase):
    """验证基于 JSON 的行转换器类型校验与异常处理。"""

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
        self.converter = RowConverter(self.schema)

    def test_roundtrip_all_types_chinese_and_empty_text(self) -> None:
        rows = [
            (1, 95.5, "你好，TouchDB！", True),
            (-42, 0.0, "", False),
            (10**18, -1.25, "测试🚀Emoji与多字节UTF-8", False),
            (7, 100, "int coerced to real", True),
        ]
        for row in rows:
            encoded = self.converter.row_to_bytes(row)
            decoded = self.converter.bytes_to_row(encoded)
            expected = (row[0], float(row[1]), row[2], row[3])
            self.assertEqual(decoded, expected)
            self.assertIsInstance(decoded[1], float)

    def test_null_values_roundtrip(self) -> None:
        all_null = (None, None, None, None)
        self.assertEqual(
            self.converter.bytes_to_row(self.converter.row_to_bytes(all_null)),
            all_null,
        )

        partial_null = (7, None, "中", None)
        self.assertEqual(
            self.converter.bytes_to_row(self.converter.row_to_bytes(partial_null)),
            partial_null,
        )

    def test_encode_validation(self) -> None:
        strict_schema = TableSchema(
            name="strict",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("score", DataType.REAL, nullable=False),
            ),
        )
        strict_converter = RowConverter(strict_schema)
        with self.assertRaises(DatabaseError):
            strict_converter.row_to_bytes((None, 1.0))
        with self.assertRaises(DatabaseError):
            strict_converter.row_to_bytes((True, 1.0))
        with self.assertRaises(DatabaseError):
            strict_converter.row_to_bytes((1, float("nan")))
        with self.assertRaises(DatabaseError):
            strict_converter.row_to_bytes((1,))

    def test_decode_corrupted_bytes_raises(self) -> None:
        for bad_payload in (b"", b"not-json", b'{"a":1}', b"[1, 2]", b"\xff\xfe", b'["bad",1.0,"x",true]'):
            with self.subTest(bad_payload=bad_payload):
                with self.assertRaises(DatabaseError):
                    self.converter.bytes_to_row(bad_payload)

        not_null_converter = RowConverter(
            TableSchema(name="nn", columns=(Column("id", DataType.INTEGER, nullable=False),))
        )
        with self.assertRaises(DatabaseError):
            not_null_converter.bytes_to_row(b"[null]")


class TestPage(unittest.TestCase):
    """验证 4KB 槽页的插入、删除、边界与序列化。"""

    def test_create_header_and_boundaries(self) -> None:
        page = Page.create(0)
        self.assertEqual(page.page_id, 0)
        self.assertEqual(page.slot_count, 0)
        self.assertEqual(page.free_space(), PAGE_SIZE - HEADER_SIZE)

        with self.assertRaises(DatabaseError):
            page.insert_record(b"x" * (MAX_RECORD_SIZE + 1))

        max_page = Page.create(1)
        max_rec = b"M" * MAX_RECORD_SIZE
        self.assertEqual(max_page.insert_record(max_rec), 0)
        self.assertEqual(max_page.free_space(), 0)
        self.assertEqual(max_page.get_record(0), max_rec)
        with self.assertRaises(DatabaseError):
            max_page.insert_record(b"a")

    def test_insert_until_full_and_delete(self) -> None:
        page = Page.create(3)
        payload = b"A" * 500
        inserted_slots: list[int] = []
        while page.free_space() >= len(payload) + SLOT_SIZE:
            inserted_slots.append(page.insert_record(payload))

        # 每条占 500 + 4 = 504 字节，4088 // 504 = 8 条
        self.assertEqual(inserted_slots, list(range(8)))
        self.assertEqual(page.slot_count, 8)
        with self.assertRaises(DatabaseError):
            page.insert_record(payload)

        page.delete_record(3)
        self.assertEqual(page.read_slot(3), (0, 0))

    def test_serialization_and_converter_integration(self) -> None:
        schema = TableSchema(
            name="students",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("name", DataType.TEXT),
                Column("score", DataType.REAL),
                Column("active", DataType.BOOLEAN),
            ),
        )
        converter = RowConverter(schema)
        page = Page.create(2)
        s0 = page.insert_record(converter.row_to_bytes((1, "小明", 92.5, True)))
        s1 = page.insert_record(converter.row_to_bytes((2, None, 80, False)))
        self.assertEqual((s0, s1), (0, 1))

        raw = page.to_bytes()
        self.assertEqual(len(raw), PAGE_SIZE)

        restored = Page.from_bytes(raw)
        self.assertEqual(restored.page_id, 2)
        self.assertEqual(restored.slot_count, 2)
        self.assertEqual(converter.bytes_to_row(restored.get_record(0)), (1, "小明", 92.5, True))
        self.assertEqual(converter.bytes_to_row(restored.get_record(1)), (2, None, 80.0, False))

        with self.assertRaises(DatabaseError):
            Page.from_bytes(raw[:-1])
        with self.assertRaises(DatabaseError):
            restored.get_record(-1)
        with self.assertRaises(DatabaseError):
            restored.get_record(2)
        self.assertEqual(SLOT_SIZE, 4)


if __name__ == "__main__":
    unittest.main()
