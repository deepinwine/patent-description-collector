import csv,datetime,gzip,hashlib,io,json,pathlib,shutil,sqlite3,tempfile,zipfile
from .parser import render_description_text

def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()

def connect(path):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);c=sqlite3.connect(path,timeout=60);c.execute('PRAGMA journal_mode=WAL');c.executescript('''
 CREATE TABLE IF NOT EXISTS patents(publication TEXT PRIMARY KEY,metadata_json TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending');
 CREATE TABLE IF NOT EXISTS inputs(publication TEXT,source_file TEXT,source_row INTEGER,PRIMARY KEY(source_file,source_row));
 CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY,publication TEXT NOT NULL,language TEXT,source_url TEXT,source_file TEXT,source_sha256 TEXT NOT NULL,description_sha256 TEXT NOT NULL,description_text TEXT NOT NULL,paragraphs_json TEXT NOT NULL,retrieved_at TEXT NOT NULL,method TEXT NOT NULL,UNIQUE(publication,description_sha256));
 CREATE INDEX IF NOT EXISTS documents_publication ON documents(publication);
 CREATE TABLE IF NOT EXISTS patent_figures(
  publication TEXT NOT NULL REFERENCES patents(publication), source_url TEXT NOT NULL,
  sequence INTEGER NOT NULL, media_type TEXT NOT NULL, byte_count INTEGER NOT NULL,
  sha256 TEXT NOT NULL, image_bytes BLOB NOT NULL,
  PRIMARY KEY(publication, source_url)
 );
 CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY,publication TEXT,attempted_at TEXT,url TEXT,http_status INTEGER,outcome TEXT,detail TEXT);
 CREATE INDEX IF NOT EXISTS attempts_publication ON attempts(publication);
 CREATE TABLE IF NOT EXISTS classifications(id INTEGER PRIMARY KEY,publication TEXT,taxonomy_version TEXT,level1 TEXT,level2 TEXT,level3 TEXT,evidence_document_id INTEGER,evidence_paragraph_ids_json TEXT,reason TEXT,review_status TEXT,created_at TEXT);
 CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS identifier_resolutions(requested_publication TEXT,google_publication TEXT,source_sha256 TEXT,proof_json TEXT,PRIMARY KEY(requested_publication,google_publication,source_sha256));
 ''');return c

def validate_document(d):
 if len(d['description_text'])<100:raise ValueError('Description too short')
 if hashlib.sha256(d['description_text'].encode()).hexdigest()!=d['description_sha256']:raise ValueError('Description checksum mismatch')
 if '\n\n'.join(p['text'] for p in d['paragraphs'])!=d['description_text']:raise ValueError('Paragraph text mismatch')

def save_document(c,d,path,method='google_patents_http_keepalive'):
 validate_document(d)
 if d.get('identifier_resolution'):
  proof=d['identifier_resolution'];c.execute('INSERT OR REPLACE INTO identifier_resolutions VALUES(?,?,?,?)',(d['publication'],proof['google_publication'],d['source_sha256'],json.dumps(proof,ensure_ascii=False)))
 if not c.execute('SELECT 1 FROM patents WHERE publication=?',(d['publication'],)).fetchone():raise ValueError('Publication missing from master')
 c.execute('INSERT OR IGNORE INTO documents(publication,language,source_url,source_file,source_sha256,description_sha256,description_text,paragraphs_json,retrieved_at,method) VALUES(?,?,?,?,?,?,?,?,?,?)',(d['publication'],d.get('language'),d['source_url'],str(path),d['source_sha256'],d['description_sha256'],d['description_text'],json.dumps(d['paragraphs'],ensure_ascii=False),d.get('retrieved_at',now()),method))
 c.execute("UPDATE patents SET status='complete' WHERE publication=?",(d['publication'],))
 return c.execute('SELECT id FROM documents WHERE publication=? AND description_sha256=?',(d['publication'],d['description_sha256'])).fetchone()[0]

