from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        ("/index.html", "/"),
        ("/kseb-bill-calculator.html", "/kseb-bill-calculator"),
        ("/kseb-solar-net-metering.html", "/kseb-solar-net-metering"),
        ("/kseb-tariff-slabs.html", "/kseb-tariff-slabs"),
        ("/kseb-bill-calculator/", "/kseb-bill-calculator"),
        ("/kseb-solar-net-metering/", "/kseb-solar-net-metering"),
        ("/kseb-tariff-slabs/", "/kseb-tariff-slabs"),
    ],
)
def test_public_alias_redirects_to_canonical_path(client, alias, canonical):
    for method in ("GET", "HEAD"):
        response = client.request(method, alias + "?ref=example", follow_redirects=False)
        assert response.status_code == 308
        assert response.headers["location"] == canonical + "?ref=example"


def test_public_sitemap_lists_pages_that_are_served_directly(client):
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    namespace = {"site": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    root = ElementTree.fromstring(sitemap.content)
    links = [element.text for element in root.findall("site:url/site:loc", namespace)]
    paths = [urlsplit(link).path for link in links]
    assert set(paths) == {
        "/",
        "/kseb-bill-calculator",
        "/kseb-solar-net-metering",
        "/kseb-tariff-slabs",
    }
    assert len(links) == len(set(links))

    for path in [*paths, "/robots.txt", "/sitemap.xml"]:
        get = client.get(path, follow_redirects=False)
        head = client.head(path, follow_redirects=False)
        assert get.status_code == head.status_code == 200
        assert get.headers["content-type"] == head.headers["content-type"]
        assert head.content == b""
