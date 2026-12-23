"""Discover the official department/period HTML links, without guessing URLs."""

import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from models.teacher import PublishedTeacherPeriod

CATALOG_URL = "https://old.vyatsu.ru/studentu-1/spravochnaya-informatsiya/teacher.html"
_LINK = re.compile(
    r"^/reports/schedule/prepod/(\d{1,20})_([12])_(\d{8})_(\d{8})\.html$", re.I
)


def parse_catalog(html: bytes | str) -> list[PublishedTeacherPeriod]:
    soup = BeautifulSoup(html, "html.parser")
    result = {}
    blocks = soup.select(".listPeriod")
    if not blocks:
        raise ValueError("Teacher catalog: department list not found")
    for block in blocks:
        label = block.find_previous_sibling("div", class_="kafPeriod")
        if label is None:
            raise ValueError("Teacher catalog: department label missing")
        name = " ".join(label.get_text(" ", strip=True).split())
        count = 0
        for anchor in block.select("a[href]"):
            url = urljoin(CATALOG_URL, anchor["href"])
            parts = urlsplit(url)
            if not parts.path.lower().endswith(".html"):
                continue
            m = _LINK.fullmatch(parts.path)
            if (
                not m
                or parts.scheme != "https"
                or parts.netloc != "old.vyatsu.ru"
                or parts.query
                or parts.fragment
            ):
                raise ValueError(f"Teacher catalog: unexpected link {url}")
            dept, _, start, end = m.groups()
            start = datetime.strptime(start, "%d%m%Y").date()
            end = datetime.strptime(end, "%d%m%Y").date()
            if not name or not 0 <= (end - start).days <= 13:
                raise ValueError(f"Teacher catalog: invalid period {url}")
            key = (dept, start, end)
            period = PublishedTeacherPeriod(dept, name, start, end, url)
            if key in result and result[key] != period:
                raise ValueError(f"Teacher catalog: conflicting period {url}")
            result[key] = period
            count += 1
        if not count:
            raise ValueError(f"Teacher catalog: no periods for {name}")
    return sorted(result.values(), key=lambda p: (p.start, p.department_id))
