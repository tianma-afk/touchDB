"""事务存储的测试：CatalogStorage 的提交、回滚、崩溃恢复，以及缓冲池为回滚提供的支持。"""

from collections.abc import Callable
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import touchdb
from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage import RID, BufferPoolManager, CatalogStorage, DiskManager, UndoJournal
from touchdb.storage.journal import JOURNAL_FILE_NAME

STUDENTS = TableSchema(
    name="students",
    columns=(Column("id", DataType.INTEGER, nullable=False), Column("name", DataType.TEXT)),
)
COURSES = TableSchema(name="courses", columns=(Column("cid", DataType.INTEGER, nullable=False),))

# 子进程脚本：开事务、插入大量行，然后不做任何收尾直接 os._exit，模拟进程崩溃
CRASH_SCRIPT = """
import os
import sys

from touchdb.storage import CatalogStorage, UndoJournal

data_dir, crash_point = sys.argv[1], sys.argv[2]
storage = CatalogStorage(data_dir, pool_size=2, durable=False)
heap = storage.get_heap("students")
storage.begin_transaction()
for index in range(100, 200):
    heap.insert_row((index, "crashed-%d-" % index + "x" * 400))
if crash_point == "mid_transaction":
    heap.flush()
    with open(os.path.join(data_dir, "students.tdb"), "ab") as table_file:
        table_file.write(b"half written page" * 6)
    os._exit(3)
UndoJournal.finish = lambda self: os._exit(3)
storage.commit_transaction()
os._exit(4)
"""


def make_row(index: int) -> tuple[int, str]:
    """生成约 420 字节的一行，一页只放得下 9 行左右，几十行就能跨好几页。"""
    return (index, f"student-{index}-" + "x" * 400)


def read_rows(storage: CatalogStorage) -> list[tuple]:
    """按表堆顺序读出 students 表的所有行。"""
    return list(storage.get_heap("students").iter_rows())


