import io
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError
from zipfile import ZipFile

from patent_collector import store
from patent_collector.figures import save_figures


class FigureTests(unittest.TestCase):
    def test_partial_retry_keeps_bytes_and_ignores_other_images(self):
        prefix = 'https://patentimages.storage.googleapis.com/'
        body = f'''<article><img src="https://example.com/logo.png">
        <li itemprop="images"><img itemprop="thumbnail" src="{prefix}one.png">
        <img itemprop="thumbnail" src="{prefix}two.png"></li></article>'''
        image = b'\x89PNG\r\n\x1a\nimage'

        class Response(io.BytesIO):
            headers = Message()

        Response.headers['Content-Type'] = 'image/png'
        opener = Mock()
        opener.open.side_effect = [Response(image), URLError('temporary'), Response(image)]
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            with store.connect(root / 'patents.db') as db, patch(
                'patent_collector.figures.build_opener', return_value=opener,
            ):
                db.execute("INSERT INTO patents VALUES('CN123A','{}','pending')")
                added, errors, complete = save_figures(db, 'CN123A', body)
                self.assertEqual(added, 1)
                self.assertEqual(len(errors), 1)
                self.assertFalse(complete)
                self.assertEqual(save_figures(db, 'CN123A', body), (1, [], True))
                self.assertEqual(save_figures(db, 'CN123A', body), (0, [], True))
                self.assertEqual(opener.open.call_count, 3)
                store.export_zip(db, root / 'out.zip')
            with ZipFile(root / 'out.zip') as archive:
                names = [name for name in archive.namelist() if name.startswith('figures/CN123A/')]
                self.assertEqual(len(names), 2)
                self.assertEqual([archive.read(name) for name in names], [image, image])
