import argparse,contextlib,csv,gzip,hashlib,json,os,pathlib,sqlite3,time
from . import store,tasks
from .parser import parse
from .identifiers import fetch_description
from .pdf_text import fallback as pdf_fallback
from .network import PersistentHTTP,retrieve,AccessLimited,NetworkFailure


def write_json(path,data):
 path=pathlib.Path(path);temp=path.with_suffix('.tmp');temp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(path)

@contextlib.contextmanager
def process_lock(workspace):
 path=workspace/'collector.lock'
 with path.open('a+b') as f:
  f.seek(0);f.write(b'0');f.flush();f.seek(0)
  try:
   if os.name=='nt':
    import msvcrt
    msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
   else:
    import fcntl
    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except OSError as e:raise RuntimeError('A collector is already running in this workspace') from e
  try:yield
  finally:
   f.seek(0)
   if os.name=='nt':msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
   else:fcntl.flock(f,fcntl.LOCK_UN)

def paths(args):
 workspace=pathlib.Path(args.workspace).resolve();workspace.mkdir(parents=True,exist_ok=True)
 return workspace,pathlib.Path(args.db).resolve() if args.db else workspace/'patents.sqlite3'

def dataset(args):
 path=pathlib.Path(args.manifest).resolve();manifest=json.loads(path.read_text(encoding='utf-8'));pubs=tasks.validate_dataset(manifest,path.parent);return path,manifest,pubs

def adopt(c,manifest,pubs):
 existing=c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
 if existing and existing[0]!=manifest['dataset_id']:raise ValueError('Database dataset_id differs from manifest')
 if {r[0] for r in c.execute('SELECT publication FROM patents')}!=set(pubs):raise ValueError('Database publication list differs from master; initialize with the five source files')
 c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('dataset_id',manifest['dataset_id']));c.commit()

def initialize(args):
 workspace,db=paths(args);path,manifest,pubs=dataset(args);sources=pathlib.Path(args.sources)
 for entry in manifest['sources']:
  p=sources/entry['file']
  if hashlib.sha256(p.read_bytes()).hexdigest()!=entry['sha256']:raise ValueError('Source checksum mismatch: '+str(p))
 c=store.connect(db)
 try:
  existing=c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
  if existing and existing[0]!=manifest['dataset_id']:raise ValueError('Workspace belongs to another dataset')
  with c:
   for pub,file,row,metadata in tasks.iter_records(manifest,path.parent,sources):
    c.execute('INSERT OR IGNORE INTO patents(publication,metadata_json) VALUES(?,?)',(pub,json.dumps(metadata,ensure_ascii=False)));c.execute('INSERT OR IGNORE INTO inputs VALUES(?,?,?)',(pub,file,row))
  adopt(c,manifest,pubs);print(json.dumps({'initialized':True,'database':str(db),'publications':len(pubs)},ensure_ascii=False))
 finally:c.close()

