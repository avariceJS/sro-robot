from __future__ import annotations

from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from app.api.deps import current_user
from app.api import routes_kad_helper
from app.kad_helper_package import FILES, STORE_ORIGIN, development_archive, store_archive


class KadHelperDistributionTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(routes_kad_helper.router)
        self.app.mount('/static', StaticFiles(directory='app/web/static'), name='static')
        self.app.add_api_route('/debtors/intake', lambda: {}, name='tasks_page')
        self.app.add_api_route('/logout', lambda: {}, name='logout')
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()

    def test_staff_setup_bookmark_redirects_to_search(self):
        self.app.dependency_overrides[current_user] = lambda: SimpleNamespace(display_name='Synthetic employee')
        response = self.client.get('/kad-helper', follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/debtors/intake')

    def test_privacy_disclosure_is_public_and_describes_unselected_candidates(self):
        response = self.client.get('/kad-helper/privacy')
        self.assertEqual(response.status_code, 200)
        self.assertIn('/debtors/intake', response.text)
        self.assertIn('полный список видимых строк хронологии', response.text)
        self.assertIn('отправляет текст документа в DeepSeek', response.text)
        self.assertIn('передаёт в DeepSeek весь PDF', response.text)
        self.assertIn('При недоступности DeepSeek резервное распознавание выполняется на сервере организации', response.text)
        self.assertIn('все введённые номера', response.text)
        self.assertIn('зашифрованный список', response.text)
        self.assertIn('webRequest', response.text)
        self.assertIn('Повтор можно отменить', response.text)
        self.assertIn('единственный видимый PDF', response.text)

    def test_authentication_precedes_store_page_and_developer_package(self):
        def deny():
            raise HTTPException(status_code=401)
        self.app.dependency_overrides[current_user] = deny
        self.assertEqual(self.client.get('/kad-helper').status_code, 401)
        self.assertEqual(self.client.get('/kad-helper/download').status_code, 401)

    def test_production_has_no_unpacked_download_route(self):
        self.app.dependency_overrides[current_user] = lambda: SimpleNamespace(display_name='Synthetic employee')
        with patch.object(routes_kad_helper.settings, 'debug', False):
            self.assertEqual(self.client.get('/kad-helper/download').status_code, 404)

    def test_development_archive_is_deterministic_and_explicitly_local(self):
        raw = development_archive()
        self.assertEqual(raw, development_archive())
        with ZipFile(BytesIO(raw)) as archive:
            self.assertEqual(set(archive.namelist()), set(FILES))
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['version'], '0.3.14')
            self.assertEqual(manifest['permissions'], ['storage', 'debugger', 'webRequest'])
            self.assertIn('http://localhost/*', manifest['host_permissions'])
            self.assertIn('person-office.js', next(item['js'] for item in manifest['content_scripts']
                                                   if 'service.js' in item['js']))
            self.assertIn('person-preview.js', manifest['background']['scripts'])
            self.assertIn(b'person-preview.js', archive.read('background.js'))
            self.assertIn(b'person-preview-capabilities', archive.read('background.js'))

    def test_static_store_packages_are_origin_pinned_and_browser_specific(self):
        self.assertEqual(store_archive('chrome'), store_archive('chrome'))
        for browser in ('chrome', 'edge', 'firefox'):
            with self.subTest(browser=browser), ZipFile(BytesIO(store_archive(browser))) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                self.assertEqual(manifest['version'], '0.3.14')
                self.assertEqual(set(archive.namelist()), set(FILES) - {'README.md', 'person-office.js', 'person-preview.js'})
                self.assertEqual(manifest['host_permissions'], ['https://kad.arbitr.ru/*', STORE_ORIGIN + '/*'])
                service = next(item for item in manifest['content_scripts'] if 'service.js' in item['js'])
                self.assertEqual(service['matches'], [STORE_ORIGIN + '/*'])
                self.assertNotIn('externally_connectable', manifest)
                for filename in archive.namelist():
                    if filename.endswith(('.js', '.json')):
                        self.assertNotRegex(archive.read(filename), rb'localhost|127\.0\.0\.1|person-(office|preview)|SroPersonPreview')
                self.assertIn(b"importScripts('protocol.js', 'native-pdf.js', 'bridge.js')", archive.read('background.js'))
                self.assertIn(b'SroKadBridge.receive', archive.read('background.js'))
                self.assertIn(STORE_ORIGIN, archive.read('popup.js').decode())
                if browser in {'chrome', 'edge'}:
                    self.assertEqual(manifest['permissions'], ['storage', 'debugger', 'webRequest'])
                    self.assertNotIn('optional_permissions', manifest)
                    self.assertNotIn('scripts', manifest['background'])
                    self.assertIn('service_worker', manifest['background'])
                else:
                    self.assertEqual(manifest['permissions'], ['storage'])
                    self.assertEqual(manifest['optional_permissions'], ['webRequest', 'webRequestBlocking', 'webRequestFilterResponse'])
                    self.assertNotIn('service_worker', manifest['background'])
                    self.assertIn('scripts', manifest['background'])

    def test_packager_rejects_unknown_browser_without_reading_sources(self):
        with self.assertRaises(ValueError):
            store_archive('safari')


if __name__ == '__main__':
    unittest.main()
