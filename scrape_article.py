import os
import sys

import scrapy
from dotenv import load_dotenv
from openai import OpenAI
from scrapy.crawler import CrawlerProcess

load_dotenv()


def clean_with_llm(raw_text: str) -> str:
    """Send raw article body to an LLM via OpenRouter; return only the article prose."""
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        print("WARN: OPENROUTER_API_KEY not set — skipping LLM cleanup.", file=sys.stderr)
        return raw_text

    model = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5")
    client = OpenAI(api_key=api_key, base_url="https://openrouter.ai/api/v1")

    system = (
        "You clean scraped news-article text. Return ONLY the article's main body prose. "
        "Remove: affiliate disclosures, newsletter signups, ads, 'related articles', "
        "author bios, social-share prompts, cookie notices, image captions/credits, "
        "and any boilerplate. Preserve paragraph breaks. Do not summarize, paraphrase, "
        "or add commentary — return the original sentences verbatim, just filtered."
    )

    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": raw_text},
        ],
        temperature=0,
    )
    return resp.choices[0].message.content.strip()


class ArticleSpider(scrapy.Spider):
    name = "article"
    start_urls = ["https://www.livescience.com/64655-purest-laser.html"]
    custom_settings = {
        "USER_AGENT": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "ROBOTSTXT_OBEY": False,
        "LOG_LEVEL": "ERROR",
        "FEEDS": {
            "article.json": {"format": "json", "overwrite": True, "indent": 2},
        },
    }

    def parse(self, response):
        title = response.css("h1::text").get(default="").strip()
        author = response.css('[class*="author"] a::text, .author-byline a::text').get(default="").strip()
        published = response.css("time::attr(datetime)").get(default="").strip()
        description = response.css('meta[name="description"]::attr(content)').get(default="").strip()
        keywords = response.css('meta[name="news_keywords"]::attr(content)').get(default="").strip()

        body_sel = response.css("#article-body, .news-article, article")
        if not body_sel:
            body_sel = response

        paragraphs = body_sel.css("p::text").getall()
        if not paragraphs:
            paragraphs = response.css("p::text").getall()
        raw_body = "\n\n".join(p.strip() for p in paragraphs if p.strip())

        links = []
        seen = set()
        for a in body_sel.css("p a"):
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

        cleaned_body = clean_with_llm(raw_body)

        yield {
            "url": response.url,
            "title": title,
            "author": author,
            "published": published,
            "description": description,
            "keywords": keywords,
            "body_raw": raw_body,
            "body": cleaned_body,
            "links": links,
        }


if __name__ == "__main__":
    process = CrawlerProcess()
    process.crawl(ArticleSpider)
    process.start()
    print("\nSaved to article.json")