def save_page_metadata(c,publication,page_meta=None,pdf_file=None):
 row=c.execute('SELECT metadata_json FROM patents WHERE publication=?',(publication,)).fetchone()
 if not row:return
 metadata=json.loads(row[0] or '{}')
 gp=dict(metadata.get('_google_patents') or {})
 if page_meta:gp.update({k:v for k,v in page_meta.items() if v})
 if pdf_file:gp['pdf_file']=str(pdf_file)
 if gp:
  metadata['_google_patents']=gp
  c.execute('UPDATE patents SET metadata_json=? WHERE publication=?',(json.dumps(metadata,ensure_ascii=False),publication))

def _meta_val(metadata,gp,keys,gp_key=None):
 for k in keys:
  v=metadata.get(k)
  if v is not None and str(v).strip():return str(v).strip()
 if gp_key and gp.get(gp_key):
  v=gp[gp_key]
  if isinstance(v,list):return '; '.join(str(x) for x in v if x)
  return str(v).strip()
 return ''

def _iter_patent_export_rows(c):
 doc_keys=[col[1] for col in c.execute('PRAGMA table_info(documents)')]
 has_res=bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='identifier_resolutions'").fetchone())
 for pub,metadata_raw,status in c.execute('SELECT publication,metadata_json,status FROM patents ORDER BY rowid'):
  metadata=json.loads(metadata_raw or '{}')
  gp=metadata.get('_google_patents') or {}
  docs=[]
  for row in c.execute('SELECT * FROM documents WHERE publication=? ORDER BY id',(pub,)):
   d=dict(zip(doc_keys,row));d['paragraphs']=json.loads(d.pop('paragraphs_json'))
   if has_res:
    proof=c.execute('SELECT proof_json FROM identifier_resolutions WHERE requested_publication=? AND source_sha256=?',(pub,d['source_sha256'])).fetchone()
    if proof:d['identifier_resolution']=json.loads(proof[0])
   docs.append(d)
  yield pub,metadata,gp,status,docs

def export_jsonl(c,path):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix(path.suffix+'.tmp')
 with temp.open('w',encoding='utf-8') as f:
  for pub,metadata,_gp,status,docs in _iter_patent_export_rows(c):
   f.write(json.dumps({'publication':pub,'metadata':metadata,'status':status,'documents':docs},ensure_ascii=False)+'\n')
 temp.replace(path)

def export_jsonl_gz(c,path):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix(path.suffix+'.tmp')
 with gzip.open(temp,'wt',encoding='utf-8') as f:
  for pub,metadata,_gp,status,docs in _iter_patent_export_rows(c):
   f.write(json.dumps({'publication':pub,'metadata':metadata,'status':status,'documents':docs},ensure_ascii=False)+'\n')
 temp.replace(path)

def _pick_gp_section(metadata,gp,meta_keys,gp_key,gp_orig_key,text_mode='all'):
 if text_mode=='original' and gp.get(gp_orig_key):
  return str(gp[gp_orig_key]).strip()
 return _meta_val(metadata,gp,meta_keys,gp_key)

