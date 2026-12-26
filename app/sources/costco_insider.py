"""Automated RSS + Coupon Book page-scan OCR source (graceful degradation)."""

from __future__ import annotations

import shutil
import sqlite3
import xml.etree.ElementTree as ET
from datetime import date

import httpx
from bs4 import BeautifulSoup

from app.models import DealCreateRequest
from app.repositories import upsert_keyword_observation, upsert_price_observation
from app.services.coupon_ocr import scan_coupon_book_post
from app.sources.base import SourceResult
from app.sources.manual_deals import detect_date_range, parse_deals_text

_USER_AGENT = "CostcoAdjust/0.2 (self-hosted personal price-adjustment tracker)"


class CouponFeedSource:
    name = "coupon_feed"
    display_name = "Costco Insider Coupon Book & Weekly OCR Sync"

    def __init__(self, feed_urls: list[str], enabled: bool = True) -> None:
        self.feed_urls = feed_urls
        self.enabled = enabled

    def fetch(self, today: date) -> SourceResult:
        return self.fetch_and_store(conn=None, today=today, now_iso=today.isoformat())

    def fetch_and_store(
        self,
        conn: sqlite3.Connection | None,
        today: date,
        now_iso: str,
    ) -> SourceResult:
        if not self.enabled:
            return SourceResult(
                source_name=self.name,
                status="disabled",
                message="Disabled in Settings.",
            )
        if not self.feed_urls:
            return SourceResult(
                source_name=self.name,
                status="disabled",
                message="No feed URLs configured.",
            )

        collected: list[DealCreateRequest] = []
        notes: list[str] = []
        any_ok = False
        coupon_posts: list[tuple[str, str, str, str, str]] = []

        for url in self.feed_urls:
            try:
                resp = httpx.get(
                    url,
                    headers={"User-Agent": _USER_AGENT},
                    timeout=12,
                    follow_redirects=True,
                )
                resp.raise_for_status()
                any_ok = True
                deals, posts = _parse_rss_xml(resp.text, today, url)
                collected.extend(deals)
                coupon_posts.extend(posts)
            except Exception as exc:
                notes.append(f"{url}: {type(exc).__name__} ({str(exc)[:100]})")

        if not any_ok:
            return SourceResult(
                source_name=self.name,
                status="degraded",
                message="Feed unreachable — existing deals remain active. " + "; ".join(notes),
            )

        exact_saved = 0
        keyword_saved = 0
        pages_scanned = 0
        pages_cached = 0

        if conn is not None:
            for d in collected:
                try:
                    upsert_price_observation(conn, d, now_iso)
                    exact_saved += 1
                except ValueError:
                    continue

            # Scan the newest active coupon book + newest weekly post via local Tesseract OCR
            if shutil.which("tesseract"):
                targets = _select_posts_to_scan(coupon_posts, today)
                for title, link, start_dt, end_dt, src_kind in targets:
                    cards, scanned, cached = scan_coupon_book_post(
                        conn=conn,
                        post_url=link,
                        post_title=title,
                        source=src_kind,
                        fallback_start=start_dt,
                        fallback_end=end_dt,
                        today=today,
                        now_iso=now_iso,
                    )
                    pages_scanned += scanned
                    pages_cached += cached
                    for card in cards:
                        if card.item_numbers:
                            for num in card.item_numbers:
                                upsert_price_observation(
                                    conn,
                                    DealCreateRequest(
                                        item_number=num,
                                        item_name=card.title,
                                        source=src_kind,
                                        promo_type="amount_off",
                                        discount_amount=card.discount_amount,
                                        promo_start=card.promo_start,
                                        promo_end=card.promo_end,
                                        quantity_limit=card.quantity_limit,
                                        source_url=card.page_url,
                                        notes=(
                                            "Auto-extracted (Multi-offer box — verify exact discount on scan)"
                                            if card.multi_offer
                                            else "Auto-extracted via Coupon Book OCR"
                                        ),
                                    ),
                                    now_iso,
                                )
                                exact_saved += 1
                        elif card.keywords:
                            upsert_keyword_observation(
                                conn,
                                item_name=card.title,
                                keywords=card.keywords,
                                discount_amount=card.discount_amount,
                                promo_start=card.promo_start,
                                promo_end=card.promo_end,
                                source=src_kind,
                                source_url=card.page_url,
                                notes="Auto-extracted (Item numbers vary — verify scan)",
                                now_iso=now_iso,
                                quantity_limit=card.quantity_limit,
                            )
                            keyword_saved += 1

        total_saved = exact_saved + keyword_saved
        if shutil.which("tesseract"):
            msg = (
                f"Active! Scanned {pages_scanned} new page(s) ({pages_cached} cached) · "
                f"saved {exact_saved} item-# deal(s) + {keyword_saved} multi-size/brand deal(s)."
            )
        else:
            msg = (
                f"Feed reachable ({len(coupon_posts)} post(s)). Install tesseract-ocr to auto-scan "
                "coupon-book page images."
            )

        return SourceResult(
            source_name=self.name,
            status="ok",
            message=msg,
            deals=collected if conn is None else [],
        )


def _select_posts_to_scan(
    posts: list[tuple[str, str, str, str, str]], today: date
) -> list[tuple[str, str, str, str, str]]:
    """Prioritize current/upcoming Coupon Book + latest weekly coupons (avoid scraping old archives)."""
    selected: list[tuple[str, str, str, str, str]] = []
    books = [p for p in posts if "coupon book" in p[0].lower()]
    weekly = [p for p in posts if "coupon book" not in p[0].lower()]
    for p in books[:2]:
        try:
            if date.fromisoformat(p[3]) >= today:
                selected.append(p)
        except ValueError:
            selected.append(p)
    if not selected and books:
        selected.append(books[0])
    for p in weekly[:1]:
        try:
            if date.fromisoformat(p[3]) >= today:
                selected.append(p)
        except ValueError:
            continue
    return selected


def _parse_rss_xml(
    xml_text: str, today: date, feed_url: str
) -> tuple[list[DealCreateRequest], list[tuple[str, str, str, str, str]]]:
    deals: list[DealCreateRequest] = []
    posts: list[tuple[str, str, str, str, str]] = []
    root = ET.fromstring(xml_text)

    for item in root.findall(".//item")[:15]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or feed_url).strip()
        desc = item.findtext("description") or ""
        encoded = ""
        for child in item:
            if child.tag.endswith("encoded") and child.text:
                encoded = child.text
                break

        blob_html = f"{title}\n{desc}\n{encoded}"
        title_l = title.lower()
        if not any(k in title_l for k in ("coupon", "hot buy", "instant savings", "member-only", "savings")):
            continue

        plain = BeautifulSoup(blob_html, "html.parser").get_text("\n")
        start_dt, end_dt = detect_date_range(plain, today)
        src_kind = "hot_buys" if "hot buy" in title_l else "coupon_book"
        posts.append((title, link, start_dt, end_dt, src_kind))

        parsed, _ = parse_deals_text(
            plain,
            today=today,
            source=src_kind,
            promo_start=start_dt,
            promo_end=end_dt,
        )
        for d in parsed:
            d.source_url = link
            deals.append(d)

    return deals, posts
