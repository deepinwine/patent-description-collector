import pathlib
import shutil
import tempfile
import unittest
import warnings

from patent_collector.baseline import snapshot as sn
from patent_collector.baseline.cli import REPO
from patent_collector.profile import cli
from patent_collector.reader import Reader, SnapshotMismatch
from tests.test_profile import args, sample_documents, write_shards

warnings.simplefilter('ignore', ResourceWarning)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.root = self.tmp / 'data'
        write_shards(self.root, sample_documents())
        self.out = self.root / 'profile'          # where the profile commands put it by default
        self.assertEqual(cli.run(args(self.root, self.out, profile_action='all')), 0)
        self.manifest = self.out.parent / 'p0' / sn.MANIFEST
        sn.build(self.root, self.manifest.parent, REPO, 1, hash_db=False)       # the code state is this repository's

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_locate_and_read_texts_by_language(self):
        with Reader(self.root, self.manifest) as reader:
            numbers = ['US-0000001-A', 'CN-0000003-A', 'JP-0000004-A', 'XX-0000000-A']
            located = reader.locate(numbers)
            self.assertEqual(sorted(located), sorted(numbers[:3]))                       # what is not in the collection is left out
            rows = reader.read(located)
            self.assertEqual(rows['US-0000001-A']['title_localized'], {'en': 'Semiconductor device'})
            self.assertEqual(rows['US-0000001-A']['description_localized'], {'en': 'A detailed description.'})
            self.assertEqual(rows['CN-0000003-A']['title_localized'], {'zh': '半导体器件'})   # the empty English entry is dropped
            self.assertEqual(rows['JP-0000004-A']['description_localized'], {'ja': '本発明は…'})
            self.assertNotIn('claims_localized', rows['JP-0000004-A']['abstract_localized'])
            with_lists = reader.read({'US-0000001-A': located['US-0000001-A']}, fields=('title_localized',), with_lists=True)
            self.assertEqual([code for code in with_lists['US-0000001-A']['cpc']], [{'code': 'H10B12/31', 'inventive': True, 'first': False, 'tree': ''}] * 2)
            document = reader.document('US-0000001-A')
            self.assertEqual(document['texts']['claims_localized'], {'en': '1. A method'})
            self.assertEqual(document['scalars']['country_code'], 'US')
            self.assertEqual(document['codes']['cpc'], ['H10B12/31', 'H10B12/31'])
            self.assertEqual(document['parties']['assignee_harmonized'], [('ACME SEMICONDUCTOR CO', 'US')])
            self.assertEqual(document['locator']['snapshot_id'], reader.manifest['snapshot_id'])
            self.assertEqual(document['locator']['crc32c'], reader.shards[document['locator']['shard']]['crc32c'])
        self.assertIsNone(Reader(self.root, self.manifest).document('XX-0000000-A'))

    def test_a_changed_shard_or_a_stale_locator_never_returns_another_document(self):
        with Reader(self.root, self.manifest) as reader:
            located = reader.locate(['US-0000001-A', 'US-0000002-B2'])
            # a locator into the wrong row: the row carries another publication number
            stale = {'US-0000001-A': dict(located['US-0000001-A'], row_in_group=located['US-0000002-B2']['row_in_group'])}
            with self.assertRaises(SnapshotMismatch):
                reader.read(stale)
            # a locator beyond the rows of the row group
            with self.assertRaises(SnapshotMismatch):
                reader.read({'US-0000001-A': dict(located['US-0000001-A'], row_in_group=10_000)})
            with self.assertRaises(SnapshotMismatch):
                reader.check_shard('part-99999.parquet')
            reader.close()
            shard = reader.data / located['US-0000001-A']['shard']
            # the shard changed on disk: its size gives it away before anything is read
            with open(shard, 'ab') as fh:
                fh.write(b'x')
            with Reader(self.root, self.manifest) as reader:
                with self.assertRaises(SnapshotMismatch):
                    reader.read(reader.locate(['US-0000001-A']))
                with self.assertRaisesRegex(SnapshotMismatch, 'baseline verify'):
                    reader.check_shard(shard.name)


if __name__ == '__main__':
    unittest.main()
