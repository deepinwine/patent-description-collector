"""Country-specific identifier spellings, verified against the returned record."""
import re
from lxml import html
from .parser import norm,parse,parse_metadata
from .network import retrieve


def _first_meta(metadata,keys):
 if not metadata:return ''
 for k in keys:
  v=metadata.get(k)
  if v is not None and str(v).strip():return str(v).strip()
 return ''


def candidates(publication,metadata=None):
 publication=norm(publication);items=[]
 def add(pub,rule):
  if pub not in [p for p,r in items]:items.append((pub,rule))
 m=re.fullmatch(r'KR(10|20)((?:19|20)\d{2})(\d{7})([A-Z]\d?)',publication)
 if m:
  kind,year,serial,suffix=m.groups();long='KR'+year+serial+suffix;short='KR'+year[2:]+serial+suffix
  add(long if int(year)>=1998 else short,'kr_type_prefix_and_year')
  if int(year)<2000:add(short if int(year)>=1998 else long,'kr_alternate_year_spelling')
  add(publication,'exact');return items
 add(publication,'exact')
 m=re.fullmatch(r'KR(?:10|20)(0\d{6})([BY]\d)',publication)
 if m:add('KR'+m[1]+m[2],'kr_legacy_registration_prefix')
 m=re.fullmatch(r'JP((?:19)\d{2})(\d{6})([A-Z]\d?)',publication)
 if m and 1926<=int(m[1])<=1999:
  year=int(m[1]);serial=str(int(m[2]));suffix=m[3]
  if year>=1989:add('JPH'+str(year-1988).zfill(2)+serial+suffix,'jp_heisei_year')
  if year<=1989:add('JPS'+str(year-1925).zfill(2)+serial+suffix,'jp_showa_year')
 return items


def _is_kindless_redirect(lookup,actual):
 return bool(re.fullmatch(r'[A-Z]{2,4}\d+',lookup) and re.fullmatch(re.escape(lookup)+r'[A-Z]\d?',actual))


def identity(raw,requested,lookup,rule,metadata,require_alias_dates=True,allow_kind_redirect=False):
 metadata=metadata or {}
 tree=html.fromstring(raw,parser=html.HTMLParser(encoding='utf-8'));canonical=tree.xpath('//link[@rel="canonical"]/@href');url=canonical[0] if canonical else '';match=re.search(r'/patent/([^/]+)',url);actual=norm(match[1]) if match else ''
 effective_rule=rule
 if actual!=lookup:
  if allow_kind_redirect and _is_kindless_redirect(lookup,actual):
   effective_rule='kind_code_redirect'
  else:
   raise ValueError('identity_publication_mismatch:'+actual)
 checks={};dates={}
 for key,itemprop,fields in [
  ('publication_date','publicationDate',('Publication Date','publication_date','公开日','公开（公告）日','公开(公告)日','公告日')),
  ('filing_date','filingDate',('Application Date','Filing Date','filing_date','application_date','申请日')),
 ]:
  nodes=tree.xpath('//time[@itemprop="'+itemprop+'"]/@datetime');actualdate=nodes[0][:10] if nodes else '';expected=_first_meta(metadata,fields)[:10];dates[key]=actualdate
  if expected:
   checks[key]=bool(actualdate and actualdate==expected)
   if actual!=requested and not checks[key]:raise ValueError('identity_'+key+'_mismatch:'+actualdate+' != '+expected)
 if actual!=requested and not checks and require_alias_dates:raise ValueError('identity_missing_dates_for_alias')
 title=tree.xpath('//meta[@name="DC.title"]/@content');title=title[0] if title else ''
 expected_title=_first_meta(metadata,('Title','title','标题','发明名称','专利名称'))
 info={'requested_publication':requested,'google_publication':actual,'rule':effective_rule,'source_url':url,'date_checks':checks,'page_dates':dates,'page_title':title,'title_exact_match':bool(title and expected_title and re.sub(r'\W','',title.lower())==re.sub(r'\W','',expected_title.lower()))}
 if actual!=requested and not checks:info['date_verification']='not_provided'
 return info


def fetch_description(publication,metadata,request,pause=None,require_alias_dates=True,allow_kind_redirect=False):
 events=[];best=None
 for lookup,rule in candidates(publication,metadata):
  url='https://patents.google.com/patent/'+lookup+'/en'
  result=retrieve(url,request,**({'pause':pause} if pause else {}));events.extend([{**e,'url':url,'lookup_publication':lookup} for e in result['events']]);result.update({'events':list(events),'lookup_publication':lookup,'requested_url':url,'document':None})
  if result['http_status']!=200:
   if best is None:best=result
   continue
  try:
   result['page_metadata']=parse_metadata(result['body'])
  except Exception:
   pass
  try:
   resolution=identity(result['body'],publication,lookup,rule,metadata,require_alias_dates=require_alias_dates,allow_kind_redirect=allow_kind_redirect);result['identifier_resolution']=resolution
   resolved_pub=resolution['google_publication']
   d=parse(result['body'],resolved_pub);d['publication']=publication
   if resolved_pub!=publication:d['identifier_resolution']=resolution
   result['document']=d;return result
  except ValueError as e:result['error']=str(e);best=result
 if best is None:raise ValueError('No lookup candidate')
 best['events']=events;return best
