import csv
import hashlib
import html
import io
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from contextvars import ContextVar, copy_context
from http import HTTPStatus
from urllib.parse import parse_qs, quote
import workspace as store
from accounts import Accounts, RequestError
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

ROOT=Path(__file__).resolve().parent
PROJECT = ContextVar('review_project')
PORT=int(os.environ.get('REVIEW_PORT','4174'))
EXPORT_LOCK=threading.Lock()
import included_exports
CITATION_REFRESH={}
CITATION_REFRESH_LOCK=threading.Lock()
DOWNLOADS={}
DOWNLOAD_LOCK=threading.Lock()
ALLOWED_FIELDS={'Eligibility decision','Primary reason code','Decision rationale','Evidence URL','Published version URL','Publication pool','Publication type','Provisional exclusion / recheck','Screened date'}
def connect():
    return store.connect(store.project_db(PROJECT.get()['id']))

def project_url(path):
    return '/p/' + PROJECT.get()['id'] + path

def local_fulltext(path):
    if not path:
        return None
    local = Path(path).resolve()
    root = (ROOT / 'fulltexts').resolve()
    if not local.is_relative_to(root):
        if 'fulltexts' not in local.parts:
            return None
        index = len(local.parts) - 1 - local.parts[::-1].index('fulltexts')
        local = root.joinpath(*local.parts[index+1:]).resolve()
    return local if local.is_relative_to(root) and local.is_file() else None

def read_fulltext(f, reader=False):
    if f.get('stored'):
        with connect() as db:
            row = db.execute('SELECT content FROM uploaded_pdfs WHERE id=?',(f['id'],)).fetchone()
        return row[0] if row else None
    local = local_fulltext(f.get('readerPath' if reader else 'path'))
    return local.read_bytes() if local else None

def import_summary(db):
    row = db.execute("SELECT value FROM settings WHERE key='import_summary'").fetchone()
    return json.loads(row[0]) if row else store.EMPTY_SUMMARY


def overview():
    from collections import Counter

    with connect() as db:
        db.execute('BEGIN')
        source = import_summary(db)
        records = [json.loads(row[0]) for row in db.execute('SELECT payload FROM articles ORDER BY id')]
    years = Counter(str(a['data']['Year']) if a['data'].get('Year') is not None else 'Not available'
                    for a in records
                    if a['data']['Eligibility decision'] == 'Include'
                    and not (a.get('screeningStage') == 'Secondary review'
                             and a.get('secondaryReviewStatus') == 'Pending review'))
    return {**source, 'articleCount': len(records), 'reviewFlow': review_flow(records),
            'includedByYear': years}


def review_history():
    with connect() as db:
        rows = db.execute("""SELECT article_id, timestamp, actor_email,
                                    json_extract(previous, '$.data."Eligibility decision"') AS previous_decision,
                                    json_extract(current, '$.data."Eligibility decision"') AS decision,
                                    json_extract(current, '$.data."Decision rationale"') AS rationale,
                                    json_extract(current, '$.notes') AS notes,
                                    json_extract(previous, '$.publicationStatus') AS previous_workflow,
                                    json_extract(current, '$.publicationStatus') AS workflow
                             FROM history ORDER BY seq DESC""")
        return [dict(row) for row in rows]


def state(*, include_history=True):
    with connect() as db:
        db.execute('BEGIN')
        source=import_summary(db)
        records=[]
        for row in db.execute('SELECT payload,revision FROM articles ORDER BY id'):
            a=json.loads(row['payload']); a['revision']=row['revision']; records.append(a)
        history=[dict(r) for r in db.execute('SELECT * FROM history ORDER BY seq')] if include_history else []
        setting=db.execute("SELECT value FROM settings WHERE key='prisma'").fetchone()
        fulltexts={}
        for row in db.execute('SELECT article_id,metadata FROM fulltexts'):
            f=json.loads(row['metadata'])
            f['available']=bool(f.get('stored') or local_fulltext(f.get('path')))
            base=project_url('/api/fulltext/'+quote(f['id'],safe=''))
            f['url']=base+'?download=1'
            f['viewUrl']=base+'/read' if local_fulltext(f.get('readerPath')) else base
            fulltexts.setdefault(row['article_id'],[]).append(f)
        for a in records:
            a['fulltexts']=sorted(fulltexts.get(a['id'],[]),key=lambda f:(f['role']!='fulltext',f.get('version','') in ('Accepted manuscript','Submitted manuscript'),{'pdf':0,'xml':1,'html':2,'epub':3}.get(f['format'],4)))
            primary=next((f for f in a['fulltexts'] if f['available'] and f['role']=='fulltext'),None)
            a['fulltextAvailable']=bool(primary)
            a['localFullTextUrl']=primary['viewUrl'] if primary else None
    config=json.loads(setting['value']) if setting else {}
    fingerprint=hashlib.sha256(json.dumps([(a['id'],a['data']['Eligibility decision']) for a in records]).encode()).hexdigest()
    config['current']=config.get('fingerprint')==fingerprint
    included=[a for a in records if a['data']['Eligibility decision']=='Include' and a.get('secondaryReviewStatus')!='Pending review']
    missing=[a for a in included if not a['fulltextAvailable']]
    ftstats={'included':len(included),'available':len(included)-len(missing),'missing':len(missing),'missingWithDOI':sum(bool(a['data'].get('DOI')) for a in missing),'missingWithoutDOI':sum(not a['data'].get('DOI') for a in missing)}
    return {**source,'project':PROJECT.get(),'articles':records,'history':history,'prisma':config,'decisionFingerprint':fingerprint,'fulltextStats':ftstats,'reviewFlow':review_flow(records)}
