"""Exports of a current, completed included-record snapshot; no review writes."""
import csv,io,json,re,hashlib,unicodedata,uuid,zipfile,posixpath,threading,urllib.request,urllib.parse,difflib,copy,html
from pathlib import Path
from contextvars import ContextVar
from datetime import datetime
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parent
PROJECT_DB = ContextVar('citation_project_db', default=None)
LOCK=threading.RLock()
B='http://schemas.openxmlformats.org/officeDocument/2006/bibliography'
W='http://schemas.openxmlformats.org/wordprocessingml/2006/main'
R='http://schemas.openxmlformats.org/package/2006/relationships'
DS='http://schemas.openxmlformats.org/officeDocument/2006/customXml'
CT='http://schemas.openxmlformats.org/package/2006/content-types'
CUSTOM_REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXml'
PROPS_REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXmlProps'
ET.register_namespace('b',B)
def norm_doi(value):
 s=urllib.parse.unquote(str(value or '').strip())
 s=re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)','',s,flags=re.I).strip().rstrip('.,;')
 return s.lower() if re.fullmatch(r'10\.\d{4,9}/\S+',s,re.I) else ''
def norm_title(value):return re.sub(r'[^a-z0-9]','',unicodedata.normalize('NFKD',value or '').encode('ascii','ignore').decode().lower())
def included(snapshot):return [a for a in snapshot['articles'] if a['data']['Eligibility decision']=='Include' and a.get('secondaryReviewStatus')!='Pending review']
def load_registry():
 from workspace import connect
 path=PROJECT_DB.get()
 if path is not None:
  with connect(path) as db:
   row=db.execute('SELECT payload FROM citation_registry WHERE id=1').fetchone()
   if row:return json.loads(row[0])
 return {'version':1,'records':{},'tags':{}}
def save_registry(reg):
 from workspace import connect
 path=PROJECT_DB.get()
 if path is not None:
  with connect(path) as db:
   db.execute('INSERT OR REPLACE INTO citation_registry VALUES (1,?)',(json.dumps(reg,ensure_ascii=False),))
def plain(s):return re.sub(r'\s+',' ',html.unescape(re.sub(r'<[^>]+>','',str(s or '')))).strip()
def from_crossref(msg):
 dates=msg.get('published',{}).get('date-parts',[[]])[0]
 return {'title':plain(' '.join(msg.get('title',[]))),'authors':[{'family':a.get('family',''),'given':a.get('given',''),'literal':a.get('name','')} for a in msg.get('author',[])], 'year':str(dates[0]) if dates else '', 'container':plain(' '.join(msg.get('container-title',[]))), 'volume':msg.get('volume',''),'issue':msg.get('issue',''),'pages':msg.get('page','') or msg.get('article-number',''),'article_number':msg.get('article-number',''),'doi':norm_doi(msg.get('DOI')),'url':msg.get('URL',''),'publisher':msg.get('publisher',''),'type':'ConferenceProceedings' if msg.get('type')=='proceedings-article' else 'JournalArticle','verified':True}
def from_pubmed(p):
 j=p.get('journalInfo',{});title=j.get('journal',{}).get('title','')
 return {'title':p.get('title','').rstrip('.'),'authors':[{'family':a.get('lastName',''),'given':a.get('firstName',''),'literal':a.get('collectiveName','')} for a in p.get('authorList',{}).get('author',[])],'year':p.get('pubYear',''),'container':title,'volume':j.get('volume',''),'issue':j.get('issue',''),'pages':p.get('pageInfo',''),'article_number':'','doi':norm_doi(p.get('doi')),'url':'https://pubmed.ncbi.nlm.nih.gov/'+str(p.get('id',''))+'/','publisher':'','type':'ConferenceProceedings' if 'proceedings' in title.lower() else 'JournalArticle','verified':True}
def problems(m):
 issues=[]
 for k in ['title','year','container']:
  if not m.get(k):issues.append('Missing '+k)
 if not m.get('verified'):issues.append('Metadata not yet verified against a primary source')
 if not m.get('authors'):issues.append('Complete author list needed')
 for a in m.get('authors',[]):
  if re.search(r'et\s*al\b|\.\.\.|…',a.get('family','')+' '+a.get('given','')+' '+a.get('literal',''),re.I):issues.append('Truncated author list')
  if not a.get('literal') and (not a.get('family') or not a.get('given')):issues.append('Author name needs verification')
 return sorted(set(issues))
