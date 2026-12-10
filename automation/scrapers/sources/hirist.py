"""
Hirist public job-listing scraper (BE-69).

The parser is fixture-friendly and does not attempt to bypass authentication,
CAPTCHAs, or protected content.
"""

from html.parser import HTMLParser
import json
import re
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urljoin

import requests

from automation.scrapers.base import (
    AccessDeniedError,
    BaseScraper,
    NetworkTimeoutError,
    RateLimitedError,
)
from automation.scrapers.normalizer import normalize_experience
from automation.scrapers.registry import register_scraper


class _Node:
    def __init__(
        self,
        tag: str = "",
        attrs: Optional[Dict[str, str]] = None,
        parent: Optional["_Node"] = None,
    ) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.parent = parent
        self.children: List[Any] = []

    def text(self) -> str:
        parts: List[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                parts.append(child.text())
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def descendants(self) -> Iterable["_Node"]:
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.descendants()

    def has_class(self, *needles: str) -> bool:
        classes = set(self.attrs.get("class", "").lower().split())
        return any(needle.lower() in " ".join(classes) for needle in needles)


class _DOMParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.current = self.root
        self.scripts: List[Dict[str, str]] = []
        self._script_node: Optional[_Node] = None

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        attrs_dict = {key.lower(): value or "" for key, value in attrs}
        node = _Node(tag.lower(), attrs_dict, self.current)
        self.current.children.append(node)
        if tag.lower() not in {"area", "base", "br", "hr", "img", "input", "link", "meta"}:
            self.current = node

    def handle_endtag(self, tag: str) -> None:
        if self._script_node is not None and self.current is self._script_node and tag.lower() == "script":
            self._script_node = None
        while self.current is not self.root:
            if self.current.tag == tag.lower():
                self.current = self.current.parent
                break
            self.current = self.current.parent

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.current.children.append(data)


class HiristScraper(BaseScraper):
    """Scrape public Hirist job listings into the platform lead format."""

    def __init__(
        self,
        source_id: str = "hirist",
        base_url: str = "https://www.hirist.tech/jobs",
        snapshot_dir: str = "snapshots",
    ) -> None:
        super().__init__(source_id, base_url, snapshot_dir)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (compatible; AI-Powered-CRM-Outreach/1.0; "
                    "+https://github.com/SriGowri20/AI-Powered-CRM-and-Outreach-Automation-Platform)"
                ),
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-IN,en;q=0.9",
            }
        )

    def fetch(self, url: str) -> str:
        try:
            response = self.session.get(url, timeout=20)
        except requests.Timeout as exc:
            raise NetworkTimeoutError(str(exc)) from exc
        except requests.RequestException as exc:
            raise NetworkTimeoutError(str(exc)) from exc

        if response.status_code == 429:
            raise RateLimitedError("Hirist returned HTTP 429")
        if response.status_code == 403:
            raise AccessDeniedError("Hirist returned HTTP 403")
        response.raise_for_status()
        return response.text

    def parse(self, content: str) -> List[Dict[str, Any]]:
        if not content or not content.strip():
            return []

        json_records = self._parse_json_ld(content)
        if json_records:
            return json_records

        parser = _DOMParser()
        parser.feed(content)

        cards = self._find_cards(parser.root)
        if not cards:
            cards = self._find_cards_by_link(parser.root)

        results: List[Dict[str, Any]] = []
        seen_urls = set()
        for card in cards:
            record = self._parse_card(card)
            if not record:
                continue
            source_url = record["source_url"]
            if source_url in seen_urls:
                continue
            seen_urls.add(source_url)
            results.append(record)
        return results

    def _parse_json_ld(self, content: str) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for match in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            content,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            try:
                payload = json.loads(match.group(1))
            except (json.JSONDecodeError, TypeError):
                continue

            objects = payload if isinstance(payload, list) else payload.get("@graph", [payload])
            for item in objects if isinstance(objects, list) else []:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("@type", "")
                if isinstance(item_type, list):
                    is_job = "JobPosting" in item_type
                else:
                    is_job = item_type == "JobPosting"
                if not is_job:
                    continue
                record = self._record_from_json_ld(item)
                if record:
                    results.append(record)
        return results

    def _record_from_json_ld(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        title = self._clean(item.get("title"))
        organization = item.get("hiringOrganization")
        if isinstance(organization, dict):
            organization_name = self._clean(organization.get("name"))
        else:
            organization_name = self._clean(organization)

        description = self._clean(item.get("description"))
        location = ""
        job_location = item.get("jobLocation")
        if isinstance(job_location, dict):
            address = job_location.get("address")
            location = self._clean(address.get("addressLocality") if isinstance(address, dict) else address)
        elif isinstance(job_location, list) and job_location:
            first_location = job_location[0]
            if isinstance(first_location, dict):
                address = first_location.get("address")
                location = self._clean(address.get("addressLocality") if isinstance(address, dict) else address)

        experience_text = self._clean(item.get("experienceRequirements"))
        if not experience_text:
            description_match = re.search(
                r"(\d+\s*(?:-|to)\s*\d+\s*(?:\+?\s*)?(?:yrs?|years?)"
                r"|\d+\s*(?:\+?\s*)?(?:yrs?|years?)",
                description,
                flags=re.IGNORECASE,
            )
            experience_text = description_match.group(1) if description_match else ""
        experience = normalize_experience(experience_text)

        salary_text = ""
        base_salary = item.get("baseSalary")
        if isinstance(base_salary, dict):
            value = base_salary.get("value")
            if isinstance(value, dict):
                salary_text = self._clean(
                    f"{value.get('minValue', '')}-{value.get('maxValue', '')} "
                    f"{base_salary.get('currency', '')}"
                )
            else:
                salary_text = self._clean(f"{value} {base_salary.get('currency', '')}")
        elif base_salary:
            salary_text = self._clean(base_salary)

        source_url = self._clean(item.get("url") or item.get("identifier"))
        if source_url:
            source_url = urljoin(self.base_url, source_url)
        if not title or not source_url:
            return None

        return {
            "organization_name": organization_name,
            "title": title,
            "description": description,
            "experience_min": experience[0] if experience else None,
            "experience_max": experience[1] if experience else None,
            "salary_text": salary_text,
            "location": location,
            "source_url": source_url,
            "source_name": "hirist",
        }

    def _find_cards(self, root: _Node) -> List[_Node]:
        card_nodes: List[_Node] = []
        card_terms = (
            "job-card", "job-item", "job-listing", "job-list",
            "job-card-wrapper", "hirist-card", "job-result",
        )
        for node in root.descendants():
            class_text = " ".join(node.attrs.get("class", "").lower().split())
            if node.tag in {"article", "li"} or any(term in class_text for term in card_terms):
                if node.tag in {"article", "li"} or "job" in class_text:
                    card_nodes.append(node)
        return card_nodes

    def _find_cards_by_link(self, root: _Node) -> List[_Node]:
        cards: List[_Node] = []
        for node in root.descendants():
            if node.tag != "a":
                continue
            href = node.attrs.get("href", "")
            if re.search(r"/(?:job|jobs|j)/", href, flags=re.IGNORECASE):
                parent = node.parent
                if parent is not None:
                    cards.append(parent)
        return cards

    def _parse_card(self, card: _Node) -> Optional[Dict[str, Any]]:
        title_node = self._find_node(
            card,
            tags={"h1", "h2", "h3", "h4"},
            class_terms=("title", "job-name", "position"),
        )
        title = self._clean(title_node.text()) if title_node else ""

        title_link = self._find_node(card, tags={"a"}, class_terms=("title", "job-name"))
        if not title_link:
            title_link = self._find_node(card, tags={"a"}, class_terms=())
        source_url = ""
        if title_link:
            source_url = urljoin(self.base_url, title_link.attrs.get("href", "") or title_link.attrs.get("data-url", ""))
        if not source_url:
            source_url = self._clean(card.attrs.get("data-url") or card.attrs.get("href"))
            if source_url:
                source_url = urljoin(self.base_url, source_url)

        organization_node = self._find_node(
            card,
            tags={"a", "span", "div", "p"},
            class_terms=("company", "organization", "employer", "org"),
        )
        organization_name = self._clean(organization_node.text()) if organization_node else ""

        location_node = self._find_node(
            card,
            tags={"span", "div", "p", "li"},
            class_terms=("location", "place", "city"),
        )
        location = self._clean(location_node.text()) if location_node else ""

        salary_node = self._find_node(
            card,
            tags={"span", "div", "p", "li"},
            class_terms=("salary", "ctc", "compensation", "pay"),
        )
        salary_text = self._clean(salary_node.text()) if salary_node else ""

        experience_node = self._find_node(
            card,
            tags={"span", "div", "p", "li"},
            class_terms=("experience", "exp", "yoe"),
        )
        experience_text = self._clean(experience_node.text()) if experience_node else ""

        description_node = self._find_node(
            card,
            tags={"div", "p", "section", "span"},
            class_terms=("description", "summary", "details", "skills"),
        )
        description = self._clean(description_node.text()) if description_node else ""

        card_text = card.text()
        if not title:
            title_match = re.search(
                r"(?:title|position)[\"'>:\s]*([A-Za-z][^<\n]{2,80})",
                card_text,
                flags=re.IGNORECASE,
            )
            title = self._clean(title_match.group(1)) if title_match else ""
        if not organization_name:
            organization_name = self._extract_labeled_value(card_text, "company")
        if not location:
            location_match = re.search(
                r"(?i)\b(?:location|city)\s*[:\-]\s*([A-Za-z][A-Za-z ,/-]{1,50})",
                card_text,
            )
            location = self._clean(location_match.group(1)) if location_match else ""
        if not salary_text:
            salary_match = re.search(
                r"(₹\s*[\d,.]+(?:\s*(?:-|\bto\b)\s*₹?\s*[\d,.]+)?(?:\s*(?:LPA|lakh|lakhs|k|crore))?"
                r"|(?:\d+(?:\.\d+)?)\s*(?:-|to)\s*(?:\d+(?:\.\d+)?)\s*(?:LPA|Lakh|Lakhs))",
                card_text,
                flags=re.IGNORECASE,
            )
            salary_text = self._clean(salary_match.group(0)) if salary_match else ""
        if not experience_text:
            experience_match = re.search(
                r"\b(?:0\s*[-–to]+\s*2|[0-2]\s*[-–to]+\s*[0-9]+|"
                r"[0-9]+\s*(?:\+)?\s*(?:yrs?|years?))\b",
                card_text,
                flags=re.IGNORECASE,
            )
            experience_text = experience_match.group(0) if experience_match else ""
        if not description:
            description = card_text

        experience = normalize_experience(experience_text)
        if not title or not source_url:
            return None

        return {
            "organization_name": organization_name,
            "title": title,
            "description": description,
            "experience_min": experience[0] if experience else None,
            "experience_max": experience[1] if experience else None,
            "salary_text": salary_text,
            "location": location,
            "source_url": source_url,
            "source_name": "hirist",
        }

    def _find_node(
        self,
        node: _Node,
        tags: set,
        class_terms: tuple,
    ) -> Optional[_Node]:
        candidates: List[_Node] = []
        for descendant in node.descendants():
            if descendant.tag not in tags:
                continue
            class_text = " ".join(descendant.attrs.get("class", "").lower().split())
            if not class_terms or any(term in class_text for term in class_terms):
                candidates.append(descendant)
        for descendant in node.descendants():
            if descendant.tag not in tags:
                continue
            text = descendant.text()
            if text:
                if not class_terms:
                    return descendant
        return candidates[0] if candidates else None

    def _extract_labeled_value(self, text: str, label: str) -> str:
        match = re.search(
            rf"\b{re.escape(label)}\s*[:\-]\s*([A-Za-z][A-Za-z0-9 .&/-]{{1,80}})",
            text,
            flags=re.IGNORECASE,
        )
        return self._clean(match.group(1)) if match else ""

    @staticmethod
    def _clean(value: Any) -> str:
        if value is None:
            return ""
        return re.sub(r"\s+", " ", str(value)).strip()


register_scraper("hirist", HiristScraper)
