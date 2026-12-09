import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services import catalog_sync
from services.group_catalog import CatalogGroup, GroupCatalog, PublishedPeriod


class CatalogSyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_daily_run_uses_cached_history_and_continues_after_failure(self):
        past = PublishedPeriod(1, date(2000, 9, 1), date(2000, 9, 14), "old")
        future = PublishedPeriod(2, date(2099, 2, 1), date(2099, 2, 14), "new")
        catalog = GroupCatalog((
            CatalogGroup("1", "ФИб-1301-51-00", (past, future)),
            CatalogGroup("2", "ФИб-2301-51-00", (future,)),
            CatalogGroup("3", "ФИб-3301-51-00", (future,)),
        ), (), "2098-2099")
        groups = [SimpleNamespace(id=n, external_id=str(n), is_active=True) for n in range(1, 4)]
        update = AsyncMock(side_effect=[RuntimeError("download failed"), None, []])
        with tempfile.TemporaryDirectory() as directory:
            with patch.multiple(catalog_sync, REPORT_DIR=Path(directory),
                                LAST_REPORT=Path(directory) / "last_report.json", REQUEST_PAUSE=0), \
                    patch.object(catalog_sync, "fetch_catalog", return_value=catalog), \
                    patch.object(catalog_sync, "save_snapshot"), \
                    patch.object(catalog_sync, "_prepare", return_value=(groups, 2, 1)), \
                    patch.object(catalog_sync, "_known_history", side_effect=[{(past.start, past.end)}, set(), set()]), \
                    patch.object(catalog_sync, "_mark_checked"):
                report = await catalog_sync.run(None, update, full_history=False)
                self.assertTrue(report.finished)
                self.assertEqual(update.await_count, 3)
                self.assertEqual([g.status for g in report.groups], ["Частично", "Успешно", "Успешно"])
                self.assertEqual(report.groups[0].cached, 1)
                self.assertEqual(report.groups[1].unchanged, 1)
                self.assertEqual(report.groups[2].saved, 1)
                summary, content = catalog_sync.last_report()
                self.assertIn("Успешно: 2", summary)
                self.assertIn("download failed", content.decode("utf-8-sig"))


    async def test_manual_modes_select_only_requested_periods(self):
        past = PublishedPeriod(1, date(2000, 9, 1), date(2000, 9, 14), "old")
        future = PublishedPeriod(2, date(2099, 2, 1), date(2099, 2, 14), "new")
        later = PublishedPeriod(2, date(2099, 2, 15), date(2099, 2, 28), "latest")
        catalog = GroupCatalog((
            CatalogGroup("1", "A", (later, past, future)),
            CatalogGroup("2", "B", (past,)),
        ), (), "2098-2099")
        groups = [SimpleNamespace(id=n, external_id=str(n), is_active=True) for n in (1, 2)]
        cases = {
            "latest": [later, past],
            "current": [later, future],
            "all": [later, future, past, past],
            "catalog": [],
        }
        for mode, expected in cases.items():
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                update = AsyncMock(return_value=[])
                with patch.multiple(catalog_sync, REPORT_DIR=Path(directory),
                                    LAST_REPORT=Path(directory) / "last_report.json", REQUEST_PAUSE=0), \
                        patch.object(catalog_sync, "fetch_catalog", return_value=catalog), \
                        patch.object(catalog_sync, "save_snapshot"), \
                        patch.object(catalog_sync, "_prepare", return_value=(groups, 2, 0)) as prepare, \
                        patch.object(catalog_sync, "_known_history") as history, \
                        patch.object(catalog_sync, "_mark_checked") as checked:
                    report = await catalog_sync.run(None, update, full_history=True, period_mode=mode)
                    self.assertTrue(report.finished)
                    self.assertEqual(report.period_mode, mode)
                    self.assertEqual(len(report.groups), 2)
                    self.assertEqual(sum(g.total for g in report.groups), len(expected))
                    self.assertEqual([c.kwargs["published"] for c in update.await_args_list], expected)
                    prepare.assert_called_once_with(
                        catalog, False, mode == "catalog"
                    )
                    history.assert_not_called()
                    if mode in ("catalog", "latest"):
                        checked.assert_not_called()
                    if mode == "catalog":
                        self.assertEqual([g.status for g in report.groups], ["Успешно", "Успешно"])
                    if mode == "current":
                        self.assertEqual(report.groups[1].status, "Нет выбранных периодов")
                    self.assertIn(catalog_sync.PERIOD_MODE_LABELS[mode], report.summary())

    async def test_unknown_mode_is_rejected_before_fetching(self):
        with patch.object(catalog_sync, "fetch_catalog") as fetch:
            with self.assertRaises(ValueError):
                await catalog_sync.run(None, AsyncMock(), full_history=True, period_mode="bad")
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
