import datetime,gzip,hashlib,json,pathlib,shutil,sqlite3

def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()

def connect(path):
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True);c=sqlite3.connect(path,timeout=60);c.execute('PRAGMA journal_mode=WAL');c.executescript('''
 CREATE TABLE IF NOT EXISTS patents(publication TEXT PRIMARY KEY,metadata_json TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending');
 CREATE TABLE IF NOT EXISTS inputs(publication TEXT,source_file TEXT,source_row INTEGER,PRIMARY KEY(source_file,source_row));
 CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY,publication TEXT NOT NULL,language TEXT,source_url TEXT,source_file TEXT,source_sha256 TEXT NOT NULL,description_sha256 TEXT NOT NULL,description_text TEXT NOT NULL,paragraphs_json TEXT NOT NULL,retrieved_at TEXT NOT NULL,method TEXT NOT NULL,UNIQUE(publication,description_sha256));
 CREATE INDEX IF NOT EXISTS documents_publication ON documents(publication);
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

def export_jsonl(c,path):
 path=pathlib.Path(path);temp=path.with_suffix(path.suffix+'.tmp')
 with temp.open('w',encoding='utf-8') as f:
  for pub,metadata,status in c.execute('SELECT publication,metadata_json,status FROM patents ORDER BY rowid'):
   docs=[]
   for row in c.execute('SELECT * FROM documents WHERE publication=?',(pub,)):
    keys=[col[1] for col in c.execute('PRAGMA table_info(documents)')];d=dict(zip(keys,row));d['paragraphs']=json.loads(d.pop('paragraphs_json'))
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='identifier_resolutions'").fetchone():
     proof=c.execute('SELECT proof_json FROM identifier_resolutions WHERE requested_publication=? AND source_sha256=?',(pub,d['source_sha256'])).fetchone()
     if proof:d['identifier_resolution']=json.loads(proof[0])
    docs.append(d)
   f.write(json.dumps({'publication':pub,'metadata':json.loads(metadata),'status':status,'documents':docs},ensure_ascii=False)+'\n')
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
      raw=pathlib.Path(d['source_file']);raw=raw if raw.is_absolute() else path.parent/raw
      kind='pdf' if 'pdf' in d['method'] else 'html';destination=kind+'/'+d['publication']+'.'+d['source_sha256']+'.'+kind+'.gz';dest=target.parent/destination
      if raw.exists():
       data=gzip.open(raw).read() if raw.suffix=='.gz' else raw.read_bytes()
       if hashlib.sha256(data).hexdigest()==d['source_sha256']:
        if not dest.exists():
         dest.parent.mkdir(parents=True,exist_ok=True)
         with gzip.open(dest,'wb') as f:f.write(data)
         report['raw_files_copied']+=1
       else:report['raw_files_bad_hash']+=1;destination='unavailable:'+d['source_sha256']
      else:report['raw_files_missing']+=1;destination='unavailable:'+d['source_sha256']
      mapping[row['id']]=save_document(out,d,destination,d['method']);report['documents_added']+=int(not existing)
     if src.execute("SELECT 1 FROM sqlite_master WHERE name='identifier_resolutions'").fetchone():
      for row in src.execute('SELECT * FROM identifier_resolutions'):out.execute('INSERT OR IGNORE INTO identifier_resolutions VALUES(?,?,?,?)',tuple(row))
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
