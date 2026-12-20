import os
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
import xml.etree.ElementTree as ET
from PIL import Image
from generate_feed import (
    SOURCE, DEFAULT_FEED_URL, MEDIA, MAX_ARTICLES, MAX_CACHED_IMAGES,
    article_url, extract_article_links, parse_article, parse_french_date,
    same_photo, valid_thumbnail, save_thumbnail, thumbnail_name, record_image_response,
    cache_image, listing_images, read_previous, merge_articles, build_rss, update, retain_images,
)

PHOTO = 'https://www.defense.gouv.fr/sites/default/files/ministere-armees/photo.png'
DERIVATIVE = 'https://www.defense.gouv.fr/sites/default/files/styles/16_9_md/public/ministere-armees/photo.png?itok=x'
FEED = DEFAULT_FEED_URL
NOW = datetime(2026, 12, 18, 13, 52, 36, tzinfo=timezone.utc)


def sample(i=0, image=''):
    link = SOURCE + f'/article-{i}'
    return {'title': f'Titre de l’article de test {i}', 'link': link, 'guid': link,
            'description': 'Résumé avec les caractères <test> & guillemets.', 'published': NOW - timedelta(days=i), 'image': image}


def png_bytes():
    out = BytesIO()
    photo = Image.new('RGBA', (1200, 900), (42, 100, 144, 255))
    exif = Image.Exif()
    exif[315] = 'Photographe de test'
    photo.save(out, format='PNG', exif=exif)
    return out.getvalue()


