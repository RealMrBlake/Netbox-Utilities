from django.test import SimpleTestCase

from netbox_utilities import software_latest as latest


class NameCandidatesTest(SimpleTestCase):
    def test_strips_vendor_architecture_language_and_version(self):
        self.assertEqual(
            latest.name_candidates("Mozilla Firefox (x64 de)", "Mozilla"),
            ["firefox", "mozilla-firefox", "mozillafirefox"],
        )
        self.assertEqual(latest.name_candidates("7-Zip 23.01 (x64)")[:2], ["7-zip", "7zip"])
        self.assertEqual(latest.name_candidates("Notepad++ (64-bit x64)")[0], "notepad++")
        self.assertEqual(latest.name_candidates("VLC media player", "VideoLAN")[0], "vlc-media-player")
        self.assertEqual(latest.name_candidates("VLC media player", "VideoLAN")[-1], "vlc")

    def test_single_word_is_kept_even_if_it_is_a_vendor(self):
        self.assertEqual(latest.name_candidates("Google")[0], "google")


class CompareTest(SimpleTestCase):
    def test_precision_of_online_version_counts(self):
        self.assertEqual(latest.compare("128.0.3.8945", "128.0.3"), "current")
        self.assertEqual(latest.compare("128.0", "128.0.3"), "outdated")
        self.assertEqual(latest.compare("129.0", "128.0.3"), "current")
        self.assertEqual(latest.compare("9.11", "10.2"), "outdated")
        self.assertEqual(latest.compare("unbekannt", "10.2"), "unknown")

    def test_newest_is_numeric(self):
        self.assertEqual(latest.newest(["9.11", "10.2", "10.10", None]), "10.10")
        self.assertEqual(latest.newest(["161.0.0", "161.0", "160.0.1"]), "161.0")


class ParseTest(SimpleTestCase):
    def test_endoflife_prefers_supported_cycles(self):
        payload = {
            "result": {
                "releases": [
                    {"name": "esr", "isEol": False, "latest": {"name": "128.5.0"}},
                    {"name": "133", "isEol": False, "latest": {"name": "133.0.3"}},
                    {"name": "old", "isEol": True, "latest": {"name": "200.0"}},
                ]
            }
        }
        self.assertEqual(latest.parse_endoflife(payload), "133.0.3")
        self.assertIsNone(latest.parse_endoflife({"result": {"releases": []}}))

    def test_repology_prefers_windows_repositories(self):
        packages = [
            {"repo": "arch", "version": "24.09", "status": "newest"},
            {"repo": "debian", "version": "24.09", "status": "newest"},
            {"repo": "winget", "version": "24.08", "status": "newest"},
            {"repo": "chocolatey", "version": "24.08", "status": "newest"},
            {"repo": "ubuntu", "version": "23.01", "status": "outdated"},
        ]
        self.assertEqual(latest.parse_repology(packages), "24.08")
        self.assertEqual(latest.parse_repology(packages[:2]), "24.09")
        self.assertIsNone(latest.parse_repology([{"repo": "x", "version": "1", "status": "outdated"}]))


class FindLatestTest(SimpleTestCase):
    def fake_fetch(self, answers):
        calls = []

        def fetch(url):
            calls.append(url)
            for fragment, answer in answers.items():
                if fragment in url:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            return None

        return fetch, calls

    def test_tries_candidates_and_combines_sources(self):
        latest.REPOLOGY_INTERVAL = 0
        fetch, calls = self.fake_fetch(
            {
                "endoflife.date/api/v1/products/firefox/": {
                    "result": {"releases": [{"isEol": False, "latest": {"name": "133.0.3"}}]}
                },
                "repology.org/api/v1/project/firefox": [{"repo": "winget", "version": "133.0.3", "status": "newest"}],
            }
        )
        result = latest.find_latest(
            "Mozilla Firefox (x64 de)", "Mozilla", sources=["endoflife", "repology"], mapping={}, fetch=fetch
        )

        self.assertEqual(result["latest"], "133.0.3")
        self.assertEqual([hit["source"] for hit in result["found"]], ["endoflife", "repology"])
        self.assertEqual(len(calls), 2)

    def test_manual_mapping_and_disabling(self):
        fetch, calls = self.fake_fetch(
            {"products/chrome/": {"result": {"releases": [{"isEol": False, "latest": {"name": "131.0.6778.86"}}]}}}
        )
        mapping = {"google chrome": {"endoflife": "chrome"}, "Intern Tool": False}

        result = latest.find_latest("Google Chrome", sources=["endoflife", "repology"], mapping=mapping, fetch=fetch)
        self.assertEqual(result["latest"], "131.0.6778.86")
        self.assertEqual(len(calls), 1)  # repology has no mapping entry and is skipped

        self.assertTrue(latest.find_latest("Intern Tool", mapping=mapping, fetch=fetch)["disabled"])

    def test_network_errors_are_reported_not_raised(self):
        fetch, _ = self.fake_fetch({"endoflife": OSError("timeout")})
        result = latest.find_latest("Firefox", sources=["endoflife"], mapping={}, fetch=fetch)

        self.assertIsNone(result["latest"])
        self.assertIn("endoflife.date: timeout", result["errors"])


class SslContextTest(SimpleTestCase):
    def test_verifies_certificates_without_strict_x509_checks(self):
        import ssl

        context = latest.ssl_context()

        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertFalse(context.verify_flags & getattr(ssl, "VERIFY_X509_STRICT", 0))


