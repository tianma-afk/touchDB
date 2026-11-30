"""Tests for Day 5 Part 1: row binary codec and 4KB slotted page."""

import struct
import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import (
    HEADER_SIZE,
    INVALID_PAGE_ID,
    MAX_RECORD_SIZE,
    PAGE_SIZE,
    SLOT_SIZE,
    SlottedPage,
)


class TestRowCodec(unittest.TestCase):
    """验证行记录二进制编解码器的类型编码、空值位图与异常校验。"""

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
            (-(1 << 63), -1.25, "测试🚀Emoji与多字节UTF-8", False),
            ((1 << 63) - 1, 100, "int coerced to real", True),
        ]
        for row in rows:
            encoded = encode_row(self.schema, row)
            decoded = decode_row(self.schema, encoded)
            expected = (row[0], float(row[1]), row[2], row[3])
            self.assertEqual(decoded, expected)
            self.assertIsInstance(decoded[1], float)

    def test_null_bitmap_all_null_partial_null_and_wide_schema(self) -> None:
        all_null = (None, None, None, None)
        encoded_all_null = encode_row(self.schema, all_null)
        self.assertEqual(encoded_all_null, b"\x0f")
        self.assertEqual(decode_row(self.schema, encoded_all_null), all_null)

        partial_null = (7, None, "中", None)
        encoded_partial = encode_row(self.schema, partial_null)
        self.assertEqual(decode_row(self.schema, encoded_partial), partial_null)

        # 10 列跨越 2 字节空值位图，验证第 9、10 列（第二字节 bit0、bit1）的编码
        wide_schema = TableSchema(
            name="wide",
            columns=tuple(Column(f"c{i}", DataType.INTEGER) for i in range(10)),
        )
        wide_row = (0, None, 2, None, 4, None, 6, None, None, 9)
        encoded_wide = encode_row(wide_schema, wide_row)
        self.assertEqual(encoded_wide[0], 0b10101010)
        self.assertEqual(encoded_wide[1], 0b00000001)
        self.assertEqual(decode_row(wide_schema, encoded_wide), wide_row)

    def test_encode_validation_and_int64_bounds(self) -> None:
        strict_schema = TableSchema(
            name="strict",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("flag", DataType.BOOLEAN, nullable=False),
            ),
        )
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (None, True))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (True, False))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (1 << 63, True))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (-(1 << 63) - 1, False))
        with self.assertRaises(DatabaseError):
            encode_row(strict_schema, (1,))

    def test_decode_corrupted_or_truncated_bytes_raises(self) -> None:
        valid = encode_row(self.schema, (123, 4.5, "abc", True))

        # 截断任意前缀（空字节、位图、定长字段、TEXT长度或正文）都会报错
        for cut in range(len(valid)):
            with self.subTest(cut=cut):
                with self.assertRaises(DatabaseError):
                    decode_row(self.schema, valid[:cut])

        # 多余尾部字节
        with self.assertRaises(DatabaseError):
            decode_row(self.schema, valid + b"\x00")

        # 非法 UTF-8 内容
        bad_utf8 = b"\x00" + struct.pack("<qdI", 1, 1.0, 2) + b"\xff\xfe" + b"\x01"
        with self.assertRaises(DatabaseError):
            decode_row(self.schema, bad_utf8)

        # 非法 BOOLEAN 字节
        bad_bool = valid[:-1] + b"\x02"
        with self.assertRaises(DatabaseError):
            decode_row(self.schema, bad_bool)

        # NOT NULL 列在空值位图中被损坏置位
        not_null_schema = TableSchema(
            name="nn", columns=(Column("id", DataType.INTEGER, nullable=False),)
        )
        with self.assertRaises(DatabaseError):
            decode_row(not_null_schema, b"\x01")


