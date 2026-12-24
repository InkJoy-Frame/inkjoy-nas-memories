"""ISFR layout publish: original photo plus adjust, local crop/fill stay local."""

import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api_client import InkJoyClient  # noqa: E402
from image_utils import encode_image_for_publish  # noqa: E402


class PublishAdjustClientTest(unittest.TestCase):
    def test_publish_sends_adjust_and_timezone(self):
        client = InkJoyClient('https://openapi.example', token='tok')
        captured = {}

        def fake_post(url, files=None, data=None, timeout=None):
            captured['url'] = url
            captured['files'] = files
            captured['data'] = data
            resp = MagicMock()
            resp.raise_for_status = lambda: None
            resp.json = lambda: {'code': 0, 'data': 99}
            return resp

        client.session.post = fake_post
        result = client.publish_image(
            'dev-1', b'png-bytes', filename='image.png',
            adjust='auto', timezone='Asia/Shanghai',
        )

        self.assertEqual(result, 99)
        self.assertTrue(captured['url'].endswith('/api/v1/devices/dev-1/publish'))
        self.assertEqual(captured['data']['adjust'], 'AUTO')
        self.assertEqual(captured['data']['timezone'], 'Asia/Shanghai')
        self.assertIn('file', captured['files'])

    def test_local_publish_omits_adjust(self):
        client = InkJoyClient('https://openapi.example', token='tok')
        captured = {}

        def fake_post(url, files=None, data=None, timeout=None):
            captured['data'] = data
            resp = MagicMock()
            resp.raise_for_status = lambda: None
            resp.json = lambda: {'code': 0, 'data': 1}
            return resp

        client.session.post = fake_post
        client.publish_image('dev-1', b'jpg-bytes', filename='image.jpg')
        self.assertIsNone(captured['data'])


class EncodeOriginalTest(unittest.TestCase):
    def test_encode_keeps_original_aspect(self):
        img = Image.new('RGB', (80, 40), (12, 34, 56))
        buf = BytesIO()
        img.save(buf, format='JPEG')
        buf.seek(0)
        raw, ext, mime = encode_image_for_publish(buf, '.jpg')
        out = Image.open(BytesIO(raw))
        self.assertEqual(out.size, (80, 40))
        self.assertIn(ext, ('png', 'jpeg'))
        self.assertTrue(mime.startswith('image/'))


class SchedulerIsfrTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.images = Path(self.tmp.name) / 'images'
        self.images.mkdir()
        Image.new('RGB', (60, 30), (200, 10, 10)).save(self.images / 'wide.jpg', 'JPEG')

    def tearDown(self):
        self.tmp.cleanup()

    def test_isfr_schedule_publishes_original_with_adjust(self):
        import scheduler_manager

        published = {}

        class FakeClient:
            def __init__(self, server_url, token=None):
                self.server_url = server_url

            def login(self, email, password):
                return {'token': 'tok'}

            def get_devices(self):
                return [{'deviceId': 'dev-1', 'orientation': 0}]

            def publish_image(self, device_id, image_data, filename='image.png', adjust=None, timezone=None):
                published['device_id'] = device_id
                published['adjust'] = adjust
                published['timezone'] = timezone
                published['size'] = Image.open(BytesIO(image_data)).size
                published['filename'] = filename
                return 7

        schedule = {
            'id': 3,
            'enabled': 1,
            'account_id': 1,
            'device_id': 'dev-1',
            'device_width': 480,
            'device_height': 800,
            'device_orientation': 0,
            'folder_path': '',
            'resize_mode': 'isfr_fill',
        }
        account = {
            'id': 1,
            'email': 'a@example.com',
            'password': 'pw',
            'server_url': 'https://openapi.example',
        }

        fake_db = types.ModuleType('database')
        fake_db.get_schedule = lambda schedule_id: schedule
        fake_db.get_account = lambda account_id: account
        fake_db.update_account_token = lambda *args, **kwargs: None
        status = MagicMock()
        fake_db.update_schedule_run_status = status

        with patch.object(scheduler_manager, '_images_dir', str(self.images)), \
             patch.object(scheduler_manager, '_tz', 'Asia/Shanghai'), \
             patch.dict(sys.modules, {'database': fake_db}), \
             patch('api_client.InkJoyClient', FakeClient):
            scheduler_manager.execute_schedule(3)

        status.assert_called_with(3, 'success')
        self.assertEqual(published['adjust'], 'FILL')
        self.assertEqual(published['device_id'], 'dev-1')
        self.assertEqual(published['size'], (60, 30))
        self.assertEqual(published['timezone'], 'Asia/Shanghai')

    def test_local_crop_schedule_still_matches_panel_size(self):
        import scheduler_manager

        published = {}

        class FakeClient:
            def __init__(self, server_url, token=None):
                pass

            def login(self, email, password):
                return {'token': 'tok'}

            def get_devices(self):
                return [{'deviceId': 'dev-1', 'orientation': 0}]

            def publish_image(self, device_id, image_data, filename='image.png', adjust=None, timezone=None):
                published['adjust'] = adjust
                published['size'] = Image.open(BytesIO(image_data)).size
                return 8

        schedule = {
            'id': 4,
            'enabled': 1,
            'account_id': 1,
            'device_id': 'dev-1',
            'device_width': 48,
            'device_height': 80,
            'device_orientation': 0,
            'folder_path': '',
            'resize_mode': 'crop',
        }
        account = {
            'id': 1,
            'email': 'a@example.com',
            'password': 'pw',
            'server_url': 'https://openapi.example',
        }

        fake_db = types.ModuleType('database')
        fake_db.get_schedule = lambda schedule_id: schedule
        fake_db.get_account = lambda account_id: account
        fake_db.update_account_token = lambda *args, **kwargs: None
        status = MagicMock()
        fake_db.update_schedule_run_status = status

        with patch.object(scheduler_manager, '_images_dir', str(self.images)), \
             patch.dict(sys.modules, {'database': fake_db}), \
             patch('api_client.InkJoyClient', FakeClient):
            scheduler_manager.execute_schedule(4)

        status.assert_called_with(4, 'success')
        self.assertIsNone(published['adjust'])
        self.assertEqual(published['size'], (48, 80))


if __name__ == '__main__':
    unittest.main()
