from pathlib import Path

from automation.scrapers.base import BaseScraper
from automation.scrapers.registry import get_scraper_class, register_scraper
from automation.scrapers.sources.hirist import HiristScraper


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "hirist_sample.html"


def test_hirist_scraper_contract():
    assert issubclass(HiristScraper, BaseScraper)


def test_hirist_parse_offline_fixture():
    content = FIXTURE_PATH.read_text(encoding="utf-8")
    scraper = HiristScraper()

    records = scraper.parse(content)

    assert len(records) == 1
    record = records[0]
    assert record["organization_name"] == "Nova Systems"
    assert record["title"] == "Python Developer"
    assert record["description"] == "Build backend APIs and data pipelines."
    assert record["experience_min"] == 0
    assert record["experience_max"] == 2
    assert record["salary_text"] == "Rs. 4 - 8 LPA"
    assert record["location"] == "Bangalore"
    assert record["source_url"].endswith("/jobs/python-developer")
    assert record["source_name"] == "hirist"


def test_hirist_is_registered():
    register_scraper("hirist", HiristScraper)