class TestSlottedPage(unittest.TestCase):
    """验证 4KB 槽页的插入、复用、碎片整理、页内更新与序列化。"""

    def test_create_header_stats_and_boundaries(self) -> None:
        page = SlottedPage.create(0)
        self.assertEqual(page.page_id, 0)
        self.assertEqual(page.next_page_id, INVALID_PAGE_ID)
        self.assertEqual(page.slot_count, 0)
        self.assertEqual(page.live_count, 0)
        self.assertEqual(page.contiguous_free_space(), PAGE_SIZE - HEADER_SIZE)
        self.assertEqual(page.total_free_space(), PAGE_SIZE - HEADER_SIZE)

        stats = page.page_stats()
        self.assertEqual(stats["page_id"], 0)
        self.assertEqual(stats["next_page_id"], INVALID_PAGE_ID)
        self.assertEqual(stats["slot_count"], 0)
        self.assertEqual(stats["live_count"], 0)
        self.assertEqual(stats["free_bytes"], PAGE_SIZE - HEADER_SIZE)
        self.assertEqual(stats["used_bytes"], HEADER_SIZE)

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

        # 每条占 500 + 4 = 504 字节，4080 // 504 = 8 条
        self.assertEqual(inserted_slots, list(range(8)))
        self.assertEqual(page.slot_count, 8)
        self.assertEqual(page.live_count, 8)
        self.assertIsNone(page.insert_record(payload))

        # 删除中间槽位后再次删除应返回 False，且读取返回 None
        self.assertTrue(page.delete_record(3))
        self.assertFalse(page.delete_record(3))
        self.assertIsNone(page.get_record(3))
        self.assertEqual(page.live_count, 7)

        # 插入新记录优先复用槽位 3，且不增加 slot_count
        new_slot = page.insert_record(b"B" * 400)
        self.assertEqual(new_slot, 3)
        self.assertEqual(page.slot_count, 8)
        self.assertEqual(page.live_count, 8)
        self.assertEqual(page.get_record(3), b"B" * 400)

    def test_fragmentation_triggers_compact_and_preserves_slot_ids(self) -> None:
        page = SlottedPage.create(5)
        s0 = page.insert_record(b"0" * 1000)
        s1 = page.insert_record(b"1" * 1000)
        s2 = page.insert_record(b"2" * 1000)
        s3 = page.insert_record(b"3" * 900)
        self.assertEqual((s0, s1, s2, s3), (0, 1, 2, 3))

        # 删除 s1，制造 1000 字节内部碎片；连续空间不足 1100，但整理后总空间足够
        self.assertTrue(page.delete_record(1))
        self.assertLess(page.contiguous_free_space(), 1100)
        self.assertGreaterEqual(page.total_free_space(), 1100)

        reused = page.insert_record(b"N" * 1100)
        self.assertEqual(reused, 1)
        self.assertEqual(page.slot_count, 4)
        self.assertEqual(page.live_count, 4)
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

    def test_update_inplace_expand_and_overflow_preserves_original(self) -> None:
        page = SlottedPage.create(7)
        s0 = page.insert_record(b"A" * 1500)
        s1 = page.insert_record(b"B" * 1500)
        s2 = page.insert_record(b"C" * 1000)
        self.assertEqual((s0, s1, s2), (0, 1, 2))

        # 原地缩小更新（1500 -> 500），制造 1000 字节内部碎片
        self.assertTrue(page.update_record(s0, b"a" * 500))
        self.assertEqual(page.get_record(s0), b"a" * 500)
        self.assertGreater(page.total_free_space(), page.contiguous_free_space())

        # 扩容更新触发页内碎片整理（1000 -> 1500），保持 slot_id 不变
        self.assertTrue(page.update_record(s2, b"c" * 1500))
        self.assertEqual(page.get_record(s2), b"c" * 1500)
        self.assertEqual(page.get_record(s0), b"a" * 500)
        self.assertEqual(page.get_record(s1), b"B" * 1500)

        # 超出本页可容纳空间时返回 False，且原记录与全页字节均不被破坏
        before_bytes = page.to_bytes()
        self.assertFalse(page.update_record(s0, b"X" * 2000))
        self.assertEqual(page.to_bytes(), before_bytes)
        self.assertEqual(page.get_record(s0), b"a" * 500)

        # 非法槽位或已删除槽位更新应抛异常
        self.assertTrue(page.delete_record(s1))
        with self.assertRaises(DatabaseError):
            page.update_record(s1, b"y" * 10)
        with self.assertRaises(DatabaseError):
            page.update_record(99, b"y" * 10)
        with self.assertRaises(DatabaseError):
            page.update_record(s0, b"")
        with self.assertRaises(DatabaseError):
            page.update_record(s0, b"Z" * (MAX_RECORD_SIZE + 1))

    def test_serialization_next_page_id_and_codec_integration(self) -> None:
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
        page.next_page_id = 9

        r0 = encode_row(schema, (1, "小明", 92.5, True))
        r1 = encode_row(schema, (2, None, 80, False))
        s0 = page.insert_record(r0)
        s1 = page.insert_record(r1)
        self.assertEqual((s0, s1), (0, 1))

        raw = page.to_bytes()
        self.assertEqual(len(raw), PAGE_SIZE)

        restored = SlottedPage.from_bytes(raw)
        self.assertEqual(restored.page_id, 2)
        self.assertEqual(restored.next_page_id, 9)
        self.assertEqual(restored.slot_count, 2)
        self.assertEqual(restored.live_count, 2)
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
        struct.pack_into("<H", corrupted, 10, 4)
        with self.assertRaises(DatabaseError):
            SlottedPage.from_bytes(corrupted)

        # 校验槽位尺寸常量未意外偏移
        self.assertEqual(SLOT_SIZE, 4)
