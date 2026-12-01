"""Standalone Word editing restrictions; this is not document encryption.

Password preprocessing follows MS-OI29500 / MS-OFFCRYPTO method 2 and the
Apache POI CryptoFunctions implementation. Source DOCX is never modified.
"""
import base64
import hashlib
import os
import struct
import zipfile
from pathlib import Path
from lxml import etree

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
INITIAL = (0xE1F0,0x1D0F,0xCC9C,0x84C0,0x110C,0x0E10,0xF1CE,0x313E,0x1872,0xE139,0xD40F,0x84F9,0x280C,0xA96A,0x4EC3)
MATRIX = (
(0xAEFC,0x4DD9,0x9BB2,0x2745,0x4E8A,0x9D14,0x2A09),
(0x7B61,0xF6C2,0xFDA5,0xEB6B,0xC6F7,0x9DCF,0x2BBF),
(0x4563,0x8AC6,0x05AD,0x0B5A,0x16B4,0x2D68,0x5AD0),
(0x0375,0x06EA,0x0DD4,0x1BA8,0x3750,0x6EA0,0xDD40),
(0xD849,0xA0B3,0x5147,0xA28E,0x553D,0xAA7A,0x44D5),
(0x6F45,0xDE8A,0xAD35,0x4A4B,0x9496,0x390D,0x721A),
(0xEB23,0xC667,0x9CEF,0x29FF,0x53FE,0xA7FC,0x5FD9),
(0x47D3,0x8FA6,0x0F6D,0x1EDA,0x3DB4,0x7B68,0xF6D0),
(0xB861,0x60E3,0xC1C6,0x93AD,0x377B,0x6EF6,0xDDEC),
(0x45A0,0x8B40,0x06A1,0x0D42,0x1A84,0x3508,0x6A10),
(0xAA51,0x4483,0x8906,0x022D,0x045A,0x08B4,0x1168),
(0x76B4,0xED68,0xCAF1,0x85C3,0x1BA7,0x374E,0x6E9C),
(0x3730,0x6E60,0xDCC0,0xA9A1,0x4363,0x86C6,0x1DAD),
(0x3331,0x6662,0xCCC4,0x89A9,0x0373,0x06E6,0x0DCC),
(0x1021,0x2042,0x4084,0x8108,0x1231,0x2462,0x48C4))

def legacy_key(password: str) -> str:
    if not password or len(password.encode('utf-16le')) > 30:
        raise ValueError('Пароль должен содержать от 1 до 15 символов UTF-16')
    raw=password.encode('utf-16le')
    chars=[raw[i] or raw[i+1] for i in range(0,len(raw),2)]
    high=INITIAL[len(chars)-1]
    for char,row in zip(chars,MATRIX[15-len(chars):]):
        for bit,value in enumerate(row):
            if char & (1<<bit): high ^= value
    low=0
    for char in reversed(chars): low=(((low<<1)&0x7fff)|(low>>14))^char
    low=((((low<<1)&0x7fff)|(low>>14))^len(chars)^0xCE4B)&0xffff
    return struct.pack('<HH',low,high).hex().upper()

def password_hash(password: str, salt: bytes, spin_count: int = 100000) -> bytes:
    if len(salt)!=16 or not 0<=spin_count<=1000000: raise ValueError('Некорректные параметры защиты')
    digest=hashlib.sha512(salt+legacy_key(password).encode('utf-16le')).digest()
    for index in range(spin_count): digest=hashlib.sha512(digest+struct.pack('<I',index)).digest()
    return digest

def protect_docx(source: Path, target: Path, password: str, *, spin_count: int = 100000) -> None:
    source=Path(source);target=Path(target)
    if source.resolve()==target.resolve(): raise ValueError('Исходный и выходной файлы должны отличаться')
    salt=os.urandom(16);digest=password_hash(password,salt,spin_count)
    with zipfile.ZipFile(source) as src:
        if 'word/settings.xml' not in src.namelist(): raise ValueError('DOCX не содержит word/settings.xml')
        root=etree.fromstring(src.read('word/settings.xml'),etree.XMLParser(resolve_entities=False,no_network=True))
        for existing in root.findall(f'{{{W}}}documentProtection'): root.remove(existing)
        item=etree.Element(f'{{{W}}}documentProtection')
        for key,value in {'edit':'readOnly','enforcement':'1','cryptProviderType':'rsaAES','cryptAlgorithmClass':'hash','cryptAlgorithmType':'typeAny','cryptAlgorithmSid':'14','cryptSpinCount':str(spin_count),'hash':base64.b64encode(digest).decode(),'salt':base64.b64encode(salt).decode()}.items():item.set(f'{{{W}}}{key}',value)
        # Insert at the documentProtection slot in CT_Settings, before defaultTabStop and later settings.
        previous={'writeProtection','view','zoom','removePersonalInformation','removeDateAndTime','doNotDisplayPageBoundaries','displayBackgroundShape','printPostScriptOverText','printFractionalCharacterWidth','printFormsData','embedTrueTypeFonts','embedSystemFonts','saveSubsetFonts','saveFormsData','mirrorMargins','alignBordersAndEdges','bordersDoNotSurroundHeader','bordersDoNotSurroundFooter','gutterAtTop','hideSpellingErrors','hideGrammaticalErrors','activeWritingStyle','proofState','formsDesign','attachedTemplate','linkStyles','stylePaneFormatFilter','stylePaneSortMethod','documentType','mailMerge','revisionView','trackRevisions','doNotTrackMoves','doNotTrackFormatting'}
        index=next((i for i,child in enumerate(root) if etree.QName(child).namespace==W and etree.QName(child).localname not in previous),len(root))
        root.insert(index,item)
        with zipfile.ZipFile(target,'w') as dst:
            for info in src.infolist():dst.writestr(info,etree.tostring(root,encoding='UTF-8',xml_declaration=True,standalone=True) if info.filename=='word/settings.xml' else src.read(info.filename))
