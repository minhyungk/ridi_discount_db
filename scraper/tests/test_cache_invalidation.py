import unittest
from unittest.mock import Mock, patch
from scraper.scraper import RidiScraper


class CacheInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.scraper = RidiScraper({})
        self.scraper.session = Mock()

    @patch.dict('os.environ', {'CACHE_REVALIDATE_URL': 'https://example.test/api/revalidate', 'REVALIDATE_SECRET': 'test-only'})
    def test_authenticated_success(self):
        self.scraper.session.post.return_value = Mock(status_code=200)
        self.scraper.session.post.return_value.json.return_value = {'revalidated': True}
        self.scraper.invalidate_site_cache()
        kwargs = self.scraper.session.post.call_args.kwargs
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-only')

    @patch.dict('os.environ', {'CACHE_REVALIDATE_URL': 'https://example.test/api/revalidate', 'REVALIDATE_SECRET': 'test-only'})
    def test_auth_failure_is_reported_without_retries(self):
        self.scraper.session.post.return_value = Mock(status_code=401)
        with self.assertRaisesRegex(RuntimeError, 'DB saved'):
            self.scraper.invalidate_site_cache()
        self.assertEqual(self.scraper.session.post.call_count, 1)

    @patch.dict('os.environ', {'CACHE_REVALIDATE_URL': 'https://example.test/api/revalidate', 'REVALIDATE_SECRET': 'test-only'})
    @patch('scraper.scraper.time.sleep')
    def test_retry_transient_failure(self, sleep):
        ok = Mock(status_code=200)
        ok.json.return_value = {'revalidated': True}
        self.scraper.session.post.side_effect = [Mock(status_code=503), ok]
        self.scraper.invalidate_site_cache()
        self.assertEqual(self.scraper.session.post.call_count, 2)

    @patch('scraper.scraper.time.sleep')
    def test_only_successful_run_invalidates_after_commit(self, sleep):
        s = self.scraper
        conn = Mock()
        s.get_db_connection = Mock(return_value=conn)
        s.init_db = Mock()
        s.backfill_series = Mock()
        s.fetch_all_items = Mock(return_value=[{'book': {'book_id': '1', 'title': 'test'}}])
        s.extract_metadata = Mock(return_value={})
        s._upsert = Mock()
        events = []
        conn.commit.side_effect = lambda: events.append('commit')
        s.invalidate_site_cache = Mock(side_effect=lambda: events.append('invalidate'))
        s.extract_detail = Mock(return_value={'set_price': 100})
        s.run()
        self.assertEqual(events[-2:], ['commit', 'invalidate'])
        s.invalidate_site_cache.reset_mock()
        s.extract_detail.return_value = None
        with self.assertRaises(SystemExit):
            s.run()
        s.invalidate_site_cache.assert_not_called()


if __name__ == '__main__':
    unittest.main()
