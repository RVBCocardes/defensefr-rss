"""Flux général du ministère : métadonnées des articles et vignettes JPEG locales."""
import argparse
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from html import escape as escape_html, unescape
from io import BytesIO
import json
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote
import xml.etree.ElementTree as ET
from lxml import html
from PIL import Image, ImageOps

SOURCE = "https://www.defense.gouv.fr/actualites"
BASE_URL = "https://www.defense.gouv.fr"
FEED_TITLE = "Ministère des Armées - Actualités"
FEED_DESCRIPTION = "Actualités du Ministère des Armées et des Anciens combattants"
DEFAULT_FEED_URL = "https://rvbcocardes.github.io/defensefr-rss/feed.xml"
MAX_ARTICLES, MAX_CANDIDATES, MAX_LIST_PAGES = 25, 40, 3
MAX_CACHED_IMAGES = 100
THUMB_SIZE = (720, 480)
MAX_IMAGE_BYTES = 24 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
THUMB_NAME = re.compile(r"[0-9a-f]{64}\.jpg\Z")
MEDIA = "http://search.yahoo.com/mrss/"
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("media", MEDIA)
ET.register_namespace("atom", ATOM)
MONTHS = {name: index for index, name in enumerate("janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split(), 1)}
MONTHS.update(fevrier=2, aout=8, decembre=12)
LIST_SELECTOR = 'main a[href^="/actualites/"]'


def clean_text(value):
    return re.sub(r"\s+", " ", unescape(value or "")).strip()


def article_url(value):
    # Conserver l'URL exacte (y compris les éventuels paramètres) pour le GUID historique.
    if not value:
        return ""
    url = urljoin(BASE_URL, value.strip())
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() != "www.defense.gouv.fr":
        return ""
    path = parts.path.rstrip("/")
    if not path.startswith("/actualites/"):
        return ""
    slug = path.removeprefix("/actualites/")
    if not slug or "/" in slug or slug.lower() in {"recherche", "contact", "mentions-legales", "accessibilite", "plan-du-site"}:
        return ""
    return url


def valid_image_url(value):
    if not value:
        return ""
    try:
        parts = urlsplit(urljoin(BASE_URL, value.strip()))
    except ValueError:
        return ""
    if (parts.scheme, parts.netloc) != ("https", "www.defense.gouv.fr"):
        return ""
    if not parts.path.startswith("/sites/default/files/"):
        return ""
    if not parts.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")):
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def parse_french_date(value):
    match = re.search(r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})\b", value or "", re.I)
    if not match:
        return None
    try:
        day, month, year = match.groups()
        return datetime(int(year), MONTHS[month.lower()], int(day), 12, tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_iso_date(value):
    try:
        dt = datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def extract_article_links(markup):
    tree = html.fromstring(markup)
    results, seen = [], set()
    for link in tree.xpath("//a[@href]"):
        url = article_url(link.get("href"))
        if not url or url in seen:
            continue
        title = clean_text(" ".join(link.itertext()))
        if len(title) < 15:
            continue
        results.append({"url": url, "link_title": title})
        seen.add(url)
        if len(results) >= MAX_CANDIDATES:
            break
    return results


def get_meta(tree, *names):
    for name in names:
        for attribute in ("property", "name"):
            values = tree.xpath(f"//meta[@{attribute}=$name]/@content", name=name)
            if values and values[0]:
                return clean_text(values[0])
    return ""


def main_content(tree):
    return next(iter(tree.xpath("//main")), tree)


def parse_article(markup, candidate):
    tree = html.fromstring(markup)
    main = main_content(tree)
    h1 = next(iter(main.xpath(".//h1")), None)
    title = get_meta(tree, "og:title") or (clean_text(" ".join(h1.itertext())) if h1 is not None else "") or candidate["link_title"]
    published = None
    for name in ("article:published_time", "datePublished", "date"):
        published = parse_iso_date(get_meta(tree, name))
        if published:
            break
    if not published:
        for tag in main.xpath(".//time"):
            value = tag.get("datetime") or clean_text(" ".join(tag.itertext()))
            published = parse_iso_date(value) or parse_french_date(value)
            if published:
                break
    published = published or parse_french_date(clean_text(" ".join(main.itertext())))
    if not title or not published:
        return None
    description = get_meta(tree, "og:description", "description")
    if not description and h1 is not None:
        for element in h1.xpath("following::*[self::p or self::div]")[:30]:
            string = clean_text(" ".join(element.itertext()))
            if len(string) >= 50 and string != title and "Publié le :" not in string and "Direction :" not in string:
                description = string
                break
    original_image = valid_image_url(get_meta(tree, "og:image", "twitter:image"))
    if not original_image:
        for src in main.xpath(".//img/@src"):
            original_image = valid_image_url(src)
            if original_image:
                break
    return {"title": title, "link": candidate["url"], "guid": candidate["url"],
            "published": published, "description": description[:2000], "original_image": original_image, "image": ""}

def thumbnail_name(source):
    return sha256(source.encode("utf-8")).hexdigest() + ".jpg"


def valid_thumbnail(path):
    """Ne jamais référencer un fichier absent ou une fausse image JPEG."""
    try:
        if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
            return False
        with Image.open(path) as im:
            if im.format != "JPEG" or not (0 < im.width <= THUMB_SIZE[0] and 0 < im.height <= THUMB_SIZE[1]):
                return False
            im.load()
        return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def save_thumbnail(data, path):
    """Miniature proportionnelle, avec conservation du crédit EXIF lorsqu'il existe."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Taille de l'image hors limites")
    with Image.open(BytesIO(data)) as original:
        if not 0 < original.width * original.height <= MAX_IMAGE_PIXELS:
            raise ValueError("Dimensions de l'image hors limites")
        original.load()
        credit = Image.Exif()
        for tag in (270, 315, 33432):  # Description, artiste, copyright
            if tag in original.getexif():
                credit[tag] = original.getexif()[tag]
        im = ImageOps.exif_transpose(original)
        im.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
        if im.mode in ("RGBA", "LA") or "transparency" in im.info:
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, "white")
            bg.paste(rgba, mask=rgba.getchannel("A"))
            im = bg
        else:
            im = im.convert("RGB")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        try:
            im.save(tmp, format="JPEG", quality=82, optimize=True, exif=credit)
            if not valid_thumbnail(tmp):
                raise ValueError("JPEG produit invalide")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)



def hosted_name(url, feed_url):
    prefix = urljoin(feed_url, "images/")
    name = url[len(prefix):] if url and url.startswith(prefix) else ""
    return name if THUMB_NAME.fullmatch(name) else ""


def record_image_response(response, responses):
    source = valid_image_url(response.url)
    if (source and response.request.resource_type == "image"
            and 200 <= response.status < 300
            and response.headers.get("content-type", "").lower().startswith("image/")):
        responses[source] = response


def cache_image(entry, responses, image_dir):
    """Seules les images effectivement chargées par Chromium sont utilisables."""
    source = valid_image_url(entry.get("source"))
    if not source:
        return ""
    name = thumbnail_name(source)
    target = image_dir / name
    if valid_thumbnail(target):
        return name
    response = responses.get(source)
    if not entry.get("ready") or response is None:
        return ""
    try:
        length = response.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
            return ""
        save_thumbnail(response.body(), target)
        return name
    except Exception as exc:
        print(f"  Vignette ignorée : {type(exc).__name__}: {exc}", flush=True)
        return ""


def load_visible(page, selector, wait_ms=7000):
    """Déclenche normalement le lazy-loading en faisant défiler les images visibles."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    for image in page.locator(selector).all():
        try:
            if not image.evaluate('(im) => im.complete && im.naturalWidth > 0'):
                image.scroll_into_view_if_needed(timeout=1500)
        except PlaywrightTimeout:
            continue
    try:
        page.wait_for_function("(s) => [...document.querySelectorAll(s)].every(im => im.complete)", arg=selector, timeout=wait_ms)
    except PlaywrightTimeout:
        pass


def listing_images(page, candidates, responses, image_dir):
    load_visible(page, 'main .fr-card picture img, main .fr-card img.fr-responsive-img')
    entries = page.locator(LIST_SELECTOR).evaluate_all('''anchors => anchors.map(a => {
      const im = a.closest('.fr-card')?.querySelector('picture img, img.fr-responsive-img');
      return {link: a.href, source: im?.currentSrc || '', ready: !!im && im.complete && im.naturalWidth > 0};
    })''')
    links = {item["url"] for item in candidates}
    result = {}
    for entry in entries:
        link = article_url(entry["link"])
        if link in links and link not in result:
            name = cache_image(entry, responses, image_dir)
            if name:
                result[link] = name
    return result


def same_photo(candidate, reference):
    """Compare les variantes Drupal d'un même fichier, pas des photos arbitraires."""
    first, second = valid_image_url(candidate), valid_image_url(reference)
    if not first or not second:
        return False
    def original_path(url):
        path = unquote(urlsplit(url).path)
        return re.sub(r"^/sites/default/files/styles/[^/]+/public/", "/sites/default/files/", path)
    return original_path(first) == original_path(second)


def article_image(page, source, responses, image_dir):
    # Si la carte n'a livré aucune photo, rechercher la même photo éditoriale
    # dans le contenu réellement affiché, jamais une requête directe vers og:image.
    if not source:
        return ""
    selector = 'main picture img, main img.fr-responsive-img, main article img'
    locator = page.locator(selector)
    entries = locator.evaluate_all('''images => images.map(im => ({source: im.currentSrc || im.src,
      ready: im.complete && im.naturalWidth > 0}))''')
    for index, entry in enumerate(entries):
        if not same_photo(entry.get("source"), source):
            continue
        name = cache_image(entry, responses, image_dir)
        if name:
            return name
        try:
            im = locator.nth(index)
            im.scroll_into_view_if_needed(timeout=1500)
            entry = im.evaluate('''im => new Promise(resolve => {
              const result = () => resolve({source: im.currentSrc || im.src, ready: im.complete && im.naturalWidth > 0});
              if (im.complete && im.naturalWidth > 0) result();
              else { im.addEventListener('load', result, {once:true}); im.addEventListener('error', result, {once:true}); setTimeout(result, 4000); }
            })''')
            if same_photo(entry.get("source"), source):
                name = cache_image(entry, responses, image_dir)
                if name:
                    return name
        except Exception as exc:
            print(f"  Photo d'article indisponible : {type(exc).__name__}", flush=True)
    return ""


def fetch(page, url, responses):
    from playwright.sync_api import Error as PlaywrightError
    expected = urlsplit(url)
    listing = expected.path.rstrip('/') == '/actualites'
    selector = LIST_SELECTOR if listing else 'main h1'
    responses.clear()
    print(f"CHROMIUM {url}", flush=True)
    try:
        response = page.goto(url, wait_until='domcontentloaded', timeout=45000)
        if response is None:
            return None
        if response.status in (401, 403, 429):
            raise RuntimeError(f"Accès refusé ou limité : HTTP {response.status}. Collecte arrêtée.")
        if response.status >= 400:
            return None
        page.locator(selector).first.wait_for(state='attached', timeout=20000)
        final = urlsplit(page.url)
        if (final.scheme, final.hostname, final.path.rstrip('/')) != (expected.scheme, expected.hostname, expected.path.rstrip('/')) or (listing and final.query != expected.query):
            return None
        return page.content()
    except PlaywrightError as exc:
        print(f"  Navigation incomplète : {exc}", flush=True)
        try:
            if 'this website requires js enabled and cookies' in page.locator('body').inner_text(timeout=3000).lower():
                raise RuntimeError('Page intermédiaire persistante : accès non confirmé. Flux conservé.')
        except PlaywrightError:
            pass
        return None


def read_previous(path, feed_url):
    if not path.exists():
        return []
    result = []
    for item in ET.parse(path).findall('./channel/item'):
        link = item.findtext('link', '')
        guid = item.findtext('guid', link)
        if not article_url(link) or not guid:
            continue
        try:
            published = parsedate_to_datetime(item.findtext('pubDate', ''))
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        desc = item.findtext('description', '') or ''
        fragment = html.fragment_fromstring(desc, create_parent='div')
        summaries = fragment.xpath('.//p[@class="rss-summary"]')
        if not summaries:
            summaries = fragment.xpath('.//p[not(.//img) and not(.//a)]')
        if summaries:
            desc = clean_text(' '.join(p.text_content() for p in summaries))
        elif not fragment.xpath('.//img | .//a'):
            desc = clean_text(fragment.text_content())
        else:
            desc = ''
        thumb = item.find(f'{{{MEDIA}}}thumbnail')
        if thumb is None:
            thumb = item.find('enclosure')
        name = hosted_name(thumb.get('url', '') if thumb is not None else '', feed_url)
        if name and not valid_thumbnail(path.parent / 'images' / name):
            name = ''
        result.append({'title': item.findtext('title', ''), 'link': link, 'guid': guid,
                       'description': desc, 'published': published, 'image': name})
    return result


def merge_articles(previous, fresh):
    # Ne perdre ni identifiants historiques ni articles récents lors d'une collecte partielle.
    by_link = {item['link']: dict(item) for item in previous}
    for item in fresh:
        item = dict(item)
        old = by_link.get(item['link'])
        if old:
            item['guid'] = old['guid']
            item['published'] = old['published']
            if not item['image']:
                item['image'] = old['image']
        by_link[item['link']] = item
    return sorted(by_link.values(), key=lambda item: item['published'], reverse=True)[:MAX_ARTICLES]


def build_rss(articles, feed_url, image_dir):
    rss = ET.Element('rss', version='2.0')
    channel = ET.SubElement(rss, 'channel')
    for tag, value in {'title': FEED_TITLE, 'link': SOURCE, 'description': FEED_DESCRIPTION,
                       'language': 'fr-fr', 'ttl': '60', 'lastBuildDate': format_datetime(datetime.now(timezone.utc))}.items():
        ET.SubElement(channel, tag).text = value
    ET.SubElement(channel, f'{{{ATOM}}}link', {'href': feed_url, 'rel': 'self', 'type': 'application/rss+xml'})
    for record in articles:
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = record['title']
        ET.SubElement(item, 'link').text = record['link']
        ET.SubElement(item, 'guid', {'isPermaLink': 'true'}).text = record['guid']
        ET.SubElement(item, 'pubDate').text = format_datetime(record['published'])
        name = record['image']
        path = image_dir / name if name and THUMB_NAME.fullmatch(name) else None
        desc = ''
        if path and valid_thumbnail(path):
            url = urljoin(feed_url, 'images/' + name)
            desc += f'<p><img src="{escape_html(url, quote=True)}" alt="{escape_html(record["title"], quote=True)}" style="max-width:100%;height:auto;" /></p>'
            ET.SubElement(item, 'enclosure', {'url': url, 'type': 'image/jpeg', 'length': str(path.stat().st_size)})
            ET.SubElement(item, f'{{{MEDIA}}}thumbnail', {'url': url})
            ET.SubElement(item, f'{{{MEDIA}}}content', {'url': url, 'type': 'image/jpeg', 'medium': 'image'})
        desc += f'<p class="rss-summary">{escape_html(record["description"])}</p>'
        desc += f'<p><a href="{escape_html(record["link"], quote=True)}">Lire l\'article complet sur defense.gouv.fr</a></p>'
        ET.SubElement(item, 'description').text = desc
    ET.indent(rss, space='  ')
    return ET.tostring(rss, encoding='utf-8', xml_declaration=True)


def comparison(data):
    root = ET.fromstring(data)
    stamp = root.find('./channel/lastBuildDate')
    if stamp is not None:
        stamp.text = ''
    return ET.tostring(root, encoding='utf-8')


def retain_images(image_dir, articles):
    """Garder 100 photos au plus dans la publication, dont toutes celles du RSS."""
    image_dir.mkdir(parents=True, exist_ok=True)
    manifest = image_dir / 'index.json'
    previous = json.loads(manifest.read_text(encoding='utf-8')) if manifest.exists() else {}
    if not isinstance(previous, dict):
        raise ValueError('Index de vignettes invalide')
    dates = {name: stamp for name, stamp in previous.items() if isinstance(name, str) and isinstance(stamp, str)
             and THUMB_NAME.fullmatch(name) and valid_thumbnail(image_dir / name)}
    active = set()
    for record in articles:
        name = record['image']
        if name and THUMB_NAME.fullmatch(name) and valid_thumbnail(image_dir / name):
            stamp = record['published'].astimezone(timezone.utc).isoformat()
            dates[name] = max(dates.get(name, ''), stamp)
            active.add(name)
    keep = set(active)
    for name in sorted(dates, key=lambda n: (dates[n], n), reverse=True):
        if len(keep) >= MAX_CACHED_IMAGES:
            break
        keep.add(name)
    content = json.dumps({name: dates[name] for name in sorted(keep)}, ensure_ascii=False, indent=2) + '\n'
    if not manifest.exists() or manifest.read_text(encoding='utf-8') != content:
        tmp = manifest.with_suffix('.tmp')
        tmp.write_text(content, encoding='utf-8')
        tmp.replace(manifest)
    for path in image_dir.iterdir():
        if THUMB_NAME.fullmatch(path.name) and path.is_file() and path.name not in keep:
            path.unlink()


def update(path, articles, feed_url, previous=None):
    if len(articles) < 5:
        raise RuntimeError(f'Moins de 5 articles valides ({len(articles)}). Flux précédent conservé.')
    previous = read_previous(path, feed_url) if previous is None else previous
    merged = merge_articles(previous, articles)
    image_dir = path.parent / 'images'
    rss = build_rss(merged, feed_url, image_dir)
    if len(ET.fromstring(rss).findall('./channel/item')) != len(merged):
        raise RuntimeError('RSS invalide, flux précédent conservé.')
    if not path.exists() or comparison(path.read_bytes()) != comparison(rss):
        tmp = path.with_suffix('.tmp')
        tmp.write_bytes(rss)
        tmp.replace(path)
    retain_images(image_dir, merged)
    photos = sum(bool(record['image']) and valid_thumbnail(image_dir / record['image']) for record in merged)
    print(f'{len(merged)} articles dans le RSS ; {photos} avec vignette locale valide.', flush=True)
    if not photos:
        print('::warning::Aucune vignette locale disponible. Vérifier le chargement normal des images du site.', flush=True)


def generate(page, path, feed_url):
    previous = read_previous(path, feed_url)
    old_by_link = {item['link']: item for item in previous}
    image_dir = path.parent / 'images'
    responses = {}
    page.on('response', lambda response: record_image_response(response, responses))
    candidates, seen, thumbnails = [], set(), {}
    for index in range(MAX_LIST_PAGES):
        url = SOURCE if not index else f'{SOURCE}?page={index}'
        markup = fetch(page, url, responses)
        if markup is None:
            if not index:
                raise RuntimeError('Impossible de récupérer les actualités. Flux conservé.')
            break
        found = extract_article_links(markup)
        for candidate in found:
            if candidate['url'] not in seen:
                candidates.append(candidate)
                seen.add(candidate['url'])
        detected = listing_images(page, found, responses, image_dir)
        thumbnails.update(detected)
        print(f'Page {index + 1} : {len(found)} candidats, {len(detected)} vignettes locales valides.', flush=True)
        if len(candidates) >= MAX_CANDIDATES or not html.fromstring(markup).xpath('//a[@href=$next]', next=f'?page={index + 1}'):
            break
        time.sleep(1)
    candidates = candidates[:MAX_CANDIDATES]
    if len(candidates) < 5:
        raise RuntimeError('Trop peu de candidats. Flux conservé.')
    articles = []
    for candidate in candidates:
        markup = fetch(page, candidate['url'], responses)
        if markup is not None:
            article = parse_article(markup, candidate)
            if article:
                name = thumbnails.get(article['link'], '') or old_by_link.get(article['link'], {}).get('image', '')
                if not name:
                    name = article_image(page, article['original_image'], responses, image_dir)
                article['image'] = name
                articles.append(article)
                print(f"  ARTICLE : {article['title']} — {'JPEG local' if name else 'sans vignette locale'}", flush=True)
        if len(articles) >= MAX_ARTICLES:
            break
        time.sleep(0.5)
    update(path, articles, feed_url, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--feed-url', default=DEFAULT_FEED_URL)
    parser.add_argument('--output', type=Path, default=Path('feed.xml'))
    args = parser.parse_args()
    url = urlsplit(args.feed_url)
    if url.scheme != 'https' or not url.netloc or not url.path.endswith('/feed.xml') or url.query or url.fragment:
        parser.error('--feed-url doit être une URL publique HTTPS de feed.xml')
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(locale='fr-FR')
            try:
                generate(context.new_page(), args.output, args.feed_url)
            finally:
                context.close()
        finally:
            browser.close()


if __name__ == '__main__':
    main()