def run(args):
 workspace,db=paths(args)
 if not db.exists():raise ValueError('Run init first, or pass --db for the existing database')
 path,manifest,master=dataset(args);publications=tasks.load_task(manifest,path.parent,args.task)
 active_publications=publications
 if args.publications_file:
  selected=pathlib.Path(args.publications_file).read_text(encoding='utf-8').splitlines()
  if not set(selected)<=set(publications):raise ValueError('Requested publication does not belong to this task')
  active_publications=[p for p in publications if p in set(selected)]
 with process_lock(workspace):
  c=store.connect(db);transport=PersistentHTTP();adopt(c,manifest,master)
  c.executescript('CREATE TABLE IF NOT EXISTS task_members(task TEXT,position INTEGER,publication TEXT,PRIMARY KEY(task,publication)); CREATE INDEX IF NOT EXISTS task_member_pub ON task_members(publication);')
  assigned=c.execute("SELECT value FROM settings WHERE key='assigned_task'").fetchone()
  if assigned and assigned[0]!=args.task:raise ValueError('Use a separate workspace for a different task')
  c.execute("INSERT OR REPLACE INTO settings VALUES('assigned_task',?)",(args.task,));c.executemany('INSERT OR IGNORE INTO task_members VALUES(?,?,?)',((args.task,i,p) for i,p in enumerate(publications,1)));c.commit()
  progress={'started_at':store.now(),'pid':os.getpid(),'task':args.task,'dataset_id':manifest['dataset_id'],'task_total':len(publications),'requested':0,'newly_complete':0,'errors':0,'state':'running','database':str(db)}
  network_streak=network_pauses=access_pauses=0;processed_limit=0
  def stopped():return (workspace/'STOP').exists() or (workspace/'停止采集.flag').exists()
  def emit(state=None,**extra):
   if state:progress['state']=state
   progress.update(extra);progress['updated_at']=store.now();progress['task_complete']=c.execute("SELECT COUNT(*) FROM task_members t JOIN patents p ON p.publication=t.publication WHERE t.task=? AND p.status='complete'",(args.task,)).fetchone()[0];progress['task_remaining']=len(publications)-progress['task_complete'];progress['all_database_complete']=c.execute("SELECT COUNT(*) FROM patents WHERE status='complete'").fetchone()[0];write_json(workspace/'progress.json',progress)
   if (workspace/'采集进度.json').exists():
    write_json(workspace/'采集进度.json',{'updated_at':progress['updated_at'],'total_patents':c.execute('SELECT COUNT(*) FROM patents').fetchone()[0],'status':dict(c.execute('SELECT status,COUNT(*) FROM patents GROUP BY status')),'documents':c.execute('SELECT COUNT(*) FROM documents').fetchone()[0],'run':progress})
   if (workspace/'全量运行状态.json').exists():write_json(workspace/'全量运行状态.json',{'updated_at':progress['updated_at'],'pid':os.getpid(),'state':progress['state'],'task':args.task})
   print(json.dumps(progress,ensure_ascii=False),flush=True)
  def wait(seconds,state):
   emit(state,retry_after_seconds=seconds);until=time.monotonic()+seconds
   while time.monotonic()<until:
    if stopped():return False
    time.sleep(min(5,max(0,until-time.monotonic())))
   emit('running');return True
  def attempt(pub):
   nonlocal network_streak,network_pauses,access_pauses,processed_limit
   url='https://patents.google.com/patent/'+pub+'/en';progress['current_publication']=pub
   while True:
    if stopped():emit('stopped');return False
    try:
     metadata=json.loads(c.execute('SELECT metadata_json FROM patents WHERE publication=?',(pub,)).fetchone()[0])
     result=fetch_description(pub,metadata,transport.request);result=pdf_fallback(result,pub,workspace);code=result['http_status'];raw=result['body'];url=result['requested_url']
     if code!=200:outcome='not_found' if code==404 else 'http_error';detail=json.dumps(result['events'])
     else:
      name='html/'+pub+'.'+hashlib.sha256(raw).hexdigest()+'.html.gz';local=workspace/name;local.parent.mkdir(exist_ok=True)
      with gzip.open(local,'wb') as f:f.write(raw)
      d=result.get('document')
      if d:
       store.save_document(c,d,result.get('pdf_source_file',name),result.get('document_method','google_patents_http_keepalive'));outcome='complete';detail=json.dumps({'events':result['events'],'characters':len(d['description_text']),'paragraphs':len(d['paragraphs']),'identifier_resolution':result.get('identifier_resolution')},ensure_ascii=False);progress['newly_complete']+=1
      else:
       reason=result.get('error','no_description');outcome='no_description' if reason in ('no_description','description_too_short','description_placeholder') else 'identity_mismatch' if reason.startswith(('identity','publication_mismatch')) else 'parse_error';detail=json.dumps({'reason':reason,'events':result['events'],'identifier_resolution':result.get('identifier_resolution'),'pdf_url':result.get('pdf_url'),'pdf_error':result.get('pdf_error')},ensure_ascii=False)
     break
    except AccessLimited as e:
     c.execute('INSERT INTO attempts(publication,attempted_at,url,outcome,detail) VALUES(?,?,?,?,?)',(pub,store.now(),url,'blocked',str(e)));c.commit();access_pauses+=1;transport.close()
     if access_pauses>=args.max_access_pauses:emit('paused_access_limit');return False
     if not wait(args.access_pause*access_pauses,'waiting_access_limit'):emit('stopped');return False
    except NetworkFailure as e:outcome='network_error';detail=str(e);code=None;break
   c.execute('INSERT INTO attempts(publication,attempted_at,url,http_status,outcome,detail) VALUES(?,?,?,?,?,?)',(pub,store.now(),url,code,outcome,detail));c.commit();progress['requested']+=1;processed_limit+=1;progress['errors']+=int(outcome!='complete');network_streak=network_streak+1 if outcome=='network_error' else 0;emit('running')
   if network_streak>=5:
    network_pauses+=1;network_streak=0;transport.close()
    if network_pauses>=args.max_network_pauses:emit('paused_network_failure');return False
    if not wait(args.network_pause,'waiting_network'):emit('stopped');return False
   if args.limit and processed_limit>=args.limit:emit('limit_reached');return False
   time.sleep(args.delay);return True
  try:
   emit('running');success=True
   for round_number in range(args.retry_rounds+1):
    pending=[]
    for pub in active_publications:
     if c.execute('SELECT status FROM patents WHERE publication=?',(pub,)).fetchone()[0]=='complete':continue
     if args.retry_failures and round_number==0 and not c.execute('SELECT 1 FROM attempts WHERE publication=?',(pub,)).fetchone():continue
     if round_number:
      last=c.execute('SELECT outcome FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 1',(pub,)).fetchone()
      if not last or last[0]!='network_error':continue
     pending.append(pub)
    progress['round']=round_number+1
    for pub in pending:
     if not attempt(pub):success=False;break
    if not success:break
   if success:
    emit('finished' if progress['task_remaining']==0 else 'finished_with_gaps')
   with (workspace/'failures.csv').open('w',encoding='utf-8-sig',newline='') as f:
    writer=csv.writer(f);writer.writerow(['publication','outcome','http_status','detail'])
    for pub in active_publications:
     if c.execute('SELECT status FROM patents WHERE publication=?',(pub,)).fetchone()[0]!='complete':
      row=c.execute('SELECT outcome,http_status,detail FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 1',(pub,)).fetchone();writer.writerow([pub,*(row or ('not_attempted',None,''))])
   return 0 if progress['state'] in ('finished','finished_with_gaps','limit_reached') else 2
  except KeyboardInterrupt:emit('stopped');return 2
  except Exception as e:emit('failed',error=str(e));raise
  finally:transport.close();c.close()

