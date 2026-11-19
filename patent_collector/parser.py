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
