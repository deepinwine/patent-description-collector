import unittest,json,sqlite3,tempfile,pathlib
from unittest.mock import Mock
from patent_collector.identifiers import candidates,fetch_description
from patent_collector.store import connect,save_document

META={'Publication Date':'2016-07-12','Application Date':'2015-09-08','Title':'Module'}
def page(pub,pubdate='2016-07-12',filing='2015-09-08',body=None):
 return ('<html lang="en"><link rel="canonical" href="https://patents.google.com/patent/'+pub+'/en"><meta name="DC.title" content="Module"><time itemprop="publicationDate" datetime="'+pubdate+'"></time><time itemprop="filingDate" datetime="'+filing+'"></time><section itemprop="description"><p>'+(body if body is not None else '说明书全文 '*100)+'</p></section></html>').encode()

class IdentifierTests(unittest.TestCase):
 def test_modern_and_historical_korean_formats(self):
  self.assertIn('KR20160083794A',[p for p,r in candidates('KR1020160083794A',META)])
  self.assertIn('KR930022574A',[p for p,r in candidates('KR1019930022574A',META)])
  self.assertIn('KR970005946B1',[p for p,r in candidates('KR1019970005946B1',META)])
  self.assertIn('KR0128257Y1',[p for p,r in candidates('KR200128257Y1',META)])
  self.assertEqual(candidates('US1234567B2',META),[('US1234567B2','exact')])
 def test_era_format_and_registration_number_distinction(self):
  self.assertIn('JPS58182375A',[p for p,r in candidates('JP1983182375A',META)])
  self.assertIn('JPH09118836A',[p for p,r in candidates('JP1997118836A',META)])
  self.assertEqual(candidates('JP5410183B2',META),[('JP5410183B2','exact')])
 def test_mapping_preserves_requested_publication_and_verifies_dates(self):
  raw=page('KR20160083794A');request=Mock(return_value=(0,200,raw,''));result=fetch_description('KR1020160083794A',META,request,pause=Mock())
  self.assertEqual(result['document']['publication'],'KR1020160083794A');self.assertEqual(result['document']['identifier_resolution']['google_publication'],'KR20160083794A')
  self.assertEqual(result['document']['identifier_resolution']['date_checks'],{'publication_date':True,'filing_date':True})
 def test_same_title_with_wrong_dates_is_rejected(self):
  request=Mock(return_value=(0,200,page('KR20160083794A',pubdate='2017-07-12'),''));result=fetch_description('KR1020160083794A',META,request,pause=Mock())
  self.assertIsNone(result.get('document'));self.assertIn('identity',result['error'])
 def test_omitted_fulltext_is_not_complete(self):
  request=Mock(return_value=(0,200,page('US1A1',body='본 내용은 요부공개 건이므로 전문내용을 수록하지 않았음 '+('Figure title '*30)),''));result=fetch_description('US1A1',META,request,pause=Mock())
  self.assertIsNone(result.get('document'));self.assertEqual(result['error'],'description_placeholder')
 def test_resolution_proof_is_persisted(self):
  result=fetch_description('KR1020160083794A',META,Mock(return_value=(0,200,page('KR20160083794A'),'')),pause=Mock())
  with tempfile.TemporaryDirectory() as d:
   c=connect(pathlib.Path(d)/'db.sqlite3');c.execute("INSERT INTO patents VALUES('KR1020160083794A','{}','pending')");save_document(c,result['document'],'html.gz')
   row=c.execute('SELECT requested_publication,google_publication FROM identifier_resolutions').fetchone();self.assertEqual(row,('KR1020160083794A','KR20160083794A'));c.close()

class ResolutionMergeTests(unittest.TestCase):
 def test_alias_proof_survives_merge_and_jsonl_export(self):
  from patent_collector.store import merge_databases,export_jsonl
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);source=root/'source.sqlite3';c=connect(source);c.execute("INSERT INTO settings VALUES('dataset_id','fixed')");c.execute("INSERT INTO patents VALUES('KR1020160083794A','{}','pending')")
   result=fetch_description('KR1020160083794A',META,Mock(return_value=(0,200,page('KR20160083794A'),'')),pause=Mock());save_document(c,result['document'],'missing.gz');c.commit();c.close();merge_databases(root/'merged.sqlite3',[source]);c=connect(root/'merged.sqlite3');export_jsonl(c,root/'out.jsonl');c.close()
   row=json.loads((root/'out.jsonl').read_text());self.assertEqual(row['documents'][0]['identifier_resolution']['google_publication'],'KR20160083794A')
