"""Portable IMA integration. No source-account IDs, credentials, or UI automation.

Official API helper and COS uploader are installed separately.
Client endpoints were observed in IMA 5.24.4; see README.md.
"""
from __future__ import annotations
import argparse
import collections
import datetime as dt
from decimal import Decimal
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'vendor' / 'ima-skill'


class Stop(RuntimeError):
    pass


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def stamp():
    return dt.datetime.now().astimezone().isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def natural(value):
    return [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', value)]


def load_capture(path):
    """Only exact ima.qq.com POSTs; never return credentials in CLI output."""
    items = []
    principals = set()
    with zipfile.ZipFile(path) as archive:
        for name in sorted(archive.namelist(), key=natural):
            if not name.endswith('_c.txt'):
                continue
            info = archive.getinfo(name)
            if info.file_size > 8_000_000:
                continue
            raw = archive.read(name)
            head, _, body = raw.partition(b'\r\n\r\n')
            lines = head.decode('latin1').split('\r\n')
            first = lines[0].split()
            if len(first) < 3 or first[0] != 'POST':
                continue
            parsed = urlsplit(first[1])
            if parsed.scheme != 'https' or parsed.hostname != 'ima.qq.com':
                continue
            headers = {}
            for line in lines[1:]:
                key, sep, val = line.partition(':')
                if sep:
                    headers[key.lower()] = val.strip()
            if not headers.get('x-ima-cookie'):
                continue
            cookies = dict(x.strip().split('=', 1) for x in headers['x-ima-cookie'].split(';') if '=' in x)
            if cookies.get('IMA-UID'):
                principals.add(cookies['IMA-UID'])
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeError):
                payload = None
            items.append({'path': parsed.path, 'headers': headers, 'payload': payload,
                          'principal': cookies.get('IMA-UID', '')})
    if not items:
        raise Stop('SAZ中没有目标IMA客户端认证请求；请重新保存所选IMA会话。')
    if len(principals) > 1:
        raise Stop('SAZ包含多个IMA账号；请只捕获目标账号的最小样本。')
    return items


def consume_sse(lines, allowed, on_message=None, on_event=None):
    """Group visible deltas by message ID; omit thinking; require business success."""
    event, data = '', []
    messages = collections.OrderedDict()
    references = {}
    events = []
    complete = None
    for line in lines:
        if line.startswith('event:'):
            event = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].strip())
        elif not line and event:
            try:
                value = json.loads('\n'.join(data))
            except ValueError as exc:
                raise Stop('SSE事件不是合法JSON；保留检查点，不自动重发。') from exc
            if not isinstance(value, dict):
                raise Stop('SSE事件结构已变化。')
            typ = value.get('Type')
            if event != 'THINKING' and not (event == 'STRUCTURED_BLOCK' and typ == 'blockThinking'):
                entry = {'event': event, 'data': value}
                events.append(entry)
                if on_event:
                    on_event(entry)
            if event == 'STRUCTURED_BLOCK' and typ == 'blockMessage':
                mid = value.get('Id')
                if not mid:
                    raise Stop('回答缺少消息块ID，不能安全分离进度与最终回答。')
                text = value.get('Data', {}).get('text_message', {}).get('Text', '')
                messages[mid] = messages.get(mid, '') + text
                if on_message:
                    on_message(messages)
            if event == 'STRUCTURED_BLOCK' and typ == 'referenceIndexes':
                references.update(value.get('Data', {}).get('reference_indexes', {}).get('indexes', {}))
            if event == 'COMPLETED':
                complete = value
                break
            event, data = '', []
    if not complete or complete.get('Code') != 0:
        raise Stop(f'缺少成功结束标记；业务码={None if not complete else complete.get("Code")}。')
    answer = next(reversed(messages.values()), '').strip()
    if not answer:
        raise Stop('成功标记之后没有可交付的最终回答。')
    outside = [v.get('title') for v in references.values()
               if v.get('media_id') and v['media_id'] not in allowed]
    if outside:
        raise Stop('出现产品文件白名单之外的引用；停止导出。')
    missing_ids = sum(not v.get('media_id') for v in references.values())
    return {'answer': answer, 'completed': complete, 'references': references,
            'reference_check': 'passed' if references and not missing_ids else 'insufficient_evidence',
            'events': events}