def new_tag(m,aid,reg):
 key='doi:'+m['doi'] if m.get('doi') else 'id:'+aid
 if key in reg['tags']:return reg['tags'][key]
 # Retain the ID alias even if a DOI is recovered on a later refresh.
 if 'id:'+aid in reg['tags']:tag=reg['tags']['id:'+aid]
 else:
  author=(m.get('authors') or [{}])[0];surname=author.get('family') or 'Source'
  surname=re.sub('[^A-Za-z0-9]','',unicodedata.normalize('NFKD',surname).encode('ascii','ignore').decode()) or 'Source'
  tag=surname[:28]+str(m.get('year') or '')+aid
  if tag in reg['tags'].values():tag+='_'+hashlib.sha256(key.encode()).hexdigest()[:6]
 reg['tags'][key]=tag;reg['tags']['id:'+aid]=tag;return tag

def records_for(snapshot):
 with LOCK:
  reg=load_registry();records=[];seen={}
  for a in included(snapshot):
   aid=a['id'];d=a['data'];doi=norm_doi(d.get('DOI')) or norm_doi(d.get('Published version URL'))
   cached=reg['records'].get(aid)
   # A reviewer-edited DOI must not silently retain the old source.
   if cached and doi and cached.get('doi') and doi!=cached['doi']:
    aliases=cached.get('doi_aliases',[])
    if doi not in aliases:cached=None
   if cached:
    m=copy.deepcopy(cached)
    if difflib.SequenceMatcher(None,norm_title(d.get('Title')),norm_title(m.get('title'))).ratio()<.85:m['verified']=False
   else:m={'title':d['Title'],'authors':[],'year':str(d.get('Year') or ''),'container':d.get('Journal / venue') or '', 'doi':doi,'url':d.get('Published version URL') or d.get('Preferred record URL') or '', 'type':'JournalArticle','verified':False,'verification_sources':[]}
   m['id']=aid;m['article_ids']=[aid];m['tag']=new_tag(m,aid,reg);m['issues']=problems(m)
   key='doi:'+m['doi'] if m.get('doi') else 'id:'+aid
   if key in seen:seen[key]['article_ids'].append(aid);continue
   seen[key]=m;records.append(m)
  save_registry(reg)
  return records

def status(snapshot):
 ms=records_for(snapshot);articles=included(snapshot);byid={aid:m for m in ms for aid in m['article_ids']}
 return {'includedCount':len(articles),'sourceCount':len(ms),'verifiedCount':sum(not m['issues'] for m in ms),'doiCount':sum(bool(m.get('doi')) for m in ms),'missingFulltextCount':sum(not a['fulltextAvailable'] for a in articles),'fingerprint':fingerprint(articles),'records':[{'id':a['id'],'title':byid[a['id']]['title'],'doi':byid[a['id']].get('doi',''),'doiUrl':('https://doi.org/'+byid[a['id']]['doi']) if byid[a['id']].get('doi') else '', 'tag':byid[a['id']]['tag'],'authors':'; '.join(author_display(x) for x in byid[a['id']].get('authors',[])), 'verified':not byid[a['id']]['issues'],'issues':byid[a['id']]['issues'],'fulltextAvailable':a['fulltextAvailable'],'sources':byid[a['id']].get('verification_sources',[])} for a in articles]}