class TransactionTestCase(unittest.TestCase):
    """提供临时数据目录，以及测试结束时自动关闭的 CatalogStorage。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.data_dir = Path(temp_dir.name)
        self.table_path = self.data_dir / "students.tdb"
        self.journal_path = self.data_dir / JOURNAL_FILE_NAME

    def open_storage(self, **options: int | bool) -> CatalogStorage:
        """默认缓冲池只有 2 页，迫使事务中途淘汰脏页；durable 默认关闭以加快测试。"""
        options.setdefault("pool_size", 2)
        options.setdefault("durable", False)
        storage = CatalogStorage(self.data_dir, **options)
        self.addCleanup(storage.close)
        return storage

    def seed_students(self, row_count: int) -> list[tuple]:
        """建好 students 表并写入 row_count 行后关闭，返回写入的行。"""
        rows = [make_row(index) for index in range(row_count)]
        with self.open_storage() as storage:
            storage.create_table(STUDENTS)
            for row in rows:
                storage.get_heap("students").insert_row(row)
        return rows

    def assert_all_raise_database_error(self, *calls: Callable[[], object]) -> None:
        """逐个调用，每个调用都必须抛出 DatabaseError。"""
        for call in calls:
            with self.assertRaises(DatabaseError):
                call()


class TestTransactionCommitAndRollback(TransactionTestCase):
    """验证事务的提交、回滚、写前日志顺序，以及各种出错路径。"""

    def test_commit_persists_after_reopen(self) -> None:
        rows = self.seed_students(10)
        with self.open_storage(durable=True) as storage:
            heap = storage.get_heap("students")
            self.assertFalse(storage.in_transaction)
            storage.begin_transaction()
            self.assertTrue(storage.in_transaction)
            self.assertTrue(self.journal_path.exists())
            heap.insert_row(make_row(100))
            heap.delete_row(RID(0, 0))
            storage.commit_transaction()
            self.assertFalse(storage.in_transaction)
            self.assertFalse(self.journal_path.exists())
        with self.open_storage(durable=True) as reopened:
            self.assertEqual(reopened.recovered_pages, 0)
            self.assertEqual(read_rows(reopened), rows[1:] + [make_row(100)])

    def test_rollback_undoes_inserts_deletes_and_new_pages(self) -> None:
        rows = self.seed_students(30)
        seeded_bytes = self.table_path.read_bytes()
        with self.open_storage() as storage:
            heap = storage.get_heap("students")
            seeded_tail_page_id = heap.tail_page_id
            seeded_page_count = heap.disk_manager.num_pages()

            storage.begin_transaction()
            for index in range(100, 140):
                heap.insert_row(make_row(index))
            for rid, _row in list(heap.iter_rows_with_rid())[:15]:
                heap.delete_row(rid)
            self.assertGreater(heap.disk_manager.num_pages(), seeded_page_count)
            storage.rollback_transaction()

            self.assertFalse(storage.in_transaction)
            self.assertFalse(self.journal_path.exists())
            self.assertEqual(self.table_path.read_bytes(), seeded_bytes)
            self.assertEqual(read_rows(storage), rows)
            self.assertEqual(heap.tail_page_id, seeded_tail_page_id)
            self.assertEqual(heap.disk_manager.num_pages(), seeded_page_count)
            self.assertEqual(storage.stats()["pinned_pages"], 0)

            # 回滚之后表还能继续读写，并且能提交
            heap.insert_row(make_row(200))
            storage.begin_transaction()
            heap.insert_row(make_row(201))
            storage.commit_transaction()
        with self.open_storage() as reopened:
            self.assertEqual(read_rows(reopened), rows + [make_row(200), make_row(201)])

    def test_rollback_returns_reused_free_page_to_free_list(self) -> None:
        # 表是在同一个会话里新建的，顺便验证 create_table 建出的表堆也挂着日志；
        # 开始事务前插入的行还没落盘，BEGIN 会先刷盘，所以回滚后这些行仍然在
        storage = self.open_storage()
        storage.create_table(STUDENTS)
        heap = storage.get_heap("students")
        rows = [make_row(index) for index in range(10)]
        for row in rows:
            heap.insert_row(row)
        spare_page_id = heap.disk_manager.allocate_page()
        heap.disk_manager.deallocate_page(spare_page_id)
        seeded_tail_page_id = heap.tail_page_id

        # 回滚后空闲页要重新变回空闲，再开一个事务时才能再次被复用
        for _attempt in range(2):
            storage.begin_transaction()
            for index in range(100, 120):
                heap.insert_row(make_row(index))
            self.assertEqual(heap.disk_manager.free_pages, set())
            storage.rollback_transaction()
            self.assertEqual(heap.disk_manager.free_pages, {spare_page_id})
            self.assertEqual(heap.disk_manager.num_pages(), spare_page_id + 1)
            self.assertEqual(heap.tail_page_id, seeded_tail_page_id)
            self.assertEqual(read_rows(storage), rows)

    def test_dirty_pages_evicted_during_transaction_are_restored(self) -> None:
        rows = self.seed_students(30)
        seeded_bytes = self.table_path.read_bytes()
        with self.open_storage() as storage:
            heap = storage.get_heap("students")
            storage.begin_transaction()
            for rid, row in list(heap.iter_rows_with_rid()):
                heap.update_row(rid, (row[0], row[1].replace("student", "changed")))
            # 缓冲池只有 2 页，更新途中脏页被淘汰并写进了数据文件，而事务还没有提交
            self.assertNotEqual(self.table_path.read_bytes(), seeded_bytes)
            storage.rollback_transaction()
            self.assertEqual(self.table_path.read_bytes(), seeded_bytes)
            self.assertEqual(read_rows(storage), rows)

    def test_commit_syncs_journal_before_data_and_flush_syncs_journal_once(self) -> None:
        self.seed_students(20)
        seeded_bytes = self.table_path.read_bytes()
        file_bytes_at_each_fsync: list[bytes] = []
        real_fsync = os.fsync

        def spy_fsync(file_descriptor: int) -> None:
            file_bytes_at_each_fsync.append(self.table_path.read_bytes())
            real_fsync(file_descriptor)

        with self.open_storage(pool_size=64, durable=True) as storage:
            storage.create_table(COURSES)
            heap = storage.get_heap("students")
            storage.begin_transaction()
            storage.get_heap("courses").insert_row((1,))
            for page_id in (0, 1, 2):
                heap.delete_row(RID(page_id, 0))
            with mock.patch("touchdb.storage.journal.os.fsync", spy_fsync):
                storage.commit_transaction()

            # 事务内直接刷表堆：三个脏页的旧镜像先批量记入日志，日志只 fsync 一次
            storage.begin_transaction()
            for page_id in (0, 1, 2):
                heap.delete_row(RID(page_id, 1))
            with mock.patch("touchdb.storage.journal.os.fsync") as fake_fsync:
                heap.flush()
            self.assertEqual(fake_fsync.call_count, 1)
            storage.rollback_transaction()

        # 提交共 3 次 fsync：第一次是日志（两张表的旧镜像合并成一次），此刻数据文件还没动；
        # 之后每个数据文件各一次，此刻数据页已写完
        self.assertEqual(len(file_bytes_at_each_fsync), 3)
        self.assertEqual(file_bytes_at_each_fsync[0], seeded_bytes)
        self.assertNotEqual(file_bytes_at_each_fsync[1], seeded_bytes)

    def test_invalid_transaction_calls_raise_database_error(self) -> None:
        self.seed_students(3)
        with self.assertRaises(DatabaseError):
            CatalogStorage(self.data_dir, durable="yes")
        storage = self.open_storage()
        self.assert_all_raise_database_error(
            storage.commit_transaction, storage.rollback_transaction
        )

        storage.begin_transaction()
        self.assert_all_raise_database_error(
            storage.begin_transaction,
            lambda: storage.create_table(COURSES),
            lambda: storage.drop_table("students"),
        )
        self.assertTrue(storage.in_transaction)
        storage.rollback_transaction()
        storage.create_table(COURSES)
        self.assertTrue(storage.drop_table("courses"))

    def test_failed_commit_is_rolled_back_and_storage_stays_usable(self) -> None:
        rows = self.seed_students(20)
        storage = self.open_storage(durable=True)
        heap = storage.get_heap("students")
        sync_fails = mock.patch.object(
            DiskManager, "sync", side_effect=DatabaseError("disk failure")
        )
        restore_fails = mock.patch(
            "touchdb.storage.catalog_storage.restore_from_journal",
            side_effect=DatabaseError("restore failure"),
        )

        storage.begin_transaction()
        heap.insert_row(make_row(100))
        with sync_fails, self.assertRaisesRegex(DatabaseError, "rolled back"):
            storage.commit_transaction()
        self.assertFalse(storage.in_transaction)
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(read_rows(storage), rows)

        # 提交失败后回滚也失败：事务和日志都保留着，故障排除后 close 会再回滚一次
        storage.begin_transaction()
        heap.insert_row(make_row(101))
        with sync_fails, restore_fails:
            with self.assertRaisesRegex(DatabaseError, "disk failure.*restore failure"):
                storage.commit_transaction()
        self.assertTrue(storage.in_transaction)
        self.assertTrue(self.journal_path.exists())
        # 回滚没完成时缓存页也已经丢弃，之后不会再被写回数据文件
        self.assertEqual(storage.stats()["cached_pages"], 0)
        storage.close()
        self.assertFalse(self.journal_path.exists())
        with self.open_storage() as reopened:
            self.assertEqual(reopened.recovered_pages, 0)
            self.assertEqual(read_rows(reopened), rows)

    def test_storage_stops_when_journal_cannot_be_deleted(self) -> None:
        rows = self.seed_students(20)
        storage = self.open_storage()
        storage.begin_transaction()
        storage.get_heap("students").insert_row(make_row(100))
        with mock.patch.object(
            UndoJournal, "_delete_journal_file", side_effect=DatabaseError("file is locked")
        ):
            with self.assertRaisesRegex(DatabaseError, "file is locked"):
                storage.commit_transaction()
        # 日志还留在磁盘上，继续使用会让下次启动的恢复把之后的改动一并回滚，所以存储已被关闭
        with self.assertRaises(DatabaseError):
            storage.list_tables()
        self.assertTrue(self.journal_path.exists())
        with self.open_storage() as recovered:
            self.assertGreater(recovered.recovered_pages, 0)
            self.assertEqual(read_rows(recovered), rows)

    def test_close_rolls_back_unfinished_transaction(self) -> None:
        rows = self.seed_students(20)
        seeded_bytes = self.table_path.read_bytes()
        storage = self.open_storage()
        storage.begin_transaction()
        for index in range(100, 120):
            storage.get_heap("students").insert_row(make_row(index))
        storage.close()
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(self.table_path.read_bytes(), seeded_bytes)
        with self.open_storage() as reopened:
            self.assertEqual(reopened.recovered_pages, 0)
            self.assertEqual(read_rows(reopened), rows)


class TestCrashRecovery(TransactionTestCase):
    """验证进程在事务里崩溃后，下次启动 CatalogStorage 会按日志回滚。"""

    def crash_in_child_process(self, crash_point: str) -> None:
        """起一个子进程，让它在指定位置用 os._exit 退出，不做任何收尾。"""
        # 让子进程一定导入当前被测试的 touchdb 源码
        source_dir = str(Path(touchdb.__file__).resolve().parent.parent)
        result = subprocess.run(
            [sys.executable, "-c", CRASH_SCRIPT, str(self.data_dir), crash_point],
            env=dict(os.environ, PYTHONPATH=source_dir),
            capture_output=True,
            text=True,
            timeout=120,
        )
        # 返回码 3 说明脚本按预期走到了崩溃点；其他返回码说明脚本自己出了错
        self.assertEqual(result.returncode, 3, result.stderr)

    def check_recovery_after_crash(self, crash_point: str) -> None:
        rows = self.seed_students(20)
        seeded_bytes = self.table_path.read_bytes()
        self.crash_in_child_process(crash_point)
        self.assertTrue(self.journal_path.exists())
        self.assertNotEqual(self.table_path.read_bytes(), seeded_bytes)

        with self.open_storage() as recovered:
            self.assertGreater(recovered.recovered_pages, 0)
            self.assertEqual(read_rows(recovered), rows)
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(self.table_path.read_bytes(), seeded_bytes)
        with self.open_storage() as reopened:
            self.assertEqual(reopened.recovered_pages, 0)

    def test_crash_in_middle_of_transaction(self) -> None:
        # 脏页已被淘汰并刷进数据文件，文件尾部还留着写了一半的页
        self.check_recovery_after_crash("mid_transaction")

    def test_crash_after_data_written_but_before_journal_deleted(self) -> None:
        # 数据页已经全部写完，但提交点（删除日志）还没到，所以仍然要回滚
        self.check_recovery_after_crash("commit_point")


class TestBufferPoolRollbackSupport(TransactionTestCase):
    """验证缓冲池为回滚提供的脏页查询与整体丢弃。"""

    def test_dirty_page_ids_and_discard_all_pages(self) -> None:
        disk_manager = DiskManager(self.data_dir / "pool.tdb")
        self.addCleanup(disk_manager.close)
        pool = BufferPoolManager(disk_manager, pool_size=4)
        for _ in range(3):
            pool.new_page()
        pool.unpin_page(1, is_dirty=True)
        # 0 号和 2 号页仍被 pin 着，脏页列表里也要有它们
        self.assertEqual(pool.dirty_page_ids(), [0, 1, 2])
        pool.flush_page(1)
        self.assertEqual(pool.dirty_page_ids(), [0, 2])

        write_count = disk_manager.write_count
        pool.discard_all_pages()
        # 被 pin 的页也被丢弃了，并且没有把脏页写回磁盘
        self.assertEqual(pool.stats()["cached_pages"], 0)
        self.assertEqual(disk_manager.write_count, write_count)


if __name__ == "__main__":
    unittest.main()