class FeedTests(unittest.TestCase):
    def test_scope_and_existing_url_guid(self):
        markup = '''<main><a href="/actualites/un-article?x=1">Un vrai titre assez long</a>
        <a href="/actualites/un-article?x=1">Un vrai titre dupliqué</a>
        <a href="/air/actualites/article">Article Air à exclure</a>
        <a href="/actualites/sous/rubrique">Une sous-rubrique à exclure</a>
        <a href="https://example.com/actualites/autre">Une autre source à exclure</a></main>'''
        self.assertEqual(extract_article_links(markup), [{'url': SOURCE + '/un-article?x=1', 'link_title': 'Un vrai titre assez long'}])
        self.assertFalse(article_url('/actualites'))

    def test_article_metadata(self):
        markup = f'''<html><head><meta property="og:title" content="Titre &amp; source">
        <meta property="article:published_time" content="2026-12-18T13:52:36Z">
        <meta property="og:description" content="Le résumé">
        <meta property="og:image" content="{DERIVATIVE}"></head><main><h1>Titre alternatif</h1></main></html>'''
        link = SOURCE + '/article'
        record = parse_article(markup, {'url': link, 'link_title': 'Autre titre'})
        self.assertEqual(record['title'], 'Titre & source')
        self.assertEqual(record['guid'], link)
        self.assertEqual(record['published'], NOW)
        self.assertEqual(record['description'], 'Le résumé')
        self.assertEqual(record['original_image'], DERIVATIVE)

    def test_date_fallback(self):
        self.assertEqual(parse_french_date('Publié le : 18 décembre 2026'), datetime(2026, 12, 18, 12, tzinfo=timezone.utc))
        markup = '<main><h1>Un titre</h1><p>Publié le : 18 décembre 2026</p><p>Ce résumé comporte suffisamment de mots pour être détecté comme description.</p></main>'
        record = parse_article(markup, {'url': SOURCE + '/test', 'link_title': 'Test'})
        self.assertIn('suffisamment', record['description'])
        self.assertEqual(record['published'].hour, 12)

    def test_photo_variants(self):
        self.assertTrue(same_photo(PHOTO, DERIVATIVE))
        self.assertFalse(same_photo(PHOTO, PHOTO.replace('photo', 'autre')))
        self.assertFalse(same_photo(PHOTO, PHOTO.replace('www.defense.gouv.fr', 'example.com')))

    def test_jpeg_and_exif(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'photo.jpg'
            save_thumbnail(png_bytes(), path)
            self.assertTrue(valid_thumbnail(path))
            with Image.open(path) as im:
                self.assertEqual(im.size, (640, 480))
                self.assertEqual(im.format, 'JPEG')
                self.assertEqual(im.getexif().get(315), 'Photographe de test')
            with self.assertRaises(OSError):
                save_thumbnail(b'<html>not a photo</html>', Path(folder) / 'false.jpg')

    def test_only_loaded_image_and_cache(self):
        with TemporaryDirectory() as folder:
            responses = {}
            response = Mock(url=PHOTO, status=200, headers={'content-type': 'text/html'})
            response.request.resource_type = 'image'
            record_image_response(response, responses)
            self.assertEqual(responses, {})
            entry = {'source': PHOTO, 'ready': True}
            self.assertEqual(cache_image(entry, responses, Path(folder)), '')
            response.headers = {'content-type': 'image/png'}
            response.body.return_value = png_bytes()
            record_image_response(response, responses)
            name = cache_image(entry, responses, Path(folder))
            self.assertEqual(name, thumbnail_name(PHOTO))
            self.assertEqual(cache_image(entry, {}, Path(folder)), name)
            response.body.assert_called_once()
            self.assertTrue(valid_thumbnail(Path(folder) / name))

    def test_listing_uses_current_src(self):
        with TemporaryDirectory() as folder:
            page = Mock()
            page.locator.return_value.all.return_value = []
            url = SOURCE + '/article'
            page.locator.return_value.evaluate_all.return_value = [{'link': url, 'source': PHOTO, 'ready': True}]
            response = Mock(headers={'content-type': 'image/png'})
            response.body.return_value = png_bytes()
            result = listing_images(page, [{'url': url}], {PHOTO: response}, Path(folder))
            self.assertEqual(result[url], thumbnail_name(PHOTO))

    def test_migration_old_cdata_and_guid(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'feed.xml'
            article = sample()
            legacy = f'''<rss version="2.0"><channel><item><title>Ancien titre</title><link>{article['link']}</link>
                <guid isPermaLink="true">{article['guid']}</guid><pubDate>Fri, 18 Dec 2026 13:52:36 +0000</pubDate>
                <description><![CDATA[<p><img src="{DERIVATIVE}" /></p><p>Ancien résumé &amp; source.</p><p><a href="{article['link']}">Lire</a></p>]]></description>
                <enclosure url="{DERIVATIVE}" type="image/jpeg" /></item></channel></rss>'''
            path.write_text(legacy)
            previous = read_previous(path, FEED)
            self.assertEqual(previous[0]['description'], 'Ancien résumé & source.')
            self.assertEqual(previous[0]['image'], '')
            name = thumbnail_name(PHOTO)
            save_thumbnail(png_bytes(), root / 'images' / name)
            fresh = [dict(article, image=name, published=NOW + timedelta(days=1))] + [sample(i) for i in range(1, 5)]
            update(path, fresh, FEED)
            item = ET.parse(path).find('./channel/item')
            self.assertEqual(item.findtext('guid'), article['guid'])
            self.assertEqual(item.findtext('pubDate'), 'Fri, 18 Dec 2026 13:52:36 +0000')
            url = FEED.replace('feed.xml', 'images/' + name)
            self.assertEqual(item.find(f'{{{MEDIA}}}thumbnail').get('url'), url)
            self.assertEqual(item.find('enclosure').get('url'), url)
            self.assertGreater(int(item.find('enclosure').get('length')), 0)
            self.assertIn(url, item.findtext('description'))
            self.assertNotIn(DERIVATIVE, item.findtext('description'))
            self.assertEqual(read_previous(path, FEED)[0]['description'], article['description'])
            original = path.read_bytes()
            update(path, [sample(i) for i in range(5)], FEED)
            self.assertEqual(path.read_bytes(), original)

    def test_preserve_partial_and_limit(self):
        result = merge_articles([sample(i) for i in range(25)], [sample(i) for i in range(5)])
        self.assertEqual(len(result), MAX_ARTICLES)
        self.assertEqual(len(merge_articles([], [sample(i) for i in range(40)])), MAX_ARTICLES)

    def test_no_broken_image_and_no_overwrite_on_failure(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'feed.xml'
            update(path, [sample(i, thumbnail_name(PHOTO)) for i in range(5)], FEED)
            self.assertIsNone(ET.parse(path).find(f'./channel/item/{{{MEDIA}}}thumbnail'))
            original = path.read_bytes()
            with self.assertRaises(RuntimeError):
                update(path, [sample()], FEED)
            self.assertEqual(path.read_bytes(), original)

    def test_cache_retains_old_valid_images_and_limits(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            # Petit JPEG valide, sans coût inutile pour 101 fichiers de test.
            out = BytesIO(); Image.new('RGB', (16, 16)).save(out, format='JPEG')
            data = out.getvalue()
            records = []
            for i in range(MAX_CACHED_IMAGES + 1):
                name = thumbnail_name(PHOTO + str(i))
                (directory / name).write_bytes(data)
                records.append(sample(i, name))
                retain_images(directory, [records[-1]])
            # Le dernier lot doit impérativement conserver la photo du RSS actif.
            self.assertEqual(len(list(directory.glob('*.jpg'))), MAX_CACHED_IMAGES)
            self.assertTrue((directory / records[-1]['image']).exists())
            self.assertTrue((directory / records[0]['image']).exists())

    @unittest.skipUnless(os.environ.get('GITHUB_ACTIONS') == 'true', 'Chromium installé dans GitHub Actions')
    def test_chromium_simulated_site(self):
        from playwright.sync_api import sync_playwright
        markup = f'''<main><div class="fr-card"><h3><a href="/actualites/article">Un titre de test assez long</a></h3>
        <picture><source srcset="{PHOTO}"><img class="fr-responsive-img" src="{DERIVATIVE}"></picture></div></main>'''
        with TemporaryDirectory() as folder, sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                def route_handler(route):
                    if route.request.url == SOURCE:
                        route.fulfill(status=200, content_type='text/html', body=markup)
                    elif route.request.url == PHOTO:
                        route.fulfill(status=200, content_type='image/png', body=png_bytes())
                    else:
                        route.abort()
                page.route('**/*', route_handler)
                responses = {}
                page.on('response', lambda response: record_image_response(response, responses))
                page.goto(SOURCE, wait_until='domcontentloaded')
                result = listing_images(page, extract_article_links(page.content()), responses, Path(folder))
                self.assertEqual(result[SOURCE + '/article'], thumbnail_name(PHOTO))
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
