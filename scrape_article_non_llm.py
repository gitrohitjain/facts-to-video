import json

import scrapy
import trafilatura
from scrapy.crawler import CrawlerProcess


class ArticleSpider(scrapy.Spider):
    name = "article_non_llm"
    start_urls = ["https://www.livescience.com/64655-purest-laser.html"]
    custom_settings = {
        "USER_AGENT": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "ROBOTSTXT_OBEY": False,
        "LOG_LEVEL": "ERROR",
        "FEEDS": {
            "article_non_llm.json": {"format": "json", "overwrite": True, "indent": 2},
        },
    }

    def parse(self, response):
        html = response.text

        extracted_json = trafilatura.extract(
            html,
            url=response.url,
            output_format="json",
            with_metadata=True,
            include_links=True,
            include_comments=False,
            favor_precision=True,
        )
        meta = json.loads(extracted_json) if extracted_json else {}

        body = (meta.get("text") or "").strip()
        title = (meta.get("title") or response.css("h1::text").get(default="")).strip()
        author = (meta.get("author") or "").strip()
        published = (meta.get("date") or "").strip()
        description = (meta.get("description") or
                       response.css('meta[name="description"]::attr(content)').get(default="")).strip()
        categories = meta.get("categories") or []
        tags = meta.get("tags") or []

        body_html = trafilatura.extract(
            html,
            url=response.url,
            output_format="html",
            include_links=True,
            include_comments=False,
            favor_precision=True,
        ) or ""
        body_sel = scrapy.Selector(text=body_html)

        links = []
        seen = set()
        for a in body_sel.css("a"):
            href = a.attrib.get("href", "").strip()
            text = " ".join(a.css("::text").getall()).strip()
            if not href or not text:
                continue
            absolute = response.urljoin(href)
            key = (text, absolute)
            if key in seen:
                continue
            seen.add(key)
            links.append({"text": text, "url": absolute})

        yield {
            "url": response.url,
            "title": title,
            "author": author,
            "published": published,
            "description": description,
            "categories": categories,
            "tags": tags,
            "body": body,
            "links": links,
        }


if __name__ == "__main__":
    process = CrawlerProcess()
    process.crawl(ArticleSpider)
    process.start()
    print("\nSaved to article_non_llm.json")
