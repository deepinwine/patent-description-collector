import csv,hashlib,json,pathlib
from .parser import norm

def task_digest(publications):
 return hashlib.sha256(('\n'.join(publications)+'\n').encode()).hexdigest()

def split_publications(publications):
 if len(set(publications))!=len(publications):raise ValueError('Duplicate publication in master list')
 half=(len(publications)+1)//2
 return publications[:half],list(reversed(publications[half:]))

def load_task(manifest,root,task):
 entry=manifest['tasks'][task];path=pathlib.Path(root)/entry['file'];pubs=path.read_text(encoding='utf-8').splitlines()
 if len(pubs)!=entry['count'] or task_digest(pubs)!=entry['sha256']:raise ValueError('Task checksum/count mismatch')
 if any(norm(p)!=p or not p for p in pubs) or len(set(pubs))!=len(pubs):raise ValueError('Invalid/duplicate task identifier')
 return pubs

def iter_excel(sources):
 from openpyxl import load_workbook
 for path in sorted(map(pathlib.Path,sources)):
  wb=load_workbook(path,read_only=True,data_only=True)
  try:
   ws=wb.worksheets[0];ws.reset_dimensions();rows=ws.iter_rows(values_only=True);headers=[str(x) if x is not None else '' for x in next(rows)]
   index=next((headers.index(x) for x in ['Publication Number','公开号','公开（公告）号'] if x in headers),None)
   if index is None:raise ValueError('Publication column not found: '+str(path))
   for line,row in enumerate(rows,2):
    if index>=len(row) or not row[index]:continue
    pub=norm(str(row[index]));metadata={k:(v.isoformat() if hasattr(v,'isoformat') else v) for k,v in zip(headers,row) if k}
    yield pub,path.name,line,metadata
  finally:wb.close()

def iter_source_files(sources,column=None):
 from .inputs import parse_file
 for path in sorted(map(pathlib.Path,sources)):
  if path.suffix.lower() in ('.xlsx','.xlsm') and column is None:
   try:
    yield from iter_excel([path]);continue
   except ValueError:
    pass
  parsed=parse_file(path,column=column)
  for rec in parsed['records']:
   yield rec

def prepare(sources,output,column=None):
 root=pathlib.Path(output);root.mkdir(parents=True,exist_ok=True);(root/'tasks').mkdir(exist_ok=True)
 pubs=[];seen=set();rowcount=0
 with (root/'master.csv').open('w',encoding='utf-8',newline='') as f:
  writer=csv.writer(f,lineterminator="\n");writer.writerow(['global_index','publication','source_file','source_row'])
  for pub,file,row,meta in iter_source_files(sources,column=column):
   rowcount+=1
   if pub in seen:continue
   seen.add(pub);pubs.append(pub);writer.writerow([len(pubs),pub,file,row])
 if not pubs:raise ValueError('No valid publication numbers found in source files')
 a,b=split_publications(pubs);manifest={'version':1,'dataset_id':task_digest(pubs),'unique_publications':len(pubs),'input_rows':rowcount,'master_file':'master.csv','sources':[],'tasks':{}}
 for p in sorted(map(pathlib.Path,sources)):
  manifest['sources'].append({'file':p.name,'sha256':hashlib.sha256(p.read_bytes()).hexdigest(),'bytes':p.stat().st_size})
 for name,items in [('A',a),('B',b)]:
  path=root/'tasks'/(name+'.txt');path.write_text('\n'.join(items)+'\n',encoding='utf-8')
  manifest['tasks'][name]={'file':'tasks/'+name+'.txt','count':len(items),'sha256':task_digest(items),'direction':'forward' if name=='A' else 'reverse'}
 (root/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');return manifest

def validate_dataset(manifest,root):
 root=pathlib.Path(root)
 with (root/manifest['master_file']).open(encoding='utf-8',newline='') as f:pubs=[row['publication'] for row in csv.DictReader(f)]
 if len(pubs)!=manifest['unique_publications'] or task_digest(pubs)!=manifest['dataset_id']:raise ValueError('Master list checksum mismatch')
 a=load_task(manifest,root,'A');b=load_task(manifest,root,'B')
 if (a,b)!=split_publications(pubs):raise ValueError('Shard overlap, order, or coverage mismatch')
 return pubs

def iter_records(manifest,root,sources):
 import gzip
 archive=manifest.get('metadata_archive')
 if archive:
  path=pathlib.Path(root)/archive['file']
  if hashlib.sha256(path.read_bytes()).hexdigest()!=archive['sha256']:raise ValueError('Metadata archive checksum mismatch')
  count=0
  with gzip.open(path,'rt',encoding='utf-8') as f:
   for line in f:
    row=json.loads(line);count+=1;yield row['publication'],row['source_file'],row['source_row'],row['data']
  if count!=archive['rows']:raise ValueError('Metadata archive row count mismatch')
 else:yield from iter_source_files([pathlib.Path(sources)/e['file'] for e in manifest['sources']])
