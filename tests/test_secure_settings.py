from web import trading_config as t
from sim import llm, secure_cfg
import pytest
import json

def test_secrets(tmp_path,monkeypatch):
    from cryptography.fernet import Fernet
    master=tmp_path/'master'
    master.write_bytes(Fernet.generate_key())
    monkeypatch.setenv('TRADER_CONFIG_KEY_FILE',str(master))
    cfg=tmp_path/'settings.json'
    monkeypatch.setattr(t,'_CONFIG_PATH',cfg)
    pair=dict(api_key='testkey',api_secret='testsecret')
    t.update({'mode':'demo','demo':pair})
    assert t.load()['demo']==pair and 'testsecret' not in cfg.read_text()
    assert cfg.stat().st_mode & 0o777 == 0o600
    assert 'testsecret' not in json.dumps(t.public_status())
    for body in ({'mode':'live','live':pair,'demo':pair},{'mode':'demo','demo':{'api_key':'test'}},{'mode':'demo','demo':{'api_secret':'test'}},{'mode':'demo','demo':{'api_key':'****','api_secret':'abc'}}):
        with pytest.raises(ValueError): t.submission(body)
    assert t.submission({'mode':'demo','demo':{}})['demo']['api_key']==''
    for name in ('OVERRIDE_BASE','OVERRIDE_KEY','OVERRIDE_MODEL'):
        monkeypatch.setattr(llm,name,'')
    monkeypatch.setattr(llm,'_CFG_FILE',tmp_path/'ai.json')
    llm.set_overrides('https://example.com','demo','test-model-secret')
    assert 'test-model-secret' not in llm._CFG_FILE.read_text()
    llm.set_overrides(key='')
    assert secure_cfg.read(llm._CFG_FILE)['key']=='test-model-secret'
    llm.set_overrides(clear=True)
    assert not secure_cfg.read(llm._CFG_FILE)['key']
