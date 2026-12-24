import json
from zipfile import ZipFile

from bs4 import BeautifulSoup
from core.tests.base import UserFactory
from django.test import TestCase
from django.utils.cache import has_vary_header
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.validation import validate_schema

from library.tests.base import CodebaseFactory, ReleaseSetup
from library.urls import router
from library.views import CodebaseReleaseViewSet


class ReleaseCodeMetaTestCase(TestCase):
    def setUp(self):
        submitter = UserFactory().create(first_name="Alex", last_name="Modeler")
        self.codebase = CodebaseFactory(submitter=submitter).create(identifier="codemeta-test")
        self.release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        self.url = self.release.get_absolute_url()

    def test_published_representations(self):
        self.release.publish()
        html = self.client.get(self.url, HTTP_ACCEPT="text/html")
        response = self.client.get(self.url, HTTP_ACCEPT="application/ld+json")
        self.assertEqual(html.status_code, 200)
        self.assertTrue(html["Content-Type"].startswith("text/html"))
        self.assertTrue(has_vary_header(html, "Accept"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/ld+json")
        self.assertTrue(has_vary_header(response, "Accept"))
        record = response.json()
        self.assertEqual(record["@context"], "https://w3id.org/codemeta/3.0")
        self.assertEqual(record["@type"], "SoftwareSourceCode")
        self.assertEqual(record["@id"], self.release.comses_permanent_url)
        self.assertEqual(record["version"], self.release.version_number)
        self.assertEqual(record["name"], self.codebase.title)
        self.assertEqual(record["author"][0]["familyName"], "Modeler")
        for field in ("hasChangePerm", "hasDeletePerm", "urls", "versionNumber"):
            self.assertNotIn(field, record)
        with ZipFile(self.release.get_fs_api().archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json")), record)

        scripts = BeautifulSoup(html.content, "html.parser").select('script[type="application/ld+json"]')
        records = [json.loads(script.string) for script in scripts]
        self.assertEqual([item for item in records if item.get("@type") == "SoftwareSourceCode"], [record])

        alias = self.client.get(self.url, {"format": "jsonld"})
        self.assertEqual(alias["Content-Type"], "application/ld+json")
        self.assertEqual(alias.json(), record)

    def test_existing_release_representations(self):
        self.release.publish()
        for accept in (None, "*/*", "text/html,*/*;q=0.8"):
            with self.subTest(accept=accept):
                headers = {"HTTP_ACCEPT": accept} if accept else {}
                page = self.client.get(self.url, **headers)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(page["Content-Type"].startswith("text/html"))
                self.assertTrue(has_vary_header(page, "Accept"))
                self.assertContains(page, 'type="application/ld+json"')

        app = self.client.get(self.url, HTTP_ACCEPT="application/json")
        self.assertEqual(app["Content-Type"], "application/json")
        self.assertEqual(app.json()["versionNumber"], self.release.version_number)
        self.assertIn("hasChangePerm", app.json())
        self.assertNotContains(app, self.release.submitter.email)
        self.client.force_login(self.release.submitter)
        signed_in = self.client.get(self.url, HTTP_ACCEPT="application/json").json()
        self.assertEqual(signed_in["submitter"]["memberProfile"]["email"], self.release.submitter.email)
        contributor = signed_in["releaseContributors"][0]["contributor"]
        self.assertEqual(contributor["email"], self.release.submitter.email)

    def test_anonymous_draft_access(self):
        app = self.client.get(self.url, HTTP_ACCEPT="application/json")
        self.assertIn(app.status_code, (403, 404))
        response = self.client.get(self.url, HTTP_ACCEPT="application/ld+json")
        self.assertEqual(response.status_code, app.status_code)
        self.assertNotIn("@context", response.json())

    def test_other_actions_reject_jsonld(self):
        for response in (
            self.client.get(self.release.get_list_url(), HTTP_ACCEPT="application/ld+json"),
            self.client.put(self.url, HTTP_ACCEPT="application/ld+json"),
        ):
            self.assertEqual(response.status_code, 406)


class ReleaseSchemaTestCase(TestCase):
    def test_release_operation_schema(self):
        patterns = [pattern for pattern in router.urls if pattern.callback.cls is CodebaseReleaseViewSet]
        schema = SchemaGenerator(patterns=patterns).get_schema(public=True)
        validate_schema(schema)
        path = "/codebases/{identifier}/releases/{version_number}/"
        retrieve = schema["paths"][path]["get"]
        format_param = next(param for param in retrieve["parameters"] if param["name"] == "format")
        self.assertIn("jsonld", format_param["schema"]["enum"])
        detail = retrieve["responses"]["200"]["content"]
        self.assertEqual(set(detail), {"application/json", "text/html", "application/ld+json"})
        self.assertIn("@context", detail["application/ld+json"]["schema"]["properties"])
        for url, operations in schema["paths"].items():
            for method, operation in operations.items():
                if (url, method) != (path, "get"):
                    for response in operation["responses"].values():
                        self.assertNotIn("application/ld+json", response.get("content", {}))
