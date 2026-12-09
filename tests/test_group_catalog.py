import tempfile
import unittest
from datetime import date
from pathlib import Path

from services.group_catalog import parse_catalog, save_snapshot


class CatalogTest(unittest.TestCase):
    def test_published_periods_and_duplicate_links(self):
        html = """
        <table>
          <tr><td rowspan="2">ФИб-3301-51-00</td><td>
            <a href="/reports/schedule/Group/26248_1_23112026_06122026.pdf">текущий</a>
          </td></tr>
          <tr><td><a href="/reports/schedule/Group/26248_1_09112026_22112026.pdf">старый</a></td></tr>
          <tr><td>ФИб-4301-51-00</td><td>
            <a href="https://old.vyatsu.ru/reports/schedule/Group/26892_1_23112026_06122026.pdf">текущий</a>
            <a href="/reports/schedule/Group/26892_1_23112026_06122026.pdf">дубликат</a>
          </td></tr>
        </table>
        """
        catalog = parse_catalog(html)
        self.assertEqual(catalog.academic_year, "2026-2027")
        self.assertEqual(catalog.issues, ())
        self.assertEqual(len(catalog.groups), 2)
        group = catalog.groups[0]
        self.assertEqual(group.external_id, "26248")
        self.assertEqual(group.name, "ФИб-3301-51-00")
        self.assertEqual(len(group.periods), 2)
        self.assertEqual(group.periods[0].start, date(2026, 11, 9))
        self.assertEqual(len(catalog.groups[1].periods), 1)

    def test_separate_label_and_sibling_links(self):
        html = """
        <div><p>ФИб-3301-51-00</p><p><a href="/reports/schedule/Group/26248_1_23112026_06122026.pdf">1</a></p></div>
        <p>ФИб-4301-51-00</p>
        <p><a href="/reports/schedule/Group/26892_1_23112026_06122026.pdf">2</a></p>
        """
        self.assertEqual(len(parse_catalog(html).groups), 2)

    def test_conflict_does_not_assign_wrong_group(self):
        html = """
        <table>
        <tr><td>ФИб-3301-51-00</td><td><a href="/reports/schedule/Group/26248_1_23112026_06122026.pdf">1</a></td></tr>
        <tr><td>ФИб-4301-51-00</td><td><a href="/reports/schedule/Group/26248_1_09112026_22112026.pdf">2</a></td></tr>
        <tr><td>ФИб-2301-51-00</td><td><a href="/reports/schedule/Group/11111_1_23112026_06122026.pdf">3</a></td></tr>
        </table>
        """
        catalog = parse_catalog(html)
        self.assertEqual([g.external_id for g in catalog.groups], ["11111"])
        self.assertTrue(catalog.issues)
        with tempfile.TemporaryDirectory() as directory:
            previous = Path(directory) / "2026-2027.json"
            previous.write_text("previous", encoding="utf-8")
            path = save_snapshot(catalog, directory)
            self.assertEqual(path.name, "partial.json")
            self.assertEqual(previous.read_text(encoding="utf-8"), "previous")

    def test_empty_or_foreign_links_rejected(self):
        with self.assertRaises(ValueError):
            parse_catalog('<a href="https://example.com/reports/schedule/Group/1_1_23112026_06122026.pdf">ФИб-3301-51-00</a>')


if __name__ == "__main__":
    unittest.main()
