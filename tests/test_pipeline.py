import hashlib,json,pathlib,sqlite3,tempfile,unittest
from unittest.mock import Mock
from patent_collector.tasks import split_publications, task_digest, load_task
from patent_collector.store import connect, save_document, merge_databases
from patent_collector.network import retrieve, AccessLimited, NetworkFailure, PersistentHTTP
from patent_collector.parser import parse

class TaskTests(unittest.TestCase):
 def test_odd_and_even_shards_are_disjoint_complete_and_reverse(self):
  for n in (1,2,5,42024):
   pubs=['US'+str(i)+'A1' for i in range(n)];a,b=split_publications(pubs)
   self.assertEqual(set(a)&set(b),set());self.assertEqual(set(a)|set(b),set(pubs))
   self.assertEqual(a,pubs[:(n+1)//2]);self.assertEqual(b,list(reversed(pubs[(n+1)//2:])))
 def test_dataset_hash_is_order_sensitive(self):self.assertNotEqual(task_digest(['US1A1','US2A1']),task_digest(['US2A1','US1A1']))
 def test_modified_task_is_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'A.txt';p.write_text('US2A1\n');m={'tasks':{'A':{'file':'A.txt','sha256':task_digest(['US1A1']),'count':1}},'dataset_id':'test'}
   with self.assertRaises(ValueError):load_task(m,p.parent,'A')

class NetworkTests(unittest.TestCase):
 def test_connection_failure_is_retried_but_access_limit_is_not(self):
  request=Mock(side_effect=[(35,0,b'','closed'),(0,200,b'html','')]);self.assertEqual(retrieve('https://patents.google.com/patent/US1A1/en',request,Mock())['body'],b'html')
  request=Mock(return_value=(0,503,b'blocked',''))
  with self.assertRaises(AccessLimited):retrieve('url',request,Mock())
  self.assertEqual(request.call_count,1)
 def test_persistent_connection_is_reused(self):
  response=Mock(status=200,will_close=False);response.read.return_value=b'html';connection=Mock();connection.getresponse.return_value=response;factory=Mock(return_value=connection);client=PersistentHTTP(factory)
  client.request('https://patents.google.com/patent/US1A1/en');client.request('https://patents.google.com/patent/US2A1/en');self.assertEqual(factory.call_count,1)

def document(pub='US1A1',text='说明书正文'*100):
 return {'publication':pub,'language':'en','source_url':'https://patents.google.com/patent/'+pub+'/en','source_sha256':hashlib.sha256(b'html').hexdigest(),'description_sha256':hashlib.sha256(text.encode()).hexdigest(),'description_text':text,'paragraphs':[{'sequence':1,'original_id':'p1','original_num':'0001','text':text}]}

class StoreTests(unittest.TestCase):
 def test_same_document_resume_is_idempotent_and_bad_hash_is_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   c=connect(pathlib.Path(d)/'db.sqlite3');c.execute("INSERT INTO patents VALUES('US1A1','{}','pending')");save_document(c,document(),'html/test.gz');save_document(c,document(),'html/test.gz');c.commit()
   self.assertEqual(c.execute('SELECT COUNT(*) FROM documents').fetchone()[0],1)
   bad=document();bad['description_text']='wrong'
   with self.assertRaises(ValueError):save_document(c,bad,'html/test.gz')
   c.close()
 def test_merge_deduplicates_and_remaps_evidence_ids(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);paths=[root/'a.sqlite3',root/'b.sqlite3']
   for i,p in enumerate(paths):
    c=connect(p);c.execute("INSERT INTO settings VALUES('dataset_id','same')")
    for pub in ['US1A1', 'US'+str(i+2)+'A1']:
     c.execute('INSERT INTO patents VALUES(?,?,?)',(pub,'{}','pending'));save_document(c,document(pub),'missing.gz')
    evidence=c.execute("SELECT id FROM documents WHERE publication=?",('US'+str(i+2)+'A1',)).fetchone()[0]
    c.execute('INSERT INTO classifications(publication,taxonomy_version,evidence_document_id,reason) VALUES(?,?,?,?)',('US'+str(i+2)+'A1','v1',evidence,'test'));c.commit();c.close()
   report=merge_databases(root/'merged.sqlite3',paths);c=connect(root/'merged.sqlite3')
   self.assertEqual(c.execute('SELECT COUNT(*) FROM documents').fetchone()[0],3)
   self.assertEqual(c.execute('SELECT COUNT(*) FROM classifications x JOIN documents d ON d.id=x.evidence_document_id WHERE x.publication=d.publication').fetchone()[0],2);c.close()
 def test_merge_conflicting_dataset_is_atomic(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);paths=[]
   for name in ['a','b']:
    p=root/(name+'.sqlite3');c=connect(p);c.execute("INSERT INTO settings VALUES('dataset_id',?)",(name,));c.commit();c.close();paths.append(p)
   with self.assertRaises(ValueError):merge_databases(root/'out.sqlite3',paths)

class ParserTests(unittest.TestCase):
 def test_original_and_translation_and_original_number(self):
  raw=('<html lang="en"><head><link rel="canonical" href="https://patents.google.com/patent/US1A1/en"></head><section itemprop="description"><p num="0001"><span class="google-src-text">'+('原文'*80)+'</span>'+('Translation '*80)+'</p></section></html>').encode();p=parse(raw,'US1A1')['paragraphs'][0]
  self.assertEqual(p['original_text'],'原文'*80);self.assertEqual(p['original_num'],'0001');self.assertNotIn('原文',p['translated_text'])
 def test_wrong_publication_and_claims_only_fail(self):
  raw=b'<html><link rel="canonical" href="https://patents.google.com/patent/US2A1/en"><section itemprop="claims">claims</section></html>'
  with self.assertRaisesRegex(ValueError,'publication_mismatch'):parse(raw,'US1A1')
  with self.assertRaisesRegex(ValueError,'no_description'):parse(raw,'US2A1')

if __name__=='__main__':unittest.main()

class CliTests(unittest.TestCase):
 def test_reverse_worker_skips_completed_and_never_enters_other_shard(self):
  from patent_collector import cli
  from unittest.mock import patch
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);pubs=['US1A1','US2A1','US3A1','US4A1'];(root/'A.txt').write_text('US1A1\nUS2A1\n');(root/'B.txt').write_text('US4A1\nUS3A1\n')
   import csv,argparse
   with (root/'master.csv').open('w',newline='') as f:
    w=csv.writer(f);w.writerow(['publication']);w.writerows([[p] for p in pubs])
   manifest={'dataset_id':task_digest(pubs),'unique_publications':4,'master_file':'master.csv','sources':[],'tasks':{k:{'file':k+'.txt','count':2,'sha256':task_digest(v)} for k,v in [('A',pubs[:2]),('B',pubs[:1:-1])]}};(root/'manifest.json').write_text(json.dumps(manifest))
   db=root/'patents.sqlite3';c=connect(db)
   for pub in pubs:c.execute('INSERT INTO patents VALUES(?,?,?)',(pub,'{}','pending'))
   save_document(c,document('US4A1'),'missing.gz');c.commit();c.close()
   raw=('<html lang="en"><link rel="canonical" href="https://patents.google.com/patent/US3A1/en"><section itemprop="description"><p>'+('body '*100)+'</p></section></html>').encode();client=Mock();client.request.return_value=(0,200,raw,'')
   argv=['collector','run','--task','B','--workspace',str(root),'--manifest',str(root/'manifest.json'),'--limit','1','--delay','0']
   with patch('sys.argv',argv),patch.object(cli,'PersistentHTTP',return_value=client):self.assertEqual(cli.main(),0)
   self.assertEqual(client.request.call_count,1);self.assertIn('/US3A1/',client.request.call_args.args[0]);c=connect(db)
   self.assertEqual(c.execute("SELECT status FROM patents WHERE publication='US1A1'").fetchone()[0],'pending');c.close()

class MetadataTests(unittest.TestCase):
 def test_compressed_master_preserves_all_fields_and_source_rows(self):
  import gzip
  from patent_collector.tasks import iter_records
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);p=root/'master.jsonl.gz';item={'publication':'US1A1','source_file':'one.XLSX','source_row':2,'data':{'Title':'标题','Claims':'权项全文'}}
   with gzip.open(p,'wt',encoding='utf-8') as f:f.write(json.dumps(item,ensure_ascii=False)+'\n')
   m={'metadata_archive':{'file':p.name,'sha256':hashlib.sha256(p.read_bytes()).hexdigest(),'rows':1}}
   records=list(iter_records(m,root,root/'sources'));self.assertEqual(records,[('US1A1','one.XLSX',2,item['data'])])
   m['metadata_archive']['sha256']='wrong'
   with self.assertRaises(ValueError):list(iter_records(m,root,root/'sources'))