def review_flow(records):
    from collections import Counter
    primary=[a for a in records if a.get('screeningStage')=='Primary screening']
    primary_excluded=[a for a in primary if a['data']['Eligibility decision']=='Exclude']
    primary_pending=len(primary)-len(primary_excluded)
    secondary=[a for a in records if a.get('screeningStage')=='Secondary review']
    pending=[a for a in secondary if a.get('secondaryReviewStatus')=='Pending review' or a['data']['Eligibility decision']=='Awaiting evidence']
    pending_ids={a['id'] for a in pending}
    resolved=[a for a in secondary if a['id'] not in pending_ids]
    not_retrieved=[a for a in secondary if a.get('retrievalStatus')=='Not retrieved']
    full_excluded=[a for a in resolved if a['data']['Eligibility decision']=='Exclude' and a.get('retrievalStatus')!='Not retrieved']
    included=[a for a in resolved if a['data']['Eligibility decision']=='Include']
    study_ids=[a.get('studyId','').strip() for a in included]
    return {'primaryPending':primary_pending,'primaryScreened':len(records)-primary_pending,'primaryExcluded':len(primary_excluded),'secondaryTotal':len(secondary),'secondaryPending':len(pending),
            'secondaryExcluded':len(full_excluded),'includedReports':len(included),
            'assessed':sum(a.get('retrievalStatus')=='Retrieved' for a in resolved),'pendingRetrieved':sum(a.get('retrievalStatus')=='Retrieved' for a in pending),
            'notRetrieved':len(not_retrieved),'retrieved':sum(a.get('retrievalStatus')=='Retrieved' for a in secondary),
            'retrievalUnrecorded':sum(a.get('retrievalStatus') not in ('Retrieved','Not retrieved') for a in secondary),
            'resolvedRetrievalUnrecorded':sum(a.get('retrievalStatus') not in ('Retrieved','Not retrieved') for a in resolved),
            'includedStudies':len(set(study_ids)) if included and all(study_ids) else None,
            'primaryReasons':dict(Counter(a['data'].get('Primary reason code') or 'Unspecified' for a in primary_excluded)),
            'secondaryReasons':dict(Counter(a['data'].get('Primary reason code') or 'Unspecified' for a in full_excluded))}
