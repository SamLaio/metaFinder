from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from metafinder.models import BookCandidate, BookMetadata
from metafinder.normalize import clean_description, clean_text, clean_title, extract_labeled_isbns, normalize_isbn, normalize_publisher, short_tags, split_people
from metafinder.series import infer_series_from_title
from metafinder.source_rules import source_info as _source_info, source_rule_for_url
from metafinder.sources.web_search import USER_AGENT, polite_get
from metafinder.tags import apply_awards_to_tags, awards_as_dict, infer_awards_from_trusted_record, infer_tags


BASE_SOURCE_SCORE = {
    "publisher": 40,
    "government": 34,
    "store": 30,
    "catalog": 24,
    "web-novel": 18,
    "other": 8,
}


@dataclass
class GenericPageParser:
    timeout: float = 20.0

    def fetch(self, url: str) -> str:
        response = polite_get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding
        return response.text

    def parse_url(self, url: str, query: str | None = None, expected_isbn: str | None = None) -> BookCandidate:
        parse_url = _qidian_mobile_equivalent(url) or url
        html = self.fetch(parse_url)
        return self.parse_html(parse_url, html, query=query, expected_isbn=expected_isbn)

    def parse_html(
        self,
        url: str,
        html: str,
        query: str | None = None,
        expected_isbn: str | None = None,
    ) -> BookCandidate:
        # fetch() 已解碼；避免背景執行緒再次採用頁面舊 charset。
        soup = BeautifulSoup(html.encode("utf-8"), "lxml", from_encoding="utf-8")
        metadata = BookMetadata()
        evidence: list[str] = []

        self._extract_common_metadata(soup, url, metadata, evidence)
        self._apply_site_patch(soup, url, metadata, evidence)
        self._extract_fallback_metadata(soup, url, metadata, evidence)
        self._cleanup(metadata)

        parsed_url = urlparse(url)
        if parsed_url.hostname in {"readmoo.com", "www.readmoo.com"} and parsed_url.path.startswith("/search"):
            raise ValueError("Readmoo搜尋列表不是單本書籍頁，請提供商品網址")
        if (
            parsed_url.hostname in {"pubu.com.tw", "www.pubu.com.tw"}
            and (metadata.title or "").lower() == "pubu"
            and not (metadata.isbn or metadata.eisbn)
        ):
            raise ValueError("Pubu回傳商店通用頁，沒有可核實書籍資料")

        if not urlparse(url).path.strip("/") and not (
            metadata.authors or metadata.publisher or metadata.isbn or metadata.eisbn
        ):
            raise ValueError("網站首頁沒有可核實書籍資料")

        if (
            urlparse(url).hostname in {"eslite.com", "www.eslite.com"}
            and re.fullmatch(r"誠品線上\s*[-－|｜]\s*把生活變成喜歡的樣子", metadata.title or "")
            and not (metadata.authors or metadata.publisher or metadata.isbn or metadata.eisbn)
        ):
            raise ValueError("誠品回傳商店首頁，沒有可核實書籍資料")

        source_name, source_kind = source_info(url)
        page_text = soup.get_text("\n", strip=True)
        tag_info = infer_tags(metadata)
        metadata.tags = tag_info.tags
        awards = infer_awards_from_trusted_record(url, metadata, page_text)
        metadata.awards = awards_as_dict(awards)
        metadata.tags = apply_awards_to_tags(metadata.tags, awards)
        if awards:
            evidence.append("verified-award-record")
        if tag_info.tags:
            evidence.append("inferred-tags")
        score = self._score(metadata, source_kind, query=query, expected_isbn=expected_isbn)
        return BookCandidate(
            source_name=source_name,
            source_url=url,
            source_kind=source_kind,
            metadata=metadata,
            score=score,
            evidence=evidence,
        )

    def _extract_common_metadata(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        self._from_json_ld(soup, metadata, evidence)
        self._from_meta_tags(soup, url, metadata, evidence)

    def _apply_site_patch(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        rule = source_rule_for_url(url)
        if not rule or not rule.patch:
            return
        patch = getattr(self, f"_patch_{rule.patch}", None)
        if patch:
            patch(soup, url, metadata, evidence)

    def _extract_fallback_metadata(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        label_soup = soup
        if (urlparse(url).hostname or "").removeprefix("www.") == "readmoo.com":
            label_soup = BeautifulSoup(str(soup), "lxml")
            for recommendation in label_soup.select('.listItem-box, [itemtype$="/ItemList"]'):
                recommendation.decompose()
        self._from_visible_labels(label_soup, metadata, evidence)
        self._from_images(soup, url, metadata, evidence)
        host = (urlparse(url).hostname or "").removeprefix("www.").removeprefix("mail.")
        if host == "xxsy.net" and re.fullmatch(r"/book/\d+/?", urlparse(url).path):
            heading = soup.find("h1")
            author = soup.select_one(".author-profile .p-name")
            panel = soup.select_one("#book_intro")
            if heading and author and panel:
                metadata.title = clean_text(heading.get_text(" ", strip=True))
                metadata.authors = split_people(author.get_text(" ", strip=True))
                metadata.description = clean_description(panel.get_text("\n", strip=True)) or metadata.description
                metadata.publisher = "網版"
                evidence.append("xxsy-book-profile")
        if host == "cite.com.tw" and urlparse(url).path == "/book":
            for panel in soup.select(".font08.pre-wrap"):
                match = re.search(r"(?:^|[\r\n])\s*譯者\s*[:：]\s*([^\r\n]+)", panel.get_text("", strip=False))
                people = split_people(match.group(1)) if match else []
                if people and set(metadata.translators).issubset(people):
                    metadata.translators = people
                    evidence.append("cite-linked-translators")
                    break
        if host == "reading.udn.com" and re.fullmatch(r"/story/products/\d+/?", urlparse(url).path) and not metadata.authors:
            heading = soup.find("h1")
            byline = heading.find_next("h3") if heading else None
            author = byline.select_one('a[title][href^="/story/search/"]') if byline else None
            if author and clean_text(author.get("title")) == clean_text(author.get_text(" ", strip=True)):
                metadata.authors = [clean_text(author.get("title"))]
                evidence.append("udn-story-author")
        publisher_panels = {
            "acornbooks.com.tw": (".mainbookscontact", "acornbooks-description-panel"),
            "bookrep.com.tw": (".nrjj_c_box > .nrjj_c", "bookrep-description-panel"),
        }
        if host == "locuspublishing.com" and re.fullmatch(r"/book/detail/\d+/?", urlparse(url).path):
            publisher_panels[host] = (".book_com .editor_box", "locus-description-panel")
        if host in publisher_panels:
            selector, marker = publisher_panels[host]
            panel = soup.select_one(selector)
            description = clean_description(panel.get_text("\n", strip=True)) if panel is not None else None
            if description and not _looks_like_catalog_fact_sheet(description):
                metadata.description = description
                evidence.append(marker)
        if urlparse(url).netloc.lower() in {"crown.com.tw", "www.crown.com.tw"}:
            label = soup.find("span", string="內容簡介")
            panel = label.parent.find_next_sibling("div", class_="mb-10") if label else None
            if panel:
                for br in panel.find_all("br"):
                    br.replace_with("\n")
                description = clean_description(panel.get_text())
                if description and len(description) > len(metadata.description or ""):
                    metadata.description = description
                    evidence.append("crown-description-panel")
        description_panel = soup.select_one(".woocommerce-Tabs-panel--description#tab-description")
        if description_panel is not None:
            description = clean_description(description_panel.get_text("\n", strip=True))
            if description and not _looks_like_catalog_fact_sheet(description):
                metadata.description = description
                evidence.append("woocommerce-description-panel")

        if urlparse(url).hostname == "reading.udn.com" and urlparse(url).path.endswith("/store_product.do"):
            for section in soup.select(".detail-section"):
                heading = section.select_one("h2")
                panel = section.select_one(".detail-paragraph")
                if not heading or heading.get_text(strip=True) != "簡介" or panel is None:
                    continue
                text = panel.get_text("\n", strip=True)
                translator = re.search(r"(?:^|\n)譯者簡介\s*\n([^\n]+)", text)
                if translator and not metadata.translators:
                    metadata.translators = split_people(translator.group(1))
                description = re.split(r"(?:^|\n)(?:作者|譯者)簡介(?:\n|$)", text, maxsplit=1)[0]
                metadata.description = clean_description(description) or metadata.description
                evidence.append("udn-description-panel")
                break
            fields = {}
            for row in soup.select(".public-info"):
                label = row.select_one(".public-info__heading")
                value = row.select_one(".public-info__txt")
                if label and value:
                    fields[label.get_text(strip=True)] = value.get_text(strip=True)
            metadata.isbn = normalize_isbn(fields.get("ISBN")) or metadata.isbn
            metadata.eisbn = normalize_isbn(fields.get("EISBN")) or metadata.eisbn
            metadata.published_date = fields.get("線上出版日期") or fields.get("出版日期") or metadata.published_date

    def _from_json_ld(self, soup: BeautifulSoup, metadata: BookMetadata, evidence: list[str]) -> None:
        for script in soup.find_all("script", type=lambda t: t and "ld+json" in t):
            raw = script.string or script.get_text()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                try:
                    data = json.loads(raw, strict=False)
                except json.JSONDecodeError:
                    continue
            for item in _walk_jsonld(data):
                item_type = item.get("@type") or item.get("type")
                types = item_type if isinstance(item_type, list) else [item_type]
                if not any(str(t).lower() in {"book", "product"} for t in types if t):
                    continue
                metadata.title = metadata.title or clean_title(_string(item.get("name")))
                metadata.description = metadata.description or clean_description(_string(item.get("description")))
                metadata.publisher = metadata.publisher or _name_field(item.get("publisher"))
                date = item.get("datePublished") or item.get("dateCreated")
                metadata.published_date = metadata.published_date or clean_text(_string(date))
                metadata.language = metadata.language or clean_text(_string(item.get("inLanguage")))
                isbn = normalize_isbn(_string(item.get("isbn")))
                metadata.isbn = metadata.isbn or isbn
                image = _image_value(item.get("image"))
                if image:
                    metadata.cover_url = metadata.cover_url or image
                authors = _names_field(item.get("author"))
                if authors:
                    metadata.authors = metadata.authors or authors
                evidence.append("json-ld")

    def _from_meta_tags(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        title = _meta_content(soup, ["og:title", "twitter:title", "title"])
        description = _meta_content(soup, ["og:description", "description", "twitter:description"])
        image = _meta_content(soup, ["og:image", "og:image:secure_url", "twitter:image", "twitter:image:src", "image"])
        metadata.title = metadata.title or clean_title(title or (soup.title.get_text(" ", strip=True) if soup.title else None))
        metadata.description = metadata.description or clean_description(description)
        if image and not metadata.cover_url:
            metadata.cover_url = urljoin(url, image)
        if title or description or image:
            evidence.append("meta-tags")

    def _from_visible_labels(self, soup: BeautifulSoup, metadata: BookMetadata, evidence: list[str]) -> None:
        text = soup.get_text("\n", strip=True)
        label_map = {
            "authors": [r"(?:作者|作家|著者)\s*[:：]\s*(.+)"],
            "translators": [r"(?:譯者|译者)\s*[:：]\s*(.+)"],
            "publisher": [r"(?:出版社|出版者|出版)\s*[:：]\s*(.+)"],
            "published_date": [r"(?:出版日期|出版日|出版時間|更新)\s*[:：]\s*([0-9]{4}[-/.年][0-9]{1,2}(?:[-/.月][0-9]{1,2}日?)?)"],
            "tags": [r"(?:標籤|标签|類別|类别|分類|分类)\s*[:：]\s*(.+)"],
        }
        identifiers = extract_labeled_isbns(text)
        if identifiers.get("eisbn"):
            metadata.eisbn = metadata.eisbn or identifiers["eisbn"]
            if metadata.isbn == identifiers["eisbn"]:
                metadata.isbn = None
        metadata.isbn = metadata.isbn or identifiers.get("isbn")
        found = bool(identifiers)
        for field, patterns in label_map.items():
            for pattern in patterns:
                match = re.search(r"^\s*" + pattern, text, flags=re.I | re.M)
                if not match:
                    continue
                value = clean_text(match.group(1))
                if not value:
                    continue
                found = True
                if field == "authors" and not metadata.authors:
                    metadata.authors = split_people(value)
                elif field == "translators" and not metadata.translators:
                    metadata.translators = split_people(value)
                elif field == "publisher" and not metadata.publisher:
                    metadata.publisher = value
                elif field == "published_date" and not metadata.published_date:
                    metadata.published_date = value
                elif field == "tags" and not metadata.tags:
                    metadata.tags = short_tags([value])
                break
        h1 = soup.find("h1")
        if h1 and not metadata.title:
            metadata.title = clean_title(h1.get_text(" ", strip=True))
            found = True
        if found:
            evidence.append("visible-labels")

    def _patch_fanqie(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "fanqienovel.com" or host.endswith(".fanqienovel.com")):
            return

        found = False
        title = soup.select_one("h1")
        if title:
            metadata.title = clean_title(title.get_text(" ", strip=True)) or metadata.title
            found = True

        author = soup.select_one(".author-name-text")
        if author:
            metadata.authors = split_people(author.get_text(" ", strip=True)) or metadata.authors
            found = True

        labels = [clean_text(node.get_text(" ", strip=True)) for node in soup.select(".info-label span, .info-label-grey, .info-label-yellow")]
        if labels:
            metadata.tags = short_tags([label for label in labels if label and label not in {"已完結", "連載中"}]) or metadata.tags
            found = True

        abstract = soup.select_one(".page-abstract-content")
        if abstract:
            metadata.description = clean_description(abstract.get_text("\n", strip=True)) or metadata.description
            found = True

        if not metadata.cover_url:
            image = _fanqie_cover_url(soup)
            if image:
                metadata.cover_url = image
                found = True

        if found:
            evidence.append("fanqie-page")

    def _patch_jjwxc(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "jjwxc.net" or host.endswith(".jjwxc.net")):
            return

        found = False
        page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
        match = re.search(r"《([^》]+)》\s*([^_《》]+)?_?(?:(?:剧集|劇集)\s*[:：][^_]+_)?(?:晋江文学城|晉江文學城)", page_title)
        if match:
            metadata.title = clean_title(match.group(1)) or metadata.title
            author = clean_text(match.group(2))
            if author and not metadata.authors:
                metadata.authors = split_people(author)
            found = True

        text = soup.get_text("\n", strip=True)
        if not metadata.authors:
            author_match = re.search(r"作者\s*[:：]\s*([^\n\r]+)", text)
            if author_match:
                metadata.authors = split_people(author_match.group(1))
                found = True
        if not metadata.publisher:
            # 網路連載頁的站台不是出版社；書庫以網版標示出版資訊缺省。
            metadata.publisher = "網版"
            found = True

        description = _jjwxc_description(text)
        if description and not metadata.description:
            metadata.description = description
            found = True

        tags = _jjwxc_tags(text)
        if tags and not metadata.tags:
            metadata.tags = tags
            found = True

        if not metadata.cover_url:
            for img in soup.find_all("img"):
                src = _image_src(img)
                if src and "imgdb.cn" in src:
                    metadata.cover_url = urljoin(url, src)
                    found = True
                    break

        if found:
            evidence.append("jjwxc-page")

    def _patch_kadokawa(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "kadokawa.co.jp" or host.endswith(".kadokawa.co.jp")):
            return

        lines = [clean_text(line) for line in soup.get_text("\n", strip=True).splitlines()]
        lines = [line for line in lines if line]
        found = False
        if not metadata.publisher:
            metadata.publisher = "KADOKAWA"
            found = True
        if not metadata.authors:
            author = _kadokawa_following_value(lines, "著者")
            if author:
                metadata.authors = split_people(author)
                found = True
        if not metadata.published_date:
            date = _kadokawa_following_value(lines, "発売日")
            if date:
                metadata.published_date = date
                found = True
        if not metadata.isbn:
            isbn = _kadokawa_following_value(lines, "ISBN")
            if isbn:
                metadata.isbn = normalize_isbn(isbn)
                found = True
        description = _kadokawa_description(lines)
        if description and (not metadata.description or metadata.description.startswith("ライトノベル「")):
            metadata.description = description
            found = True
        if metadata.title and re.search(r"[\u3040-\u30ff]", metadata.title):
            metadata.tags = short_tags([*metadata.tags, "原文"])
            found = True
        if found:
            evidence.append("kadokawa-page")

    def _patch_pubu(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "pubu.com.tw" or host.endswith(".pubu.com.tw")):
            return

        found = False
        raw_title = _meta_content(soup, ["og:title", "twitter:title", "title"]) or (soup.title.get_text(" ", strip=True) if soup.title else "")
        title_match = re.search(r"\|\s*(.*?)\s*\|\s*Pubu\b", raw_title)
        if title_match:
            title = clean_title(title_match.group(1))
            if title:
                metadata.title = title
                found = True

        raw_description = _meta_content(soup, ["og:description", "description", "twitter:description"])
        pubu_meta = _pubu_description_parts(raw_description)
        if pubu_meta:
            publisher, authors, description = pubu_meta
            if publisher and not metadata.publisher:
                metadata.publisher = publisher
                found = True
            if authors and not metadata.authors:
                metadata.authors = authors
                found = True
            if description:
                metadata.description = description
                found = True

        panel = soup.select_one("#info-content > .list-group-collapse > .collapse > .font-base")
        if panel:
            description = clean_description(panel.get_text("\n", strip=True))
            if description and len(description) > len(metadata.description or ""):
                metadata.description = description
                found = True
                evidence.append("pubu-description-panel")

        if not metadata.authors or all(re.fullmatch(r"\{\d+\}", author) for author in metadata.authors):
            authors = [person for a in soup.select(".info-name-metaAuthor a[href*='condition=fl_ahr']") for person in split_people(a.get_text(" ", strip=True))]
            metadata.authors = list(dict.fromkeys(a for a in authors if a))
            found = True

        isbn = _pubu_visible_field(soup, "ISBN")
        if isbn and not metadata.isbn:
            metadata.isbn = normalize_isbn(isbn)
            found = True

        published_date = _pubu_visible_field(soup, "發行")
        if published_date and not metadata.published_date:
            metadata.published_date = published_date
            found = True

        language = _pubu_visible_field(soup, "語言")
        if language and not metadata.language:
            metadata.language = language
            found = True

        if found:
            evidence.append("pubu-page")

    def _patch_readmoo(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        """Prefer Readmoo's on-page blurb over its deliberately shortened meta preview."""
        host = urlparse(url).netloc.lower()
        if not (host == "readmoo.com" or host.endswith(".readmoo.com")):
            return

        panels = soup.select("#book-detail-description p") or soup.select(".book-description-container .book-description")
        text = "\n".join(panel.get_text("\n", strip=True) for panel in panels)
        text = re.split(r"(?:^|\n)(?:作者|譯者)(?:介紹|簡介)(?:\n|$)", text, maxsplit=1)[0]
        description = clean_description(text)
        if description and len(description) > len(metadata.description or ""):
            metadata.description = description
            evidence.append("readmoo-description-panel")

    def _patch_anobii(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "anobii.com" or host.endswith(".anobii.com")):
            return

        found = False
        match = re.search(r"/books/[^/]+/([0-9Xx-]{10,17})/", url)
        if match and not metadata.isbn:
            metadata.isbn = normalize_isbn(match.group(1))
            found = True

        if metadata.title and "anobii" in metadata.title.lower() and "passion" in metadata.title.lower():
            metadata.title = None
            found = True

        if found:
            evidence.append("anobii-url")

    def _patch_sanmin(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "sanmin.com.tw" or host.endswith(".sanmin.com.tw")):
            return

        found = False
        text = soup.get_text("\n", strip=True)
        title = _first_text(soup, ["h1", ".prod_title", ".product-title", ".book-title"])
        if title and not metadata.title:
            metadata.title = clean_title(title)
            found = True

        fields = _label_values(text)
        for field in soup.select("li h3"):
            label, separator, value = field.get_text(" ", strip=True).partition("：")
            if separator and label.strip() in {"作者", "譯者", "出版社", "出版日", "ISBN13"}:
                fields[label.strip()] = value.strip()
        if not metadata.isbn:
            metadata.isbn = normalize_isbn(fields.get("ISBN13") or fields.get("ISBN"))
            found = found or bool(metadata.isbn)
        if not metadata.publisher:
            metadata.publisher = fields.get("出版社")
            found = found or bool(metadata.publisher)
        if fields.get("作者"):
            people = split_people(fields["作者"])
            writers = [re.sub(r"(?:\s*[-－]\s*|\s+)(?:作|著|文)$", "", name).strip() for name in people
                       if not re.search(r"(?:[-－]\s*|\s+)(?:插畫|插画|繪|绘|繪圖|绘图|攝影|摄影|裝幀設計|装帧设计)$", name)]
            if writers:
                metadata.authors = writers
                found = True
        if fields.get("譯者") and fields["譯者"] not in {"簡介", "：", ":"}:
            metadata.translators = split_people(fields["譯者"])
            found = found or bool(metadata.translators)
        if not metadata.published_date:
            metadata.published_date = fields.get("出版日") or fields.get("出版日期")
            found = found or bool(metadata.published_date)

        heading = soup.select_one("#Intro1")
        body = heading.find_next_sibling("div", class_="SectionBody") if heading else None
        if body:
            metadata.description = clean_description(body.get_text("\n", strip=True))
            found = found or bool(metadata.description)
        elif not metadata.description or _looks_like_catalog_fact_sheet(metadata.description):
            description = _section_after_heading(soup, ["內容簡介", "商品簡介", "書籍簡介"])
            if description:
                metadata.description = description
                found = True

        if found:
            evidence.append("sanmin-page")

    def _patch_tdtb(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        host = urlparse(url).netloc.lower()
        if not (host == "tdtb.org" or host.endswith(".tdtb.org")):
            return

        found = False
        title = _tdtb_title(soup)
        clean_library_title = clean_title(re.sub(r"\s*@\s*本館館藏\s*$", "", title or ""))
        if clean_library_title and (not metadata.title or "本館館藏" in metadata.title):
            metadata.title = clean_library_title
            found = True

        text = soup.get_text("\n", strip=True)
        fields = _label_values(text)
        if not metadata.authors and fields.get("作者"):
            metadata.authors = split_people(fields["作者"])
            found = found or bool(metadata.authors)
        if not metadata.publisher:
            metadata.publisher = fields.get("出版單位") or fields.get("出版社")
            found = found or bool(metadata.publisher)
        if not metadata.published_date:
            metadata.published_date = fields.get("出版年份") or fields.get("出版日期")
            found = found or bool(metadata.published_date)
        if not metadata.description:
            description = _tdtb_description(text)
            if description:
                metadata.description = description
                found = True

        if found:
            evidence.append("tdtb-library-page")

    def _from_images(self, soup: BeautifulSoup, url: str, metadata: BookMetadata, evidence: list[str]) -> None:
        if metadata.cover_url:
            metadata.cover_url = urljoin(url, metadata.cover_url)
            return
        candidates: list[str] = []
        for img in soup.find_all("img"):
            alt = img.get("alt") or ""
            src = _image_src(img)
            if not src:
                continue
            haystack = f"{alt} {src}".lower()
            if any(word in haystack for word in ["cover", "封面", "book"]):
                candidates.append(urljoin(url, src))
        if candidates:
            metadata.cover_url = candidates[0]
            evidence.append("image-heuristic")

    def _cleanup(self, metadata: BookMetadata) -> None:
        metadata.title = clean_title(metadata.title)
        metadata.subtitle = clean_text(metadata.subtitle)
        metadata.authors = split_people(metadata.authors)
        metadata.translators = split_people(metadata.translators)
        metadata.publisher = normalize_publisher(metadata.publisher)
        metadata.published_date = clean_text(metadata.published_date)
        metadata.isbn = normalize_isbn(metadata.isbn)
        metadata.eisbn = normalize_isbn(metadata.eisbn)
        metadata.language = clean_text(metadata.language)
        metadata.description = _strip_description_field_prefixes(clean_description(metadata.description))
        if _looks_like_catalog_fact_sheet(metadata.description):
            metadata.description = None
        metadata.tags = short_tags(metadata.tags)
        if metadata.title and not metadata.series:
            series = infer_series_from_title(metadata.title)
            if series:
                metadata.series = series.name
                metadata.series_index = series.index

    def _score(
        self,
        metadata: BookMetadata,
        source_kind: str,
        query: str | None = None,
        expected_isbn: str | None = None,
    ) -> float:
        score = BASE_SOURCE_SCORE.get(source_kind, BASE_SOURCE_SCORE["other"])
        score += metadata.completeness_score() * 4
        description_length = len(metadata.description or "")
        if description_length >= 160:
            score += 2
        elif 0 < description_length < 80:
            score -= 2
        if expected_isbn and expected_isbn in {metadata.isbn, metadata.eisbn}:
            score += 25
        if query and metadata.title:
            query_tokens = {t.lower() for t in re.findall(r"[\w\u4e00-\u9fff]+", query) if len(t) > 1}
            title_lower = metadata.title.lower()
            score += sum(3 for token in query_tokens if token in title_lower)
        if metadata.cover_url:
            score += 5
        return float(score)


def source_info(url: str) -> tuple[str, str]:
    return _source_info(url)


def _meta_content(soup: BeautifulSoup, names: list[str]) -> str | None:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return tag["content"]
    return None


def _walk_jsonld(data: Any):
    if isinstance(data, dict):
        if "@graph" in data:
            for item in _walk_jsonld(data["@graph"]):
                yield item
        yield data
    elif isinstance(data, list):
        for item in data:
            yield from _walk_jsonld(item)


def _string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        return _string(value[0])
    if isinstance(value, dict):
        return _string(value.get("name") or value.get("@id") or value.get("url"))
    return str(value)


def _image_value(value: Any) -> str | None:
    if isinstance(value, dict):
        return _string(value.get("url") or value.get("contentUrl") or value.get("@id") or value.get("name"))
    return _string(value)


def _image_src(img) -> str | None:
    for attr in ["src", "data-src", "data-original", "data-lazy-src", "data-lazyload", "data-actualsrc", "data-url"]:
        value = img.get(attr)
        if value:
            return value
    srcset = img.get("srcset") or img.get("data-srcset")
    if srcset:
        first = srcset.split(",", 1)[0].strip()
        if first:
            return first.split()[0]
    return None


def _qidian_mobile_equivalent(url: str) -> str | None:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host != "www.qidian.com":
        return None
    match = re.fullmatch(r"/book/(\d+)/?", parsed.path)
    if not match:
        return None
    return f"https://m.qidian.com/book/{match.group(1)}/"


def _looks_like_catalog_fact_sheet(value: str | None) -> bool:
    """Reject bookstore fact sheets that are metadata, not book descriptions."""

    text = clean_description(value)
    if not text:
        return False
    labels = ["書名", "原文名稱", "語言", "ISBN", "頁數", "出版社", "作者", "譯者", "出版日期", "類別"]
    label_hits = sum(1 for label in labels if re.search(rf"{re.escape(label)}\s*[:：]", text, flags=re.I))
    if label_hits >= 4:
        return True
    return bool(text.startswith("書名：") and label_hits >= 2)


def _strip_description_field_prefixes(value: str | None) -> str | None:
    """Remove metadata labels accidentally prepended to a real description."""

    text = clean_description(value)
    if not text:
        return None
    match = re.match(
        r"^(?:出版|出版社|Publisher)\s*[:：]\s*[^，,]+[，,]\s*"
        r"(?:作者|Author)\s*[:：]\s*[^，,]+[，,]\s*(?P<description>.+)$",
        text,
        flags=re.I,
    )
    if match:
        return clean_description(re.sub(r"^(?:內容簡介|簡介)\s*[:：]\s*", "", match.group("description")))
    return text


def _pubu_description_parts(value: str | None) -> tuple[str | None, list[str], str | None] | None:
    text = clean_description(value)
    if not text:
        return None
    match = re.match(
        r"^(?:出版|Publisher)\s*[:：]\s*(?P<publisher>[^，,]+)[，,]\s*"
        r"(?:作者|Author)\s*[:：]\s*(?P<authors>[^，,]+)[，,]\s*(?P<description>.+)$",
        text,
        flags=re.I,
    )
    if not match:
        return None
    description = clean_description(re.sub(r"^(?:內容簡介|簡介)\s*[:：]\s*", "", match.group("description")))
    return (
        normalize_publisher(match.group("publisher")),
        split_people(match.group("authors")),
        description,
    )


def _pubu_visible_field(soup: BeautifulSoup, label: str) -> str | None:
    lines = [line for line in (clean_text(part) for part in soup.get_text("\n", strip=True).split("\n")) if line]
    for index, line in enumerate(lines[:-1]):
        if line == label:
            return lines[index + 1]
    return None


def _kadokawa_following_value(lines: list[str], label: str) -> str | None:
    for index, line in enumerate(lines):
        if line == label and index + 1 < len(lines):
            return lines[index + 1]
    return None


def _kadokawa_description(lines: list[str]) -> str | None:
    starts = [index + 2 for index, line in enumerate(lines) if line == "ISBN"]
    for start in reversed(starts):
        parts: list[str] = []
        for line in lines[start:]:
            if line.startswith(("※", "紙書籍", "発売情報", "電子版を購入")):
                break
            if len(line) >= 12 and line not in parts:
                parts.append(line)
            if len(parts) >= 3:
                break
        description = clean_description("\n".join(parts))
        if description:
            return description
    return None


def _jjwxc_lines(text: str) -> list[str]:
    return [line for line in (clean_text(part) for part in text.split("\n")) if line]


def _jjwxc_description(text: str) -> str | None:
    lines = _jjwxc_lines(text)
    try:
        start = lines.index("文案") + 1
    except ValueError:
        return None
    stops = {
        "內容標籤：",
        "內容標籤",
        "一句話簡介：",
        "一句話簡介",
        "立意：",
        "立意",
        "文章基本資訊",
        "文章基本信息",
    }
    chunks: list[str] = []
    for line in lines[start:]:
        if line in stops or any(line.startswith(stop) for stop in stops):
            break
        if chunks and re.search(r"預收|预收|新坑|下(?:一)?本[：:《]|新文[《：:]|^(?:[—\-＝=★☆～~!！]\s*)*推推下(?:一)?本", line):
            break
        if any(
            marker in line
            for marker in [
                "正文完結",
                "正文完结",
                "謝謝支持晉江正版",
                "谢谢支持晋江正版",
                "預收",
                "预收",
                "新坑",
            ]
        ):
            continue
        if re.match(r"^(?:注意|避雷|戳【?作者專欄|戳【?作者专栏|連載文|连载文|已完結文|已完结文|美食文|娛樂圈|娱乐圈|快穿文|電競文|电竞文)", line):
            break
        if re.match(r"^[—\-＝=]{3,}", line):
            break
        chunks.append(line)
    description = clean_text(" ".join(chunks))
    return description[:1200] if description else None


def _jjwxc_tags(text: str) -> list[str]:
    lines = _jjwxc_lines(text)
    tags: list[str] = []
    for marker in ("內容標籤：", "內容標籤"):
        if marker not in lines:
            continue
        for line in lines[lines.index(marker) + 1 :]:
            if (
                line.startswith("一句話簡介")
                or line.startswith("搜索關鍵字")
                or line.startswith("搜索关键字")
                or line in {"文章基本資訊", "文章基本信息", "立意：", "立意"}
            ):
                break
            if _is_jjwxc_content_tag(line):
                tags.append(line)
        break

    for marker in ("文章類型：", "文章類型", "文章类型：", "文章类型"):
        if marker in lines:
            index = lines.index(marker)
            if index + 1 < len(lines):
                tags.extend(lines[index + 1].split("-"))
            break
    return short_tags(tags)


def _is_jjwxc_content_tag(line: str) -> bool:
    if not line or any(marker in line for marker in ["：", ":", "主角", "配角", "其它", "其他"]):
        return False
    # 晉江「內容標籤」常和角色/搜尋關鍵字混排；只收明確題材詞，避免人物名進 Calibre tag。
    return bool(
        re.search(
            r"(重生|穿越|架空|輕鬆|轻松|正劇|正剧|悲劇|悲剧|甜文|爽文|虐文|種田|种田|"
            r"隨身空間|随身空间|系統|系统|美食|經營|经营|基建|升級|升级|"
            r"情有獨鍾|情有独钟|天作之合|歡喜冤家|欢喜冤家|宮廷侯爵|宫廷侯爵|"
            r"穿書|穿书|打臉|打脸|女強|女强|男強|男强|強強|强强|"
            r"仙俠|仙侠|修真|武俠|武侠|玄幻|奇幻|西幻|都市|豪門|豪门|"
            r"娛樂圈|娱乐圈|電競|电竞|校園|校园|年代|科舉|科举|"
            r"快穿|末世|無限流|无限流|直播|團寵|团宠|萌寵|萌宠|"
            r"星際|星际|機甲|机甲|異能|异能|懸疑|悬疑|推理|開掛|开挂)$",
            line,
        )
    )


def _fanqie_cover_url(soup: BeautifulSoup) -> str | None:
    text = "\n".join(script.get_text() or "" for script in soup.find_all("script"))
    for pattern in [r'"thumbUrl"\s*:\s*"([^"]+)"', r'"image"\s*:\s*\[\s*"([^"]+)"']:
        match = re.search(pattern, text)
        if match:
            return unescape(match.group(1)).replace("\\u002F", "/")
    return None


def _first_text(soup: BeautifulSoup, selectors: list[str]) -> str | None:
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            value = clean_text(node.get_text(" ", strip=True))
            if value:
                return value
    return None


def _tdtb_title(soup: BeautifulSoup) -> str | None:
    title = _first_text(soup, [".title"])
    if title:
        return title
    for node in soup.select("main h2, h2"):
        value = clean_text(node.get_text(" ", strip=True))
        if value and value not in {"本館館藏", "你可能也想要看...", "最新消息", "關於我們", "服務項目", "精選內容", "學習資源"}:
            return value
    return None


def _label_values(text: str) -> dict[str, str]:
    labels = {
        "作者",
        "譯者",
        "译者",
        "出版社",
        "出版單位",
        "出版年份",
        "出版日期",
        "出版日",
        "ISBN13",
        "ISBN",
    }
    field_labels = labels | {"格式類型", "書籍類型", "錄音者", "內容簡介"}
    values: dict[str, str] = {}
    lines = [clean_text(line) or "" for line in text.splitlines()]
    for index, line in enumerate(lines):
        if not line:
            continue
        match = re.match(r"^(作者|譯者|译者|出版社|出版單位|出版年份|出版日期|出版日|ISBN13|ISBN)(?:\s*[:：]\s*|\s+|$)(.*)$", line)
        if not match:
            continue
        label, value = match.group(1), clean_text(match.group(2)) or ""
        if not value and index + 1 < len(lines):
            value = clean_text(lines[index + 1]) or ""
        if value in field_labels:
            value = ""
        if value:
            values["譯者" if label == "译者" else label] = value
    return {label: value for label, value in values.items() if label in labels and value}


def _section_after_heading(soup: BeautifulSoup, headings: list[str]) -> str | None:
    for node in soup.find_all(string=lambda s: bool(s and clean_text(str(s)) in headings)):
        parent = node.parent
        if not parent:
            continue
        chunks: list[str] = []
        for sibling in parent.find_all_next():
            name = (sibling.name or "").lower()
            if name in {"h2", "h3", "h4"} and clean_text(sibling.get_text(" ", strip=True)) not in headings:
                break
            text = clean_text(sibling.get_text(" ", strip=True))
            if text and text not in headings:
                chunks.append(text)
            if len(" ".join(chunks)) >= 80:
                break
        description = clean_text(" ".join(chunks))
        if description:
            return description
    return None


def _tdtb_description(text: str) -> str | None:
    lines = [clean_text(line) or "" for line in text.splitlines()]
    skip_prefixes = ("作者", "出版單位", "出版年份", "格式類型", "書籍類型")
    chunks: list[str] = []
    for line in lines:
        if not line or line in {"前往登入", "回頂端"}:
            continue
        if line.startswith(skip_prefixes) or line.startswith(("客服信箱", "地址：")):
            continue
        line = re.split(r"\s*(?:客服信箱|地址：|©\s*\d{4})", line, maxsplit=1)[0]
        if len(line) < 20:
            continue
        chunks.append(line)
    return clean_text(" ".join(chunks[:3]))


def _name_field(value: Any) -> str | None:
    return clean_text(_string(value))


def _names_field(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return split_people([_string(v) or "" for v in value])
    raw = _string(value)
    if raw and "," in raw and re.search(r"[\u3400-\u9fff\u3040-\u30ff]", raw):
        raw = raw.replace(",", "、")
    return split_people(raw)