CHOCOLATEY_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices"
      xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata" xmlns="http://www.w3.org/2005/Atom">
  <entry><title type="text">vlc</title>
    <m:properties><d:Title>VLC media player</d:Title><d:Version>3.0.24</d:Version></m:properties></entry>
  <entry><title type="text">vlc.portable</title>
    <m:properties><d:Title>VLC media player (Portable)</d:Title><d:Version>3.0.21</d:Version></m:properties></entry>
  <entry><title type="text">vlc-nightly</title>
    <m:properties><d:Title>VLC nightly</d:Title><d:Version>4.0.0</d:Version></m:properties></entry>
</feed>"""


class PackageSourcesTest(SimpleTestCase):
    def test_package_ids_follow_chocolatey_and_scoop_spelling(self):
        self.assertIn("notepadplusplus", latest.package_ids("Notepad++ (64-bit x64)"))
        self.assertEqual(latest.package_ids("Google Chrome", "Google LLC")[:2], ["chrome", "googlechrome"])

    def test_winget_identifier_from_manufacturer_and_name(self):
        self.assertEqual(latest.winget_ids("Mozilla Firefox (x64 de)", "Mozilla"), ["Mozilla.Firefox"])
        self.assertEqual(latest.winget_ids("Firefox", "Mozilla"), ["Mozilla.Firefox"])

    def test_chocolatey_accepts_exact_id_or_title_only(self):
        version, package_id = latest.parse_chocolatey(CHOCOLATEY_XML, ["vlc"], set())
        self.assertEqual((version, package_id), ("3.0.24", "vlc"))
        self.assertEqual(latest.parse_chocolatey(CHOCOLATEY_XML, [], {"vlc media player"})[0], "3.0.24")
        self.assertEqual(latest.parse_chocolatey(CHOCOLATEY_XML, ["vlcplayer"], {"other"}), (None, None))
        self.assertEqual(latest.parse_chocolatey("<broken", ["vlc"], set()), (None, None))

    def test_scoop_tries_buckets_until_a_manifest_exists(self):
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            return {"version": "161.0"} if "/Extras/" in url and url.endswith("/firefox.json") else None

        hit = latest.query_scoop("Mozilla Firefox", "Mozilla", fetch=fetch)
        self.assertEqual((hit["version"], hit["project"]), ("161.0", "extras/firefox"))
        self.assertEqual(len(calls), 2)

    def test_winget_needs_token_and_skips_sub_packages(self):
        listing = [
            {"name": "160.0.1", "type": "dir"},
            {"name": "99.0", "type": "dir"},
            {"name": "ESR", "type": "dir"},
            {"name": "README.md", "type": "file"},
        ]
        seen = {}

        def fetch(url, headers=None, **kwargs):
            seen.update(url=url, headers=headers)
            return listing

        self.assertIsNone(latest.query_winget("Firefox", "Mozilla", fetch=fetch, token=""))
        hit = latest.query_winget("Firefox", "Mozilla", fetch=fetch, token="secret")
        self.assertEqual(hit["version"], "160.0.1")
        self.assertTrue(seen["url"].endswith("/contents/manifests/m/Mozilla/Firefox"))
        self.assertEqual(seen["headers"]["Authorization"], "Bearer secret")

    def test_mapping_passes_ids_to_package_sources(self):
        def fetch(url, **kwargs):
            return {"version": "3.0.24"} if url.endswith("/bucket/vlc.json") else None

        result = latest.find_latest(
            "VLC media player", sources=["scoop"], mapping={"VLC media player": {"scoop": "vlc"}}, fetch=fetch
        )
        self.assertEqual(result["latest"], "3.0.24")


class ReachabilityTest(SimpleTestCase):
    def setUp(self):
        latest.REPOLOGY_INTERVAL = 0
        latest._repology_paused_until = 0.0

    def tearDown(self):
        latest._repology_paused_until = 0.0

    def test_unknown_product_with_one_failing_source_is_not_unreachable(self):
        def fetch(url, **kwargs):
            if "repology" in url:
                raise OSError("Network is unreachable")

        result = latest.find_latest("Sophos Endpoint Agent", sources=["endoflife", "repology"], mapping={}, fetch=fetch)

        self.assertIsNone(result["latest"])
        self.assertFalse(result["unreachable"])
        self.assertEqual(len(result["errors"]), 1)

    def test_all_sources_failing_is_unreachable(self):
        def fetch(url, **kwargs):
            raise OSError("down")

        result = latest.find_latest("Firefox", sources=["endoflife", "scoop"], mapping={}, fetch=fetch)
        self.assertTrue(result["unreachable"])

    def test_repology_pauses_after_a_network_error(self):
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            raise OSError("Network is unreachable")

        latest.find_latest("Firefox", sources=["repology"], mapping={}, fetch=fetch)
        result = latest.find_latest("Thunderbird", sources=["repology"], mapping={}, fetch=fetch)

        self.assertEqual(len(calls), 1)
        self.assertIn("pausiert", result["errors"][0])

    def test_winget_without_token_is_not_asked(self):
        result = latest.find_latest("Firefox", sources=["winget"], mapping={}, fetch=lambda url, **kwargs: 1 / 0)
        self.assertEqual(result["errors"], [])
