import base64
import hashlib
import hmac
import io
import struct
import zipfile
from docx import Document
from lxml import etree
import pytest
from app.docx_protection import W,legacy_key,password_hash,protect_docx


def test_legacy_word_specification_vector():
    # Microsoft MS-OI29500: Example -> legacy 64CEED7E, reversed to 7EEDCE64.
    assert legacy_key('Example')=='7EEDCE64'
    with pytest.raises(ValueError): legacy_key('')
    with pytest.raises(ValueError): legacy_key('x'*16)


def test_protected_docx_preserves_parts_and_password_verifier(tmp_path):
    source=tmp_path/'source.docx';target=tmp_path/'protected.docx'
    doc=Document();doc.add_paragraph('Текст договора');doc.add_table(rows=2,cols=2).cell(0,0).text='Таблица';doc.sections[0].header.paragraphs[0].text='Колонтитул';doc.save(source)
    original=source.read_bytes();protect_docx(source,target,'Example',spin_count=1000)
    assert source.read_bytes()==original
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(target) as after:
        assert before.namelist()==after.namelist()
        for name in before.namelist():
            if name!='word/settings.xml':assert before.read(name)==after.read(name)
        xml=etree.fromstring(after.read('word/settings.xml'));node=xml.find(f'{{{W}}}documentProtection')
        assert node.get(f'{{{W}}}edit')=='readOnly' and node.get(f'{{{W}}}enforcement')=='1'
        assert node.get(f'{{{W}}}cryptAlgorithmSid')=='14'
        salt=base64.b64decode(node.get(f'{{{W}}}salt'));actual=base64.b64decode(node.get(f'{{{W}}}hash'))
        independent=hashlib.sha512(salt+'7EEDCE64'.encode('utf-16le')).digest()
        for i in range(1000):independent=hashlib.sha512(independent+struct.pack('<I',i)).digest()
        assert hmac.compare_digest(independent,actual)
        assert not hmac.compare_digest(password_hash('Incorrect',salt,1000),actual)
        assert b'Example' not in after.read('word/settings.xml')
    reopened=Document(target)
    assert reopened.paragraphs[0].text=='Текст договора'
    assert reopened.tables[0].cell(0,0).text=='Таблица'
    assert reopened.sections[0].header.paragraphs[0].text=='Колонтитул'
    with pytest.raises(ValueError):protect_docx(source,source,'Example')