def export_csv(c,path,text_mode='all'):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix(path.suffix+'.tmp')
 headers=['publication','status','title','language','publication_date','filing_date','assignees','inventors','source_url','pdf_file','abstract','description_text','claims','description_chars','retrieved_at']
 with temp.open('w',encoding='utf-8-sig',newline='') as f:
  writer=csv.writer(f);writer.writerow(headers)
  for pub,metadata,gp,status,docs in _iter_patent_export_rows(c):
   doc=docs[-1] if docs else {}
   title=_meta_val(metadata,gp,('Title','title','标题','发明名称','专利名称'),'title')
   pub_date=_meta_val(metadata,gp,('Publication Date','publication_date','公开日','公开（公告）日','公开(公告)日','公告日'),'publication_date')
   filing_date=_meta_val(metadata,gp,('Application Date','Filing Date','filing_date','application_date','申请日'),'filing_date')
   assignees=_meta_val(metadata,gp,('Assignee','Assignees','Applicant','Applicants','Current Assignee','申请人','当前权利人','专利权人'),'assignees')
   inventors=_meta_val(metadata,gp,('Inventor','Inventors','发明人'),'inventors')
   abstract=_pick_gp_section(metadata,gp,('Abstract','abstract','摘要'),'abstract','abstract_original',text_mode=text_mode)
   claims=_pick_gp_section(metadata,gp,('Claims','claims','权利要求','权利要求书'),'claims','claims_original',text_mode=text_mode)
   desc=render_description_text(doc,text_mode=text_mode)
   pdf_file=gp.get('pdf_file') or (doc.get('source_file') if doc.get('method')=='google_patents_pdf_text' else '')
   writer.writerow([pub,status,title,doc.get('language') or gp.get('language',''),pub_date,filing_date,assignees,inventors,doc.get('source_url') or gp.get('canonical_url',''),pdf_file,abstract,desc,claims,len(desc),doc.get('retrieved_at','')])
 temp.replace(path)

def format_patent_txt(pub,metadata,gp,docs,text_mode='all'):
 doc=docs[-1] if docs else {}
 title=_meta_val(metadata,gp,('Title','title','标题','发明名称','专利名称'),'title')
 pub_date=_meta_val(metadata,gp,('Publication Date','publication_date','公开日','公开（公告）日','公开(公告)日','公告日'),'publication_date')
 filing_date=_meta_val(metadata,gp,('Application Date','Filing Date','filing_date','application_date','申请日'),'filing_date')
 assignees=_meta_val(metadata,gp,('Assignee','Assignees','Applicant','Applicants','Current Assignee','申请人','当前权利人','专利权人'),'assignees')
 inventors=_meta_val(metadata,gp,('Inventor','Inventors','发明人'),'inventors')
 abstract=_pick_gp_section(metadata,gp,('Abstract','abstract','摘要'),'abstract','abstract_original',text_mode=text_mode)
 claims=_pick_gp_section(metadata,gp,('Claims','claims','权利要求','权利要求书'),'claims','claims_original',text_mode=text_mode)
 desc=render_description_text(doc,text_mode=text_mode)
 url=doc.get('source_url') or gp.get('canonical_url') or f'https://patents.google.com/patent/{pub}/en'
 lines=[f'Publication: {pub}']
 if title:lines.append(f'Title: {title}')
 if pub_date:lines.append(f'Publication Date: {pub_date}')
 if filing_date:lines.append(f'Filing Date: {filing_date}')
 if assignees:lines.append(f'Assignee/Applicant: {assignees}')
 if inventors:lines.append(f'Inventor: {inventors}')
 if doc.get('language') or gp.get('language'):lines.append(f"Language: {doc.get('language') or gp.get('language')}")
 lines.append(f'Source URL: {url}')
 if abstract:lines.extend(['','=== ABSTRACT ===',abstract])
 if desc:lines.extend(['','=== DESCRIPTION ===',desc])
 if claims:lines.extend(['','=== CLAIMS ===',claims])
 return '\n'.join(lines)+'\n'

