import json,tempfile,unittest
from unittest.mock import patch
from pathlib import Path
from monitor.store import Store,now
from monitor.llm import ModelClassifier

class FullBodyTests(unittest.TestCase):
    def test_cache_queue_and_model_request_keep_tail_after_24000_chars(self):
        body='TPU power issue\n'+'正文上下文。'*5000+'\n影响范围：1 x TPU subblock\nsubblock ID:\nsynthetic-tail-id-001'
        msg={'id':'long','thread_id':'long','subject':'power issue','sender':'synthetic@example.test','body':body,'received_at':now(),'labels':['INBOX']}
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'test.db')
            store.record(msg,None,model_enabled=True)
            job=store.model_job();actual=store.model_message(job)
            self.assertEqual(actual['body'],body)
            self.assertEqual(json.loads(job['message'])['body'],body)
            captured={}
            def request(*args,**kw):
                captured.update(json.loads(kw['payload']['messages'][1]['content']))
                raise RuntimeError('synthetic stop before network')
            with patch('monitor.llm.request_json',side_effect=request):
                with self.assertRaises(RuntimeError):
                    ModelClassifier({'model':'synthetic','base_url':'https://example.test','api_key':'synthetic'}).classify(actual)
            self.assertEqual(captured['body'],body)
            store.db.close()
    def test_explicitly_authorized_full_body_has_no_application_cap(self):
        body='x'*100001+'\nsubblock ID: synthetic-tail'
        with patch('monitor.llm.request_json', side_effect=RuntimeError('stop')) as request:
            with self.assertRaises(RuntimeError):
                ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'test'}).classify({'subject':'power issue','sender':'test','body':body})
            payload=request.call_args.kwargs['payload']
            self.assertEqual(json.loads(payload['messages'][1]['content'])['body'],body)
