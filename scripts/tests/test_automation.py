"""Offline behavioral tests using synthetic identities and files only."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ima_automation import Stop, Runtime, consume_sse, export_docx, load_capture, write


def frame(event, value):
    return ['event: '+event,'data: '+json.dumps(value,ensure_ascii=False),'']


def message(mid, text):
    return frame('STRUCTURED_BLOCK',{'Type':'blockMessage','Id':mid,'Data':{'text_message':{'Text':text}}})


class SseTests(unittest.TestCase):
    def test_progress_is_not_final_and_thinking_is_not_saved(self):
        lines = message('progress','读取中')
        lines += frame('STRUCTURED_BLOCK',{'Type':'blockThinking','Id':'thought','Data':{'secret':'synthetic reasoning'}})
        lines += message('final','正式')+message('final','回答')
        lines += frame('STRUCTURED_BLOCK',{'Type':'referenceIndexes','Data':{'reference_indexes':{'indexes':{'1':{'title':'test','media_id':'test-file'}}}}})
        lines += frame('COMPLETED',{'Code':0,'MsgSeqID':'test-msg'})
        out=consume_sse(lines,{'test-file'})
        self.assertEqual(out['answer'],'正式回答')
        self.assertEqual(out['reference_check'],'passed')
        self.assertNotIn('synthetic reasoning',json.dumps(out))

    def test_eof_without_complete_fails(self):
        with self.assertRaises(Stop):consume_sse(message('final','半截'),set())

    def test_business_error_fails(self):
        with self.assertRaises(Stop):consume_sse(message('final','错误')+frame('COMPLETED',{'Code':600001}),set())

    def test_outside_reference_fails(self):
        lines=message('final','回答')+frame('STRUCTURED_BLOCK',{'Type':'referenceIndexes','Data':{'reference_indexes':{'indexes':{'1':{'media_id':'outside'}}}}})+frame('COMPLETED',{'Code':0})
        with self.assertRaises(Stop):consume_sse(lines,{'inside'})

    def test_no_references_is_not_proof(self):
        result=consume_sse(message('final','未找到')+frame('COMPLETED',{'Code':0}),set())
        self.assertEqual(result['reference_check'],'insufficient_evidence')


class CaptureTests(unittest.TestCase):
    def make(self, path, entries):
        with zipfile.ZipFile(path,'w') as z:
            for name,domain,uid,token in entries:
                raw=f'POST https://{domain}/cgi-bin/test HTTP/1.1\r\nx-ima-cookie: IMA-UID={uid}; IMA-TOKEN={token}\r\nx-ima-bkn: 1\r\nContent-Type: application/json\r\n\r\n{{}}'
                z.writestr(name,raw)

    def test_exact_domain_and_numeric_capture_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'test.saz'
            self.make(p,[('raw/10_c.txt','ima.qq.com','synthetic-a','fresh'),('raw/2_c.txt','ima.qq.com','synthetic-a','older'),('raw/11_c.txt','ima.qq.com.evil.invalid','other','bad')])
            result=load_capture(p)
            self.assertEqual(len(result),2)
            self.assertIn('fresh',result[-1]['headers']['x-ima-cookie'])

    def test_mixed_accounts_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'test.saz'
            self.make(p,[('raw/1_c.txt','ima.qq.com','synthetic-a','x'),('raw/2_c.txt','ima.qq.com','synthetic-b','y')])
            with self.assertRaises(Stop):load_capture(p)


class DocxTests(unittest.TestCase):
    def test_true_table_exact_values_and_no_source_overwrite(self):
        from docx import Document
        manifest={'product_name':'合成测试霜','nickname':'合成昵称',
                  'ingredients':{'主成分':['水','甘油'],'微量成分':['生育酚']}}
        answer='开场说明\n\n这是《合成测试霜》的配方推断分析\n\n|成分|推断添加量|推断理由|\n|---|---|---|\n|主成分|—|说明|\n|水|98.92%|余量|\n|甘油|1%|保湿|\n|微量成分|—|说明|\n|生育酚|0.08%|带入|'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);out=root/'out.docx'
            audit=export_docx(answer,manifest,out,root)
            self.assertEqual(audit['total_percent'],'100.00')
            doc=Document(out)
            self.assertEqual(doc.paragraphs[0].text,'产品昵称：合成昵称')
            self.assertEqual(doc.paragraphs[1].text,'这是《合成测试霜》的配方推断分析')
            self.assertEqual(len(doc.tables[0].rows),6)
            original=out.read_bytes()
            with self.assertRaises(Stop):export_docx(answer,manifest,out,root)
            self.assertEqual(original,out.read_bytes())

    def test_wrong_ingredient_identity_and_wrong_total_fail(self):
        manifest={'product_name':'合成测试霜','nickname':'昵称','ingredients':{'主成分':['水'],'微量成分':[]}}
        for row in ['|水|80%|错误总量|','|其他|100%|错误身份|']:
            answer='这是《合成测试霜》的配方推断分析\n\n|成分|推断添加量|推断理由|\n|---|---|---|\n|主成分|—|说明|\n'+row
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(Stop):export_docx(answer,manifest,Path(tmp)/'out.docx',tmp)


class CheckpointTests(unittest.TestCase):
    def test_discovery_resolves_new_ids_instead_of_source_account_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cfg=root/'config.json';write(cfg,{'knowledge_base_name':'合成测试库'})
            rt=Runtime(cfg,root/'run')
            rt.paginate=lambda *args:iter([{'kb_name':'合成测试库','kb_id':'public-synthetic'}])
            rt.capture=lambda:[{'principal':'synthetic-user'}]
            rt.client=lambda method,body:{'results':[{'is_end':True,'knowledge_base_list':
                [{'id':'internal-synthetic','basic_info':{'name':'合成测试库'}}] if body['params'][0]['type']==1001 else []}]}
            rt.discover()
            self.assertEqual(rt.binding['public_id'],'public-synthetic')
            self.assertEqual(rt.binding['internal_id'],'internal-synthetic')

    def test_cross_api_folder_readback_failure_blocks_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cfg=root/'config.json';write(cfg,{})
            rt=Runtime(cfg,root/'run')
            rt.binding={'public_id':'public-test','internal_id':'internal-test','principal_fingerprint':'test'}
            rt.paginate=lambda *args:iter([])
            rt.client=lambda *args:{'knowledge':{'media_id':'folder-test'}}
            rt.official=lambda *args:{'current_path':[]}
            with self.assertRaises(Stop):rt.folder('测试夹')
            self.assertFalse(rt.state['folder']['verified'])

    def test_pending_request_is_never_resent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cfg=root/'config.json';write(cfg,{'capture_path':'absent.saz'})
            rt=Runtime(cfg,root/'run')
            write(rt.run/'formula-pending.json',{'sent_at':'test'})
            rt.session=lambda:self.fail('must not start another session')
            with self.assertRaises(Stop):rt.ask('formula','test prompt')

    def test_success_checkpoint_requires_same_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cfg=root/'config.json';write(cfg,{})
            rt=Runtime(cfg,root/'run');value={'prompt_sha256':hashlib.sha256(b'test').hexdigest(),'completed':{'Code':0},'answer':'saved'}
            write(rt.run/'formula-result.json',value)
            self.assertEqual(rt.ask('formula','test')['answer'],'saved')
            with self.assertRaises(Stop):rt.ask('formula','changed')


if __name__=='__main__':unittest.main()