def svg_flow(s):
    f=s.get('reviewFlow') or review_flow(s['articles']);total=len(s['articles']);occ=s.get('identified',total)
    labels={'POPULATION':'Ineligible population','TECHNOLOGY':'Ineligible chatbot technology',
            'USE':'No qualifying use or finding','REPORT_TYPE':'Ineligible report type',
            'LANGUAGE':'Ineligible language','REPORT_NOT_RETRIEVED':'Report not retrieved',
            'HUMAN_EXCLUDE':'Reviewer exclusion'}
    out=['<svg xmlns="http://www.w3.org/2000/svg" width="1060" height="1020" viewBox="0 0 1060 1020" role="img" aria-label="PRISMA 2020 flow diagram"><rect width="1060" height="1020" fill="white"/><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0 0 L8 4 L0 8" fill="#222222"/></marker></defs><g font-family="Arial,sans-serif" fill="#111111">']
    def text(x,y,line,size=16,bold=False):out.append(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{"bold" if bold else "normal"}">{html.escape(str(line))}</text>')
    def box(x,y,w,h,lines):
        out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="0" fill="#ffffff" stroke="#222222" stroke-width="1.5"/>')
        for i,line in enumerate(lines):text(x+16,y+28+i*23,line,15,i==0)
    def arrow(x,y,x2,y2):out.append(f'<path d="M{x} {y} L{x2} {y2}" stroke="#222222" stroke-width="1.5" fill="none" marker-end="url(#arrow)"/>')
    text(90,38,'Identification of studies via databases and registers',21,True)
    box(90,65,440,205,[f'Records identified from sources (n = {occ:,})',*[f'{k} (n = {v:,})' for k,v in s.get('sources',{}).items()],'Registers: no separate search recorded'])
    box(625,65,385,145,['Records removed before screening:',f'Duplicate occurrences (n = {occ-total:,})','Other removals (n = 0 recorded)']);arrow(530,135,625,135)
    arrow(310,270,310,305);box(90,305,440,70,['Records screened',f'(n = {f["primaryScreened"]:,}; {f["primaryPending"]:,} pending)'])
    box(625,305,385,70,['Records excluded — primary screening',f'(n = {f["primaryExcluded"]:,})']);arrow(530,340,625,340)
    arrow(310,375,310,410);box(90,410,440,70,['Reports sought for retrieval',f'(n = {f["secondaryTotal"]:,})'])
    box(625,410,385,100,['Reports not retrieved',f'(n = {f["notRetrieved"]:,} confirmed)',f'Retrieval status unrecorded: {f["retrievalUnrecorded"]:,}']);arrow(530,445,625,445)
    arrow(310,480,310,550);box(90,550,440,95,['Reports assessed for eligibility',f'(n = {f["assessed"]:,} completed with retrieval recorded)',f'{f["pendingRetrieved"]:,} retrieved reports await assessment'])
    reasons=sorted(f['secondaryReasons'].items(),key=lambda x:-x[1])
    lines=[f'Reports excluded (n = {f["secondaryExcluded"]:,})']+[f'{labels.get(k,k)} (n = {v:,})' for k,v in reasons]
    box(625,550,385,40+23*len(lines),lines);arrow(530,585,625,585)
    arrow(310,645,310,810);box(90,810,440,90,['Studies included in review',f'(n = {f["includedStudies"] if f["includedStudies"] is not None else "not established"})',f'Reports of included studies (n = {f["includedReports"]:,})'])
    for y,label in [(250,'Identification'),(380,'Primary survey'),(720,'Secondary survey'),(920,'Included')]:
        for i,word in enumerate(label.split()):text(12,y+16*i,word,12,True)
    text(90,944,f'{f["primaryPending"]:,} await title/abstract screening; {f["secondaryPending"]:,} reports await secondary review.',13)
    text(90,960,f'{f["resolvedRetrievalUnrecorded"]:,} prior completed decisions also require confirmation of full-text retrieval.',13)
    text(90,977,'Counts reflect the current screening decisions.',13)
    text(90,994,'PRISMA 2020: Page MJ et al. BMJ 2021;372:n71. CC BY 4.0.',13)
    return (''.join(out)+'</g></svg>').encode()
def pdf_flow(svg):
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor
    import xml.etree.ElementTree as ET
    buf=io.BytesIO();c=canvas.Canvas(buf,pagesize=(689,663));c.setTitle('Scoping review selection flow');c.scale(.65,.65)
    root=ET.fromstring(svg);group=root.find('{http://www.w3.org/2000/svg}g')
    for el in group:
        tag=el.tag.rsplit('}',1)[-1];a=el.attrib
        if tag=='rect':
            c.setFillColor(HexColor(a.get('fill','#ffffff')));c.setStrokeColor(HexColor(a.get('stroke','#1e293b')));c.setLineWidth(float(a.get('stroke-width',1)))
            x,y,w,h=[float(a[k]) for k in ('x','y','width','height')];c.roundRect(x,1020-y-h,w,h,float(a.get('rx',0)),fill=1,stroke=1)
        elif tag=='text':
            c.setFillColor(HexColor(a.get('fill','#0f172a')));c.setFont('Helvetica-Bold' if a.get('font-weight')=='bold' else 'Helvetica',float(a.get('font-size',16)))
            text=(el.text or '').replace('−','-').replace('–','-').replace('—','-');c.drawString(float(a['x']),1020-float(a['y']),text)
        elif tag=='path':
            nums=[float(x) for x in re.findall(r'-?\d+(?:\.\d+)?',a['d'])]
            if len(nums)!=4:continue
            x,y,x2,y2=nums;y=1020-y;y2=1020-y2
            c.setStrokeColor(HexColor(a.get('stroke','#334155')));c.setFillColor(HexColor('#334155'));c.setLineWidth(float(a.get('stroke-width',2)));c.line(x,y,x2,y2)
            if 'marker-end' in a:
                angle=math.atan2(y2-y,x2-x);p=c.beginPath();p.moveTo(x2,y2);p.lineTo(x2-10*math.cos(angle)+4*math.sin(angle),y2-10*math.sin(angle)-4*math.cos(angle));p.lineTo(x2-10*math.cos(angle)-4*math.sin(angle),y2-10*math.sin(angle)+4*math.cos(angle));p.close();c.drawPath(p,fill=1,stroke=0)
    c.showPage();c.save();return buf.getvalue()
class Handler(Accounts):
    def __init__(self, environ):
        self.environ = environ
        self.method = environ['REQUEST_METHOD']
        self.path = environ['PATH_INFO']
        self.query = environ.get('QUERY_STRING','')
        self.secure = ORIGIN.startswith('https://')
        self.project = self.user = self.audit_project = None
        self.audit_action = self.audit_target = ''
        self.headers_out = [
            ('Cache-Control','no-store'),
            ('X-Content-Type-Options','nosniff'),
            ('X-Frame-Options','DENY'),
            ('Referrer-Policy','no-referrer'),
            ('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
        ]
        if self.secure:
            self.headers_out.append(('Strict-Transport-Security', 'max-age=31536000'))

    def handle(self):
        try:
            self.authenticate(self.path)
            if self.method not in ('GET','POST'):
                raise RequestError(405,'Unsupported request method.')
            if self.method == 'POST':
                origin=self.environ.get('HTTP_ORIGIN')
                if origin != ORIGIN and (origin is not None or self.environ.get('HTTP_X_REVIEW_REQUEST') != '1'):
                    raise RequestError(403,'Invalid request origin.')
            if self.project:
                project_context=PROJECT.set(self.project)
                citation_context=included_exports.PROJECT_DB.set(store.project_db(self.project['id']))
                try:
                    if self.method == 'POST':
                        self.do_POST()
                    else:
                        self.do_GET()
                finally:
                    PROJECT.reset(project_context)
                    included_exports.PROJECT_DB.reset(citation_context)
            elif self.path.startswith('/api/'):
                if self.method == 'POST':
                    self.account_post()
                else:
                    self.account_get()
            elif self.method == 'GET':
                self.do_GET()
            else:
                raise RequestError(404,'Endpoint not found.')
        except RequestError as exc:
            self.json(exc.status, {'error':str(exc)})
        except sqlite3.IntegrityError as exc:
            if 'users.email' in str(exc):
                self.json(409, {'error':'This email address is already in use.'})
            else:
                self.json(409, {'error':'The request conflicts with saved data.'})
        except (ValueError, KeyError, TypeError, csv.Error) as exc:
            self.json(400, {'error':str(exc)[:300] or 'Invalid request.'})
        except Exception:
            import logging
            logging.exception('Dashboard request failed')
            self.json(500, {'error':'The operation failed. Please retry.'})
        if self.audit_action:
            try:
                with store.connect() as db:
                    store.audit(db,self.user,self.audit_project,self.method,self.audit_action,self.status,self.audit_target)
            except sqlite3.Error:
                import logging
                logging.exception('Audit write failed')

    def send(self,status,data,content_type='application/json',filename=None,disposition='attachment'):
        self.status, self.body = status, data
        self.response_headers = [
            ('Content-Type',content_type),
            ('Content-Length',str(len(data))),
        ]
        if filename:
            safe=re.sub(r'[^a-zA-Z0-9_.-]','_',filename) or 'download'
            self.response_headers.append(('Content-Disposition',f"{disposition}; filename=\"{safe}\"; filename*=UTF-8''{quote(filename,safe='')}"))
        return data

    def json(self,status,obj):
        return self.send(status,json.dumps(obj,ensure_ascii=False).encode())

    def download(self,data,content_type,filename):
        if self.query=='prepare=1':
            token=uuid.uuid4().hex
            with DOWNLOAD_LOCK:
                expired=[k for k,v in DOWNLOADS.items() if time.monotonic()-v[0]>300]
                for k in expired:del DOWNLOADS[k]
                while len(DOWNLOADS)>=4:DOWNLOADS.pop(next(iter(DOWNLOADS)))
                if sum(len(item[1]) for item in DOWNLOADS.values())+len(data)>128*1024*1024:
                    DOWNLOADS.clear()
                DOWNLOADS[token]=(time.monotonic(),data,content_type,filename,self.user['id'],self.project['id'],store.token_hash(self.token))
            return self.json(200,{'downloadUrl':project_url('/api/download/'+token)})
        return self.send(200,data,content_type,filename)
    def do_GET(self):
        path=self.path
        try:
            if path=='/api/overview':
                return self.json(200, overview())
            if path=='/api/history':
                return self.json(200, review_history())
            if path=='/api/state':
                snapshot=state(include_history=parse_qs(self.query).get('include_history') != ['0'])
                for article in snapshot['articles']:
                    for fulltext in article['fulltexts']:
                        for key in ('path','readerPath','stored'):
                            fulltext.pop(key,None)
                return self.json(200,snapshot)
            if path=='/api/included/status':
                result=included_exports.status(state())
                with CITATION_REFRESH_LOCK:result['refresh']=dict(CITATION_REFRESH.get(self.project['id'],{}))
                return self.json(200,result)
            if path.startswith('/api/included/export/'):
                kind=path.rsplit('/',1)[-1]
                if kind not in ('csv','dois','ris','bib','docx','zip'):return self.json(404,{'error':'Unknown export format'})
                with EXPORT_LOCK:
                    try:data,ctype,name=included_exports.build_export(state(),kind,read_fulltext)
                    except ValueError as e:return self.json(422,{'error':str(e)})
                return self.download(data,ctype,name)

            if path.startswith('/api/fulltext/'):
                parts=path.strip('/').split('/')
                if len(parts) not in (3,4) or (len(parts)==4 and parts[3]!='read'):return self.json(404,{'error':'File not found'})
                with connect() as db:row=db.execute('SELECT metadata FROM fulltexts WHERE id=?',(parts[2],)).fetchone()
                if not row:return self.json(404,{'error':'File not found'})
                f=json.loads(row['metadata']);reader=len(parts)==4
                if reader and not local_fulltext(f.get('readerPath')):
                    return self.json(404,{'error':'No text reader for this file'})
                data=read_fulltext(f,reader)
                if data is None:return self.json(404,{'error':'Local full text is missing'})
                ctype='text/html; charset=utf-8' if reader else {'pdf':'application/pdf','xml':'application/xml','epub':'application/epub+zip'}.get(f['format'],'application/octet-stream')
                inline=self.query!='download=1' and (reader or f['format']=='pdf')
                self.headers_out=[(k,v) for k,v in self.headers_out if k!='Content-Security-Policy']
                policy="default-src 'none'; style-src 'unsafe-inline'"
                if reader:policy+="; sandbox"
                self.headers_out.append(('Content-Security-Policy',policy))
                self.audit_target='download' if not inline else 'view'
                return self.send(200,data,ctype,f['name'],'inline' if inline else 'attachment')
            if path in ('/api/missing-dois.txt','/api/missing-fulltexts.csv'):
                missing=[a for a in state()['articles'] if a['data']['Eligibility decision']=='Include' and not a['fulltextAvailable']]
                if path.endswith('.txt'):
                    values=sorted({a['data']['DOI'].strip() for a in missing if a['data'].get('DOI')})
                    return self.download(('\n'.join(values)+('\n' if values else '')).encode(),'text/plain; charset=utf-8','included_missing_fulltext_dois.txt')
                buf=io.StringIO();writer=csv.writer(buf);writer.writerow(['Joint ID','Title','Year','DOI','DOI availability','Full-text status'])
                for a in missing:
                    values=[a['id'],a['data']['Title'],a['data'].get('Year'),a['data'].get('DOI') or '', 'Available' if a['data'].get('DOI') else 'Not recorded','No matched local full text']
                    writer.writerow(["'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for v in values])
                return self.download(buf.getvalue().encode('utf-8-sig'),'text/csv','included_missing_fulltexts.csv')
            if path.startswith('/api/sources/'):
                article_id = path.rsplit('/', 1)[-1]
                with connect() as db:
                    rows = db.execute(
                        'SELECT r.*, e.filename FROM source_records r JOIN source_exports e '
                        'ON e.id=r.export_id WHERE r.article_id=? ORDER BY r.id', (article_id,))
                    sources = []
                    for row in rows:
                        item = dict(row)
                        item['fields'] = json.loads(item.pop('raw_json'))
                        sources.append(item)
                return self.json(200, sources) if sources else self.json(404, {'error':'No source records'})
            if path in ('/api/duplicate-candidates.csv', '/api/deduplication.csv'):
                candidates = path == '/api/duplicate-candidates.csv'
                table = 'duplicate_candidates' if candidates else 'dedup_matches'
                field = 'reason' if candidates else 'method'
                with connect() as db:
                    rows = db.execute(
                        f'SELECT a.article_id, a.source, a.row_number, a.title, a.doi, '
                        f'b.article_id, b.source, b.row_number, b.title, b.doi, m.{field} '
                        f'FROM {table} m JOIN source_records a ON a.id=m.left_id '
                        f'JOIN source_records b ON b.id=m.right_id ORDER BY m.left_id, m.right_id')
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    writer.writerow(['Article', 'Source', 'Export record', 'Title', 'DOI',
                                     'Other article', 'Other source', 'Other export record',
                                     'Other title', 'Other DOI', field.title()])
                    for row in rows:
                        writer.writerow(["'" + v if isinstance(v, str) and v.startswith(('=', '+', '-', '@'))
                                         else v for v in row])
                return self.download(buf.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8', path[5:])
            if path.startswith('/api/download/'):
                with DOWNLOAD_LOCK:item=DOWNLOADS.get(path.rsplit('/',1)[-1])
                if not item or time.monotonic()-item[0]>300 or item[4:]!=(self.user['id'],self.project['id'],store.token_hash(self.token)):return self.json(404,{'error':'Download expired. Please prepare it again.'})
                return self.send(200,item[1],item[2],item[3])
            if path=='/api/prisma.svg': return self.download(svg_flow(state()),'image/svg+xml','scoping-review-selection-flow.svg')
            if path=='/api/prisma.pdf':return self.download(pdf_flow(svg_flow(state())),'application/pdf','scoping-review-selection-flow.pdf')
            if path=='/api/export':
                with EXPORT_LOCK:
                    from review_workbook import workbook
                    return self.download(workbook(state()),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','companion_scoping_review.xlsx')
            if path=='/api/history.csv':
                buf=io.StringIO();writer=csv.writer(buf);writer.writerow(['Article ID','Timestamp','Reviewer','Previous decision','Updated decision','Reason','Rationale','Notes'])
                for r in state()['history']:
                    before=json.loads(r['previous']);after=json.loads(r['current']);d=after['data']
                    values=[r['article_id'],r['timestamp'],r.get('actor_email'),before['data']['Eligibility decision'],d['Eligibility decision'],d.get('Primary reason code'),d.get('Decision rationale'),after.get('notes')]
                    writer.writerow(["'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for v in values])
                return self.download(buf.getvalue().encode('utf-8-sig'),'text/csv','review-history.csv')
            if path in ('/','/index.html','/app.js','/workspace.js','/style.css'):
                name='index.html' if path=='/' else path[1:]
                content_type={'html':'text/html; charset=utf-8','js':'text/javascript; charset=utf-8','css':'text/css; charset=utf-8'}[name.split('.')[-1]]
                data=(ROOT/'dist'/name).read_bytes()
                if name != 'index.html':
                    etag='"'+hashlib.sha256(data).hexdigest()+'"'
                    self.headers_out=[(key,value) for key,value in self.headers_out if key!='Cache-Control']
                    self.headers_out.extend([('Cache-Control','public, no-cache'),('ETag','W/'+etag)])
                    tags=self.environ.get('HTTP_IF_NONE_MATCH','').split(',')
                    if any(tag.strip().removeprefix('W/') in ('*',etag) for tag in tags):
                        self.send(304,b'',content_type)
                        self.response_headers=[]
                        return
                return self.send(200,data,content_type)
            return self.json(404,{'error':'Not found'})
        except Exception as e:
            print(type(e).__name__,str(e)[:500]);self.json(500,{'error':'The operation failed. Please retry.'})
    def do_POST(self):
        path=self.path
        if path=='/api/articles/import':
            if not self.user['admin']:
                raise RequestError(403,'Administrator access is required.')
            raw=self.read_body(store.MAX_CSV,'text/csv','application/octet-stream')
            filename=self.filename('articles.csv')
            self.audit_target=filename
            count=store.import_csv(store.project_db(self.project['id']),raw,filename,self.project['criteria'])
            return self.json(201,{'count':count})
        if path=='/api/activity':
            data=self.json_body(4096)
            action=data.get('action')
            target=data.get('target')
            tabs=('overview','articles','primary','secondary','publication','prisma','history','included-exports')
            if action=='open-tab' and target in tabs:
                self.audit_action=action
            elif action in ('open-article','skip-article') and isinstance(target,str):
                with connect() as db:
                    if not db.execute('SELECT 1 FROM articles WHERE id=?',(target,)).fetchone():
                        raise RequestError(404,'Article not found.')
                self.audit_action=action
            else:
                raise RequestError(400,'Unknown review activity.')
            self.audit_target=target
            return self.json(200,{'recorded':True})
        upload=re.fullmatch(r'/api/articles/([A-Za-z0-9-]+)/fulltexts',path)
        if upload:
            raw=self.read_body(store.MAX_PDF,'application/pdf')
            name=self.filename('article.pdf')
            if not name.lower().endswith('.pdf') or not raw.startswith(b'%PDF-') or b'%%EOF' not in raw[-2048:]:
                raise RequestError(422,'Choose a valid PDF file.')
            file_id=uuid.uuid4().hex
            meta=dict(id=file_id,name=name,format='pdf',role='fulltext',version='Uploaded PDF',matchBasis='reviewer upload',stored=True)
            with connect() as db:
                if not db.execute('SELECT 1 FROM articles WHERE id=?',(upload[1],)).fetchone():
                    raise RequestError(404,'Article not found.')
                db.execute('INSERT INTO fulltexts(id,article_id,metadata) VALUES (?,?,?)',
                           (file_id,upload[1],json.dumps(meta)))
                db.execute('INSERT INTO uploaded_pdfs(id,content) VALUES (?,?)',(file_id,raw))
            self.audit_target=file_id
            return self.json(201,{'id':file_id,'name':name,'url':project_url('/api/fulltext/'+file_id)})
        if path not in ('/api/article','/api/prisma','/api/included/refresh','/api/included/extend-word'):
            raise RequestError(404,'Endpoint not found.')
        p=self.json_body(12000000 if path=='/api/included/extend-word' else 100000)
        try:
            if self.path=='/api/included/refresh':
                # New records need verified author metadata before native Word export.
                snap=state();ms=included_exports.records_for(snap)
                needs={m['id'] for m in ms if m['issues']}
                targets=[a for a in included_exports.included(snap) if a['id'] in needs]
                with CITATION_REFRESH_LOCK:
                    refresh=CITATION_REFRESH.setdefault(self.project['id'],{})
                    if refresh.get('running'):return self.json(200,{'running':True})
                    refresh.update(running=bool(targets),results=[],total=len(targets))
                def verify():
                    try:results=included_exports.refresh_metadata(targets)
                    except Exception as e:results=[{'ok':False,'error':str(e)}]
                    with CITATION_REFRESH_LOCK:refresh.update(running=False,results=results)
                if targets:threading.Thread(target=copy_context().run,args=(verify,),daemon=True).start()
                return self.json(200,{'running':bool(targets),'total':len(targets)})
            if self.path=='/api/included/extend-word':
                import base64,zipfile
                raw=base64.b64decode(p.get('document',''),validate=True)
                if len(raw)>8000000:return self.json(413,{'error':'Source library must be smaller than 8 MB.'})
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    if sum(x.file_size for x in z.infolist())>60000000:return self.json(413,{'error':'Unpacked source library is too large.'})
                    if any(x.filename.endswith('vbaProject.bin') for x in z.infolist()):return self.json(422,{'error':'Use a DOCX file without macros.'})
                try:
                    with EXPORT_LOCK:data=included_exports.docx_bytes(included_exports.records_for(state()),io.BytesIO(raw))
                except (ValueError,AssertionError) as e:return self.json(422,{'error':str(e)})
                return self.send(200,data,'application/vnd.openxmlformats-officedocument.wordprocessingml.document','extended_word_citation_sources.docx')

            if self.path=='/api/prisma':
                s=state();c=__import__('collections').Counter(a['data']['Eligibility decision'] for a in s['articles'])
                if p.get('clear'):
                    with connect() as db:db.execute("DELETE FROM settings WHERE key='prisma'")
                    return self.json(200,{'saved':True})
                if any(type(p.get(k)) is not int or p[k]<0 for k in ('screenExcluded','notRetrieved')):return self.json(400,{'error':'Enter nonnegative whole numbers for both screening counts.'})
                if p['screenExcluded']+p['notRetrieved']>c['Exclude']:return self.json(400,{'error':'Screening exclusions plus nonretrieved reports cannot exceed confirmed exclusions.'})
                if p.get('studies') is not None and (type(p['studies']) is not int or not 0<=p['studies']<=c['Include']):return self.json(400,{'error':'Included studies must be between zero and the included report count.'})
                p['fingerprint']=s['decisionFingerprint']
                with connect() as db:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('prisma',?)",(json.dumps(p),))
                return self.json(200,{'saved':True})
            updates=p.get('data',{})
            self.audit_target=str(p.get('id',''))
            criteria=self.project['criteria']
            if not isinstance(updates,dict) or set(updates)-(ALLOWED_FIELDS | set(criteria)):return self.json(400,{'error':'Unsupported field'})
            if any(not isinstance(v,(str,type(None))) for v in updates.values()):return self.json(400,{'error':'Invalid field value'})
            if 'Eligibility decision' in updates and updates['Eligibility decision'] not in ('Include','Exclude','Awaiting evidence'):return self.json(400,{'error':'Invalid decision'})
            if any(k in updates and updates[k] not in ('Yes','No','Unclear') for k in criteria):return self.json(400,{'error':'Invalid criterion'})
            for k in ['Evidence URL','Published version URL']:
                if updates.get(k) and urlparse(updates[k]).scheme not in ('http','https'):return self.json(400,{'error':'Links must use http or https'})
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT payload,revision FROM articles WHERE id=?',(p.get('id'),)).fetchone()
                if not row:return self.json(404,{'error':'Article not found'})
                if p.get('revision')!=row['revision']:return self.json(409,{'error':'This article changed in another window. Reload and try again.'})
                before=json.loads(row['payload']); after=json.loads(row['payload']); after['data'].update(updates)
                decision=after['data']['Eligibility decision']
                after['data']['Provisional exclusion / recheck']='Yes' if decision=='Awaiting evidence' else 'No'
                timestamp=datetime.now(ZoneInfo('Asia/Tehran')).isoformat(timespec='seconds')
                after['data']['Screened date']=timestamp[:10] if decision!='Awaiting evidence' or p.get('screeningStage')=='Secondary review' else ''
                for k in ('notes','publicationStatus','exclusionStage','screeningStage','secondaryReviewStatus','retrievalStatus','studyId'):
                    if k in p:
                        if not isinstance(p[k],str):return self.json(400,{'error':'Invalid reviewer field'})
                        after[k]=p[k]
                if after.get('publicationStatus') not in ('Not tracked','Find full text','Full text available','Extract data','Extraction complete','Ready for manuscript'):return self.json(400,{'error':'Invalid publication status'})
                if after.get('exclusionStage') not in ('Not recorded','Title / abstract','Full text'):return self.json(400,{'error':'Invalid exclusion stage'})
                if after.get('screeningStage') not in ('Primary screening','Secondary review'):return self.json(400,{'error':'Select a valid screening stage.'})
                if after.get('secondaryReviewStatus') not in ('Pending review','Reviewed'):return self.json(400,{'error':'Select a valid secondary review status.'})
                if after.get('retrievalStatus') not in ('Not applicable','Retrieved','Not retrieved','Not recorded'):return self.json(400,{'error':'Select a valid retrieval status.'})
                if after['screeningStage']=='Primary screening':
                    if decision=='Include':return self.json(400,{'error':'Complete secondary review to include a report.'})
                    after['retrievalStatus']='Not applicable';after['secondaryReviewStatus']='Reviewed'
                    after['exclusionStage']='Title / abstract' if decision=='Exclude' else 'Not recorded'
                elif after['secondaryReviewStatus']=='Reviewed' and after['retrievalStatus']=='Retrieved' and decision=='Exclude':after['exclusionStage']='Full text'
                if after['screeningStage']=='Secondary review' and after['retrievalStatus']=='Not applicable':after['retrievalStatus']='Not recorded'
                if after['secondaryReviewStatus']=='Pending review' and after['retrievalStatus']=='Not retrieved':return self.json(400,{'error':'Save Exclude to confirm nonretrieval, or leave retrieval unrecorded while still seeking the report.'})
                if decision=='Include' and after['retrievalStatus']=='Not retrieved':return self.json(400,{'error':'An included report cannot be marked not retrieved.'})
                if before['data']['Eligibility decision']=='Exclude' and before.get('secondaryReviewStatus')=='Pending review' and after['secondaryReviewStatus']=='Reviewed' and decision=='Exclude':
                    same_reason=after['data'].get('Primary reason code')==before['data'].get('Primary reason code')
                    same_rationale=(after['data'].get('Decision rationale') or '').strip()==(before['data'].get('Decision rationale') or '').strip()
                    if same_reason and same_rationale:return self.json(400,{'error':'Update the exclusion reason or rationale before completing this secondary review.'})
                db.execute('UPDATE articles SET payload=?,revision=revision+1 WHERE id=?',(json.dumps(after,ensure_ascii=False),p['id']))
                db.execute('INSERT INTO history(article_id,timestamp,previous,current,actor_id,actor_email) VALUES (?,?,?,?,?,?)',(p['id'],timestamp,json.dumps(before,ensure_ascii=False),json.dumps(after,ensure_ascii=False),self.user['id'],self.user['email']))
                after['revision']=row['revision']+1
            return self.json(200,{'article':after})
        except (ValueError,KeyError,TypeError):return self.json(400,{'error':'Invalid request'})
        except Exception as e: print(e);return self.json(500,{'error':'Save failed. Your previous decision is unchanged.'})
ORIGIN=os.environ.get('REVIEW_ORIGIN',f'http://127.0.0.1:{PORT}').rstrip('/')

def application(environ,start_response):
    request=Handler(environ)
    request.handle()
    start_response(f'{request.status} {HTTPStatus(request.status).phrase}',
                   request.headers_out + request.response_headers)
    return [request.body]

def main():
    import argparse
    import getpass
    parser=argparse.ArgumentParser(description='Review dashboard')
    cmds=parser.add_subparsers(dest='command')
    bootstrap=cmds.add_parser('create-admin',help='Create an administrator from the server console.')
    bootstrap.add_argument('--name',required=True)
    bootstrap.add_argument('--email',required=True)
    bootstrap.add_argument('--affiliation',default='')
    args=parser.parse_args()
    os.umask(0o077)
    store.initialize()
    if args.command=='create-admin':
        password=getpass.getpass('Password: ')
        if password!=getpass.getpass('Confirm password: '):
            parser.error('Passwords did not match.')
        try:
            with store.connect() as db:
                user_id=store.create_user(db,{**vars(args),'password':password},admin=True,pending=False)
                store.audit(db,None,None,'CLI','create-admin',201,user_id)
        except (ValueError,sqlite3.IntegrityError) as exc:
            parser.error(str(exc))
        return
    if not ORIGIN.startswith(('https://','http://127.0.0.1:','http://localhost:')):
        parser.error('Use an HTTPS REVIEW_ORIGIN for deployment.')
    if ORIGIN.startswith('https://'):
        from waitress import serve
        serve(application,host='127.0.0.1',port=PORT,threads=4,max_request_body_size=store.MAX_PDF,
              trusted_proxy='127.0.0.1',trusted_proxy_headers={'x-forwarded-for'},
              clear_untrusted_proxy_headers=True,channel_timeout=60)
    else:
        from wsgiref.simple_server import make_server
        with make_server('127.0.0.1',PORT,application) as server:
            print(f'Review dashboard: {ORIGIN}',flush=True)
            server.serve_forever()

if __name__=='__main__':
    main()