def main():
 parser=argparse.ArgumentParser(description='分片、断点续抓 Google Patents 说明书');sub=parser.add_subparsers(dest='command',required=True)
 p=sub.add_parser('prepare');p.add_argument('--sources',nargs='+',required=True);p.add_argument('--output',default='data')
 for command in ['init','run','status','export']:
  p=sub.add_parser(command);p.add_argument('--workspace',default='work');p.add_argument('--db')
  if command in ('init','run'):p.add_argument('--manifest',default='data/manifest.json')
  if command=='init':p.add_argument('--sources',default='data/sources')
  if command=='export':p.add_argument('--output',required=True)
  if command=='run':
   p.add_argument('--task',choices=['A','B'],required=True);p.add_argument('--delay',type=float,default=5);p.add_argument('--limit',type=int,default=0);p.add_argument('--retry-rounds',type=int,default=2);p.add_argument('--network-pause',type=int,default=300);p.add_argument('--max-network-pauses',type=int,default=12);p.add_argument('--access-pause',type=int,default=1800);p.add_argument('--max-access-pauses',type=int,default=3);p.add_argument('--publications-file');p.add_argument('--retry-failures',action='store_true')
 p=sub.add_parser('merge');p.add_argument('--target',required=True);p.add_argument('--inputs',nargs='+',required=True)
 args=parser.parse_args()
 if args.command=='prepare':print(json.dumps(tasks.prepare(args.sources,args.output),ensure_ascii=False,indent=2))
 elif args.command=='init':initialize(args)
 elif args.command=='run':
  if args.delay<0 or args.limit<0:parser.error('delay/limit must be non-negative')
  return run(args)
 elif args.command=='merge':print(json.dumps(store.merge_databases(args.target,args.inputs),ensure_ascii=False,indent=2))
 else:
  workspace,db=paths(args)
  if not db.exists():raise ValueError('Database not found: '+str(db))
  if args.command=='status':
   c=sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True);report={'checked_at':store.now(),'counts':dict(c.execute('SELECT status,COUNT(*) FROM patents GROUP BY status')),'last_progress':json.loads((workspace/'progress.json').read_text(encoding='utf-8')) if (workspace/'progress.json').exists() else None};c.close();print(json.dumps(report,ensure_ascii=False,indent=2))
  else:
   c=sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True)
   try:store.export_jsonl(c,args.output)
   finally:c.close()
 return 0
