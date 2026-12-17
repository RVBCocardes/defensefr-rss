import re
import time
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree
from datetime import datetime, timezone
from email.utils import format_datetime
from html import unescape
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright, Error as PlaywrightError
from bs4 import BeautifulSoup
from xml.sax.saxutils import escape


# ============================================================
# CONFIGURATION
# ============================================================

SOURCE_URL = "https://www.defense.gouv.fr/actualites"
BASE_URL = "https://www.defense.gouv.fr"

FEED_TITLE = "Ministère des Armées - Actualités"
FEED_DESCRIPTION = (
    "Actualités du Ministère des Armées et des Anciens combattants"
)

MAX_ARTICLES = 25

# Nombre de liens d'articles à récupérer sur la page liste
MAX_CANDIDATES = 40

# On utilise un vrai navigateur, comme dans le test GitHub réussi.
# Une seule session Chromium est conservée pendant toute l'exécution.
MAX_LIST_PAGES = 3


def fetch(page, url, attempts=3):
    """Retourne le HTML rendu uniquement si la page attendue est accessible."""
    expected = urlparse(url)
    is_listing = expected.path.rstrip("/") == "/actualites"
    selector = ('main a[href^="/actualites/"]' if is_listing
                else 'main h1')
    for attempt in range(1, attempts + 1):
        print(f"CHROMIUM {url} (tentative {attempt}/{attempts})", flush=True)
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if response and response.status >= 400:
                print(f"  HTTP {response.status} : page non accessible.")
                # Ne pas insister si le serveur refuse ou limite l'accès.
                if response.status in (401, 403, 429):
                    raise RuntimeError(f"Accès refusé ou limité : HTTP {response.status}")
                return None
            page.locator(selector).first.wait_for(state="attached", timeout=20000)
            final = urlparse(page.url)
            if (final.hostname != expected.hostname or
                    final.path.rstrip("/") != expected.path.rstrip("/") or
                    (is_listing and final.query != expected.query)):
                print(f"  URL finale inattendue : {page.url}")
                return None
            html = page.content()
            soup = BeautifulSoup(html, "html.parser")
            if not soup.select_one(selector):
                print("  Contenu attendu absent.")
                return None
            print(f"  HTML reçu : {len(html.encode('utf-8'))} octets", flush=True)
            return SimpleNamespace(text=html)
        except PlaywrightError as exc:
            print(f"  Navigation incomplète : {exc}", flush=True)
            # Une page intermédiaire persistante peut signaler un refus d'accès.
            # On s'arrête plutôt que d'essayer de contourner cette restriction.
            try:
                if "this website requires js enabled and cookies" in page.locator("body").inner_text(timeout=3000).lower():
                    raise RuntimeError("Page intermédiaire persistante : accès non confirmé. Flux conservé.")
            except PlaywrightError:
                pass
            if attempt < attempts:
                time.sleep(attempt * 3)
    return None


# ============================================================
# OUTILS
# ============================================================

MONTHS = {
    "janvier": 1,
    "février": 2,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "août": 8,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
    "decembre": 12,
}


def clean_text(value):
    if not value:
        return ""

    value = unescape(value)
    value = re.sub(r"\s+", " ", value)

    return value.strip()


def absolute_url(value):
    if not value:
        return ""

    return urljoin(BASE_URL, value.strip())