class Runtime:
    def __init__(self, config_path, run_path=None):
        self.config_path = Path(config_path).resolve()
        if ROOT == self.config_path or ROOT in self.config_path.parents:
            raise Stop('把实际配置与运行记录放到技能包外，再使用。')
        self.cfg = read(self.config_path)
        self.run = Path(run_path).resolve() if run_path else self.config_path.parent / 'runs' / 'test'
        if ROOT == self.run or ROOT in self.run.parents:
            raise Stop('运行目录不能位于技能包内。')
        self.run.mkdir(parents=True, exist_ok=True)
        self.state_path = self.run / 'state.json'
        self.state = read(self.state_path) if self.state_path.exists() else {'created_at': stamp()}
        self.binding_path = self.config_path.parent / 'binding.json'
        self.binding = read(self.binding_path) if self.binding_path.exists() else {}

    def path(self, val):
        p = Path(os.path.expandvars(os.path.expanduser(val)))
        return (self.config_path.parent / p).resolve() if not p.is_absolute() else p.resolve()

    def save(self):
        write(self.state_path, self.state)

    def mark(self, name, value):
        self.state[name] = value
        self.save()

    def capture(self):
        return load_capture(self.path(self.cfg['capture_path']))

    def headers(self):
        last = self.capture()[-1]
        fingerprint = hashlib.sha256(last['principal'].encode()).hexdigest()
        old = self.binding.get('principal_fingerprint')
        if old and old != fingerprint:
            raise Stop('客户端账号已改变；为新账号使用新的配置目录和运行目录。')
        allow = {'x-ima-cookie', 'x-ima-bkn', 'from_browser_ima', 'extension_version', 'user-agent', 'origin'}
        result = {k: v for k,v in last['headers'].items() if k in allow}
        result.update({'Content-Type':'application/json', 'Accept':'application/json'})
        return result

    def official(self, method, body):
        proc = subprocess.run([self.cfg.get('node','node'), str(VENDOR/'ima_api.cjs'),
                               'openapi/wiki/v1/'+method, json.dumps(body,ensure_ascii=False)],
                              capture_output=True, encoding='utf-8', timeout=120)
        if proc.returncode:
            raise Stop(f'官方辅助程序失败（含版本更新检查）；请检查目标电脑配置。退出码={proc.returncode}')
        try:
            result = json.loads(proc.stdout)
        except ValueError as exc:
            raise Stop('官方API未返回JSON。') from exc
        if result.get('code') != 0:
            raise Stop(f'官方API {method}: code={result.get("code")}, msg={result.get("msg")}')
        return result.get('data',{})

    def client(self, method, body):
        import requests
        r = requests.post('https://ima.qq.com/cgi-bin/'+method, headers=self.headers(),
                          json=body, timeout=(20,60), allow_redirects=False)
        if r.status_code != 200:
            raise Stop(f'客户端接口HTTP {r.status_code}；不自动重试写入。')
        try:
            result = r.json()
        except ValueError as exc:
            raise Stop('客户端接口返回空白或非JSON；检查样本/登录状态/协议版本。') from exc
        if result.get('code') != 0:
            raise Stop(f'客户端 {method}: code={result.get("code")}, msg={result.get("msg")}')
        return result

    def paginate(self, method, body, key):
        cursor, seen = '', set()
        while True:
            r = self.official(method, {**body,'cursor':cursor})
            yield from r.get(key,[])
            nxt = r.get('next_cursor','')
            if r.get('is_end') or not nxt:
                return
            if nxt in seen:
                raise Stop('分页游标重复，停止。')
            seen.add(nxt)
            cursor = nxt

    def discover(self):
        name = self.cfg['knowledge_base_name']
        pub = [x for x in self.paginate('search_knowledge_base',{'query':name,'limit':20},'info_list')
               if x.get('kb_name') == name]
        if len(pub) != 1:
            raise Stop('官方侧目标知识库名称不是唯一匹配；检查账号和名称。')
        all_client = {}
        for category in [1001,1002,1004,1005]:
            cursor, seen = '', set()
            while True:
                result = self.client('knowledge_tab_reader/get_knowledge_base_list',
                                     {'params':[{'type':category,'cursor':cursor,'limit':20}]})
                batches = result.get('results',[])
                if len(batches) != 1:
                    raise Stop('客户端知识库列表结构改变；检查最新样本，勿猜ID。')
                batch = batches[0]
                for item in batch.get('knowledge_base_list',[]):
                    if item.get('basic_info',{}).get('name') == name:
                        all_client[item['id']] = item
                nxt = batch.get('next_cursor','')
                if batch.get('is_end') or not nxt:
                    break
                if nxt in seen:
                    raise Stop('客户端知识库分页重复。')
                seen.add(nxt)
                cursor = nxt
        if len(all_client) != 1:
            raise Stop('客户端目标知识库不是唯一匹配；不能沿用另一账号ID。')
        principal = self.capture()[-1]['principal']
        if not principal:
            raise Stop('样本缺少账号标识，不能建立账号绑定。')
        binding = {'knowledge_base_name':name,'public_id':pub[0]['kb_id'],
                   'internal_id':next(iter(all_client)), 'principal_fingerprint':hashlib.sha256(principal.encode()).hexdigest(),
                   'discovered_at':stamp()}
        write(self.binding_path,binding)
        self.binding = binding
        print('已分别定位官方与客户端知识库；建夹后仍须跨接口回读确认账号资源一致。')

    def bound(self):
        if not self.binding.get('public_id') or not self.binding.get('internal_id'):
            raise Stop('先执行discover建立目标账号绑定。')
        expected = {k:self.binding[k] for k in ['public_id','internal_id','principal_fingerprint']}
        if self.state.get('binding') and self.state['binding'] != expected:
            raise Stop('运行目录属于另一账号或知识库。')
        self.state['binding'] = expected
        self.save()
        return self.binding['public_id'], self.binding['internal_id']

    def folder(self, title):
        public, internal = self.bound()
        recorded = self.state.get('folder')
        if recorded and recorded['title'] != title:
            raise Stop('该运行目录已绑定另一个文件夹名称。')
        if recorded:
            fid = recorded['id']
        else:
            matches = [x for x in self.paginate('search_knowledge',{'knowledge_base_id':public,'query':title},'info_list')
                       if x.get('title') == title]
            if matches:
                raise Stop('云端已有同名条目但本地无对应检查点；请先人工对账或换测试夹名称。')
            result = self.client('knowledge_tab_writer/create_folder',
                                 {'knowledge_base_id':internal,'folder_id':internal,'title':title})
            fid = (result.get('knowledge') or {}).get('media_id')
            if not fid:
                raise Stop('建夹返回缺少media_id；请求可能已生效，勿直接重发。')
            self.mark('folder',{'id':fid,'title':title,'verified':False})
        readback = self.official('get_knowledge_list',{'knowledge_base_id':public,'folder_id':fid,'cursor':'','limit':50})
        if fid not in {x.get('folder_id') for x in readback.get('current_path',[])}:
            raise Stop('官方侧未回显新文件夹；两套凭证可能不属于同一账号/目标知识库。')
        self.mark('folder',{'id':fid,'title':title,'verified':True})
        return fid

    def upload(self, path):
        started = time.monotonic()
        started_at = stamp()
        path = Path(path).resolve()
        public,_ = self.bound()
        folder = self.state.get('folder',{})
        if not folder.get('verified'):
            raise Stop('先创建并回读确认目标文件夹。')
        fingerprint = digest(path)
        previous = self.state.get('uploads',{}).get(path.name)
        if previous:
            if previous['sha256'] != fingerprint:
                raise Stop('本地文件内容已变；不能按旧上传检查点跳过。')
            return previous['media_id']
        pre = subprocess.run([self.cfg.get('node','node'),str(VENDOR/'knowledge-base/scripts/preflight-check.cjs'),
                              '--file',str(path)],capture_output=True,encoding='utf-8',timeout=60)
        if pre.returncode:
            raise Stop('原始文件预检失败；不继续上传。')
        meta = json.loads(pre.stdout)
        if not meta.get('pass'):
            raise Stop('预检拒绝：'+str(meta.get('reason')))
        duplicate = self.official('check_repeated_names',{'knowledge_base_id':public,'folder_id':folder['id'],
                                   'params':[{'name':path.name,'media_type':meta['media_type']}]})
        def repeated(x):
            if isinstance(x,dict):
                return x.get('is_repeated') is True or any(repeated(v) for v in x.values())
            return isinstance(x,list) and any(repeated(v) for v in x)
        if repeated(duplicate):
            raise Stop('云端同名文件缺少可证明一致的本地检查点；不覆盖、不自动再传。')
        media = self.official('create_media',{'file_name':path.name,'file_size':path.stat().st_size,
                              'file_ext':meta['file_ext'],'content_type':meta['content_type'],'knowledge_base_id':public})
        c = media['cos_credential']
        args = [self.cfg.get('node','node'),str(VENDOR/'knowledge-base/scripts/cos-upload.cjs'),'--file',str(path)]
        for k,v in [('secret-id',c['secret_id']),('secret-key',c['secret_key']),('token',c['token']),
                    ('bucket',c['bucket_name']),('region',c['region']),('cos-key',c['cos_key']),
                    ('content-type',meta['content_type']),('start-time',c['start_time']),('expired-time',c['expired_time']),('timeout',300000)]:
            args.extend(['--'+k,str(v)])
        proc = subprocess.run(args,capture_output=True,encoding='utf-8',timeout=360)
        if proc.returncode:
            raise Stop('COS上传失败；未调用add_knowledge。')
        result = self.official('add_knowledge',{'knowledge_base_id':public,'folder_id':folder['id'],
                    'media_type':meta['media_type'],'media_id':media['media_id'],'title':path.name,
                    'file_info':{'cos_key':c['cos_key'],'file_size':path.stat().st_size,'file_name':path.name}})
        self.state.setdefault('uploads',{})[path.name] = {'media_id':result['media_id'],'sha256':fingerprint,
                  'started_at':started_at,'finished_at':stamp(),'elapsed_seconds':round(time.monotonic()-started,2)}
        self.save()
        print('已上传：'+path.name,flush=True)
        return result['media_id']

    def listing(self):
        _,internal = self.bound()
        if not self.state.get('folder',{}).get('verified'):
            raise Stop('目标文件夹未验证。')
        cursor,seen,items = '',set(),[]
        while True:
            r = self.client('knowledge_tab_reader/get_knowledge_list',{'knowledge_base_id':internal,
                            'folder_id':self.state['folder']['id'],'cursor':cursor,'limit':50})
            items.extend(r.get('knowledge_list',[]))
            nxt = r.get('next_cursor','')
            if r.get('is_end') or not nxt:
                return items
            if nxt in seen:
                raise Stop('产品目录分页重复。')
            seen.add(nxt)
            cursor = nxt

    def wait_parsed(self, ids, label):
        start = time.monotonic()
        while time.monotonic()-start < self.cfg.get('parse_timeout_seconds',1200):
            items = {x['media_id']:x for x in self.listing()}
            ready = all(i in items and items[i].get('media_state') == 2 and items[i].get('parse_progress') == 100 for i in ids)
            write(self.run/(label+'-parse.json'),{'at':stamp(),'ready':ready,
                  'files':[{'media_id':i,'media_state':items.get(i,{}).get('media_state'),
                            'parse_progress':items.get(i,{}).get('parse_progress')} for i in ids]})
            if ready:
                self.mark(label+'_parse_seconds',round(time.monotonic()-start,2))
                return
            print(label+' 等待解析完成',flush=True)
            time.sleep(self.cfg.get('poll_seconds',15))
        raise Stop('资料解析超时；保留上传检查点，未发送后续问题。')

    def session(self):
        _,internal = self.bound()
        old = self.state.get('session')
        if old:
            return old
        fid = self.state['folder']['id']
        r = self.client('session_logic/init_session',{'envInfo':{'robotType':5,'interactType':0},
                        'relatedUrl':internal,'sceneType':2,'msgsLimit':10,'forbidAutoAddToHistoryList':False,
                        'knowledgeBaseInfoWithFolder':{'knowledgeBaseId':internal,'folderIds':[fid]}})
        info = r.get('session_info',{})
        scope = info.get('knowledge_base_info_with_folder',{})
        if scope.get('folder_ids') != [fid] or scope.get('knowledge_base_id') != internal or info.get('msgs'):
            raise Stop('新会话返回的范围或初始历史不符合要求。')
        self.mark('session',r['session_id'])
        write(self.run/'session-scope.json',{'session_id':r['session_id'],'scope':scope,'initial_messages':0})
        return r['session_id']

    def check_model(self):
        result = self.client('model_manage/get_models',{})
        found = []
        def visit(value):
            if isinstance(value,dict):
                if value.get('model_id')==self.cfg['model_id'] and value.get('model_type')==self.cfg['model_type']:
                    found.append({k:value.get(k) for k in ['model_id','model_type','model_name']})
                for child in value.values():
                    visit(child)
            elif isinstance(value,list):
                for child in value:
                    visit(child)
        visit(result.get('models',[]))
        if not found:
            raise Stop('目标账号模型列表没有配置的模型ID/类型；先models核对，不自动换模型。')
        write(self.run/'selected-model.json',{'checked_at':stamp(),'matches':found})

    def ask(self, label, prompt, history=None):
        import requests
        result_path = self.run/(label+'-result.json')
        if result_path.exists():
            old = read(result_path)
            if old.get('prompt_sha256') != hashlib.sha256(prompt.encode()).hexdigest():
                raise Stop('提示词已改变，不能复用旧答案。')
            if old.get('completed',{}).get('Code') != 0:
                raise Stop('旧回答检查点缺少成功业务码。')
            return old
        pending = self.run/(label+'-pending.json')
        if pending.exists():
            raise Stop('该问题可能已发送但无成功检查点；先检查客户端历史，不能直接重发。')
        sid = self.session()
        payload = {'session_id':sid,'robot_type':5,'question':prompt,'question_type':2,'client_id':str(uuid.uuid1()),
                   'command_info':{'type':14,'knowledge_qa_info':{'tags':[],'knowledge_ids':[],'media_id_infos':[]}},
                   'model_info':{'model_id':self.cfg['model_id'],'model_type':self.cfg['model_type'],'enable_enhancement':False},
                   'history_info':history or {},'client_tools':[]}
        write(pending,{'sent_at':stamp(),'request':payload})
        headers = self.headers()
        headers.update({'Content-Type':'text/plain;charset=UTF-8','Accept':'text/event-stream'})
        start = time.monotonic()
        allowed = {x['media_id'] for x in self.state.get('uploads',{}).values()}
        def messages(value):
            write(self.run/(label+'-progress.json'),{'elapsed_seconds':round(time.monotonic()-start,2),
                  'message_blocks':len(value),'visible_chars':sum(map(len,value.values()))})
        def events(entry):
            with (self.run/(label+'-events.jsonl')).open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(entry,ensure_ascii=False)+'\n')
        with requests.post('https://ima.qq.com/cgi-bin/assistant/qa',headers=headers,
                           data=json.dumps(payload,ensure_ascii=False).encode('utf-8'),stream=True,
                           timeout=(20,90),allow_redirects=False) as response:
            if response.status_code != 200 or 'text/event-stream' not in response.headers.get('Content-Type','').lower():
                raise Stop('问答未返回HTTP200 SSE；检查登录态，不把空正文当成功。')
            response.encoding = 'utf-8'
            def lines():
                for line in response.iter_lines(chunk_size=256,decode_unicode=True):
                    if time.monotonic()-start > self.cfg.get('qa_timeout_seconds',1800):
                        raise Stop('问答总时长超限；保留已发送检查点，不自动重发。')
                    yield line
            result = consume_sse(lines(),allowed,messages,events)
        result.update({'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),
                       'started_at':read(pending)['sent_at'],'finished_at':stamp(),
                       'elapsed_seconds':round(time.monotonic()-start,2)})
        write(result_path,result)
        (self.run/(label+'-raw.md')).write_text(result['answer'],encoding='utf-8')
        self.mark(label,{'elapsed_seconds':result['elapsed_seconds'],'finished_at':result['finished_at']})
        print(label+' 完成',result['elapsed_seconds'],'秒',flush=True)
        return result


