import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import BytesIO
import json

from scripts import download_semantic_models as downloader
from scripts.download_semantic_models import valid_file, safe_target


class ModelDownloadTests(unittest.TestCase):
    def test_hash_verification_rejects_nonempty_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'weights'
            path.write_bytes(b'good')
            metadata = {'size': 4, 'lfs': {'sha256': hashlib.sha256(b'good').hexdigest()}}
            self.assertTrue(valid_file(path, metadata))
            path.write_bytes(b'evil')
            self.assertFalse(valid_file(path, metadata))

    def test_git_blob_and_nested_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = safe_target(root, 'nested/config.json')
            path.parent.mkdir()
            path.write_bytes(b'abc')
            metadata = {'size': 3, 'blobId': hashlib.sha1(b'blob 3\0abc').hexdigest()}
            self.assertTrue(valid_file(path, metadata))
            with self.assertRaises(ValueError):
                safe_target(root, '../outside')

    def test_corrupt_existing_file_is_replaced_from_verified_download(self):
        payload = b'good'
        metadata = {'rfilename': 'sub/weights', 'size': len(payload),
                    'lfs': {'sha256': hashlib.sha256(payload).hexdigest()}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'models' / 'layout' / 'sub' / 'weights'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'evil')
            def response(request, timeout):
                url = getattr(request, 'full_url', request)
                if '/api/models/' in url:
                    return BytesIO(json.dumps({'siblings': [metadata]}).encode())
                return BytesIO(payload)
            with patch.object(downloader, 'ROOT', root), patch.object(downloader.urllib.request, 'urlopen', side_effect=response):
                downloader.download_model('layout')
            self.assertEqual(target.read_bytes(), payload)

    def test_bad_download_never_replaces_existing_file(self):
        expected = b'good'
        metadata = {'rfilename': 'weights', 'size': len(expected),
                    'lfs': {'sha256': hashlib.sha256(expected).hexdigest()}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'models' / 'layout' / 'weights'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'old!')
            def response(request, timeout):
                url = getattr(request, 'full_url', request)
                if '/api/models/' in url:
                    return BytesIO(json.dumps({'siblings': [metadata]}).encode())
                return BytesIO(b'evil')
            with patch.object(downloader, 'ROOT', root), patch.object(downloader.urllib.request, 'urlopen', side_effect=response):
                with self.assertRaisesRegex(ValueError, 'integrity check'):
                    downloader.download_model('layout')
            self.assertEqual(target.read_bytes(), b'old!')
