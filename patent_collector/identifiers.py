"""Country-specific identifier spellings, verified against the returned record."""
import re
from lxml import html
from .parser import norm,parse
from .network import retrieve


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


def identity(raw,requested,lookup,rule,metadata):
 tree=html.fromstring(raw,parser=html.HTMLParser(encoding='utf-8'));canonical=tree.xpath('//link[@rel="canonical"]/@href');url=canonical[0] if canonical else '';match=re.search(r'/patent/([^/]+)',url);actual=norm(match[1]) if match else ''
 if actual!=lookup:raise ValueError('identity_publication_mismatch:'+actual)
 checks={};dates={}
 for key,itemprop,field in [('publication_date','publicationDate','Publication Date'),('filing_date','filingDate','Application Date')]:
  nodes=tree.xpath('//time[@itemprop="'+itemprop+'"]/@datetime');actualdate=nodes[0][:10] if nodes else '';expected=str(metadata.get(field) or '')[:10];dates[key]=actualdate
  if expected:
   checks[key]=bool(actualdate and actualdate==expected)
   if lookup!=requested and not checks[key]:raise ValueError('identity_'+key+'_mismatch:'+actualdate+' != '+expected)
 if lookup!=requested and not checks:raise ValueError('identity_missing_dates_for_alias')
 title=tree.xpath('//meta[@name="DC.title"]/@content');title=title[0] if title else ''
 return {'requested_publication':requested,'google_publication':actual,'rule':rule,'source_url':url,'date_checks':checks,'page_dates':dates,'page_title':title,'title_exact_match':bool(title and re.sub(r'\W','',title.lower())==re.sub(r'\W','',str(metadata.get('Title','')).lower()))}


def fetch_description(publication,metadata,request,pause=None):
 events=[];best=None
 for lookup,rule in candidates(publication,metadata):
  url='https://patents.google.com/patent/'+lookup+'/en'
  result=retrieve(url,request,**({'pause':pause} if pause else {}));events.extend([{**e,'url':url,'lookup_publication':lookup} for e in result['events']]);result.update({'events':list(events),'lookup_publication':lookup,'requested_url':url,'document':None})
  if result['http_status']!=200:
   if best is None:best=result
   continue
  try:
   resolution=identity(result['body'],publication,lookup,rule,metadata);result['identifier_resolution']=resolution
   d=parse(result['body'],lookup);d['publication']=publication
   if lookup!=publication:d['identifier_resolution']=resolution
   result['document']=d;return result
  except ValueError as e:result['error']=str(e);best=result
 if best is None:raise ValueError('No lookup candidate')
 best['events']=events;return best