def parse_french_date(value):
    """
    Exemples acceptés :

      Publié le : 12 juin 2026
      12 juin 2026
    """

    if not value:
        return None

    pattern = (
        r"\b(\d{1,2})\s+"
        r"(janvier|février|fevrier|mars|avril|mai|juin|"
        r"juillet|août|aout|septembre|octobre|novembre|"
        r"décembre|decembre)\s+"
        r"(\d{4})\b"
    )

    match = re.search(
        pattern,
        value,
        re.IGNORECASE,
    )

    if not match:
        return None

    day = int(match.group(1))
    month = MONTHS[match.group(2).lower()]
    year = int(match.group(3))

    try:
        return datetime(
            year,
            month,
            day,
            12,
            0,
            0,
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def parse_iso_date(value):
    if not value:
        return None

    value = value.strip()

    try:
        # 2026-06-12T12:00:00+00:00
        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if dt.tzinfo is None:
            dt = dt.replace(
                tzinfo=timezone.utc
            )

        return dt.astimezone(timezone.utc)

    except ValueError:
        return None


# ============================================================
# DÉTECTION DES VRAIS ARTICLES
# ============================================================

def extract_article_links(html):

    soup = BeautifulSoup(
        html,
        "html.parser",
    )

    candidates = []
    seen = set()

    for link in soup.find_all(
        "a",
        href=True,
    ):

        href = absolute_url(
            link.get("href")
        )

        parsed = urlparse(href)

        # Domaine exact
        if parsed.netloc.lower() != "www.defense.gouv.fr":
            continue

        path = parsed.path.rstrip("/")

        # ----------------------------------------------------
        # IMPORTANT :
        #
        # On veut les pages du type :
        #
        # /actualites/mon-article
        #
        # mais PAS :
        #
        # /actualites
        # /actualites/une-rubrique
        #
        # ni :
        #
        # /terre/actualites/...
        # /air/actualites/...
        #
        # puisque notre source est la rubrique générale.
        # ----------------------------------------------------

        if not path.startswith("/actualites/"):
            continue

        slug = path[len("/actualites/"):].strip("/")

        if not slug:
            continue

        # Évite les URLs contenant une nouvelle sous-rubrique
        if "/" in slug:
            continue

        # Exclusion de quelques chemins manifestement techniques
        forbidden = [
            "recherche",
            "contact",
            "mentions-legales",
            "accessibilite",
            "plan-du-site",
        ]

        if slug.lower() in forbidden:
            continue

        if href in seen:
            continue

        title = clean_text(
            link.get_text(" ", strip=True)
        )

        if len(title) < 15:
            continue

        candidates.append(
            {
                "url": href,
                "link_title": title,
            }
        )

        seen.add(href)

        if len(candidates) >= MAX_CANDIDATES:
            break

    print(
        f"{len(candidates)} liens "
        f"/actualites/... candidats trouvés."
    )

    return candidates


# ============================================================
# EXTRACTION D'UNE PAGE D'ARTICLE
# ============================================================

def get_meta(soup, *names):

    for name in names:

        # <meta property="og:title" ...>
        tag = soup.find(
            "meta",
            attrs={
                "property": name
            },
        )

        if tag and tag.get("content"):
            return clean_text(
                tag.get("content")
            )

        # <meta name="description" ...>
        tag = soup.find(
            "meta",
            attrs={
                "name": name
            },
        )

        if tag and tag.get("content"):
            return clean_text(
                tag.get("content")
            )

    return ""


def get_image(soup):

    # OpenGraph = priorité
    image = get_meta(
        soup,
        "og:image",
        "twitter:image",
    )

    if image:
        return absolute_url(image)

    # Fallback : première image avec src
    for img in (soup.find("main") or soup).find_all(
        "img",
        src=True,
    ):

        src = img.get("src", "")

        if src and not src.startswith("data:"):
            return absolute_url(src)

    return ""


def extract_date(soup):

    # 1. OpenGraph / métadonnées
    for meta_name in [
        "article:published_time",
        "datePublished",
        "date",
    ]:

        value = get_meta(
            soup,
            meta_name,
        )

        parsed = parse_iso_date(value)

        if parsed:
            return parsed

    # 2. Balise <time>
    for time_tag in (soup.find("main") or soup).find_all("time"):

        value = (
            time_tag.get("datetime")
            or time_tag.get_text(
                " ",
                strip=True,
            )
        )

        parsed = (
            parse_iso_date(value)
            or parse_french_date(value)
        )

        if parsed:
            return parsed

    # 3. Recherche dans le texte
    text = clean_text(
        (soup.find("main") or soup).get_text(
            " ",
            strip=True,
        )
    )

    return parse_french_date(text)


def extract_title(soup, fallback):

    # OpenGraph
    title = get_meta(
        soup,
        "og:title",
    )

    if title:
        return title

    # H1
    h1 = (soup.find("main") or soup).find("h1")

    if h1:
        title = clean_text(
            h1.get_text(
                " ",
                strip=True,
            )
        )

        if title:
            return title

    return fallback


def extract_description(soup, title):

    # --------------------------------------------------------
    # OpenGraph description
    # --------------------------------------------------------

    description = get_meta(
        soup,
        "og:description",
        "description",
    )

    if description:
        return description[:2000]

    # --------------------------------------------------------
    # On cherche ensuite le premier paragraphe
    # significatif après le H1.
    # --------------------------------------------------------

    h1 = (soup.find("main") or soup).find("h1")

    if h1:

        # Regarde les éléments suivants
        for element in h1.find_all_next(
            ["p", "div"],
            limit=30,
        ):

            text = clean_text(
                element.get_text(
                    " ",
                    strip=True,
                )
            )

            if not text:
                continue

            if text == title:
                continue

            # Ignore les métadonnées
            if (
                "Publié le :" in text
                or "Direction :" in text
            ):
                continue

            # Évite les textes minuscules de navigation
            if len(text) < 50:
                continue

            return text[:2000]

    return ""


def extract_article(
    session,
    candidate,
):

    url = candidate["url"]

    response = fetch(
        session,
        url,
        attempts=2,
    )

    if response is None:
        print(
            "  -> article ignoré"
        )
        return None

    soup = BeautifulSoup(
        response.text,
        "html.parser",
    )

    title = extract_title(
        soup,
        candidate["link_title"],
    )

    published = extract_date(
        soup
    )

    description = extract_description(
        soup,
        title,
    )

    image = get_image(
        soup
    )

    # --------------------------------------------------------
    # Validation
    # --------------------------------------------------------

    if not title:
        print(
            "  -> titre absent : ignoré"
        )
        return None

    if not published:
        print(
            f"  -> date absente : {title}"
        )
        return None

    print(
        f"  ARTICLE : {title}"
    )

    print(
        f"    date : {published.strftime('%d/%m/%Y')}"
    )

    print(
        f"    image : "
        f"{image if image else 'AUCUNE'}"
    )

    print(
        f"    description : "
        f"{description[:120]}..."
        if description
        else
        "    description : AUCUNE"
    )

    return {
        "title": title,
        "link": url,
        "description": description,
        "image": image,
        "published": published,
    }


# ============================================================
# RSS
# ============================================================

def xml_escape(value):
    return escape(
        str(value or ""), {'"': "&quot;", "'": "&apos;"}
    )


def build_description(article):

    parts = []

    image = article["image"]

    if image:

        parts.append(
            "<p>"
            f'<img src="{xml_escape(image)}" '
            'alt="" '
            'style="max-width:100%;height:auto;" />'
            "</p>"
        )

    description = article["description"]

    if description:

        parts.append(
            "<p>"
            f"{xml_escape(description)}"
            "</p>"
        )

    parts.append(
        "<p>"
        f'<a href="{xml_escape(article["link"])}">'
        "Lire l'article complet sur defense.gouv.fr"
        "</a>"
        "</p>"
    )

    return "\n".join(parts)


def build_rss(articles):

    now = datetime.now(
        timezone.utc
    )

    items = []

    for article in articles:

        title = xml_escape(
            article["title"]
        )

        link = xml_escape(
            article["link"]
        )

        guid = xml_escape(
            article["link"]
        )

        pub_date = format_datetime(
            article["published"]
        )

        description = build_description(
            article
        ).replace("]]>", "]]]]><![CDATA[>")

        enclosure = ""

        if article["image"]:

            # On ne prétend pas connaître
            # exactement le type MIME.
            # image/jpeg fonctionne avec la
            # majorité des images du site.
            enclosure = (
                "<enclosure "
                f'url="{xml_escape(article["image"])}" '
                'type="image/jpeg" />'
            )

        items.append(
            f"""
    <item>
      <title>{title}</title>
      <link>{link}</link>
      <guid isPermaLink="true">{guid}</guid>
      <pubDate>{pub_date}</pubDate>

      <description><![CDATA[
{description}
      ]]></description>

      {enclosure}
    </item>
"""
        )

    rss = f"""<?xml version="1.0" encoding="UTF-8"?>

<rss version="2.0"
     xmlns:media="http://search.yahoo.com/mrss/"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">

  <channel>

    <title>{xml_escape(FEED_TITLE)}</title>

    <link>{SOURCE_URL}</link>

    <description>{xml_escape(FEED_DESCRIPTION)}</description>

    <language>fr-fr</language>

    <ttl>60</ttl>

    <lastBuildDate>{format_datetime(now)}</lastBuildDate>

    {''.join(items)}

  </channel>

</rss>
"""

    return rss


# ============================================================
# PROGRAMME PRINCIPAL
# ============================================================

def generate(session):

    print()
    print("=" * 60)
    print(" MINISTÈRE DES ARMÉES - GÉNÉRATION RSS")
    print("=" * 60)
    print()


    # --------------------------------------------------------
    # 1. Page des actualités
    # --------------------------------------------------------

    candidates = []
    seen = set()
    for page_number in range(MAX_LIST_PAGES):
        url = SOURCE_URL if page_number == 0 else f"{SOURCE_URL}?page={page_number}"
        response = fetch(session, url, attempts=2)
        if response is None:
            if page_number == 0:
                raise RuntimeError("Impossible de récupérer les actualités. Flux conservé.")
            break
        found = extract_article_links(response.text)
        for candidate in found:
            if candidate["url"] not in seen:
                candidates.append(candidate)
                seen.add(candidate["url"])
        if len(candidates) >= MAX_CANDIDATES:
            break
        if not BeautifulSoup(response.text, "html.parser").select_one(f'a[href="?page={page_number + 1}"]'):
            break
        time.sleep(1)
    candidates = candidates[:MAX_CANDIDATES]
    print(f"{len(candidates)} liens uniques au total.")

    if len(candidates) < 5:

        raise RuntimeError(
            "Trop peu de vrais articles détectés "
            f"({len(candidates)}). "
            "Le flux précédent n'est PAS remplacé."
        )

    # --------------------------------------------------------
    # 3. Ouverture des articles
    # --------------------------------------------------------

    articles = []

    for candidate in candidates:

        article = extract_article(
            session,
            candidate,
        )

        if article:

            articles.append(
                article
            )

        # On s'arrête dès qu'on a assez
        # d'articles valides.
        if len(articles) >= MAX_ARTICLES:
            break

        # Petite pause pour ne pas marteler
        # le serveur.
        time.sleep(0.5)

    # --------------------------------------------------------
    # 4. Validation finale
    # --------------------------------------------------------

    if len(articles) < 5:

        raise RuntimeError(
            "Moins de 5 articles valides "
            f"ont été récupérés ({len(articles)}). "
            "Le flux précédent n'est PAS remplacé."
        )

    # Tri du plus récent au plus ancien
    articles.sort(
        key=lambda item: item["published"],
        reverse=True,
    )

    articles = articles[
        :MAX_ARTICLES
    ]

    print()
    print(
        f"{len(articles)} articles valides."
    )

    # --------------------------------------------------------
    # 5. Génération du RSS
    # --------------------------------------------------------

    rss = build_rss(
        articles
    )

    # IMPORTANT :
    # feed.xml n'est écrit qu'après validation.
    root = ElementTree.fromstring(rss)
    if len(root.findall("./channel/item")) != len(articles):
        raise RuntimeError("RSS invalide. Flux précédent conservé.")
    temporary = Path("feed.xml.tmp")
    temporary.write_text(rss, encoding="utf-8")
    temporary.replace("feed.xml")

    print()
    print(
        "feed.xml généré avec succès."
    )

    print()
    print("=" * 60)


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(locale="fr-FR")
            try:
                generate(context.new_page())
            finally:
                context.close()
        finally:
            browser.close()


if __name__ == "__main__":
    main()