def export_zip(c,path,workspace=None,text_mode='all'):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix(path.suffix+'.tmp')
 ws=pathlib.Path(workspace) if workspace else None
 added_pdfs=set()
 with tempfile.TemporaryDirectory(prefix='patent-zip-') as tmpdir:
  tmp_root=pathlib.Path(tmpdir)
  summary_path=tmp_root/'summary.csv'
  fail_path=tmp_root/'failures.csv'
  jsonl_path=tmp_root/'patents.jsonl'
  with summary_path.open('w',encoding='utf-8-sig',newline='') as sf, fail_path.open('w',encoding='utf-8-sig',newline='') as ff, jsonl_path.open('w',encoding='utf-8') as jf, zipfile.ZipFile(temp,'w',compression=zipfile.ZIP_DEFLATED) as zf:
   csv_writer=csv.writer(sf)
   csv_writer.writerow(['publication','status','title','language','publication_date','filing_date','assignees','inventors','source_url','pdf_file','description_chars','retrieved_at'])
   fail_writer=csv.writer(ff)
   fail_writer.writerow(['publication','outcome','http_status','detail'])
   for pub,metadata,gp,status,docs in _iter_patent_export_rows(c):
    doc=docs[-1] if docs else {}
    title=_meta_val(metadata,gp,('Title','title','标题','发明名称','专利名称'),'title')
    pub_date=_meta_val(metadata,gp,('Publication Date','publication_date','公开日','公开（公告）日','公开(公告)日','公告日'),'publication_date')
    filing_date=_meta_val(metadata,gp,('Application Date','Filing Date','filing_date','application_date','申请日'),'filing_date')
    assignees=_meta_val(metadata,gp,('Assignee','Assignees','Applicant','Applicants','Current Assignee','申请人','当前权利人','专利权人'),'assignees')
    inventors=_meta_val(metadata,gp,('Inventor','Inventors','发明人'),'inventors')
    desc=render_description_text(doc,text_mode=text_mode)
    pdf_file=gp.get('pdf_file') or (doc.get('source_file') if doc.get('method')=='google_patents_pdf_text' else '')
    csv_writer.writerow([pub,status,title,doc.get('language') or gp.get('language',''),pub_date,filing_date,assignees,inventors,doc.get('source_url') or gp.get('canonical_url',''),pdf_file,len(desc),doc.get('retrieved_at','')])
    jf.write(json.dumps({'publication':pub,'metadata':metadata,'status':status,'documents':docs},ensure_ascii=False)+'\n')
    if status=='complete' and docs:
     zf.writestr(f'patents/{pub}.txt',format_patent_txt(pub,metadata,gp,docs,text_mode=text_mode).encode('utf-8'))
    else:
     row=c.execute('SELECT outcome,http_status,detail FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 1',(pub,)).fetchone()
     fail_writer.writerow([pub,*(row or ('not_attempted',None,''))])
    if ws and pdf_file:
     pdf_path=pathlib.Path(pdf_file)
     pdf_path=pdf_path if pdf_path.is_absolute() else ws/pdf_path
     if pdf_path.exists() and pdf_path.is_file() and pdf_path.name not in added_pdfs:
      zf.write(pdf_path,arcname=f'pdf/{pdf_path.name}');added_pdfs.add(pdf_path.name)
   if c.execute("SELECT 1 FROM sqlite_master WHERE name='patent_figures'").fetchone():
    extensions={'image/png':'png','image/jpeg':'jpg','image/gif':'gif','image/tiff':'tiff'}
    for pub,sequence,media_type,sha,data in c.execute(
     'SELECT publication,sequence,media_type,sha256,image_bytes FROM patent_figures ORDER BY publication,sequence'
    ):
     zf.writestr(f'figures/{pub}/{sequence:03d}-{sha}.{extensions[media_type]}',data)
   sf.flush();ff.flush();jf.flush()
   zf.write(summary_path,arcname='summary.csv')
   zf.write(fail_path,arcname='failures.csv')
   zf.write(jsonl_path,arcname='patents.jsonl')
 temp.replace(path)