def fingerprint(articles):return hashlib.sha256(json.dumps([(a['id'],a['data'].get('Title'),a['data'].get('DOI'),a.get('revision')) for a in articles],sort_keys=True).encode()).hexdigest()
def author_display(a):return a.get('literal') or ', '.join(x for x in [a.get('family'),a.get('given')] if x)
def csv_bytes(articles,ms):
 byid={aid:m for m in ms for aid in m['article_ids']};f=io.StringIO();w=csv.writer(f)
 w.writerow(['Article ID','Title','Authors','Year','Source type','Journal or proceedings','Volume','Issue','Pages or article number','DOI','DOI URL','Citation tag','Metadata verified','Metadata issues','Local main full text','Verification sources'])
 for a in articles:
  m=byid[a['id']];vals=[a['id'],m['title'],'; '.join(author_display(x) for x in m.get('authors',[])),m.get('year'),m.get('type'),m.get('container'),m.get('volume'),m.get('issue'),m.get('pages'),m.get('doi'),'https://doi.org/'+m['doi'] if m.get('doi') else '',m['tag'],'Yes' if not m['issues'] else 'No','; '.join(m['issues']),'Yes' if a['fulltextAvailable'] else 'No','; '.join(m.get('verification_sources',[]))]
  w.writerow(["'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for v in vals])
 return f.getvalue().encode('utf-8-sig')
def ris_bytes(ms):
 out=[]
 for m in ms:
  out+=['TY  - '+('CONF' if m['type']=='ConferenceProceedings' else 'JOUR'),'ID  - '+m['tag'],'TI  - '+m['title']]
  out+=['AU  - '+author_display(a) for a in m.get('authors',[])]
  for k,v in [('PY',m.get('year')),('T2',m.get('container')),('VL',m.get('volume')),('IS',m.get('issue')),('DO',m.get('doi')),('UR','https://doi.org/'+m['doi'] if m.get('doi') else m.get('url')),('PB',m.get('publisher'))]:
   if v:out.append(k+'  - '+str(v).replace('\n',' '))
  pages=str(m.get('pages') or '').split('-',1)
  if pages[0]:out.append('SP  - '+pages[0])
  if len(pages)>1:out.append('EP  - '+pages[1])
  if m.get('issues'):out.append('N1  - Metadata needs verification: '+'; '.join(m['issues']))
  out+=['ER  - ','']
 return ('\n'.join(out)+'\n').encode()
def bibtex_bytes(ms):
 def esc(s):
  return str(s).replace('\\',r'\textbackslash{}').replace('{',r'\{').replace('}',r'\}').replace('&',r'\&').replace('%',r'\%').replace('_',r'\_').replace('#',r'\#').replace('$',r'\$').replace('\n',' ')
 out=[]
 for m in ms:
  fields={'title':m['title'],'year':m.get('year'),'booktitle' if m['type']=='ConferenceProceedings' else 'journal':m.get('container'),'volume':m.get('volume'),'number':m.get('issue'),'pages':m.get('pages'),'doi':m.get('doi'),'url':'https://doi.org/'+m['doi'] if m.get('doi') else m.get('url'),'publisher':m.get('publisher')}
  au=' and '.join('{'+esc(a['literal'])+'}' if a.get('literal') else '{'+esc(a['family'])+'}, {'+esc(a['given'])+'}' for a in m.get('authors',[]))
  lines=['@'+('inproceedings' if m['type']=='ConferenceProceedings' else 'article')+'{'+m['tag']+',','  author = {'+au+'},']
  lines +=['  '+k+' = {'+esc(v)+'},' for k,v in fields.items() if v]
  if m.get('issues'):lines.append('  note = {'+esc('Metadata needs verification: '+'; '.join(m['issues']))+'},')
  out.append('\n'.join(lines)+'\n}')
 return ('\n\n'.join(out)+'\n').encode()
def badd(parent,name,value):
 if value is not None and str(value):ET.SubElement(parent,'{'+B+'}'+name).text=str(value)
def source_xml(m):
 s=ET.Element('{'+B+'}Source');badd(s,'Tag',m['tag']);badd(s,'SourceType',m['type']);badd(s,'Guid','{'+str(uuid.uuid5(uuid.NAMESPACE_URL,'doi:'+m['doi'] if m.get('doi') else 'review:'+m['tag'])).upper()+'}')
 wrapper=ET.SubElement(s,'{'+B+'}Author');author=ET.SubElement(wrapper,'{'+B+'}Author');names=ET.SubElement(author,'{'+B+'}NameList')
 for a in m['authors']:
  person=ET.SubElement(names,'{'+B+'}Person');badd(person,'Last',a.get('family') or a.get('literal'));badd(person,'First',a.get('given'))
 for name,value in [('Title',m['title']),('Year',m.get('year')),('JournalName' if m['type']=='JournalArticle' else 'ConferenceName',m.get('container')),('BookTitle',m.get('container') if m['type']=='ConferenceProceedings' else ''),('Volume',m.get('volume')),('Issue',m.get('issue')),('Pages',m.get('pages')),('Publisher',m.get('publisher')),('StandardNumber','doi:'+m['doi'] if m.get('doi') else ''),('URL','https://doi.org/'+m['doi'] if m.get('doi') else m.get('url')),('Comments','DOI: '+m['doi'] if m.get('doi') else 'No DOI assigned or verified')]:badd(s,name,value)
 return s

def docx_bytes(ms,template=None):
 from docx import Document
 from docx.shared import Inches,Pt,RGBColor
 from docx.oxml import OxmlElement
 from docx.oxml.ns import qn
 if not ms:raise ValueError('There are no completed included articles to export.')
 bad=[m['id']+': '+', '.join(m['issues']) for m in ms if m.get('issues')]
 if bad:raise ValueError('Verify citation metadata before creating Word sources. '+'; '.join(bad))
 doc=Document(template) if template else Document()
 # Inspect the actual package before adding sources or allocating customXml names.
 buf=io.BytesIO();doc.save(buf)
 with zipfile.ZipFile(buf) as z:parts={n:z.read(n) for n in z.namelist()}
 existing=[];bibparts=[]
 for n,data in parts.items():
  if n.startswith('customXml/') and n.endswith('.xml') and '/_rels/' not in n:
   root=ET.fromstring(data)
   if root.tag=='{'+B+'}Sources':bibparts.append(n);existing.extend(list(root))
 if len(bibparts)>1:raise ValueError('Template contains multiple bibliography stores; resolve before export.')
 used_tags={s.findtext('{'+B+'}Tag') for s in existing};doi_seen={norm_doi(s.findtext('{'+B+'}URL') or s.findtext('{'+B+'}StandardNumber')):s for s in existing if norm_doi(s.findtext('{'+B+'}URL') or s.findtext('{'+B+'}StandardNumber'))}
 sources=list(existing);active=[]
 for m in ms:
  m=copy.deepcopy(m)
  if m.get('doi') in doi_seen:
   m['tag']=doi_seen[m['doi']].findtext('{'+B+'}Tag');active.append(m);continue
  if m['tag'] in used_tags:raise ValueError('Citation tag conflict: '+m['tag'])
  s=source_xml(m);sources.append(s);used_tags.add(m['tag']);active.append(m)
  if m.get('doi'):doi_seen[m['doi']]=s
 if template:doc.add_page_break()
 sec=doc.sections[-1];sec.top_margin=Inches(.65);sec.bottom_margin=Inches(.65);sec.left_margin=Inches(.8);sec.right_margin=Inches(.8)
 normal=doc.styles['Normal'];normal.font.name='Calibri';normal.font.size=Pt(10.5);normal.paragraph_format.space_after=Pt(5)
 for style in ['Title','Heading 1','Heading 2']:
  doc.styles[style].font.color.rgb=RGBColor(0,0,0)
  for border in doc.styles[style].element.findall('.//'+qn('w:pBdr')):border.getparent().remove(border)
  doc.styles[style].font.underline=False
 doc.add_paragraph('Included article citation sources',style='Title')
 doc.add_paragraph(f'{len(active)} included article references with native Word bibliography sources and citation fields. Full author lists are embedded in the source records. This document can transfer sources into Word for Mac.')
 doc.add_paragraph('Open this file → References → Citations → pane gear or menu → Citation Source Manager. Copy the sources from Current List to Master List. In your destination document, open Citation Source Manager and copy Master List to Current List. Keep this file as your source library.')
 doc.add_paragraph('Each entry below shows the article, DOI and its citation field. Displayed citations are cached; Word can update their formatting to your chosen citation style. No DOI is invented for sources without a verified DOI.')
 for i,m in enumerate(active,1):
  p=doc.add_paragraph();p.paragraph_format.keep_with_next=True;p.paragraph_format.space_before=Pt(8);run=p.add_run(f'{i}. {m["title"]}');run.bold=True
  p=doc.add_paragraph('DOI: '+(m.get('doi') or 'No DOI assigned or verified'));p.paragraph_format.keep_with_next=True;p.paragraph_format.space_after=Pt(2);p.runs[0].font.size=Pt(9)
  p=doc.add_paragraph();p.paragraph_format.space_after=Pt(5)
  first=m['authors'][0].get('family') or m['authors'][0].get('literal');cached='('+first+(' et al.' if len(m['authors'])>2 else (' & '+(m['authors'][1].get('family') or m['authors'][1].get('literal')) if len(m['authors'])==2 else ''))+', '+str(m['year'])+')'
  for kind,value in [('begin',None),('instruction',f' CITATION {m["tag"]} \\l 1033 '),('separate',None),('display',cached),('end',None)]:
   run=OxmlElement('w:r')
   if kind=='instruction':el=OxmlElement('w:instrText');el.set(qn('xml:space'),'preserve');el.text=value
   elif kind=='display':el=OxmlElement('w:t');el.text=value
   else:el=OxmlElement('w:fldChar');el.set(qn('w:fldCharType'),kind)
   run.append(el);p._p.append(run)
 # Keep page numbers independent of citation formatting.
 footer=sec.footer.paragraphs[0];footer.alignment=2;run=footer.add_run('Page ');run.font.size=Pt(9)
 field=OxmlElement('w:fldSimple');field.set(qn('w:instr'),' PAGE ');footer._p.append(field)
 buf=io.BytesIO();doc.save(buf)
 with zipfile.ZipFile(buf) as z:parts={n:z.read(n) for n in z.namelist()}
 bibname=bibparts[0] if bibparts else None
 if not bibname:
  n=1
  while f'customXml/item{n}.xml' in parts or f'customXml/itemProps{n}.xml' in parts:n+=1
  bibname=f'customXml/item{n}.xml'
 match=re.search(r'item(\d+)\.xml$',bibname);n=match.group(1) if match else str(uuid.uuid4().int)
 propsname=f'customXml/itemProps{n}.xml';relsname='customXml/_rels/'+posixpath.basename(bibname)+'.rels'
 # Reuse an existing properties relationship if present.
 relroot=ET.fromstring(parts[relsname]) if relsname in parts else ET.Element('{'+R+'}Relationships')
 propsrels=[x for x in relroot if x.get('Type')==PROPS_REL]
 if propsrels:propsname=posixpath.normpath(posixpath.join('customXml',propsrels[0].get('Target')))
 else:ET.SubElement(relroot,'{'+R+'}Relationship',Id=unused_rel_id(relroot),Type=PROPS_REL,Target=posixpath.basename(propsname))
 root=ET.Element('{'+B+'}Sources',{'SelectedStyle':'\\APA.XSL','StyleName':'APA','Version':'6'})
 for s in sources:root.append(s)
 props=ET.Element('{'+DS+'}datastoreItem',{'{'+DS+'}itemID':'{'+str(uuid.uuid5(uuid.NAMESPACE_URL,'ScopingReviewIncludedBibliography')).upper()+'}'})
 refs=ET.SubElement(props,'{'+DS+'}schemaRefs');ET.SubElement(refs,'{'+DS+'}schemaRef',{'{'+DS+'}uri':B})
 parts[bibname]=xml_bytes(root);parts[propsname]=xml_bytes(props);parts[relsname]=xml_bytes(relroot)
 relpath='word/_rels/document.xml.rels';rel=ET.fromstring(parts[relpath]);target='../'+bibname
 if not any(x.get('Type')==CUSTOM_REL and posixpath.normpath(posixpath.join('word',x.get('Target','')))==bibname for x in rel):ET.SubElement(rel,'{'+R+'}Relationship',Id=unused_rel_id(rel),Type=CUSTOM_REL,Target=target)
 parts[relpath]=xml_bytes(rel)
 ct=ET.fromstring(parts['[Content_Types].xml'])
 overrides={'/'+propsname:'application/vnd.openxmlformats-officedocument.customXmlProperties+xml','/'+bibname:'application/xml'}
 for path,ctype in overrides.items():
  found=next((x for x in ct if x.tag=='{'+CT+'}Override' and x.get('PartName')==path),None)
  if found is not None:found.set('ContentType',ctype)
  else:ET.SubElement(ct,'{'+CT+'}Override',PartName=path,ContentType=ctype)
 parts['[Content_Types].xml']=xml_bytes(ct)
 out=io.BytesIO()
 with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
  for name,data in parts.items():z.writestr(name,data)
 data=out.getvalue();validate_docx(data,len(sources));return data

def xml_bytes(root):
 # Some Office/LibreOffice versions require canonical default OPC namespaces.
 from lxml import etree
 data=ET.tostring(root,encoding='utf-8')
 tree=etree.fromstring(data);namespace=etree.QName(tree).namespace
 if namespace in (R,CT):
  canonical=etree.Element(tree.tag,nsmap={None:namespace});canonical.attrib.update(tree.attrib)
  for child in tree:canonical.append(child)
  tree=canonical;etree.cleanup_namespaces(tree)
 return etree.tostring(tree,encoding='UTF-8',xml_declaration=True,standalone=True)
def unused_rel_id(root):
 used={x.get('Id') for x in root};i=1
 while f'rId{i}' in used:i+=1
 return f'rId{i}'
def validate_docx(data,expected=None):
 with zipfile.ZipFile(io.BytesIO(data)) as z:
  names=z.namelist();assert len(names)==len(set(names)),'Duplicate ZIP entries';assert z.testzip() is None
  trees={n:ET.fromstring(z.read(n)) for n in names if n.endswith(('.xml','.rels'))}
  bibles=[(n,t) for n,t in trees.items() if t.tag=='{'+B+'}Sources'];assert len(bibles)==1,'Expected one bibliography store'
  name,root=bibles[0];sources=root.findall('{'+B+'}Source');tags=[s.findtext('{'+B+'}Tag') for s in sources];assert len(tags)==len(set(tags)) and all(tags)
  if expected is not None:assert len(tags)==expected,(len(tags),expected)
  dois=[norm_doi(s.findtext('{'+B+'}StandardNumber') or s.findtext('{'+B+'}URL')) for s in sources];dois=[d for d in dois if d];assert len(dois)==len(set(dois))
  doc=trees['word/document.xml'];instructions=[''.join(x.itertext()) for x in doc.iter('{'+W+'}instrText')];fields=[re.search(r'\bCITATION\s+(\S+)',s).group(1) for s in instructions if re.search(r'\bCITATION\s+(\S+)',s)]
  assert fields and all(t in tags for t in fields),'Unresolved CITATION field'
  ct=trees['[Content_Types].xml'];overrides={x.get('PartName'):x.get('ContentType') for x in ct if x.tag=='{'+CT+'}Override'}
  assert overrides['/'+name]=='application/xml'
  assert any(x.get('Type')==CUSTOM_REL and posixpath.normpath(posixpath.join('word',x.get('Target','')))==name for x in trees['word/_rels/document.xml.rels'])
  propsrel=trees['customXml/_rels/'+posixpath.basename(name)+'.rels'];ps=[x for x in propsrel if x.get('Type')==PROPS_REL];assert len(ps)==1
  propname=posixpath.normpath(posixpath.join('customXml',ps[0].get('Target')));assert overrides['/'+propname]=='application/vnd.openxmlformats-officedocument.customXmlProperties+xml'
  assert trees[propname].find('{'+DS+'}schemaRefs/{'+DS+'}schemaRef').get('{'+DS+'}uri')==B
  for n,t in trees.items():
   if not n.endswith('.rels'):continue
   ids=[x.get('Id') for x in t];assert len(ids)==len(set(ids)),n
   base='' if n=='_rels/.rels' else n.rsplit('/_rels/',1)[0]
   for x in t:
    if x.get('TargetMode')=='External':continue
    target=x.get('Target','');resolved=posixpath.normpath(posixpath.join(base,target)).lstrip('/') if not target.startswith('/') else target.lstrip('/')
    assert resolved in names,(n,resolved)
  for s in sources:
   assert s.findall('{'+B+'}Author/{'+B+'}Author/{'+B+'}NameList/{'+B+'}Person'),'Missing native author hierarchy'
 return {'sources':len(tags),'citation_fields':len(fields),'unique_tags':len(set(tags)),'unique_dois':len(dois),'zip_entries':len(names),'bibliography_part':name,'validation':'passed'}

def zip_bytes(snapshot,ms,read_file=None):
 articles=included(snapshot);buf=io.BytesIO();manifest=[];total_size=0
 with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
  for a in articles:
   item={'id':a['id'],'title':a['data']['Title'],'main_fulltext_available':False,'files':[]};seen=set()
   for f in a.get('fulltexts',[]):
    if not f.get('available') or read_file is None:continue
    data=read_file(f)
    if data is None:continue
    digest=hashlib.sha256(data).hexdigest()
    if digest in seen:continue
    seen.add(digest)
    total_size+=len(data)
    if total_size>100*1024*1024:raise ValueError('This full-text bundle exceeds 100 MB. Download the PDFs individually.')
    name='fulltexts/'+a['id']+'/'+re.sub(r'[^\w.\-]','_',f['name'])
    if name in z.namelist():
     path=Path(name);name=str(path.with_name(path.stem+'_'+digest[:8]+path.suffix))
    z.writestr(name,data);item['files'].append({'path':name,'role':f.get('role'),'version':f.get('version'),'sha256':digest})
    if f.get('role')=='fulltext':item['main_fulltext_available']=True
   manifest.append(item)
  z.writestr('included_articles.csv',csv_bytes(articles,ms));z.writestr('citations.ris',ris_bytes(ms));z.writestr('citations.bib',bibtex_bytes(ms))
  z.writestr('manifest.json',json.dumps({'created_at':datetime.now(ZoneInfo('Asia/Tehran')).isoformat(),'included_articles':len(articles),'unique_citation_sources':len(ms),'missing_main_fulltexts':[a['id'] for a in manifest if not a['main_fulltext_available']],'articles':manifest},ensure_ascii=False,indent=2))
  z.writestr('README.txt','Current completed included articles only. All matched local full texts and supplements are included, with duplicate copies within an article collapsed by SHA-256. Missing main full texts are listed in manifest.json. DOI/citation metadata is verified where marked. Word sources are available as a separate DOCX download from Included exports.\n')
 return buf.getvalue()

def build_export(snapshot,kind,read_file=None):
 articles=included(snapshot);ms=records_for(snapshot)
 if kind=='csv':return csv_bytes(articles,ms),'text/csv; charset=utf-8','included_articles.csv'
 if kind=='dois':return ('\n'.join(sorted({m['doi'] for m in ms if m.get('doi')}))+'\n').encode(),'text/plain; charset=utf-8','included_dois.txt'
 if kind=='ris':return ris_bytes(ms),'application/x-research-info-systems','included_citations.ris'
 if kind=='bib':return bibtex_bytes(ms),'application/x-bibtex; charset=utf-8','included_citations.bib'
 if kind=='docx':return docx_bytes(ms),'application/vnd.openxmlformats-officedocument.wordprocessingml.document','included_word_citation_sources.docx'
 if kind=='zip':return zip_bytes(snapshot,ms,read_file),'application/zip','included_articles_fulltexts.zip'
 raise ValueError('Unknown export format')

def fetch_json(url):
 req=urllib.request.Request(url,headers={'User-Agent':'ScopingReviewMetadata/1.0'})
 return json.loads(urllib.request.urlopen(req,timeout=25).read())
def refresh_metadata(articles):
 result=[]
 for a in articles:
  aid=a['id'];d=a['data'];doi=norm_doi(d.get('DOI')) or norm_doi(d.get('Published version URL'))
  try:
   if doi:
    u='https://api.crossref.org/works/'+urllib.parse.quote(doi,safe='');m=from_crossref(fetch_json(u)['message'])
   elif d.get('PMID'):
    u='https://www.ebi.ac.uk/europepmc/webservices/rest/search?'+urllib.parse.urlencode({'query':'EXT_ID:'+str(d['PMID'])+' AND SRC:MED','format':'json','resultType':'core'})
    found=fetch_json(u)['resultList']['result'];m=from_pubmed(found[0])
   else:raise ValueError('No DOI or PMID: verify this source against its publisher before Word export.')
   similarity=difflib.SequenceMatcher(None,norm_title(d['Title']),norm_title(m['title'])).ratio()
   if similarity<.85:raise ValueError('Identifier title does not match this article; verify DOI/PMID.')
   m['verification_sources']=[u];m['verified_at']=datetime.now(ZoneInfo('Asia/Tehran')).isoformat();m['id']=aid
   if problems(m):raise ValueError('; '.join(problems(m)))
   with LOCK:
    reg=load_registry();m['tag']=new_tag(m,aid,reg);reg['records'][aid]=m;save_registry(reg)
   result.append({'id':aid,'ok':True})
  except Exception as e:result.append({'id':aid,'ok':False,'error':str(e)[:300]})
 return result
