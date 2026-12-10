import copy, hashlib, re
from lxml import html

def norm(s): return re.sub('[^A-Z0-9]','',s.upper())
def parse(raw,expected):
 tree=html.fromstring(raw,parser=html.HTMLParser(encoding="utf-8"))
 canonical=tree.xpath('//link[@rel="canonical"]/@href')
 metas=tree.xpath('//meta[@name="DC.relation"]/@content')
 pub=tree.xpath('//meta[@name="DC.publicationNumber"]/@content')
 url=canonical[0] if canonical else ''
 m=re.search(r'/patent/([^/]+)',url)
 actual=norm(pub[0]) if pub else norm(m.group(1)) if m else ''
 if actual!=expected: raise ValueError('publication_mismatch:'+actual)
 sections=tree.xpath('//section[@itemprop="description"]')
 if not sections: sections=tree.xpath('//div[@class="description"]')
 if not sections: raise ValueError('no_description')
 section=max(sections,key=lambda e:len(e.text_content()))
 compact=''.join(section.text_content().split()).lower()
 if '전문내용을수록하지않았' in compact or 'nofulltextwasincluded' in compact:raise ValueError('description_placeholder')
 lines=section.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," description-line ") or contains(concat(" ",normalize-space(@class)," ")," description-paragraph ")]')
 if not lines: lines=section.xpath('.//p')
 paragraphs=[]
 for i,e in enumerate(lines,1):
  text=' '.join(e.text_content().split())
  if text:
   paragraph={'sequence':i,'original_id':e.get('id'),'original_num':e.get('num'),'text':text}
   source_nodes=e.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," google-src-text ")]')
   if source_nodes:
    paragraph['original_text']=' '.join(' '.join(n.text_content().split()) for n in source_nodes)
    translated=copy.deepcopy(e)
    for n in translated.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," google-src-text ")]'):n.drop_tree()
    paragraph['translated_text']=' '.join(translated.text_content().split())
   paragraphs.append(paragraph)
 if not paragraphs:
  text=section.text_content().strip()
  if text: paragraphs=[{'sequence':1,'original_id':None,'original_num':None,'text':text}]
 text='\n\n'.join(p['text'] for p in paragraphs)
 if len(text)<100: raise ValueError('description_too_short')
 return {'publication':expected,'language':tree.get('lang'),'source_url':url,'description_text':text,'paragraphs':paragraphs,'description_sha256':hashlib.sha256(text.encode()).hexdigest(),'source_sha256':hashlib.sha256(raw).hexdigest()}

def _extract_section_texts(nodes):
 if not nodes:return '',''
 clean_parts=[];orig_parts=[]
 for node in nodes:
  clone=copy.deepcopy(node)
  for h in clone.xpath('.//h1|.//h2|.//h3|.//h4'):h.drop_tree()
  src_nodes=clone.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," google-src-text ")]')
  if src_nodes:
   orig='\n'.join(' '.join(n.text_content().split()) for n in src_nodes if n.text_content().strip())
   if orig:orig_parts.append(orig)
   for n in src_nodes:n.drop_tree()
  t=' '.join(clone.text_content().split())
  if t:clean_parts.append(t)
 return '\n\n'.join(clean_parts),'\n\n'.join(orig_parts)

def render_description_text(doc,text_mode='all'):
 if not doc:return ''
 if text_mode=='all':return doc.get('description_text','')
 paragraphs=doc.get('paragraphs') or []
 if not paragraphs:return doc.get('description_text','')
 key='original_text' if text_mode=='original' else 'translated_text' if text_mode=='translated' else 'text'
 parts=[]
 for p in paragraphs:
  val=p.get(key) or p.get('text','')
  if val:parts.append(val)
 return '\n\n'.join(parts)

def parse_metadata(raw):
 tree=html.fromstring(raw,parser=html.HTMLParser(encoding='utf-8'))
 canonical=tree.xpath('//link[@rel="canonical"]/@href')
 title_nodes=tree.xpath('//meta[@name="DC.title"]/@content')
 if not title_nodes:
  title_nodes=[' '.join(n.text_content().split()) for n in tree.xpath('//*[@itemprop="title"]')]
 title=' '.join(title_nodes[0].split()) if title_nodes and title_nodes[0] else ''
 pub_date=tree.xpath('//time[@itemprop="publicationDate"]/@datetime')
 filing_date=tree.xpath('//time[@itemprop="filingDate"]/@datetime')
 app_num=tree.xpath('//*[@itemprop="applicationNumber"]')
 inventors=[x.strip() for x in tree.xpath('//meta[@name="DC.contributor" and @scheme="inventor"]/@content') if x.strip()]
 if not inventors:
  inventors=[' '.join(n.text_content().split()) for n in tree.xpath('//dd[@itemprop="inventor"]') if n.text_content().strip()]
 assignees=[x.strip() for x in tree.xpath('//meta[@name="DC.contributor" and @scheme="assignee"]/@content') if x.strip()]
 if not assignees:
  assignees=[' '.join(n.text_content().split()) for n in tree.xpath('//dd[@itemprop="assigneeCurrent" or @itemprop="assigneeOriginal"]') if n.text_content().strip()]
 inventors=list(dict.fromkeys(inventors))
 assignees=list(dict.fromkeys(assignees))
 abstract,abstract_orig=_extract_section_texts(tree.xpath('//section[@itemprop="abstract"]'))
 claims,claims_orig=_extract_section_texts(tree.xpath('//section[@itemprop="claims"]'))
 pdf_urls=tree.xpath('//meta[@name="citation_pdf_url"]/@content')
 return {
  'title':title,
  'language':tree.get('lang') or '',
  'canonical_url':canonical[0] if canonical else '',
  'publication_date':pub_date[0][:10] if pub_date else '',
  'filing_date':filing_date[0][:10] if filing_date else '',
  'application_number':' '.join(app_num[0].text_content().split()) if app_num else '',
  'inventors':inventors,
  'assignees':assignees,
  'abstract':abstract,
  'abstract_original':abstract_orig,
  'claims':claims,
  'claims_original':claims_orig,
  'pdf_url':pdf_urls[0] if pdf_urls else '',
 }