def export_docx(answer, manifest, out, report_dir):
    import mistune
    from docx import Document
    from docx.shared import Pt
    out = Path(out)
    expected = '这是《'+manifest['product_name']+'》的配方推断分析'
    lines = answer.splitlines()
    indexes = [i for i,line in enumerate(lines) if line.strip().strip('*') == expected]
    if not indexes:
        raise Stop('最终消息中没有正确产品身份标题，原答已保留。')
    index = indexes[0]
    write(Path(report_dir)/'export-preamble.json',{'removed_preamble':'\n'.join(lines[:index]),'raw_answer_preserved':True})
    body = mistune.create_markdown(plugins=['table'])('\n'.join(lines[index:]))
    def text_of(value):
        value = re.sub(r'<br\s*/?>','\n',value,flags=re.I)
        value = re.sub(r'</(p|div|h[1-6]|li|tr)>','\n',value,flags=re.I)
        return html.unescape(re.sub(r'<[^>]+>','',value))
    doc = Document()
    run = doc.add_paragraph().add_run('产品昵称：'+manifest['nickname'])
    run.bold = True
    run.font.size = Pt(12)
    pos = 0
    for match in re.finditer(r'<table[\s\S]*?</table>',body,re.I):
        for line in filter(None,(x.strip() for x in text_of(body[pos:match.start()]).split('\n'))):
            doc.add_paragraph(line)
        rows = [[text_of(c).strip() for c in re.findall(r'<t[dh][^>]*>([\s\S]*?)</t[dh]>',row,re.I)]
                for row in re.findall(r'<tr[\s\S]*?</tr>',match.group(0),re.I)]
        rows = [x for x in rows if x]
        if rows:
            n = max(map(len,rows))
            tb = doc.add_table(rows=0,cols=n)
            tb.style = 'Table Grid'
            for row in rows:
                cells = tb.add_row().cells
                for i in range(n):
                    cells[i].text = row[i] if i<len(row) else ''
        pos = match.end()
    for line in filter(None,(x.strip() for x in text_of(body[pos:]).split('\n'))):
        doc.add_paragraph(line)
    groups = {'主成分':[],'微量成分':[]}
    group = None
    if len(doc.tables) != 1 or len(doc.tables[0].columns) != 3:
        raise Stop('配方未按一张三列表格输出；原答保留，勿自动改数值。')
    for row in doc.tables[0].rows:
        cells = [c.text.strip() for c in row.cells]
        if cells[0] in groups:
            group = cells[0]
        elif group:
            if not re.fullmatch(r'\d+(?:\.\d+)?\s*%',cells[1]):
                raise Stop('成分添加量不是单一百分数。')
            groups[group].append((cells[0],Decimal(cells[1].replace('%','').strip())))
    truth = manifest.get('ingredients')
    if (not isinstance(truth,dict) or not isinstance(truth.get('主成分'),list)
            or not truth['主成分'] or not isinstance(truth.get('微量成分'),list)):
        raise Stop('产品清单必须包含从备案文件核对过的主微成分数组，不能用模型回答反造底稿。')
    normalize = lambda x: re.sub(r'\s+','',x)
    audit = {'counts':{},'total_percent':str(sum((v for rows in groups.values() for _,v in rows),Decimal(0)))}
    for key,rows in groups.items():
        if list(map(normalize,[n for n,_ in rows])) != list(map(normalize,truth[key])):
            raise Stop('推断成分名称/顺序与人工核对底稿不一致。')
        vals = [v for _,v in rows]
        if key == '主成分' and (any(v<Decimal('.1') for v in vals) or any(a<b for a,b in zip(vals,vals[1:]))):
            raise Stop('主成分降序或0.1%下限校验失败。')
        if key == '微量成分' and any(not Decimal(0)<=v<Decimal('.1') for v in vals):
            raise Stop('微量成分边界校验失败。')
        audit['counts'][key] = len(rows)
    if abs(Decimal(audit['total_percent'])-100)>Decimal('.05'):
        raise Stop('总量偏离100%超过0.05个百分点；不自动补水修改模型回答。')
    if out.exists():
        raise Stop('本地已有同名配方文件；不静默覆盖。')
    tmp = out.with_name(out.stem+'.tmp.docx')
    doc.save(tmp)
    checked = Document(tmp)
    if len(checked.tables) != 1:
        raise Stop('Word回读校验失败。')
    os.replace(tmp,out)
    write(Path(report_dir)/'numeric-audit.json',audit)
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--run')
    sub = parser.add_subparsers(dest='command',required=True)
    sub.add_parser('doctor')
    sub.add_parser('discover')
    sub.add_parser('models')
    p = sub.add_parser('folder');p.add_argument('--name',required=True)
    p = sub.add_parser('upload');p.add_argument('--file',required=True)
    sub.add_parser('wait-parsed')
    p = sub.add_parser('ask');p.add_argument('--label',required=True);p.add_argument('--prompt-file',required=True)

    args = parser.parse_args()
    if args.command=='ask' and not re.fullmatch(r'[a-z0-9-]+',args.label):
        raise Stop('label只允许小写字母、数字和连字符。')
    runtime = Runtime(args.config,args.run)
    if args.command=='doctor':
        for module in ['requests','docx','mistune']:
            __import__(module)
        if not shutil.which(runtime.cfg.get('node','node')):
            raise Stop('找不到配置的Node.js。')
        node_version = subprocess.check_output([runtime.cfg.get('node','node'),'--version'],text=True).strip()
        if int(node_version.lstrip('v').split('.')[0])<18:
            raise Stop('Node.js必须为18或以上。')
        runtime.capture()
        print('Python依赖、Node版本、配置和本机样本可读；这不代表服务端登录态仍有效。')
    elif args.command=='discover':
        runtime.discover()
    elif args.command=='models':
        result = runtime.client('model_manage/get_models',{})
        write(runtime.run/'models.json',result)
        print(json.dumps(result,ensure_ascii=False,indent=2))
    elif args.command=='folder':
        runtime.folder(args.name);print('文件夹已创建并跨接口回读。')
    elif args.command=='upload':
        runtime.upload(args.file)
    elif args.command=='wait-parsed':
        runtime.wait_parsed([x['media_id'] for x in runtime.state.get('uploads',{}).values()],'all')
    elif args.command=='ask':
        result = runtime.ask(args.label,Path(args.prompt_file).read_text(encoding='utf-8').strip())
        print(result['answer'])



if __name__=='__main__':
    try:
        main()
    except (Stop,KeyError,ValueError,OSError,subprocess.SubprocessError) as exc:
        print('STOP: '+str(exc),file=sys.stderr)
        raise SystemExit(2)