def merge_databases(target,sources):
 target=pathlib.Path(target);sources=list(map(pathlib.Path,sources));ids=set()
 for path in [*sources,*([target] if target.exists() else [])]:
  if path.resolve()==target.resolve() and path in sources:raise ValueError('Target must differ from source')
  c=sqlite3.connect('file:'+str(path.resolve())+'?mode=ro',uri=True)
  try:
   setting=c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
   if not setting:raise ValueError('Source lacks dataset_id; adopt manifest first')
   ids.add(setting[0])
  finally:c.close()
 if len(ids)!=1:raise ValueError('Cannot merge different datasets')
 out=connect(target);report={'databases':len(sources),'documents_added':0,'raw_files_copied':0,'raw_files_missing':0,'raw_files_bad_hash':0}
 try:
  with out:
   out.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('dataset_id',next(iter(ids))))
   for path in sources:
    src=sqlite3.connect('file:'+str(path.resolve())+'?mode=ro',uri=True);src.row_factory=sqlite3.Row;mapping={}
    try:
     for row in src.execute('SELECT * FROM patents'):out.execute('INSERT OR IGNORE INTO patents VALUES(?,?,?)',(row['publication'],row['metadata_json'],'pending'))
     for row in src.execute('SELECT * FROM inputs'):out.execute('INSERT OR IGNORE INTO inputs VALUES(?,?,?)',tuple(row))
     for row in src.execute('SELECT * FROM documents'):
      d=dict(row);d['paragraphs']=json.loads(d.pop('paragraphs_json'));validate_document(d)
      existing=out.execute('SELECT id FROM documents WHERE publication=? AND description_sha256=?',(d['publication'],d['description_sha256'])).fetchone()
      src_file_str=str(d['source_file'] or '')
      if src_file_str.startswith(('discarded:','bigquery:','bulk:')):
       destination=src_file_str
      else:
       raw=pathlib.Path(src_file_str);raw=raw if raw.is_absolute() else path.parent/raw
       kind='pdf' if 'pdf' in d['method'] else 'html';sha=d['source_sha256'];destination=f"{kind}/{sha[:2]}/{sha[2:4]}/{d['publication']}.{sha}.{kind}.gz";dest=target.parent/destination
       if raw.exists():
        data=gzip.open(raw).read() if raw.suffix=='.gz' else raw.read_bytes()
        if hashlib.sha256(data).hexdigest()==sha:
         if not dest.exists():
          dest.parent.mkdir(parents=True,exist_ok=True)
          with gzip.open(dest,'wb') as f:f.write(data)
          report['raw_files_copied']+=1
        else:report['raw_files_bad_hash']+=1;destination='unavailable:'+sha
       else:report['raw_files_missing']+=1;destination='unavailable:'+sha
      mapping[row['id']]=save_document(out,d,destination,d['method']);report['documents_added']+=int(not existing)
     if src.execute("SELECT 1 FROM sqlite_master WHERE name='identifier_resolutions'").fetchone():
      for row in src.execute('SELECT * FROM identifier_resolutions'):out.execute('INSERT OR IGNORE INTO identifier_resolutions VALUES(?,?,?,?)',tuple(row))
     if src.execute("SELECT 1 FROM sqlite_master WHERE name='patent_figures'").fetchone():
      out.executemany('INSERT OR IGNORE INTO patent_figures VALUES(?,?,?,?,?,?,?)',src.execute('SELECT * FROM patent_figures'))
     for row in src.execute('SELECT * FROM classifications'):
      item=dict(row);item.pop('id');evidence=item['evidence_document_id']
      if evidence is not None:
       if evidence not in mapping:raise ValueError('Classification evidence document missing')
       item['evidence_document_id']=mapping[evidence]
      columns=list(item);values=list(item.values());where=' AND '.join(k+' IS ?' for k in columns)
      if not out.execute('SELECT 1 FROM classifications WHERE '+where,values).fetchone():out.execute('INSERT INTO classifications('+','.join(columns)+') VALUES('+','.join('?' for _ in columns)+')',values)
     for row in src.execute('SELECT publication,attempted_at,url,http_status,outcome,detail FROM attempts'):
      vals=tuple(row)
      if not out.execute('SELECT 1 FROM attempts WHERE publication IS ? AND attempted_at IS ? AND url IS ? AND http_status IS ? AND outcome IS ? AND detail IS ?',vals).fetchone():out.execute('INSERT INTO attempts(publication,attempted_at,url,http_status,outcome,detail) VALUES(?,?,?,?,?,?)',vals)
    finally:src.close()
  report['patents']=out.execute('SELECT COUNT(*) FROM patents').fetchone()[0];report['complete']=out.execute("SELECT COUNT(*) FROM patents WHERE status='complete'").fetchone()[0];return report
 finally:out.close()
