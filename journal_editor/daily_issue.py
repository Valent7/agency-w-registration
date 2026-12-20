"""Offline release builder. Input is a reviewed issue, not an instruction to publish.
Run from the root with python -m journal_editor.daily_issue issue.json output_dir.
The caller supplies current feed, sitemap and, for video, a checked public asset.
Only the publication task may upload the result after owner approval.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo
from . import editor

ROOT = editor.SITE_URL + "/"
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
DAYS = ("Новости ИИ", "ИИ для сетевого бизнеса", "Видеообзор", "Карусель",
        "Новости Агентства W", "Практический разбор", "Время, деньги и качество жизни")


CHRISTMAS = "Рождественские истории"


def story_page(item: dict, page: str) -> str:
    """Format approved stories using the journal's existing contact widget."""
    slug = item["slug"]
    def image(key: str, alt: str) -> str:
        filename = f"{slug}-{key}"
        if not (editor.SITE / "assets" / filename).is_file():
            raise ValueError(f"Нет иллюстрации: {filename}")
        return f'<img src="/assets/{filename}" alt="{html.escape(alt)}" style="max-width:100%;height:auto;border-radius:12px" loading="lazy">'

    blocks = []
    for index, paragraph in enumerate(item["paragraphs"]):
        if index == 0:
            blocks.append(image("1.png", "Иллюстрация к рождественской истории"))
        if index == item.get("second_image_before", len(item["paragraphs"]) // 2):
            blocks.append(image("2.png", "Продолжение рождественской истории"))
        for line in paragraph.splitlines():
            tag = "h2" if line in item.get("headings", []) else "p"
            blocks.append(f"<{tag}>{html.escape(line)}</{tag}>")
    if item.get("letter"):
        blocks.append('<h2>Давайте познакомимся</h2><div style="width:155px;float:left;margin:0 20px 10px 0">' +
                      image("author.jpg", "Валентина Полесски") + "</div>")
        blocks.extend(f"<p>{html.escape(line)}</p>" for line in item["letter"])
        blocks.append('<p style="clear:both;color:#e3ba64">С теплом, Валентина Полесски<br>Основатель Агентства W</p>')
    blocks.append('<p style="margin:32px 0 90px;color:#ffdf99">' + html.escape(item["cta"]) + '</p>')
    page = page[:page.index('<div class="article-body">')] + "".join(blocks) + page[page.index('</main>'):]
    return page.replace("<main>", "<main data-story>").replace("reader-contact.js\"", "reader-contact.js?v=editions1\"")


def check_sources(item: dict, day: dt.date) -> str:
    """Check evidence structure and news freshness. Factual review is done upstream."""
    links, hosts = [], set()
    for source in item["sources"]:
        address = source["url"]
        u = urlsplit(address)
        if u.scheme != "https" or not u.hostname or u.username or u.password or not source["label"].strip():
            raise ValueError("Недопустимый источник")
        hosts.add(u.hostname.removeprefix("www."))
        stamp = dt.date.fromisoformat(source["date"])
        if stamp > day or (day.weekday() == 0 and (day - stamp).days > 14):
            raise ValueError("Проверьте дату первоисточника")
        links.append(f'<li><a href="{html.escape(address)}">{html.escape(source["label"])}</a> · {stamp:%d.%m.%Y}</li>')
    if day.weekday() == 0 and len(hosts) < 2:
        raise ValueError("Для новостей нужны два разных источника")
    if day.weekday() == 4 and not links:
        raise ValueError("Укажите подтверждение новости Агентства")
    return '<aside><h2>Источники</h2><ol>' + ''.join(links) + '</ol></aside>' if links else ''


def render_media(item: dict, day: dt.date) -> str:
    if day.weekday() == 2:
        path = item["video"]
        if not re.fullmatch(r"assets/[a-z0-9-]+[.]mp4", path) or not (editor.SITE / path).is_file():
            raise ValueError("Видео не найдено")
        return f'<video controls playsinline preload="metadata" style="width:100%" src="/{path}"></video>'
    if day.weekday() == 3:
        cards = item["cards"]
        if len(cards) != 5 or any(not c.strip() for c in cards):
            raise ValueError("Нужны пять карточек")
        parts = ''.join(f'<li style="scroll-snap-align:start;flex:0 0 80%;padding:1em;border:1px solid #e3ba64">{i}. {html.escape(c)}</li>' for i,c in enumerate(cards,1))
        return '<ol tabindex="0" aria-label="Листайте карточки" style="list-style:none;padding:0;display:flex;gap:1em;overflow:auto;scroll-snap-type:x mandatory">'+parts+'</ol>'
    return ""


def build(item: dict, out: Path, day: dt.date) -> None:
    story = item["category"] == CHRISTMAS
    if item["date"] != day.isoformat() or (not story and item["category"] != DAYS[day.weekday()]):
        raise ValueError("Дата или рубрика не совпадают с планом")
    slug = item["slug"]
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise ValueError("Некорректный адрес")
    editor.validate(item)
    sources = "" if story else check_sources(item, day)
    media = "" if story else render_media(item, day)
    feed = editor.load_json(editor.FEED)
    route = f"editorial/{slug}.html"
    dest = ROOT + route
    entries = feed["articles"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Пустая лента — проверьте исходные данные")
    for entry in entries:
        if entry["slug"] == slug or entry["date"] == item["date"] or entry["title"].casefold() == item["title"].casefold():
            raise ValueError("Повторная публикация")
    # Keep the entire archive, including legacy pages outside the short news feed.
    tree = ET.parse(editor.SITE / "sitemap.xml")
    nodes = tree.findall(f"{{{NS}}}url")
    urls = [n.findtext(f"{{{NS}}}loc") for n in nodes]
    if (len(urls) < 13 or ROOT not in urls or len(set(urls)) != len(urls)
            or any(not u or not u.startswith(ROOT) for u in urls)
            or any(ROOT + entry["url"] not in urls for entry in entries)
            or dest in urls or (editor.SITE / route).exists()):
        raise ValueError("Неполная карта или занятый адрес")
    ET.register_namespace("", NS)
    node = ET.SubElement(tree.getroot(), f"{{{NS}}}url")
    ET.SubElement(node, f"{{{NS}}}loc").text = dest
    ET.SubElement(node, f"{{{NS}}}lastmod").text = item["date"]
    ET.indent(tree, space="  ")
    page = editor.page_html(item, item, item["date"])
    start = page.index('<div class="cta">')
    end = page.index('</main>', start)
    action = f'<div class="cta"><a href="{editor.TIME_URL}">{html.escape(item["cta"])}</a></div>'
    page = story_page(item, page) if story else page[:start] + media + sources + action + page[end:]
    if f'rel="canonical" href="{dest}"' not in page:
        raise ValueError("Неверный основной адрес")
    entries.insert(0, {**{k:item[k] for k in ("slug","title","date","category","summary")},
                       "url":route, "origin":"editorial_plan"})
    # Stage only. A failed build never changes the source files or triggers a deploy.
    out.mkdir(parents=True, exist_ok=False)
    (out/"editorial").mkdir()
    (out/route).write_text(page, encoding="utf-8")
    (out/"editorial/feed.json").write_text(json.dumps(feed,ensure_ascii=False,indent=2)+"\n", encoding="utf-8")
    tree.write(out/"sitemap.xml",encoding="utf-8",xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("issue", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        build(editor.load_json(args.issue), args.output, dt.datetime.now(ZoneInfo("Europe/Berlin")).date())
    except (OSError, KeyError, TypeError, ValueError, ET.ParseError, editor.EditorialError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
