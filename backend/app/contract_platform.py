"""Deterministic, non-AI contract-template platform."""
from __future__ import annotations
import copy,hashlib,json,re,zipfile,uuid
import tempfile
from abc import ABC,abstractmethod
from datetime import date
from decimal import Decimal,InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Any,Callable
from xml.etree import ElementTree as ET
from fastapi import APIRouter,Body,Depends,File,HTTPException,UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel,Field
from sqlalchemy.orm import Session as DBS
from sqlalchemy import case,func,or_,update
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError
from docx import Document
from app.conditions import ConditionConfigurationError,ConditionEngine
from app import choices
from app.docx_protection import legacy_key,protect_docx
from app.calculations import CalculationEngine,CalculationError,ValueFormatter
from app.db import ConditionalDocumentRegion,ContractProduct,ContractProductDraft,ContractProductFieldMapping,ContractProductVariant,ContractProductVersion,ContractStage,DocumentBinding,DocumentDraft,DocumentTemplate,DraftStageEvent,GeneratedDocument,QuestionnaireField,QuestionnaireSchema,RepeatingGroup,RepeatingGroupField,RequisiteSet,SessionLocal,TemplateAuditEvent,TemplateVersion,User,now,settings


DOCX_MIME='application/vnd.openxmlformats-officedocument.wordprocessingml.document'; DOCX_MIMES={DOCX_MIME,'application/octet-stream','application/zip'}
WORD_NS='http://schemas.openxmlformats.org/wordprocessingml/2006/main'; NS={'w':WORD_NS}; FIELD_TYPES={'TEXT','MULTILINE_TEXT','INTEGER','DECIMAL','MONEY','DATE','BOOLEAN','SINGLE_SELECT','MULTI_SELECT','LIST','COMPOSITE'}
REGION_TYPES={'CONDITIONAL_RUN','CONDITIONAL_PARAGRAPH','CONDITIONAL_PARAGRAPH_GROUP','CONDITIONAL_TABLE_ROW','CONDITIONAL_TABLE','CONDITIONAL_TABLE_COLUMN'}

def db():
 s=SessionLocal()
 try: yield s
 finally: s.close()
def validated_draft_title(value):
 if not isinstance(value,str) or not (title:=value.strip()) or len(title)>200:
  raise HTTPException(422,detail='Название должно содержать от 1 до 200 символов')
 return title
def roles(u): return set(u.roles or [])
def require_requisite_editor(u):
 if not roles(u)&{'dpo_specialist','administrator'}:raise HTTPException(403,detail='Изменять общий справочник может специалист ДПО или администратор')
def require_manager(u):
 if not roles(u)&{'dpo_specialist','administrator'}: raise HTTPException(403,detail='Управление шаблонами доступно специалистам ДПО')
def require_publisher(u):
 if not roles(u)&{'template_publisher','administrator'}: raise HTTPException(403,detail='Нет разрешения на публикацию шаблонов')
def require_draft(v):
 if v.status!='DRAFT': raise HTTPException(409,detail='Опубликованная версия неизменяема. Загрузите новую версию DOCX.')
def owned_template(id,u,s):
 x=s.get(DocumentTemplate,id)
 if not x or x.deleted_at or (x.owner_id!=u.id and 'administrator' not in roles(u)): raise HTTPException(404,detail='Шаблон не найден')
 return x
def owned_version(id,u,s):
 v=s.get(TemplateVersion,id)
 if not v: raise HTTPException(404,detail='Версия не найдена')
 return v,owned_template(v.template_id,u,s)
def own_draft(id,u,s):
 x=s.get(DocumentDraft,id)
 if not x or x.deleted_at or x.owner_id!=u.id: raise HTTPException(404,detail='Черновик не найден')
 return x
def safe_file(value,root_name,checksum):
 root=(Path(settings.storage)/root_name).resolve(); path=Path(value).resolve()
 if not path.is_relative_to(root) or not path.is_file(): raise HTTPException(404,detail='Файл недоступен')
 if hashlib.sha256(path.read_bytes()).hexdigest()!=checksum: raise HTTPException(409,detail='Нарушена целостность файла')
 return path
def safe_source(v): return safe_file(v.source_path,'template_sources',v.source_sha256)
def require_docx_protection_password():
 password=settings.docx_protection_password
 try:legacy_key(password)
 except (ValueError,UnicodeError):raise HTTPException(503,detail='Не настроен корректный пароль защиты DOCX на сервере')
 return password
def render_protected_docx(target,password,renderer):
 # Keep unfinished and unprotected files outside the downloadable storage tree.
 with tempfile.TemporaryDirectory(prefix='dpo-docx-') as directory:
  raw=Path(directory)/'rendered.docx';protected=Path(directory)/'protected.docx'
  renderer(raw)
  protect_docx(raw,protected,password)
  # Publish only a fully written protected file, on the same filesystem as target.
  staging=target.with_name(f'.{uuid.uuid4().hex}.tmp')
  try:
   with staging.open('xb') as output:output.write(protected.read_bytes())
   staging.replace(target)
  finally:staging.unlink(missing_ok=True)
def validate_docx(filename,mime,raw):
 if Path(filename).suffix.lower()!='.docx': raise HTTPException(415,detail='Поддерживается только DOCX')
 if mime and mime.lower() not in DOCX_MIMES: raise HTTPException(415,detail='Некорректный MIME-тип DOCX')
 if not raw: raise HTTPException(422,detail='Файл пустой')
 if len(raw)>settings.max_upload: raise HTTPException(413,detail='Файл превышает допустимый размер')
 try:
  with zipfile.ZipFile(BytesIO(raw)) as z:
   infos=z.infolist(); names={x.filename for x in infos}
   if len(infos)>5000 or sum(x.file_size for x in infos)>200*1024*1024: raise HTTPException(422,detail='DOCX содержит слишком много данных')
   if any(Path(x.filename).is_absolute() or '..' in Path(x.filename).parts for x in infos): raise HTTPException(422,detail='DOCX содержит небезопасные пути')
   if '[Content_Types].xml' not in names or 'word/document.xml' not in names or z.testzip() is not None: raise HTTPException(422,detail='Файл не имеет корректной структуры DOCX')
   ET.fromstring(z.read('word/document.xml'))
 except HTTPException: raise
 except (zipfile.BadZipFile,KeyError,ET.ParseError): raise HTTPException(422,detail='Файл не имеет корректной структуры DOCX')

class DocumentEditorAdapter(ABC):
 @abstractmethod
 def preview(self,path:Path)->dict[str,Any]: ...
 @abstractmethod
 def select_range(self,path:Path,locator:str,start:int,end:int,text:str)->dict[str,Any]: ...
 @abstractmethod
 def get_structural_locator(self,path:Path,selection:dict[str,Any])->dict[str,Any]: ...
class DocxXmlAdapter(DocumentEditorAdapter):
 def _parts(self,z): return [(x,ET.fromstring(z.read(x))) for x in ['word/document.xml']+sorted(n for n in z.namelist() if re.fullmatch(r'word/(?:header|footer)\d+\.xml',n))]
 def _runs(self,p): return [''.join(x.text or '' for x in r.findall('.//w:t',NS)) for r in p.findall('./w:r',NS)]
 def _node(self,part,locator,kind,text,runs,meta):
  result=[]; pos=0
  for i,value in enumerate(runs,1): result.append({'run':i,'start':pos,'end':pos+len(value)}); pos+=len(value)
  return {'part':part,'locator':locator,'kind':kind,'text':text,'runs':result,'metadata':meta}
 def preview(self,path):
  nodes=[]
  with zipfile.ZipFile(path) as z:
   for part,root in self._parts(z):
    body=root.find('w:body',NS) if part=='word/document.xml' else root
    if body is None: continue
    pno=tno=0
    for child in list(body):
     if child.tag==f'{{{WORD_NS}}}p':
      pno+=1; runs=self._runs(child); text=''.join(runs)
      if text.strip(): nodes.append(self._node(part,f'{part}#/p[{pno}]','paragraph',text,runs,{}))
     elif child.tag==f'{{{WORD_NS}}}tbl':
      tno+=1
      for rno,row in enumerate(child.findall('./w:tr',NS),1):
       for cno,cell in enumerate(row.findall('./w:tc',NS),1):
        props=cell.find('./w:tcPr',NS); grid=props.find('./w:gridSpan',NS) if props is not None else None; merge=props.find('./w:vMerge',NS) if props is not None else None
        meta={'table':tno,'row':rno,'cell':cno,'grid_span':int(grid.get(f'{{{WORD_NS}}}val','1')) if grid is not None else 1,'vertical_merge':merge.get(f'{{{WORD_NS}}}val','continue') if merge is not None else None}
        for cpno,p in enumerate(cell.findall('./w:p',NS),1):
         runs=self._runs(p); text=''.join(runs)
         # Empty table cells are selectable repeat-field targets. They are excluded
         # from the legacy fingerprint so existing uploaded versions remain valid.
         nodes.append(self._node(part,f'{part}#/tbl[{tno}]/tr[{rno}]/tc[{cno}]/p[{cpno}]','table_cell',text,runs,meta))
  fp=hashlib.sha256('\n'.join(x['locator']+'\0'+x['text'] for x in nodes if x['text'].strip()).encode()).hexdigest()
  return {'adapter':'DOCX_XML_READ_ONLY','locator_version':1,'structure_fingerprint':fp,'nodes':nodes,'limitations':['Разметка страницы отображается приблизительно.','Выделение поддерживается только внутри одного абзаца или ячейки.']}
 def select_range(self,path,locator,start,end,text):
  preview=self.preview(path); node=next((x for x in preview['nodes'] if x['locator']==locator),None)
  if not node: raise ValueError('Структурный фрагмент не найден в исходном DOCX.')
  empty_cell=node['kind']=='table_cell' and node['text']=='' and start==end==0 and text==''
  if not empty_cell and (start<0 or end<=start or end>len(node['text']) or node['text'][start:end]!=text): raise ValueError('Выделение не соответствует исходному DOCX.')
  return {'preview':preview,'node':node,'start':start,'end':end}
 def get_structural_locator(self,path,sel):
  preview,node,start,end=sel['preview'],sel['node'],sel['start'],sel['end']; touched=[x for x in node['runs'] if x['end']>start and x['start']<end]
  locator={'adapter':preview['adapter'],'locator_version':1,'structure_fingerprint':preview['structure_fingerprint'],'part':node['part'],'node':node['locator'],'text_start':start,'text_end':end}
  if touched: locator.update({'start_run':touched[0]['run'],'start_run_offset':start-touched[0]['start'],'end_run':touched[-1]['run'],'end_run_offset':end-touched[-1]['start']})
  else: locator['empty_cell']=True
  return locator
adapter=DocxXmlAdapter()

def template_out(x,s): return {'id':x.id,'code':x.code,'name':x.name,'category':x.category,'description':x.description,'status':x.status,'owner_id':x.owner_id,'current_version_id':x.current_version_id,'version_count':s.query(TemplateVersion).filter_by(template_id=x.id).count()}
def version_out(x): return {'id':x.id,'template_id':x.template_id,'version_number':x.version_number,'status':x.status,'original_filename':x.original_filename,'source_sha256':x.source_sha256,'structure_fingerprint':x.structure_fingerprint,'preview_metadata':x.preview_metadata,'lock_completed_stages':x.lock_completed_stages,'created_at':x.created_at,'published_at':x.published_at}
def field_out(x): return {'id':x.id,'schema_id':x.schema_id,'field_key':x.field_key,'label':x.label,'field_type':x.field_type,'required':x.required,'position':x.position,'config':x.config}
def binding_out(x): return {'id':x.id,'field_id':x.field_id,'binding_key':x.binding_key,'occurrence_index':x.occurrence_index,'selected_text':x.selected_text,'locator':x.locator,'format_config':x.format_config or {},'status':x.status}
def requisite_set_out(x): return {'id':x.id,'name':x.name,'status':x.status,'entries':x.entries,'revision':x.revision,'updated_at':x.updated_at}
def validate_binding_format(name,field):
 if name=='VALUE_MAPPING':
  if not field or field.field_type!='SINGLE_SELECT':raise CalculationError('Свой текст доступен только для вопроса с одним вариантом ответа')
  return
 ValueFormatter.validate(name)
 if name=='GENITIVE' and (not field or field.field_type not in {'SINGLE_SELECT','MULTI_SELECT'} or not (field.config or {}).get('option_items')):
  raise CalculationError('Родительный падеж доступен для вопросов с настроенными вариантами ответа')
 if name in {'DATE','DATE_WORDS','DATE_MONTH_SHORT'} and (not field or field.field_type not in {'DATE','TEXT','MULTILINE_TEXT'}):
  raise CalculationError('Формат даты доступен для даты или текстового вопроса с датой')
 if name in {'NUMBER','DECIMAL','MONEY','MONEY_WITH_CURRENCY','MONEY_WORDS_RUB','PERCENT'} and (not field or field.field_type not in {'INTEGER','DECIMAL','MONEY','TEXT','MULTILINE_TEXT'}):
  raise CalculationError('Числовой формат доступен для числа, суммы или текстового вопроса с числом')
def binding_option_labels(field):
 cfg=field.config or {}
 return {item['key']:item['label'] for item in cfg.get('option_items',[])} if cfg.get('option_items') else {value:value for value in cfg.get('options',[])}
def validate_binding_options(name,options,field):
 if name!='VALUE_MAPPING':ValueFormatter.validate_options(options);return
 if not isinstance(options,dict) or set(options)-{'value_map','option_labels'}:raise CalculationError('Некорректные настройки пользовательского текста')
 value_map=options.get('value_map',{});labels=options.get('option_labels',{})
 if not isinstance(value_map,dict) or not isinstance(labels,dict) or len(value_map)>100 or len(labels)>100:raise CalculationError('Слишком много соответствий вариантов')
 if any(not isinstance(key,str) or len(key)>200 or not isinstance(value,str) or len(value)>10000 for key,value in value_map.items()):raise CalculationError('Текст соответствия должен быть строкой не длиннее 10000 символов')
 if any(not isinstance(key,str) or len(key)>200 or not isinstance(value,str) or len(value)>200 for key,value in labels.items()):raise CalculationError('Некорректные названия вариантов в настройках привязки')
def binding_mapping_warnings(binding,field):
 options=(binding.format_config or {}).get('options') or {};current=binding_option_labels(field);mapped=options.get('value_map') or {};snapshot=options.get('option_labels') or {}
 warnings=[]
 missing=[label for key,label in current.items() if key not in mapped]
 stale=[key for key in mapped if key not in current]
 renamed=[current[key] for key in snapshot if key in current and snapshot[key]!=current[key]]
 if missing:warnings.append('Не заданы соответствия: '+', '.join(missing))
 if stale:warnings.append('Остались соответствия удалённых вариантов: '+', '.join(stale))
 if renamed:warnings.append('Изменились названия вариантов: '+', '.join(renamed))
 return warnings
def region_out(x): return {'id':x.id,'region_key':x.region_key,'region_type':x.region_type,'locator':x.locator,'include_when':x.include_when,'original_text':x.original_text,'status':x.status}
def repeating_field_out(x): return {'id':x.id,'group_id':x.group_id,'field_key':x.field_key,'label':x.label,'field_type':x.field_type,'required':x.required,'position':x.position,'config':x.config,'locator':x.locator}
def repeating_group_out(x,s): return {'id':x.id,'group_key':x.group_key,'name':x.name,'description':x.description,'min_items':x.min_items,'max_items':x.max_items,'required':x.required,'position':x.position,'config':x.config,'locator':x.locator,'status':x.status,'fields':[repeating_field_out(f) for f in s.query(RepeatingGroupField).filter_by(group_id=x.id).order_by(RepeatingGroupField.position).all()]}
class CreateTemplate(BaseModel):
 code:str=Field(min_length=2,max_length=80,pattern=r'^[A-Za-z0-9_-]+$'); name:str=Field(min_length=2,max_length=240); category:str=Field(default='Другое',min_length=2,max_length=120); description:str=Field(default='',max_length=2000)
class RenameTemplate(BaseModel):
 name:str=Field(min_length=2,max_length=240)
class FieldPayload(BaseModel):
 field_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); label:str=Field(min_length=2,max_length=300); field_type:str; required:bool=False; position:int=Field(ge=1); description:str=Field(default='',max_length=1000); group:str=Field(default='Основные сведения',max_length=160); placeholder:str=Field(default='',max_length=300); placeholder_mode:str=Field(default='AUTO',pattern='^(AUTO|HELP|EXAMPLE)$'); stage_ids:list[str]=Field(default_factory=list,max_length=100); validation:dict[str,Any]=Field(default_factory=dict); options:list[str]=Field(default_factory=list,max_length=100); option_items:list[dict[str,Any]]=Field(default_factory=list,max_length=100); allow_other:bool=False; other_required:bool=False; default_value:Any=None; default_source:dict[str,Any]|None=None; visible_when:dict[str,Any]|None=None; required_when:dict[str,Any]|None=None; calculated:bool=False; expression:dict[str,Any]|None=None; text_expression:dict[str,Any]|None=None; precision:int=Field(default=2,ge=0,le=12); rounding:str='HALF_UP'; output_format:str='RAW'; item_config:dict[str,Any]=Field(default_factory=dict); components:list[dict[str,Any]]=Field(default_factory=list,max_length=30); separator:str=Field(default='; ',max_length=20)

class StagePayload(BaseModel):
 name:str=Field(min_length=2,max_length=240)
 description:str=Field(default='',max_length=2000)
 status:str=Field(default='ACTIVE',pattern='^(ACTIVE|INACTIVE)$')

class StageOrderPayload(BaseModel):
 stage_ids:list[str]=Field(max_length=100)

class StageSelectionPayload(BaseModel):
 selected_stage_ids:list[str]=Field(max_length=100)

class StageCompletionPayload(BaseModel):
 answers:dict[str,Any]

class StageUnlockPayload(BaseModel):
 reason:str=Field(min_length=3,max_length=1000)

class StageAuthorizationPayload(BaseModel):
 count:int=Field(default=1,ge=1,le=100)

class StageLockSettingPayload(BaseModel):
 enabled:bool

class StageAssignmentPayload(BaseModel):
 stage_ids:list[str]=Field(max_length=100)

class FieldOrderPayload(BaseModel):
 field_ids:list[str]=Field(max_length=1000)
 group_updates:dict[str,str]=Field(default_factory=dict,max_length=1000)
class BindingPayload(BaseModel): field_id:str|None=None; binding_key:str|None=None; locator:str; start:int=Field(ge=0); end:int=Field(ge=0); selected_text:str=Field(default='',max_length=10000); output_format:str='RAW'; format_options:dict[str,Any]=Field(default_factory=dict)
class BindingFormatPayload(BaseModel): output_format:str='RAW'; format_options:dict[str,Any]=Field(default_factory=dict)
class RegionPayload(BaseModel):
 region_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); region_type:str; start_locator:str; end_locator:str|None=None; start:int|None=Field(default=None,ge=0); end:int|None=Field(default=None,gt=0); selected_text:str|None=Field(default=None,max_length=10000); include_when:dict[str,Any]; stage_ids:list[str]=Field(default_factory=list,max_length=100)
class RegionUpdatePayload(BaseModel):
 region_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); include_when:dict[str,Any]; stage_ids:list[str]=Field(default_factory=list,max_length=100)
class RepeatingGroupPayload(BaseModel):
 group_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); name:str=Field(min_length=2,max_length=240); description:str=Field(default='',max_length=2000); min_items:int=Field(default=0,ge=0,le=50); max_items:int=Field(default=10,ge=1,le=50); required:bool=False; position:int=Field(ge=1); row_locator:str; end_row_locator:str|None=None; row_count:int=Field(default=1,ge=1,le=20); source_repetitions:int=Field(default=1,ge=1,le=20); visible_when:dict[str,Any]|None=None; stage_ids:list[str]=Field(default_factory=list,max_length=100); questionnaire_section:str=Field(default='Общие вопросы',max_length=160); questionnaire_after_position:int|None=Field(default=None,ge=0); questionnaire_after_field_id:str|None=None
class RepeatingGroupUpdatePayload(BaseModel):
 group_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); name:str=Field(min_length=2,max_length=240); description:str=Field(default='',max_length=2000); min_items:int=Field(default=0,ge=0,le=50); max_items:int=Field(default=10,ge=1,le=50); required:bool=False; position:int=Field(ge=1); visible_when:dict[str,Any]|None=None; stage_ids:list[str]=Field(default_factory=list,max_length=100); questionnaire_section:str=Field(default='Общие вопросы',max_length=160); questionnaire_after_position:int|None=Field(default=None,ge=0); questionnaire_after_field_id:str|None=None
class RepeatingFieldPayload(BaseModel):
 field_key:str=Field(min_length=2,max_length=120,pattern=r'^[A-Za-z][A-Za-z0-9_.-]*$'); label:str=Field(min_length=2,max_length=300); field_type:str; required:bool=False; position:int=Field(ge=1); description:str=Field(default='',max_length=1000); placeholder:str=Field(default='',max_length=300); validation:dict[str,Any]=Field(default_factory=dict); options:list[str]=Field(default_factory=list,max_length=100); calculated:bool=False; expression:dict[str,Any]|None=None; precision:int=Field(default=2,ge=0,le=12); rounding:str='HALF_UP'; output_format:str='RAW'
class RepeatingBindingPayload(BaseModel): locator:str; start:int=Field(ge=0); end:int=Field(ge=0); selected_text:str=Field(default='',max_length=10000)
class AnswersPayload(BaseModel):
 answers:dict[str,Any]
 selected_stage_ids:list[str]|None=None
class DeleteFieldPayload(BaseModel):
 confirmed_dependencies:list[str]=Field(default_factory=list)
 acknowledge_logic_change:bool=False
class CopyQuestionsPayload(BaseModel):
 source_version_id:str
 field_ids:list[str]|None=None
class RequisiteSetPayload(BaseModel):
 name:str=Field(min_length=2,max_length=240)
 entries:list[dict[str,Any]]=Field(default_factory=list,max_length=100)
 revision:int|None=Field(default=None,ge=1)
class CandidateDecisionPayload(BaseModel):
 decision:str=Field(pattern=r'^(CONFIRMED|REJECTED)$')
class CandidateBatchPayload(BaseModel):
 candidate_ids:list[str]=Field(min_length=1,max_length=100)

def validate_field_payload(p):
 if p.field_type not in FIELD_TYPES: raise HTTPException(422,detail='Неподдерживаемый тип поля')
 if set(p.validation)-{'min_length','max_length','min','max','regex','character_set','allow_spaces','allow_hyphens'}: raise HTTPException(422,detail='Параметры проверки содержат неподдерживаемые правила')
 text_rules={'min_length','max_length','character_set','allow_spaces','allow_hyphens'}
 if p.field_type not in {'TEXT','MULTILINE_TEXT'} and set(p.validation)&text_rules:raise HTTPException(422,detail='Ограничения символов доступны только для текстового вопроса')
 for key in ('min_length','max_length'):
  if key in p.validation and (type(p.validation[key]) is not int or not 0<=p.validation[key]<=10000):raise HTTPException(422,detail='Длина ответа должна быть от 0 до 10000 символов')
 if p.validation.get('min_length',0)>p.validation.get('max_length',10000):raise HTTPException(422,detail='Минимальная длина не может быть больше максимальной')
 if p.validation.get('character_set','ANY') not in {'ANY','DIGITS','LETTERS','ALNUM'}:raise HTTPException(422,detail='Неизвестный набор допустимых символов')
 if any(key in p.validation and type(p.validation[key]) is not bool for key in ('allow_spaces','allow_hyphens')):raise HTTPException(422,detail='Разрешение пробелов и дефисов должно быть логическим')
 if 'regex' in p.validation:
  pattern=str(p.validation['regex'])
  if len(pattern)>200 or '(?' in pattern or re.search(r'\\[1-9]',pattern): raise HTTPException(422,detail='Регулярное выражение слишком сложное')
  try: re.compile(pattern)
  except re.error: raise HTTPException(422,detail='Некорректное регулярное выражение')
 if p.field_type in {'SINGLE_SELECT','MULTI_SELECT'}:
  if p.option_items:
   if not choices.validate_options(p.option_items): raise HTTPException(422,detail='Варианты должны иметь уникальные стабильные ключи и названия')
  elif p.field_type=='MULTI_SELECT' or not p.options or any(not str(x).strip() for x in p.options):
   raise HTTPException(422,detail='Добавьте варианты выбора')
  if p.allow_other and not p.option_items: raise HTTPException(422,detail='Для варианта «Иное» задайте структурированные варианты')
  if p.other_required and not p.allow_other: raise HTTPException(422,detail='Сначала разрешите вариант «Иное»')
 if p.calculated and p.field_type not in {'INTEGER','DECIMAL','MONEY','TEXT'}: raise HTTPException(422,detail='Этот тип поля нельзя вычислять')
 if p.calculated and p.field_type=='TEXT' and not p.text_expression: raise HTTPException(422,detail='Текстовому вычисляемому полю нужно выражение')
 if p.calculated and p.field_type!='TEXT' and not p.expression: raise HTTPException(422,detail='Вычисляемому полю нужна числовая формула')
 if p.field_type=='LIST':
  if set(p.item_config)-{'min_items','max_items','min_length','max_length','regex'}:raise HTTPException(422,detail='Некорректные настройки списка')
  if not 0<=int(p.item_config.get('min_items',0))<=int(p.item_config.get('max_items',20))<=100:raise HTTPException(422,detail='Пределы списка некорректны')
 if p.field_type=='COMPOSITE':
  _validate_components(p.components)
 try: ValueFormatter.validate(p.output_format)
 except CalculationError as exc: raise HTTPException(422,detail=str(exc))
 validate_default_value(p)
def validate_default_value(p):
 value=p.default_value
 if value is None:return
 if p.calculated:raise HTTPException(422,detail='Вычисляемому вопросу нельзя задать значение по умолчанию')
 kind=p.field_type
 if kind in {'TEXT','MULTILINE_TEXT','DATE'} and not isinstance(value,str):raise HTTPException(422,detail='Значение по умолчанию должно быть текстом')
 if kind=='INTEGER' and (not isinstance(value,int) or isinstance(value,bool)):raise HTTPException(422,detail='Значение по умолчанию должно быть целым числом')
 if kind in {'DECIMAL','MONEY'} and (not isinstance(value,(int,float)) or isinstance(value,bool)):raise HTTPException(422,detail='Значение по умолчанию должно быть числом')
 if kind=='BOOLEAN' and not isinstance(value,bool):raise HTTPException(422,detail='Значение по умолчанию должно быть «Да» или «Нет»')
 if kind=='SINGLE_SELECT' and not isinstance(value,dict) and not isinstance(value,str):raise HTTPException(422,detail='Выберите допустимый вариант по умолчанию')
 if kind=='MULTI_SELECT' and not isinstance(value,dict):raise HTTPException(422,detail='Выберите допустимые варианты по умолчанию')
 if kind=='LIST' and not isinstance(value,list):raise HTTPException(422,detail='Значение по умолчанию должно быть списком')
 if kind=='COMPOSITE' and not isinstance(value,dict):raise HTTPException(422,detail='Значение по умолчанию должно быть составным объектом')
 if message:=validate_answer(type('DefaultField',(),{'field_type':kind,'required':p.required,'config':field_config(p)})(),value):
  raise HTTPException(422,detail=f'Значение по умолчанию: {message}')
def validate_requisite_entries(entries):
 keys=[]
 for item in entries:
  if set(item)!={'key','label','value'} or not isinstance(item['key'],str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{1,79}',item['key']):raise HTTPException(422,detail='Некорректный ключ реквизита')
  if not isinstance(item['label'],str) or not 1<=len(item['label'].strip())<=160:raise HTTPException(422,detail='Укажите название реквизита')
  if not isinstance(item['value'],(str,int,float,bool)) or isinstance(item['value'],str) and len(item['value'])>2000:raise HTTPException(422,detail='Некорректное значение реквизита')
  keys.append(item['key'])
 if len(keys)!=len(set(keys)):raise HTTPException(422,detail='Ключи реквизитов должны быть уникальными')
def validate_default_source(p,s):
 source=p.default_source
 if source is None:return
 if set(source)!={'set_id','field_key','fallback'} or source['fallback'] not in {'NONE','FIXED'} or not isinstance(source['set_id'],str) or not isinstance(source['field_key'],str):raise HTTPException(422,detail='Некорректный источник предзаполнения')
 if p.calculated:raise HTTPException(422,detail='Вычисляемому вопросу нельзя назначить справочник')
 if source['fallback']=='FIXED' and p.default_value is None:raise HTTPException(422,detail='Укажите резервное фиксированное значение')
 item=s.get(RequisiteSet,source['set_id'])
 if not item or item.status!='ACTIVE':raise HTTPException(422,detail='Набор реквизитов недоступен')
 entry=next((entry for entry in item.entries if entry['key']==source['field_key']),None)
 if not entry:raise HTTPException(422,detail='Реквизит не найден в наборе')
 field=type('ReferenceField',(),{'field_type':p.field_type,'required':p.required,'config':field_config(p)})()
 if error:=validate_answer(field,entry['value']):raise HTTPException(422,detail=f'Значение реквизита не подходит вопросу: {error}')
def calculation_config(p): return {'calculated':p.calculated,'expression':p.expression,'precision':p.precision,'rounding':p.rounding,'output_format':p.output_format}
def field_config(p): return {'description':p.description,'group':p.group,'placeholder':p.placeholder,'placeholder_mode':p.placeholder_mode,'stage_ids':p.stage_ids,'validation':p.validation,'options':p.options,'option_items':p.option_items,'allow_other':p.allow_other,'other_required':p.other_required,'default_value':p.default_value,'default_source':p.default_source,'visible_when':p.visible_when,'required_when':p.required_when,'text_expression':p.text_expression,'item_config':p.item_config,'components':p.components,'separator':p.separator,**calculation_config(p)}
def canonical_group(name,fields):
 clean=' '.join(name.split()) or 'Основные сведения'
 return next((item.config['group'] for item in fields if ' '.join((item.config or {}).get('group','').split()).casefold()==clean.casefold()),clean)
def repeating_field_config(p): return {'description':p.description,'placeholder':p.placeholder,'validation':p.validation,'options':p.options,**calculation_config(p)}
def _validate_components(components,depth=1):
 if depth>4:raise HTTPException(422,detail='Вложенность составного поля не может превышать 4 уровня')
 keys=[x.get('key') for x in components]
 if not keys or len(keys)!=len(set(keys)) or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*',str(x)) for x in keys):raise HTTPException(422,detail='Компоненты должны иметь уникальные корректные ключи')
 allowed={'key','label','type','required','validation','components','separator'}
 if any(set(x)-allowed for x in components):raise HTTPException(422,detail='Компонент содержит неподдерживаемые настройки')
 for item in components:
  if item.get('type','TEXT') not in {'TEXT','DATE','INTEGER','DECIMAL','BOOLEAN','COMPOSITE'}:raise HTTPException(422,detail='Неподдерживаемый тип компонента')
  if item.get('type')=='COMPOSITE':_validate_components(item.get('components') or [],depth+1)
def _validate_composite(components,value):
 if not isinstance(value,dict):return 'Ожидалось составное значение'
 by_key={x['key']:x for x in components}
 if set(value)-set(by_key):return 'Составное значение содержит неизвестные компоненты'
 for key,item in by_key.items():
  current=value.get(key)
  if item.get('required') and current in (None,''):return f'Заполните «{item.get("label",key)}»'
  if current not in (None,'') and item.get('type')=='COMPOSITE':
   if error:=_validate_composite(item.get('components') or [],current):return f'«{item.get("label",key)}»: {error.lower()}'
  elif current not in (None,''):
   component_type=item.get('type',item.get('field_type','TEXT'))
   if component_type in {'TEXT','MULTILINE_TEXT','DATE'} and not isinstance(current,str):return f'«{item.get("label",key)}»: ожидалась строка'
   component=type('CompositeComponent',(),{'field_type':component_type,'config':{'validation':item.get('validation') or {}},'required':bool(item.get('required'))})()
   if error:=validate_answer(component,current):return f'«{item.get("label",key)}»: {error.lower()}'
 return None
def _render_composite(components,value,separator=', '):
 out=[]
 for item in components:
  current=value.get(item['key']) if isinstance(value,dict) else None
  if current in (None,''):continue
  out.append(_render_composite(item.get('components') or [],current,item.get('separator',', ')) if item.get('type')=='COMPOSITE' else ('Да' if current is True else 'Нет' if current is False else str(current)))
 return separator.join(out)
def validate_repeating_field_payload(p):
 if p.field_type not in FIELD_TYPES: raise HTTPException(422,detail='Неподдерживаемый тип поля строки')
 if set(p.validation)-{'min_length','max_length','min','max','regex'}: raise HTTPException(422,detail='Параметры проверки содержат неподдерживаемые правила')
 if p.field_type=='SINGLE_SELECT' and (not p.options or any(not str(x).strip() for x in p.options)): raise HTTPException(422,detail='Добавьте варианты выбора')
 if p.calculated and (p.field_type not in {'INTEGER','DECIMAL','MONEY'} or not p.expression): raise HTTPException(422,detail='Вычисляемому полю строки нужна числовая формула')
 try: ValueFormatter.validate(p.output_format)
 except CalculationError as exc: raise HTTPException(422,detail=str(exc))
 if 'regex' in p.validation:
  pattern=str(p.validation['regex'])
  if len(pattern)>200 or '(?' in pattern or re.search(r'\\[1-9]',pattern): raise HTTPException(422,detail='Регулярное выражение слишком сложное')
  try: re.compile(pattern)
  except re.error: raise HTTPException(422,detail='Некорректное регулярное выражение')
def validate_condition_schema(fields):
 try: ConditionEngine.validate_schema(fields)
 except ConditionConfigurationError as exc: raise HTTPException(422,detail=f'Некорректные условия анкеты: {exc}')
def _references_question(value,key):
 if isinstance(value,dict):
  if value.get('source') in {'ROW_FIELD','ROW_CALCULATED'} or value.get('operation') in {'SUM','COUNT','MIN','MAX'}:return False
  return value.get('field_key')==key or any(_references_question(item,key) for item in value.values())
 if isinstance(value,list):return any(_references_question(item,key) for item in value)
 return False
def _prune_question_condition(node,key):
 """Remove a referenced leaf and collapse groups without changing surviving branches."""
 if node is None:return None
 if node.get('field_key')==key:return None
 operator=node.get('operator')
 if operator in {'AND','OR'}:
  children=[item for child in node['conditions'] if (item:=_prune_question_condition(child,key)) is not None]
  return {**node,'conditions':children} if len(children)>1 else children[0] if children else None
 if operator=='NOT':
  child=_prune_question_condition(node['condition'],key)
  return {**node,'condition':child} if child is not None else None
 if operator in {'ALWAYS','NEVER'} and 'previous_condition' in node:
  previous=_prune_question_condition(node['previous_condition'],key)
  return {**node,'previous_condition':previous} if previous is not None else {'operator':operator}
 return node
def _complex_question_condition(node):
 if not isinstance(node,dict):return False
 return node.get('operator') in {'AND','OR','NOT'} or any(_complex_question_condition(value) for value in node.values() if isinstance(value,dict)) or any(_complex_question_condition(item) for value in node.values() if isinstance(value,list) for item in value)
def question_dependencies(field,version,s):
 result=[];schema=s.get(QuestionnaireSchema,field.schema_id)
 for binding in s.query(DocumentBinding).filter_by(template_version_id=version.id).all():
  if binding.field_id==field.id or binding.binding_key==field.field_key:result.append({'kind':'binding','label':f'Привязка Word: «{binding.selected_text[:80]}»','id':binding.id})
 for other in s.query(QuestionnaireField).filter_by(schema_id=schema.id).all():
  if other.id==field.id:continue
  cfg=other.config or {}
  for name in ('visible_when','required_when','document_condition'):
   if _references_question(cfg.get(name),field.field_key):result.append({'kind':'question','label':f'Условие вопроса «{other.label}» ({name})','id':f'{other.id}:{name}','complex':_complex_question_condition(cfg[name])})
  if any(_references_question(cfg.get(name),field.field_key) for name in ('expression','text_expression')):result.append({'kind':'calculation','label':f'Вычисление вопроса «{other.label}» станет обычным полем','id':other.id,'complex':True})
 for region in s.query(ConditionalDocumentRegion).filter_by(template_version_id=version.id).all():
  if _references_question(region.include_when,field.field_key):result.append({'kind':'region','label':f'Условная область «{region.region_key}»: будет всегда включена','id':region.id,'complex':_complex_question_condition(region.include_when)})
 for group in s.query(RepeatingGroup).filter_by(template_version_id=version.id).all():
  if _references_question((group.config or {}).get('visible_when'),field.field_key):result.append({'kind':'group','label':f'Условие повторяемой группы «{group.name}»','id':group.id,'complex':_complex_question_condition((group.config or {})['visible_when'])})
  for row_field in s.query(RepeatingGroupField).filter_by(group_id=group.id).all():
   cfg=row_field.config or {}
   if _references_question(cfg.get('visible_when'),field.field_key):result.append({'kind':'row_field','label':f'Условие поля группы «{row_field.label}»','id':f'{row_field.id}:visible_when','complex':_complex_question_condition(cfg['visible_when'])})
   if any(_references_question(cfg.get(name),field.field_key) for name in ('expression','text_expression')):result.append({'kind':'row_calculation','label':f'Вычисление поля группы «{row_field.label}» станет обычным полем','id':row_field.id,'complex':True})
 for mapping in s.query(ContractProductFieldMapping).filter_by(target_field_id=field.id).all():result.append({'kind':'product','label':'Сопоставление вопроса с договорным продуктом','id':mapping.id})
 return result
def validate_answer(field,value):
 if value in (None,''):
  return 'Обязательное поле' if field.required else None
 cfg=field.config or {}; rules=cfg.get('validation') or {}; kind=field.field_type
 try:
  if kind in {'TEXT','MULTILINE_TEXT'}:
   if not isinstance(value,str):return 'Ожидался текст'
   text=value
   if rules.get('min_length') is not None and len(text)<int(rules['min_length']): return f'Минимум {rules["min_length"]} символов'
   if rules.get('max_length') is not None and len(text)>int(rules['max_length']): return f'Максимум {rules["max_length"]} символов'
   charset=rules.get('character_set','ANY')
   if charset!='ANY' and any(not ((char==' ' and rules.get('allow_spaces')) or (char=='-' and rules.get('allow_hyphens')) or (charset=='DIGITS' and '0'<=char<='9') or (charset=='LETTERS' and char.isalpha()) or (charset=='ALNUM' and (char.isalpha() or '0'<=char<='9'))) for char in text):return {'DIGITS':'Допустимы только цифры','LETTERS':'Допустимы только буквы','ALNUM':'Допустимы только буквы и цифры'}[charset]+(' с пробелами' if rules.get('allow_spaces') else '')+(' и дефисами' if rules.get('allow_hyphens') else '')
   if rules.get('regex') and not re.fullmatch(str(rules['regex']),text): return 'Значение не соответствует требуемому формату'
  elif kind=='INTEGER': number=Decimal(int(value))
  elif kind in {'DECIMAL','MONEY'}: number=Decimal(str(value).replace(',','.'))
  elif kind=='DATE': date.fromisoformat(str(value))
  elif kind=='BOOLEAN' and not isinstance(value,bool): return 'Выберите да или нет'
  elif kind in {'SINGLE_SELECT','MULTI_SELECT'}:
   if cfg.get('option_items'): return choices.validate_answer(value,cfg,kind=='MULTI_SELECT')
   if kind=='SINGLE_SELECT' and value not in cfg.get('options',[]): return 'Выберите значение из списка'
  elif kind=='LIST':
   if not isinstance(value,list) or any(not isinstance(x,str) for x in value):return 'Ожидался список строк'
   item=cfg.get('item_config') or {};minimum=int(item.get('min_items',0));maximum=int(item.get('max_items',20))
   if len(value)<minimum or len(value)>maximum:return f'Количество элементов должно быть от {minimum} до {maximum}'
   if any(not x.strip() or len(x)>int(item.get('max_length',500)) for x in value):return 'Проверьте элементы списка'
   if item.get('regex') and any(not re.fullmatch(str(item['regex']),x) for x in value):return 'Элемент списка не соответствует формату'
  elif kind=='COMPOSITE':
   if error:=_validate_composite(cfg.get('components',[]),value):return error
  if kind in {'INTEGER','DECIMAL','MONEY'}:
   if rules.get('min') is not None and number<Decimal(str(rules['min'])): return f'Значение не меньше {rules["min"]}'
   if rules.get('max') is not None and number>Decimal(str(rules['max'])): return f'Значение не больше {rules["max"]}'
 except (ValueError,TypeError,InvalidOperation): return 'Некорректный формат значения'
 return None
def render_value(field,value):
 if value in (None,''): return ''
 if field.field_type=='BOOLEAN': return 'Да' if value else 'Нет'
 if field.field_type in {'SINGLE_SELECT','MULTI_SELECT'} and (field.config or {}).get('option_items'):
  return choices.render(value,field.config or {})
 if field.field_type=='LIST':
  config=field.config or {};numbering=config.get('numbering')
  if numbering:
   start=int(numbering.get('start',1));item_prefix=str(numbering.get('item_prefix','№ '));name_separator=str(numbering.get('name_separator',' — '))
   return str(numbering.get('prefix',''))+str(config.get('separator','; ')).join(f'{item_prefix}{start+i}{name_separator}{item}' for i,item in enumerate(value)) if value else ''
  return config.get('separator','; ').join(str(x) for x in value)
 if field.field_type=='COMPOSITE':
  cfg=field.config or {}
  template=cfg.get('output_template')
  if template:
   from string import Formatter
   components={item['key'] for item in cfg.get('components',[])}
   keys=[]
   for literal,key,spec,conversion in Formatter().parse(template):
    if key is not None:
     if key not in components or spec or conversion:
      raise ValueError('Недопустимый компонент шаблона вывода')
     keys.append(key)
   if not keys:
    raise ValueError('Шаблон вывода не содержит компонентов')
   if not isinstance(value,dict):
    raise ValueError('Ожидалось составное значение')
   if any(value.get(key) in (None,'') for key in keys):
    raise ValueError('Не заполнены компоненты шаблона вывода')
   formatted=dict(value)
   for item in cfg.get('components',[]):
    key=item['key']
    if item.get('type')=='DATE' and formatted.get(key):
     from datetime import date as date_type
     formatted[key]=date_type.fromisoformat(str(formatted[key])).strftime('%d.%m.%Y')
   return template.format_map(formatted)
  return _render_composite(cfg.get('components',[]),value,cfg.get('separator',', '))
 return str(value)
def schema_for(version_id,s,create=False,u=None):
 x=s.query(QuestionnaireSchema).filter_by(template_version_id=version_id).order_by(QuestionnaireSchema.schema_version.desc()).first()
 if not x and create: x=QuestionnaireSchema(template_version_id=version_id,created_by_id=u.id); s.add(x); s.flush()
 return x
def stage_out(x): return {'id':x.id,'name':x.name,'description':x.description,'position':x.position,'status':x.status}
def version_stages(version_id,s,active=False):
 query=s.query(ContractStage).filter_by(template_version_id=version_id)
 if active:query=query.filter_by(status='ACTIVE')
 return query.order_by(ContractStage.position,ContractStage.id).all()
def validate_stage_ids(version_id,ids,s,active=False):
 if len(ids)!=len(set(ids)):raise HTTPException(422,detail='Этапы не должны повторяться')
 known={x.id for x in version_stages(version_id,s,active)}
 if set(ids)-known:raise HTTPException(422,detail='Этап не существует или неактивен')
 return ids
def stage_applies(config,selected,has_stages):
 if not has_stages:return True
 assigned=(config or {}).get('stage_ids') or []
 return not assigned or bool(set(assigned)&set(selected))
def stage_fields(fields,selected,has_stages):
 return [x for x in fields if stage_applies(x.config,selected,has_stages)]
def stage_groups(groups,selected,has_stages):
 return [x for x in groups if stage_applies(x.config,selected,has_stages)]
def draft_stage_order(d,s):
 # The pinned template version owns the sequence, including legacy partial drafts.
 return version_stages(d.template_version_id,s,True)
def draft_status(d,s):
 # Legacy intermediate generations may have persisted GENERATED for a partial selection.
 if d.status=='GENERATED' and any(stage.id not in (d.completed_stage_ids or []) for stage in draft_stage_order(d,s)):return 'DRAFT'
 return d.status
def editable_stage_scope(d,s):
 ordered=draft_stage_order(d,s)
 current=next((index for index,stage in enumerate(ordered) if stage.id not in (d.completed_stage_ids or [])),len(ordered)-1)
 return [stage.id for stage in ordered[:current+1]]
def owning_stage(item,ordered):
 assigned=set((item.config or {}).get('stage_ids') or [])
 return next((stage.id for stage in ordered if not assigned or stage.id in assigned),None)
def locked_draft(s,id,u):
 d=own_draft(id,u,s)
 return s.query(DocumentDraft).filter_by(id=d.id).with_for_update().populate_existing().one()
def check_stage_answer_changes(d,v,s,updates):
 active=version_stages(v.id,s,True)
 if not active:return
 ordered=draft_stage_order(d,s);completed=set(d.completed_stage_ids or [])
 current=next((stage.id for stage in ordered if stage.id not in completed),None)
 schema=schema_for(v.id,s)
 fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
 groups=s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all()
 owners={item.field_key:owning_stage(item,ordered) for item in fields}
 owners.update({item.group_key:owning_stage(item,ordered) for item in groups})
 for key,value in updates.items():
  if key not in owners or (d.answers or {}).get(key)==value:continue
  owner=owners[key]
  if owner is None:raise HTTPException(409,detail=f'Ответ «{key}» относится к невыбранному этапу')
  if owner in completed:raise HTTPException(409,detail=f'Ответ «{key}» относится к завершённому этапу и заблокирован')
  if owner!=current:raise HTTPException(409,detail=f'Ответ «{key}» можно изменить только на текущем этапе')
def stage_progress(d,v,s):
 ordered=draft_stage_order(d,s);completed=set(d.completed_stage_ids or [])
 current=next((stage.id for stage in ordered if stage.id not in completed),None)
 return [{'id':stage.id,'name':stage.name,'position':stage.position,'state':'COMPLETED' if stage.id in completed else 'IN_PROGRESS' if stage.id==current else 'NOT_STARTED'} for stage in ordered]
def stage_selection_frozen(d,s):
 return bool(d.completed_stage_ids or s.query(DraftStageEvent.id).filter_by(draft_id=d.id,event_type='COMPLETED').first())
def schema_out(x,s): return {'id':x.id,'title':x.title,'status':x.status,'condition_schema_version':x.condition_schema_version,'calculation_schema_version':x.calculation_schema_version,'stages':[stage_out(stage) for stage in version_stages(x.template_version_id,s)],'fields':[field_out(f) for f in s.query(QuestionnaireField).filter_by(schema_id=x.id).order_by(QuestionnaireField.position).all()],'repeating_groups':[repeating_group_out(g,s) for g in s.query(RepeatingGroup).filter_by(template_version_id=x.template_version_id,status='ACTIVE').order_by(RepeatingGroup.position).all()]}
def calculation_groups(version_id,s):
 groups=s.query(RepeatingGroup).filter_by(template_version_id=version_id,status='ACTIVE').order_by(RepeatingGroup.position).all()
 for group in groups: group.fields=s.query(RepeatingGroupField).filter_by(group_id=group.id).order_by(RepeatingGroupField.position).all()
 return groups
def validate_calculations(version_id,s):
 schema=schema_for(version_id,s); fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
 try: CalculationEngine.validate(fields,calculation_groups(version_id,s))
 except CalculationError as exc: raise HTTPException(422,detail=f'Некорректные вычисления: {exc}')
def calculation_availability_warnings(fields):
 by_key={field.field_key:field for field in fields};warnings=[]
 def references(expression):
  if isinstance(expression,list):
   for item in expression:yield from references(item)
  elif isinstance(expression,dict):
   if expression.get('source') in {'FIELD','CALCULATED'} or 'field_key' in expression and 'format' in expression:yield expression['field_key']
   for key in ('operands','parts','then','else'):yield from references(expression.get(key))
 for field in fields:
  cfg=field.config or {}
  if not cfg.get('calculated'):continue
  for key in set(references(cfg.get('text_expression') if field.field_type=='TEXT' else cfg.get('expression'))):
   source=by_key.get(key)
   if not source:continue # validate_calculations blocks missing sources
   source_cfg=source.config or {};target_stages=set(cfg.get('stage_ids') or []);source_stages=set(source_cfg.get('stage_ids') or [])
   stage_risk=bool(source_stages) and (not target_stages or not target_stages.issubset(source_stages))
   visibility_risk=source_cfg.get('visible_when') is not None and cfg.get('visible_when')!=source_cfg.get('visible_when')
   if stage_risk or visibility_risk:
    reason='этапы' if stage_risk else 'условия видимости'
    warnings.append(f'Вычисляемый вопрос «{field.label}» может использовать неактивный источник «{source.label}» ({key}): проверьте {reason}')
 return warnings
def calculated_document_values(version_id,s,fields,answers,selected_stage_ids=None,has_stages=False):
 groups=calculation_groups(version_id,s); legal_fields=stage_fields(fields,selected_stage_ids or [],has_stages); legal_groups=stage_groups(groups,selected_stage_ids or [],has_stages); active_keys={x.field_key for x in ConditionEngine.active_fields(legal_fields,answers)}; active_groups={x.group_key for x in legal_groups if group_is_active(x,legal_fields,answers)}
 try:
  CalculationEngine.validate(fields,groups)
  calculated,repeated=CalculationEngine.calculate(fields,groups,answers,active_keys,active_groups)
  return legal_groups,calculated,repeated
 except CalculationError as exc: raise HTTPException(422,detail=f'Ошибка вычисления: {exc}')
def formatted_bindings(bindings,values,fields=None):
 by_id={x.id:x for x in (fields or [])}
 result={}
 for binding in bindings:
  cfg=binding.format_config or {}; value=values.get(binding.binding_key,''); field=by_id.get(binding.field_id)
  structured_choice=field and field.field_type in {'SINGLE_SELECT','MULTI_SELECT'} and (field.config or {}).get('option_items')
  if cfg.get('format')=='VALUE_MAPPING':
   key=choices.selected(value)[0] if structured_choice and choices.selected(value) else value
   options=cfg.get('options') or {};mapped=options.get('value_map') or {};snapshot=options.get('option_labels') or {};current=binding_option_labels(field) if field else {}
   approved=isinstance(key,str) and key in mapped and (key not in snapshot or snapshot[key]==current.get(key))
   result[binding.id]=mapped[key] if approved else choices.render(value,field.config or {}) if structured_choice else str(value or '')
  else:result[binding.id]=choices.render(value,field.config or {},genitive=cfg.get('format')=='GENITIVE') if structured_choice else render_value(field,value) if field and cfg.get('format','RAW')=='RAW' and (field.field_type in {'BOOLEAN','COMPOSITE'} or (field.field_type=='LIST' and cfg.get('render_list'))) else ValueFormatter.format(value,cfg.get('format','RAW'),cfg.get('options') or {})
 return result
def validate_active_answers(fields,answers):
 errors={}
 for field in fields:
  if (field.config or {}).get('calculated'): continue
  state=ConditionEngine.field_state(field,answers)
  if not state['visible']: continue
  value=answers.get(field.field_key)
  if state['required'] and (value in (None,'') or (field.field_type in {'SINGLE_SELECT','MULTI_SELECT'} and isinstance(value,dict) and not choices.selected(value))): errors[field.field_key]='Обязательное поле'
  elif value not in (None,'') and (error:=validate_answer(field,value)): errors[field.field_key]=error
 return errors
def condition_answers(fields,answers):
 """Hidden answers stay persisted, but are absent for legal-block decisions."""
 visible={x.field_key for x in ConditionEngine.active_fields(fields,answers)}
 return {key:value for key,value in answers.items() if key in visible}
def group_is_active(group,questionnaire_fields,answers):
 condition=(group.config or {}).get('visible_when')
 return ConditionEngine.evaluate(condition,condition_answers(questionnaire_fields,answers))
def validate_repeating_answers(groups,s,questionnaire_fields,answers,complete=True):
 errors={}
 for group in groups:
  items=answers.get(group.group_key,[]); active=group_is_active(group,questionnaire_fields,answers)
  if not active: continue
  if not isinstance(items,list): errors[group.group_key]=f'«{group.name}»: данные должны быть списком записей'; continue
  if len(items)>group.max_items: errors[group.group_key]=f'«{group.name}»: можно добавить не больше {group.max_items} записей'; continue
  minimum=max(group.min_items,1 if group.required else 0)
  if complete and active and len(items)<minimum: errors[group.group_key]=f'«{group.name}»: добавьте минимум {minimum} записей'; continue
  fields=s.query(RepeatingGroupField).filter_by(group_id=group.id).order_by(RepeatingGroupField.position).all(); known={x.field_key:x for x in fields}; ids=set()
  for index,item in enumerate(items,1):
   if not isinstance(item,dict): errors[group.group_key]=f'«{group.name}», запись № {index}: повреждённый формат'; break
   item_id=item.get('_id')
   if not isinstance(item_id,str) or not item_id or len(item_id)>100 or item_id in ids: errors[group.group_key]=f'«{group.name}», запись № {index}: не удалось определить запись'; break
   ids.add(item_id)
   if set(item)-set(known)-{'_id'}: errors[group.group_key]=f'«{group.name}», запись № {index}: найдены неизвестные поля'; break
   if any(k in item and (f.config or {}).get('calculated') for k,f in known.items()): errors[group.group_key]=f'«{group.name}», запись № {index}: вычисляемые поля нельзя изменять'; break
   if not active: continue
   for field in fields:
    if (field.config or {}).get('calculated'): continue
    value=item.get(field.field_key)
    if complete and field.required and value in (None,''): errors[group.group_key]=f'«{group.name}», запись № {index}: заполните поле «{field.label}»'; break
    if value not in (None,'') and (message:=validate_answer(field,value)): errors[group.group_key]=f'«{group.name}», запись № {index}, поле «{field.label}»: {message.lower()}'; break
   if group.group_key in errors: break
 return errors
def validate_bindings(v,s):
 path=safe_source(v);preview=adapter.preview(path);allow_formtext=not _form_protected(path)
 if preview['structure_fingerprint']!=v.structure_fingerprint: raise HTTPException(409,detail='DOCX изменился после создания версии')
 nodes={x['locator']:x for x in preview['nodes']}; occupied={}; roots={}; bindings=s.query(DocumentBinding).filter_by(template_version_id=v.id,status='ACTIVE').all()
 for b in bindings:
  loc=b.locator or {}; node=nodes.get(loc.get('node')); start,end=loc.get('text_start'),loc.get('text_end')
  if not node or loc.get('part')!=node['part'] or loc.get('structure_fingerprint')!=v.structure_fingerprint: raise HTTPException(422,detail=f'Привязка «{b.binding_key}» устарела')
  if not isinstance(start,int) or not isinstance(end,int) or start<0 or end>len(node['text']) or node['text'][start:end]!=b.selected_text: raise HTTPException(422,detail=f'Диапазон привязки «{b.binding_key}» повреждён')
  ranges=occupied.setdefault(node['locator'],[])
  if any(start<e and end>s0 for s0,e in ranges): raise HTTPException(422,detail='Диапазоны привязок пересекаются')
  ranges.append((start,end))
  try:
   part=node['part']
   if part not in roots: roots[part]=_part_root(path,part)
   replace_range(copy.deepcopy(paragraph_for(roots[part],node['locator'])),start,end,'ПРОВЕРКА',allow_formtext)
  except (ValueError,IndexError,KeyError) as exc:
   field=s.get(QuestionnaireField,b.field_id) if b.field_id else None
   label=field.label if field else b.binding_key
   fragment=b.selected_text[:100] or node['text'][max(0,start-30):min(len(node['text']),end+30)]
   advice=' Выделите обычный текст либо отображаемый результат поддерживаемого FILLIN; код и неизвестные поля Word изменять нельзя.' if 'поля Word' in str(exc) or 'поле Word' in str(exc) else ' Проверьте выделенный фрагмент в исходном DOCX.'
   raise HTTPException(422,detail=f'Привязка вопроса «{label}» (фрагмент «{fragment}», ключ {b.binding_key}) не может быть применена: {exc}.{advice}')
 return bindings
def _element_hash(node): return hashlib.sha256(ET.tostring(node,encoding='utf-8')).hexdigest()
def _part_root(path,part):
 with zipfile.ZipFile(path) as z: return ET.fromstring(z.read(part))
def _form_protected(path):
 with zipfile.ZipFile(path) as archive:
  if 'word/settings.xml' in archive.namelist():
   settings=ET.fromstring(archive.read('word/settings.xml'))
   for protection in settings.findall('.//w:documentProtection',NS):
    if protection.get(f'{{{WORD_NS}}}enforcement','1').lower() not in {'0','false','off'}:return True
  document=ET.fromstring(archive.read('word/document.xml'))
  return any(node.get(f'{{{WORD_NS}}}val','1').lower() not in {'0','false','off'} for node in document.findall('.//w:formProt',NS))
def _body(root): return root.find('w:body',NS) if root.tag.endswith('document') else root
def _unsafe(node):
 names=('fldChar','instrText','drawing','pict','object','bookmarkStart','bookmarkEnd')
 return next((name for name in names if node.find(f'.//w:{name}',NS) is not None),None)
def _safe_text_range_around_word_fields(paragraph,start,end):
 """Whether a range can be replaced without flattening a Word field."""
 try:return not _word_range_plan(paragraph,start,end)
 except ValueError:return False
def _formtext_metadata_error(children):
 if not children:return None
 if len(children)!=1 or children[0].tag!=f'{{{WORD_NS}}}ffData':return 'FORMTEXT содержит неподдерживаемые служебные данные'
 ffdata=children[0];allowed={'name','enabled','helpText','statusText','tabIndex','textInput'}
 if any(child.tag.rsplit('}',1)[-1] not in allowed for child in ffdata):return 'FORMTEXT содержит управляющие действия или неподдерживаемый тип формы'
 inputs=ffdata.findall('./w:textInput',NS)
 if len(inputs)!=1:return 'FORMTEXT не содержит единственного текстового ввода'
 allowed_input={'type','default','maxLength','format'}
 if any(child.tag.rsplit('}',1)[-1] not in allowed_input for child in inputs[0]):return 'FORMTEXT содержит неподдерживаемые настройки ввода'
 input_type=inputs[0].find('./w:type',NS)
 if input_type is not None and input_type.get(f'{{{WORD_NS}}}val','regular')!='regular':return 'FORMTEXT использует нетекстовый тип ввода'
 format_node=inputs[0].find('./w:format',NS)
 if format_node is not None and format_node.get(f'{{{WORD_NS}}}val',''):return 'FORMTEXT использует форматирование Word, которое нельзя безопасно сохранить'
 return None
def _bookmarks_well_nested(paragraph):
 stack=[];opened=set()
 for node in paragraph.iter():
  local=node.tag.rsplit('}',1)[-1]
  if local not in {'bookmarkStart','bookmarkEnd'}:continue
  identifier=node.get(f'{{{WORD_NS}}}id')
  if identifier is None:return False
  if local=='bookmarkStart':
   if identifier in opened:return False
   opened.add(identifier);stack.append(identifier)
  elif identifier in stack:
   if stack[-1]!=identifier:return False
   stack.pop()
 return True
def _word_range_plan(paragraph,start,end,allow_formtext=True):
 """List supported field markers to flatten in the output, leaving text offsets intact.

 The selection is interpreted in the same w:t coordinates as DocxXmlAdapter.
 Ordinary text around a field is replaced exactly as selected; field code is
 never used as display text. Unsupported or malformed fields fail closed.
 """
 if start<0 or end<start:raise ValueError('Некорректные границы выделения')
 position=0;field=None;stack=[];markers=[];parents={child:parent for parent in paragraph.iter() for child in parent}
 for element in paragraph.iter():
  local=element.tag.rsplit('}',1)[-1]
  if local=='fldChar':
   kind=element.get(f'{{{WORD_NS}}}fldCharType')
   if kind=='begin':
    if field is not None:field['valid']=False;stack.append(field)
    field={'code':[],'markers':[element],'begin':position,'result_start':None,'valid':not stack,'begin_children':list(element)}
   elif kind=='separate':
    if field is None:
     if start<position<end:raise ValueError('Выделение пересекает повреждённое поле Word')
    else:
     if field['result_start'] is not None or list(element):field['valid']=False
     field['result_start']=position;field['markers'].append(element)
   elif kind=='end':
    if field is None:
     if start<position<end:raise ValueError('Выделение пересекает повреждённое поле Word')
    else:
     touched=start<position and end>field['begin']
     if touched:
      code=''.join(field['code'])
      if not field['valid'] or list(element) or field['result_start'] is None or field['result_start']==position:
       raise ValueError('Поле Word не содержит безопасного отображаемого результата')
      if re.match(r'^\s*FILLIN(?:\s|$)',code,re.I):
       if field['begin_children']:raise ValueError('FILLIN содержит неподдерживаемые служебные данные')
      elif re.match(r'^\s*FORMTEXT(?:\s|$)',code,re.I):
       if not allow_formtext:raise ValueError('FORMTEXT в защищённой форме нельзя преобразовать в текст')
       if error:=_formtext_metadata_error(field['begin_children']):raise ValueError(error)
       if not _bookmarks_well_nested(paragraph):raise ValueError('Закладки Word вложены некорректно; FORMTEXT нельзя безопасно преобразовать')
      else:
       raise ValueError('Выделение затрагивает неподдерживаемый тип поля Word')
      markers.extend((*field['markers'],element))
     field=stack.pop() if stack else None
   elif start<position<end:raise ValueError('Выделение пересекает повреждённое поле Word')
  elif local=='instrText':
   if field is None:
    if start<position<end:raise ValueError('Выделение пересекает код поля Word вне поддерживаемой структуры')
   elif field['result_start'] is not None:field['valid']=False
   else:field['code'].append(element.text or '');field['markers'].append(element)
  elif local=='t':
   if field is not None and field['result_start'] is None:field['valid']=False
   ancestor=parents.get(element)
   while ancestor is not None and ancestor is not paragraph:
    if ancestor.tag==f'{{{WORD_NS}}}fldSimple' and start<position+len(element.text or '') and end>position:
     raise ValueError('Выделение затрагивает неподдерживаемый тип поля Word')
    ancestor=parents.get(ancestor)
   position+=len(element.text or '')
  elif local in {'drawing','pict','object','tab','br'}:
   if start<position<end:raise ValueError('Выделение пересекает нетекстовый элемент Word')
   if field is not None:field['valid']=False
  elif field is not None and local in {'fldSimple','delText','sdt'}:
   field['valid']=False
 if field is not None and start<position and end>field['begin']:
  raise ValueError('Выделение пересекает незавершённое поле Word')
 if start==end==0 and position==0 and paragraph.find('.//w:fldChar',NS) is not None:
  raise ValueError('Пустой результат поля Word нельзя заменить как пустую ячейку')
 return markers
def _table_parts(locator):
 match=re.fullmatch(r'(.+)#/tbl\[(\d+)\]/tr\[(\d+)\]/tc\[(\d+)\]/p\[(\d+)\]',locator)
 return (match.group(1),*map(int,match.groups()[1:])) if match else None
def _top_paragraph(locator):
 match=re.fullmatch(r'(.+)#/p\[(\d+)\]',locator)
 return (match.group(1),int(match.group(2))) if match else None
def _structural_element(root,locator):
 part,path=locator.split('#/',1);body=_body(root)
 if match:=re.fullmatch(r'p\[(\d+)\]',path):return body.findall('./w:p',NS)[int(match.group(1))-1]
 if match:=re.fullmatch(r'tbl\[(\d+)\]/tr\[(\d+)\]',path):return body.findall('./w:tbl',NS)[int(match.group(1))-1].findall('./w:tr',NS)[int(match.group(2))-1]
 raise ValueError('Блок поддерживает только абзацы и строки таблицы')
def _ordered_structural_units(root,part):
 body=_body(root);units=[];paragraph_number=table_number=0
 for child in body:
  if child.tag==f'{{{WORD_NS}}}p':
   paragraph_number+=1;units.append((f'{part}#/p[{paragraph_number}]',child))
  elif child.tag==f'{{{WORD_NS}}}tbl':
   table_number+=1
   for row_number,row in enumerate(child.findall('./w:tr',NS),1):units.append((f'{part}#/tbl[{table_number}]/tr[{row_number}]',row))
 return units
def _block_unit(locator):
 if _top_paragraph(locator):return locator
 if parsed:=_table_parts(locator):return f'{parsed[0]}#/tbl[{parsed[1]}]/tr[{parsed[2]}]'
 if re.fullmatch(r'.+#/tbl\[\d+\]/tr\[\d+\]',locator):return locator
 return None
def _paragraph_text(node): return ''.join(x.text or '' for x in node.findall('.//w:t',NS))
def _span(cell):
 node=cell.find('./w:tcPr/w:gridSpan',NS);return int(node.get(f'{{{WORD_NS}}}val','1')) if node is not None else 1
def _column_layout(table,column):
 grid=table.find('./w:tblGrid',NS);columns=grid.findall('./w:gridCol',NS) if grid is not None else []
 if not columns or column<1 or column>len(columns):raise ValueError('В таблице отсутствует корректный tblGrid')
 for row in table.findall('./w:tr',NS):
  cursor=1;hit=None
  for cell in row.findall('./w:tc',NS):
   span=_span(cell)
   if cursor<=column<cursor+span:hit=(cell,cursor,span);break
   cursor+=span
  if hit is None:raise ValueError('Строка не согласована с tblGrid')
  if hit[0].find('./w:tcPr/w:vMerge',NS) is not None:raise ValueError('Колонка пересекает вертикально объединённые ячейки')
 return columns
def _remove_table_column(table,column):
 columns=_column_layout(table,column);removed=columns[column-1];width=int(removed.get(f'{{{WORD_NS}}}w','0') or 0);neighbor=columns[column-2] if column>1 else (columns[1] if len(columns)>1 else None)
 if neighbor is not None and width:neighbor.set(f'{{{WORD_NS}}}w',str(int(neighbor.get(f'{{{WORD_NS}}}w','0') or 0)+width))
 table.find('./w:tblGrid',NS).remove(removed)
 for row in table.findall('./w:tr',NS):
  cursor=1
  for cell in row.findall('./w:tc',NS):
   span=_span(cell)
   if cursor<=column<cursor+span:
    if span==1:row.remove(cell)
    else:
     node=cell.find('./w:tcPr/w:gridSpan',NS)
     if span==2:cell.find('./w:tcPr',NS).remove(node)
     else:node.set(f'{{{WORD_NS}}}val',str(span-1))
    break
   cursor+=span
def _resolve_region(path,p:RegionPayload,structure_fingerprint):
 if p.region_type not in REGION_TYPES: raise ValueError('Неподдерживаемый тип условной области')
 preview=adapter.preview(path); nodes={x['locator']:x for x in preview['nodes']}; source=nodes.get(p.start_locator)
 if not source: raise ValueError('Начало области не найдено в исходном DOCX')
 part=source['part']; root=_part_root(path,part); body=_body(root); targets=[]; locator={'locator_version':2,'structure_fingerprint':structure_fingerprint,'part':part,'region_type':p.region_type}
 if p.region_type=='CONDITIONAL_RUN':
  if p.start is None or p.end is None or not p.selected_text: raise ValueError('Выделите текст условного фрагмента')
  adapter.get_structural_locator(path,adapter.select_range(path,p.start_locator,p.start,p.end,p.selected_text)); node=paragraph_for(root,p.start_locator); targets=[node]; locator.update({'node':p.start_locator,'nodes':[p.start_locator],'text_start':p.start,'text_end':p.end,'element_hash':_element_hash(node)})
 elif p.region_type=='CONDITIONAL_PARAGRAPH':
  node=paragraph_for(root,p.start_locator); targets=[node]; locator.update({'node':p.start_locator,'nodes':[p.start_locator],'element_hash':_element_hash(node)})
 elif p.region_type=='CONDITIONAL_PARAGRAPH_GROUP':
  start=_block_unit(p.start_locator);end=_block_unit(p.end_locator or '')
  if not start or not end or not nodes.get(p.end_locator) or p.end_locator.split('#/',1)[0]!=part:raise ValueError('Выберите начальный абзац или строку и конечный абзац или строку одной части Word')
  units=_ordered_structural_units(root,part);indexes={key:index for index,(key,_) in enumerate(units)}
  if start not in indexes or end not in indexes:raise ValueError('Границы блока устарели')
  if indexes[end]<indexes[start]:raise ValueError('Конец блока должен находиться после начала')
  selected=units[indexes[start]:indexes[end]+1];locators=[key for key,_ in selected];targets=[element for _,element in selected]
  selected_set=set(locators);whole_tables=[]
  for key,row in selected:
   if '/tr[' not in key:continue
   table_no=int(re.search(r'/tbl\[(\d+)\]',key).group(1));table=body.findall('./w:tbl',NS)[table_no-1]
   table_rows=[f'{part}#/tbl[{table_no}]/tr[{index}]' for index,_ in enumerate(table.findall('./w:tr',NS),1)]
   if set(table_rows)<=selected_set and table_no not in whole_tables:whole_tables.append(table_no)
   if not set(table_rows)<=selected_set and row.find('.//w:vMerge',NS) is not None:raise ValueError('Частичное удаление таблицы пересекает вертикально объединённые ячейки; выберите целую таблицу или другие границы')
  locator.update({'nodes':locators,'start_node':start,'end_node':end,'whole_tables':whole_tables,'element_hashes':[_element_hash(x) for x in targets]})
 elif p.region_type in {'CONDITIONAL_TABLE_ROW','CONDITIONAL_TABLE','CONDITIONAL_TABLE_COLUMN'}:
  parsed=_table_parts(p.start_locator)
  if not parsed: raise ValueError('Выберите ячейку нужной таблицы')
  _,table_no,row_no,_,_=parsed; table=body.findall('./w:tbl',NS)[table_no-1]
  if p.region_type=='CONDITIONAL_TABLE_COLUMN':
   _,_,_,cell_no,_=parsed;selected_row=table.findall('./w:tr',NS)[row_no-1];cursor=1;column=None
   for index,cell in enumerate(selected_row.findall('./w:tc',NS),1):
    span=_span(cell)
    if index==cell_no:
     if span!=1:raise ValueError('Выберите ячейку, не объединённую по горизонтали')
     column=cursor;break
    cursor+=span
   if column is None:raise ValueError('Колонка не найдена')
   _column_layout(table,column);cell_nodes=[]
   for logical_row,row in enumerate(table.findall('./w:tr',NS),1):
    cursor=1
    for physical_cell,cell in enumerate(row.findall('./w:tc',NS),1):
     span=_span(cell)
     if cursor<=column<cursor+span:cell_nodes.append(f'{part}#/tbl[{table_no}]/tr[{logical_row}]/tc[{physical_cell}]');break
     cursor+=span
   targets=[table];locator.update({'table':table_no,'column':column,'nodes':[f'{part}#/tbl[{table_no}]/column[{column}]'],'cell_nodes':cell_nodes,'element_hash':_element_hash(table)})
  elif p.region_type=='CONDITIONAL_TABLE_ROW':
   row=table.findall('./w:tr',NS)[row_no-1]
   if row.find('.//w:vMerge',NS) is not None: raise ValueError('Нельзя условно удалить строку с вертикально объединёнными ячейками')
   targets=[row]; locator.update({'table':table_no,'row':row_no,'nodes':[f'{part}#/tbl[{table_no}]/tr[{row_no}]'],'element_hash':_element_hash(row)})
  else: targets=[table]; locator.update({'table':table_no,'nodes':[f'{part}#/tbl[{table_no}]'],'element_hash':_element_hash(table)})
 # A whole paragraph/row/table can be removed atomically even when it contains
 # Word fields or drawings.  Only a run-level edit could split such a node and
 # therefore retains the strict safety gate.
 if p.region_type=='CONDITIONAL_RUN':replace_range(copy.deepcopy(targets[0]),p.start,p.end,'',not _form_protected(path))
 original='\n'.join(_paragraph_text(x) for target in targets for x in ([target] if target.tag==f'{{{WORD_NS}}}p' else target.findall('.//w:p',NS)))
 if not original.strip(): raise ValueError('Условная область не содержит текста')
 return locator,original
def _binding_inside_region(binding,region):
 node=binding.locator['node']; loc=region.locator; kind=region.region_type
 if kind=='CONDITIONAL_RUN': return node==loc['node'] and binding.locator['text_start']>=loc['text_start'] and binding.locator['text_end']<=loc['text_end']
 if kind=='CONDITIONAL_PARAGRAPH_GROUP':return _block_unit(node) in loc.get('nodes',[])
 if kind=='CONDITIONAL_PARAGRAPH':return node in loc.get('nodes',[])
 if kind=='CONDITIONAL_TABLE_COLUMN':
  return any(node.startswith(prefix+'/') for prefix in loc.get('cell_nodes',[]))
 prefix=f"{loc['part']}#/tbl[{loc['table']}]"
 return node.startswith(prefix+(f"/tr[{loc['row']}]" if kind=='CONDITIONAL_TABLE_ROW' else ''))
def validate_regions(v,s,bindings=None):
 fields=[]; schema=schema_for(v.id,s)
 if schema: fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all()
 regions=s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id,status='ACTIVE').all(); seen=[]
 for region in regions:
  try: ConditionEngine.validate_condition(region.include_when,fields)
  except ConditionConfigurationError as exc: raise HTTPException(422,detail=f'Условная область «{region.region_key}»: {exc}')
  loc=region.locator or {}
  if loc.get('structure_fingerprint')!=v.structure_fingerprint: raise HTTPException(422,detail=f'Locator области «{region.region_key}» устарел')
  # Re-resolve stored boundaries and fingerprints against the immutable source.
  root=_part_root(safe_source(v),loc.get('part',''))
  try:
   if region.region_type in {'CONDITIONAL_RUN','CONDITIONAL_PARAGRAPH'}: actual=[paragraph_for(root,loc['node'])]
   elif region.region_type=='CONDITIONAL_PARAGRAPH_GROUP': actual=[_structural_element(root,x) for x in loc['nodes']]
   elif region.region_type=='CONDITIONAL_TABLE_ROW': actual=[_body(root).findall('./w:tbl',NS)[loc['table']-1].findall('./w:tr',NS)[loc['row']-1]]
   else: actual=[_body(root).findall('./w:tbl',NS)[loc['table']-1]]
  except (KeyError,IndexError,ValueError): raise HTTPException(422,detail=f'Границы области «{region.region_key}» устарели')
  hashes=loc.get('element_hashes') or [loc.get('element_hash')]
  if [_element_hash(x) for x in actual]!=hashes: raise HTTPException(422,detail=f'Locator области «{region.region_key}» устарел')
  try:
   if region.region_type=='CONDITIONAL_RUN': replace_range(copy.deepcopy(actual[0]),loc['text_start'],loc['text_end'],'',not _form_protected(safe_source(v)))
   elif region.region_type=='CONDITIONAL_TABLE_COLUMN': _remove_table_column(copy.deepcopy(actual[0]),loc['column'])
  except (KeyError,IndexError,ValueError) as exc: raise HTTPException(422,detail=f'Условная область «{region.region_key}» не может быть применена: {exc}')
  for old in seen:
   if _regions_overlap(old,region): raise HTTPException(422,detail=f'Условные области «{old.region_key}» и «{region.region_key}» частично пересекаются либо имеют одинаковые границы')
  seen.append(region)
 if bindings:
  for b in bindings:
   for r in regions:
    if r.region_type=='CONDITIONAL_RUN' and b.locator['node']==r.locator['node']:
     a,z=b.locator['text_start'],b.locator['text_end']; c,d=r.locator['text_start'],r.locator['text_end']
     if a<d and z>c and not (a>=c and z<=d): raise HTTPException(422,detail='Обычная привязка частично пересекает условный фрагмент')
 return regions
def _region_contains(parent,child):
 """Strict OOXML containment; equal targets and crossing ranges are conflicts."""
 p,c=parent.locator,child.locator
 if p.get('part')!=c.get('part'): return False
 pt,ct=parent.region_type,child.region_type
 if pt=='CONDITIONAL_RUN':
  return ct=='CONDITIONAL_RUN' and p['node']==c['node'] and p['text_start']<=c['text_start'] and c['text_end']<=p['text_end'] and (p['text_start'],p['text_end'])!=(c['text_start'],c['text_end'])
 if pt=='CONDITIONAL_TABLE':
  prefix=f"{p['part']}#/tbl[{p['table']}]"
  return ct!='CONDITIONAL_TABLE' and (c.get('table')==p.get('table') or c.get('node','').startswith(prefix+'/'))
 if pt=='CONDITIONAL_TABLE_ROW':
  prefix=f"{p['part']}#/tbl[{p['table']}]/tr[{p['row']}]"
  return ct not in {'CONDITIONAL_TABLE','CONDITIONAL_TABLE_ROW','CONDITIONAL_TABLE_COLUMN'} and c.get('node','').startswith(prefix+'/')
 if pt=='CONDITIONAL_TABLE_COLUMN':
  return ct not in {'CONDITIONAL_TABLE','CONDITIONAL_TABLE_ROW','CONDITIONAL_TABLE_COLUMN'} and any(c.get('node','').startswith(node+'/') for node in p.get('cell_nodes',[]))
 if pt=='CONDITIONAL_PARAGRAPH_GROUP':
  own=set(p.get('nodes',[])); other=set(c.get('nodes',[]))
  if ct=='CONDITIONAL_PARAGRAPH_GROUP': return bool(other) and other<own
  if ct in {'CONDITIONAL_PARAGRAPH','CONDITIONAL_RUN'}:return _block_unit(c.get('node','')) in own
  if ct=='CONDITIONAL_TABLE_ROW':return f"{c['part']}#/tbl[{c['table']}]/tr[{c['row']}]" in own
  if ct=='CONDITIONAL_TABLE':return c.get('table') in p.get('whole_tables',[])
  return False
 if pt=='CONDITIONAL_PARAGRAPH':
  return ct=='CONDITIONAL_RUN' and c.get('node')==p.get('node')
 return False
def _regions_overlap(a,b):
 la,lb=a.locator,b.locator
 if la.get('part')!=lb.get('part'): return False
 if _region_contains(a,b) or _region_contains(b,a): return False
 ta,tb=a.region_type,b.region_type
 if ta==tb=='CONDITIONAL_RUN' and la.get('node')==lb.get('node'):
  return la['text_start']<lb['text_end'] and lb['text_start']<la['text_end']
 if 'CONDITIONAL_TABLE_COLUMN' in {ta,tb}:
  col,other=(a,b) if ta=='CONDITIONAL_TABLE_COLUMN' else (b,a)
  if other.region_type=='CONDITIONAL_TABLE': return col.locator.get('table')==other.locator.get('table')
  if other.region_type=='CONDITIONAL_TABLE_ROW': return col.locator.get('table')==other.locator.get('table')
  if other.region_type=='CONDITIONAL_PARAGRAPH_GROUP':return any(key.startswith(f"{col.locator['part']}#/tbl[{col.locator['table']}]/tr[") for key in other.locator.get('nodes',[]))
  return any(other.locator.get('node','').startswith(node+'/') for node in col.locator.get('cell_nodes',[]))
 def scope(region):
  loc=region.locator;kind=region.region_type
  if kind in {'CONDITIONAL_RUN','CONDITIONAL_PARAGRAPH','CONDITIONAL_PARAGRAPH_GROUP'}: return loc.get('nodes',[loc.get('node')])
  prefix=f"{loc['part']}#/tbl[{loc['table']}]"
  return [prefix+(f"/tr[{loc['row']}]" if kind=='CONDITIONAL_TABLE_ROW' else '')]
 return any(x==y or x.startswith(y+'/') or y.startswith(x+'/') for x in scope(a) for y in scope(b))
def _row_layout(row,grid_count):
 cells=[];cursor=1
 for physical,cell in enumerate(row.findall('./w:tc',NS),1):
  span=_span(cell)
  if span<1 or cursor+span-1>grid_count:raise ValueError('Строка не согласована с tblGrid')
  if cell.find('./w:tcPr/w:hMerge',NS) is not None:raise ValueError('Устаревшее hMerge внутри повторяемого блока не поддерживается; используйте gridSpan')
  merge=cell.find('./w:tcPr/w:vMerge',NS);merge_value=merge.get(f'{{{WORD_NS}}}val','continue') if merge is not None else None
  cells.append({'cell':cell,'physical':physical,'start':cursor,'span':span,'vmerge':merge_value});cursor+=span
 if cursor-1!=grid_count:raise ValueError('Строка не покрывает полный tblGrid')
 return cells
def _validate_block_merges(rows,table_rows,start_index,grid_count):
 layouts=[_row_layout(row,grid_count) for row in rows]
 def coverage(layout,column):return next((x for x in layout if x['start']<=column<x['start']+x['span']),None)
 active=set()
 for row_index,layout in enumerate(layouts):
  for column in range(1,grid_count+1):
   item=coverage(layout,column);state=item['vmerge']
   if state=='restart':active.add(column)
   elif state=='continue':
    if column not in active:raise ValueError('Вертикальное объединение пересекает начало повторяемого блока')
   else:active.discard(column)
 if start_index+len(rows)<len(table_rows):
  following=_row_layout(table_rows[start_index+len(rows)],grid_count)
  for column in active:
   if coverage(following,column)['vmerge']=='continue':raise ValueError('Вертикальное объединение пересекает конец повторяемого блока')
 return layouts
def _resolve_repeating_row(path,row_locator,structure_fingerprint,end_row_locator=None,row_count=1,source_repetitions=1):
 preview=adapter.preview(path); node=next((x for x in preview['nodes'] if x['locator']==row_locator),None)
 parsed=_table_parts(row_locator)
 if not node or not parsed: raise ValueError('Выберите ячейку строки таблицы')
 part,table_no,row_no,_,_=parsed; root=_part_root(path,part); body=_body(root)
 if end_row_locator:
  end=_table_parts(end_row_locator)
  if not end or end[0]!=part or end[1]!=table_no:raise ValueError('Блок должен состоять из строк одной таблицы')
  if end[2]<row_no:raise ValueError('Конец повторяемого блока должен находиться после начала')
  row_count=end[2]-row_no+1
 if not 1<=row_count<=20 or not 1<=source_repetitions<=20:raise ValueError('Размер блока и число заготовок должны быть от 1 до 20')
 try:
  table=body.findall('./w:tbl',NS)[table_no-1];table_rows=table.findall('./w:tr',NS);source_count=row_count*source_repetitions;source_rows=table_rows[row_no-1:row_no-1+source_count];rows=source_rows[:row_count]
 except IndexError: raise ValueError('Строка-образец не найдена')
 if len(source_rows)!=source_count:raise ValueError('Граница исходных блоков-заготовок выходит за таблицу')
 grid=table.find('./w:tblGrid',NS);grid_count=len(grid.findall('./w:gridCol',NS)) if grid is not None else 0
 if not grid_count:raise ValueError('В таблице отсутствует корректный tblGrid')
 layouts=_validate_block_merges(rows,table_rows,row_no-1,grid_count)
 for offset in range(0,source_count,row_count):_validate_block_merges(source_rows[offset:offset+row_count],table_rows,row_no-1+offset,grid_count)
 for row in source_rows:
  bad=_unsafe(row)
  if bad:raise ValueError(f'Строка содержит неподдерживаемую структуру Word ({bad})')
 return {'locator_version':4,'structure_fingerprint':structure_fingerprint,'part':part,'table':table_no,'row':row_no,'row_count':row_count,'source_repetitions':source_repetitions,'source_row_count':source_count,'row_nodes':[f'{part}#/tbl[{table_no}]/tr[{i}]' for i in range(row_no,row_no+row_count)],'row_hashes':[_element_hash(x) for x in rows],'source_row_hashes':[_element_hash(x) for x in source_rows],'row_node':f'{part}#/tbl[{table_no}]/tr[{row_no}]','row_hash':_element_hash(rows[0]),'cell_counts':[len(x) for x in layouts],'grid_count':grid_count,'has_grid_span':any(row.find('.//w:gridSpan',NS) is not None for row in rows),'has_vertical_merge':any(row.find('.//w:vMerge',NS) is not None for row in rows),'prototype_text':' || '.join(' | '.join(_paragraph_text(x['cell']) for x in layout) for layout in layouts)}
def _group_rows(root,loc):
 rows=_body(root).findall('./w:tbl',NS)[loc['table']-1].findall('./w:tr',NS);count=int(loc.get('row_count',1));return rows[loc['row']-1:loc['row']-1+count]
def _group_source_rows(root,loc):
 rows=_body(root).findall('./w:tbl',NS)[loc['table']-1].findall('./w:tr',NS);count=int(loc.get('source_row_count',loc.get('row_count',1)));return rows[loc['row']-1:loc['row']-1+count]
def _group_targets(loc):return loc.get('targets') or [loc]
def _group_row(root,loc): return _group_rows(root,loc)[0]
def _field_in_group_row(locator,group):
 parsed=_table_parts(locator)
 return bool(parsed and any(parsed[0]==target['part'] and parsed[1]==target['table'] and target['row']<=parsed[2]<target['row']+int(target.get('row_count',1)) for target in _group_targets(group.locator)))
def _field_in_primary_group_row(locator,group):
 parsed=_table_parts(locator);loc=group.locator
 return bool(parsed and parsed[0]==loc['part'] and parsed[1]==loc['table'] and loc['row']<=parsed[2]<loc['row']+int(loc.get('row_count',1)))
def validate_repeating_groups(v,s,bindings=None,regions=None):
 schema=schema_for(v.id,s); questionnaire=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
 groups=s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').order_by(RepeatingGroup.position).all(); occupied=set()
 for group in groups:
  if group.min_items<0 or group.max_items<max(group.min_items,1) or group.max_items>50: raise HTTPException(422,detail=f'Группа «{group.name}»: проверьте минимальное и максимальное количество')
  condition=(group.config or {}).get('visible_when')
  if condition is not None:
   try: ConditionEngine.validate_condition(condition,questionnaire)
   except ConditionConfigurationError as exc: raise HTTPException(422,detail=f'Группа «{group.name}»: {exc}')
  loc=group.locator or {}
  if loc.get('structure_fingerprint')!=v.structure_fingerprint: raise HTTPException(422,detail=f'Строка-образец группы «{group.name}» устарела')
  for target in _group_targets(loc):
   try: root=_part_root(safe_source(v),target['part']); rows=_group_rows(root,target);source_rows=_group_source_rows(root,target)
   except (KeyError,IndexError): raise HTTPException(422,detail=f'Строка-образец группы «{group.name}» не найдена')
   count=int(target.get('row_count',1));hashes=target.get('row_hashes') or [target.get('row_hash')]
   source_count=int(target.get('source_row_count',count));source_hashes=target.get('source_row_hashes') or hashes
   if len(rows)!=count or [_element_hash(row) for row in rows]!=hashes or len(source_rows)!=source_count or [_element_hash(row) for row in source_rows]!=source_hashes: raise HTTPException(422,detail=f'Строка-образец группы «{group.name}» устарела')
   try:
    table=_body(root).findall('./w:tbl',NS)[target['table']-1];grid=table.find('./w:tblGrid',NS);grid_count=len(grid.findall('./w:gridCol',NS)) if grid is not None else 0
    if not grid_count:raise ValueError('В таблице отсутствует корректный tblGrid')
    _validate_block_merges(rows,table.findall('./w:tr',NS),target['row']-1,grid_count)
   except ValueError as exc:raise HTTPException(422,detail=f'Группа «{group.name}»: {exc}')
   keys={(target['part'],target['table'],row) for row in range(target['row'],target['row']+source_count)}
   if occupied & keys: raise HTTPException(422,detail='Повторяемые группы пересекаются по строкам')
   occupied|=keys
  root=_part_root(safe_source(v),loc['part'])
  fields=s.query(RepeatingGroupField).filter_by(group_id=group.id).order_by(RepeatingGroupField.position).all()
  if not fields: raise HTTPException(422,detail=f'Добавьте поля в группу «{group.name}»')
  for field in fields:
   if not field.locator:
    if field.required: raise HTTPException(422,detail=f'Свяжите поле «{field.label}» с текстом в строке-образце')
    continue
   floc=field.locator
   if not _field_in_primary_group_row(floc.get('node',''),group) or floc.get('structure_fingerprint')!=v.structure_fingerprint: raise HTTPException(422,detail=f'Привязка поля «{field.label}» устарела')
   try: p=paragraph_for(root,floc['node']); text=_paragraph_text(p)
   except (KeyError,IndexError,ValueError): raise HTTPException(422,detail=f'Привязка поля «{field.label}» не найдена')
   if text[floc['text_start']:floc['text_end']]!=floc.get('selected_text'): raise HTTPException(422,detail=f'Привязка поля «{field.label}» устарела')
   try:
    cfg=field.config or {};validate_binding_format(cfg.get('output_format','RAW'),field)
    ValueFormatter.validate_options({'precision':cfg.get('precision',2),'rounding':cfg.get('rounding','HALF_UP')})
    replace_range(copy.deepcopy(p),floc['text_start'],floc['text_end'],'ПРОВЕРКА',not _form_protected(safe_source(v)))
   except (CalculationError,ValueError,IndexError,KeyError) as exc: raise HTTPException(422,detail=f'Поле группы «{field.label}» не может быть подставлено: {exc}')
  ranges={}
  for field in fields:
   locf=field.locator
   if locf: ranges.setdefault(locf['node'],[]).append((locf['text_start'],locf['text_end']))
  if any(any(a<d and b>c for i,(a,b) in enumerate(items) for c,d in items[i+1:]) for items in ranges.values()): raise HTTPException(422,detail=f'Привязки полей группы «{group.name}» пересекаются')
  for binding in bindings or []:
   if _field_in_group_row(binding.locator.get('node',''),group): raise HTTPException(422,detail=f'Обычная привязка пересекает строку-образец группы «{group.name}»')
  for region in regions or []:
   if region.region_type=='CONDITIONAL_TABLE_COLUMN': continue
   for target in _group_targets(loc):
    for row_number in range(target['row'],target['row']+int(target.get('source_row_count',target.get('row_count',1)))):
     fake=type('RowRegion',(),{'region_type':'CONDITIONAL_TABLE_ROW','locator':{**target,'row':row_number}})()
     if _regions_overlap(fake,region): raise HTTPException(422,detail=f'Условная область пересекает строку-образец группы «{group.name}»')
 return groups

def publication_fingerprint(v,s):
 """Digest of generation-relevant draft settings; test documents do not affect it."""
 schema=schema_for(v.id,s)
 fields=sorted(s.query(QuestionnaireField).filter_by(schema_id=schema.id).all(),key=lambda x:x.id) if schema else []
 bindings=sorted(s.query(DocumentBinding).filter_by(template_version_id=v.id,status='ACTIVE').all(),key=lambda x:x.id)
 regions=sorted(s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id,status='ACTIVE').all(),key=lambda x:x.id)
 groups=sorted(s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all(),key=lambda x:x.id)
 payload={
  'source':v.source_sha256,
  'lock_completed_stages':v.lock_completed_stages,
  'stages':[(x.id,x.name,x.description,x.position,x.status) for x in sorted(version_stages(v.id,s),key=lambda x:x.id)],
  'fields':[(x.id,x.field_key,x.label,x.field_type,x.required,x.position,x.config) for x in fields],
  'bindings':[(x.id,x.field_id,x.binding_key,x.locator,x.selected_text,x.format_config) for x in bindings],
  'regions':[(x.id,x.region_type,x.locator,x.include_when) for x in regions],
  'groups':[(x.id,x.group_key,x.name,x.min_items,x.max_items,x.required,x.position,x.config,x.locator,
             [(f.id,f.field_key,f.field_type,f.required,f.position,f.config,f.locator) for f in sorted(s.query(RepeatingGroupField).filter_by(group_id=x.id).all(),key=lambda f:f.id)]) for x in groups],
 }
 return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

def publication_check(v,s):
 """Keep integrity failures blocking; report configuration completeness separately."""
 errors=[];warnings=[]
 try: safe_source(v); source_valid=True
 except HTTPException as exc: errors.append(str(exc.detail)); source_valid=False
 schema=schema_for(v.id,s)
 if not schema: errors.append('Создайте анкету')
 fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
 if not fields: errors.append('Добавьте хотя бы одно поле анкеты')
 bindings=[];regions=[];groups=[]
 if schema and source_valid:
  try:
   bindings=validate_bindings(v,s)
   regions=validate_regions(v,s,bindings)
   groups=validate_repeating_groups(v,s,bindings,regions)
   validate_condition_schema(fields)
   validate_calculations(v.id,s)
   for field in fields:validate_stage_ids(v.id,(field.config or {}).get('stage_ids',[]),s)
   for region in regions:validate_stage_ids(v.id,(region.locator or {}).get('stage_ids',[]),s)
   for group in groups:validate_stage_ids(v.id,(group.config or {}).get('stage_ids',[]),s)
  except (HTTPException,ConditionConfigurationError,CalculationError) as exc: errors.append(str(exc.detail) if isinstance(exc,HTTPException) else str(exc))
 if not errors:
  known={field.id:field for field in fields}
  warnings.extend(calculation_availability_warnings(fields))
  for binding in bindings:
   if binding.field_id not in known: errors.append(f'Привязка «{binding.binding_key}» ссылается на отсутствующий вопрос')
   elif binding.binding_key!=known[binding.field_id].field_key: errors.append(f'Привязка «{binding.binding_key}» ссылается на другой ключ вопроса')
   else:
    try:
     cfg=binding.format_config or {};field=known[binding.field_id];validate_binding_format(cfg.get('format','RAW'),field);validate_binding_options(cfg.get('format','RAW'),cfg.get('options') or {},field)
     if cfg.get('format')=='VALUE_MAPPING':warnings.extend(f'Привязка «{binding.binding_key}»: {message}' for message in binding_mapping_warnings(binding,field))
    except CalculationError as exc: errors.append(f'Привязка «{binding.binding_key}»: {exc}')
 if not bindings: warnings.append('В документе нет прямых привязок к вопросам')
 used={x.field_key for x in fields if x.id in {b.field_id for b in bindings}}
 references=[]
 for field in fields:
  cfg=field.config or {}
  references.extend(cfg.get(key) for key in ('visible_when','required_when','document_condition','expression','text_expression','default_source') if cfg.get(key))
 references.extend(x.include_when for x in regions)
 references.extend((x.config or {}).get('visible_when') for x in groups)
 dependency_text=json.dumps(references,ensure_ascii=False,default=str)
 for field in fields:
  if field.field_key not in used and ('"'+field.field_key+'"') not in dependency_text:
   warnings.append(f'Вопрос «{field.label}» не используется в документе или правилах')
 for group in groups:
  for field in s.query(RepeatingGroupField).filter_by(group_id=group.id).all():
   if not field.locator and not field.required: warnings.append(f'Необязательное поле «{field.label}» группы «{group.name}» не связано с Word')
 candidates=(v.preview_metadata or {}).get('binding_candidates',[])
 unresolved=sum(1 for item in candidates if item.get('status') in {'CANDIDATE_FOUND','PENDING','REVIEW_REQUIRED','BLOCKED'})
 if unresolved: warnings.append(f'Не завершена разметка кандидатов на привязку: {unresolved}')
 revision=publication_fingerprint(v,s)
 tested=False
 for item in reversed((v.preview_metadata or {}).get('test_documents',[])):
  if item.get('configuration_fingerprint')!=revision: continue
  try: safe_file(item.get('path',''),'test_contracts',item.get('sha256','')); tested=True; break
  except HTTPException: continue
 return {'errors':errors,'warnings':warnings,'configuration_fingerprint':revision,'tested_current_revision':tested}
def paragraph_for(root,locator):
 path=locator.split('#/',1)[1]; body=root.find('w:body',NS) if root.tag.endswith('document') else root
 m=re.fullmatch(r'p\[(\d+)\]',path)
 if m: return body.findall('./w:p',NS)[int(m.group(1))-1]
 m=re.fullmatch(r'tbl\[(\d+)\]/tr\[(\d+)\]/tc\[(\d+)\]/p\[(\d+)\]',path)
 if not m: raise ValueError('Неподдерживаемый структурный locator')
 t,r,c,p=map(int,m.groups()); return body.findall('./w:tbl',NS)[t-1].findall('./w:tr',NS)[r-1].findall('./w:tc',NS)[c-1].findall('./w:p',NS)[p-1]
def replace_range(p,start,end,value,allow_formtext=True):
 preview_text=''.join(node.text or '' for run in p.findall('./w:r',NS) for node in run.findall('.//w:t',NS))
 actual_text=''.join(node.text or '' for node in p.findall('.//w:t',NS))
 if preview_text!=actual_text:raise ValueError('Текст поля Word или вложенного контейнера отсутствует в координатах предпросмотра; выберите другой фрагмент')
 markers=_word_range_plan(p,start,end,allow_formtext)
 spans=[]; pos=0
 for node in p.findall('.//w:t',NS): text=node.text or ''; spans.append((node,pos,pos+len(text),text)); pos+=len(text)
 if end>pos:raise ValueError('Диапазон привязки выходит за границы текста')
 if start==end==0 and pos==0:
  run=p.find('./w:r',NS)
  if run is None: run=ET.SubElement(p,f'{{{WORD_NS}}}r')
  text_node=run.find('./w:t',NS)
  if text_node is None: text_node=ET.SubElement(run,f'{{{WORD_NS}}}t')
  text_node.text=str(value)
  return
 touched=[x for x in spans if x[2]>start and x[1]<end]
 if not touched: raise ValueError('Диапазон привязки выходит за границы текста')
 for marker in markers:
  parent=_parent_of(p,marker)
  if parent is None:raise ValueError('Структура поля FILLIN повреждена')
  parent.remove(marker)
 first,last=touched[0],touched[-1]
 for node,s,e,text in touched:
  prefix=text[:max(0,start-s)] if node is first[0] else ''; suffix=text[max(0,end-s):] if node is last[0] else ''; node.text=(prefix+str(value)+suffix) if node is first[0] else suffix
  if node.text.startswith(' ') or node.text.endswith(' '): node.set('{http://www.w3.org/XML/1998/namespace}space','preserve')
def _parent_of(root,node):
 for parent in root.iter():
  if node in list(parent): return parent
 return None
def render_docx(v,bindings,values,target,regions=None,included_region_ids=None,repeating_groups=None,repeating_values=None,repeating_fields=None):
 source=safe_source(v);allow_formtext=not _form_protected(source)
 regions=regions or []; included_region_ids=set(included_region_ids or [])
 repeating_groups=repeating_groups or []; repeating_values=repeating_values or {}; repeating_fields=repeating_fields or {}
 excluded_all=[x for x in regions if x.id not in included_region_ids]
 excluded=[x for x in excluded_all if not any(y.id!=x.id and _region_contains(y,x) for y in excluded_all)]
 bindings=[b for b in bindings if not any(_binding_inside_region(b,r) for r in excluded)]
 grouped={}
 for b in bindings: grouped.setdefault(b.locator['part'],{'bindings':[],'regions':[]})['bindings'].append(b)
 for r in excluded: grouped.setdefault(r.locator['part'],{'bindings':[],'regions':[]})['regions'].append(r)
 for g in repeating_groups:
  for part in {target['part'] for target in _group_targets(g.locator)}:grouped.setdefault(part,{'bindings':[],'regions':[],'groups':[]}).setdefault('groups',[]).append(g)
 with zipfile.ZipFile(source,'r') as src,zipfile.ZipFile(target,'w') as dst:
  for info in src.infolist():
   raw=src.read(info.filename)
   if info.filename in grouped:
    root=ET.fromstring(raw); by_node={}; jobs=[];structural_removals=[];column_removals=[]
    for group in grouped[info.filename].get('groups',[]):
     for target_loc in (x for x in _group_targets(group.locator) if x['part']==info.filename):jobs.append((group,target_loc,_group_rows(root,target_loc),_group_source_rows(root,target_loc)))
    # Resolve structural targets before row insertion changes table indices.
    for region in grouped[info.filename]['regions']:
     loc=region.locator
     if region.region_type=='CONDITIONAL_RUN':continue
     if region.region_type=='CONDITIONAL_PARAGRAPH':structural_removals.extend(paragraph_for(root,x) for x in loc['nodes'])
     elif region.region_type=='CONDITIONAL_PARAGRAPH_GROUP':structural_removals.extend(_structural_element(root,x) for x in loc['nodes'])
     elif region.region_type=='CONDITIONAL_TABLE_ROW':structural_removals.append(_body(root).findall('./w:tbl',NS)[loc['table']-1].findall('./w:tr',NS)[loc['row']-1])
     elif region.region_type=='CONDITIONAL_TABLE_COLUMN':column_removals.append((_body(root).findall('./w:tbl',NS)[loc['table']-1],loc['column']))
     else:structural_removals.append(_body(root).findall('./w:tbl',NS)[loc['table']-1])
    for b in grouped[info.filename]['bindings']: by_node.setdefault(b.locator['node'],[]).append((b.locator['text_start'],b.locator['text_end'],values[b.id] if b.id in values else values[b.binding_key]))
    for region in grouped[info.filename]['regions']:
     if region.region_type=='CONDITIONAL_RUN': by_node.setdefault(region.locator['node'],[]).append((region.locator['text_start'],region.locator['text_end'],''))
    for locator,items in by_node.items():
     p=paragraph_for(root,locator)
     for start,end,value in sorted(items,key=lambda x:x[0],reverse=True): replace_range(p,start,end,value,allow_formtext)
    for group,target_loc,rows,source_rows in jobs:
     if not rows:raise ValueError(f'Блок-образец группы «{group.name}» недоступен')
     table=_parent_of(root,rows[0])
     if table is None: raise ValueError(f'Строка-образец группы «{group.name}» недоступна')
     if any(_parent_of(root,row) is not table for row in rows):raise ValueError(f'Строки группы «{group.name}» находятся в разных таблицах')
     insert_at=list(table).index(rows[0]);items=repeating_values.get(group.group_key,[]);fields=repeating_fields.get(group.id,[]);block_size=len(rows)
     for item_index,item in enumerate(items):
      clones=[copy.deepcopy(row) for row in rows];actions={}
      for field in fields:
       if not field.locator: continue
       loc=field.locator; parsed=_table_parts(loc['node'])
       if not parsed: raise ValueError(f'Привязка поля «{field.label}» повреждена')
       _,_,source_row,cell_no,paragraph_no=parsed;row_offset=source_row-group.locator['row']
       try: paragraph=clones[row_offset].findall('./w:tc',NS)[cell_no-1].findall('./w:p',NS)[paragraph_no-1]
       except IndexError: raise ValueError(f'Привязка поля «{field.label}» устарела')
       cfg=field.config or {}; formatted=render_value(field,item.get(field.field_key,'')) if field.field_type=='BOOLEAN' and cfg.get('output_format','RAW')=='RAW' else ValueFormatter.format(item.get(field.field_key,''),cfg.get('output_format','RAW'),{'precision':cfg.get('precision',2),'rounding':cfg.get('rounding','HALF_UP')})
       actions.setdefault(paragraph,[]).append((loc['text_start'],loc['text_end'],formatted))
      for paragraph,ranges in actions.items():
       for start,end,value in sorted(ranges,key=lambda x:x[0],reverse=True): replace_range(paragraph,start,end,value,allow_formtext)
      for row_offset,clone in enumerate(clones):table.insert(insert_at+item_index*block_size+row_offset,clone)
     for row in source_rows:table.remove(row)
    for table,column in column_removals:_remove_table_column(table,column)
    affected_tables=set()
    for node in structural_removals:
     parent=_parent_of(root,node)
     if parent is None: raise ValueError('Не удалось безопасно удалить OOXML-область')
     if node.tag==f'{{{WORD_NS}}}tr':affected_tables.add(parent)
     parent.remove(node)
    for table in affected_tables:
     if not table.findall('./w:tr',NS):
      parent=_parent_of(root,table)
      if parent is not None:parent.remove(table)
    raw=ET.tostring(root,encoding='utf-8',xml_declaration=True)
   dst.writestr(info,raw)
 validate_docx(target.name,DOCX_MIME,target.read_bytes())

def build_contract_platform_router(current_dependency:Callable)->APIRouter:
 r=APIRouter(tags=['contract-platform']); prefix='/api/v1/document-templates'
 def admin_stage_count(s):
  return s.query(func.count(ContractStage.id)).filter(ContractStage.template_version_id==DocumentDraft.template_version_id,ContractStage.status=='ACTIVE').correlate(DocumentDraft).scalar_subquery()
 def admin_drafts(u,s):
  require_manager(u)
  query=s.query(DocumentDraft,User,DocumentTemplate).join(User,User.id==DocumentDraft.owner_id).join(TemplateVersion,TemplateVersion.id==DocumentDraft.template_version_id).join(DocumentTemplate,DocumentTemplate.id==TemplateVersion.template_id).filter(DocumentDraft.deleted_at.is_(None),DocumentTemplate.deleted_at.is_(None))
  if 'administrator' not in roles(u):query=query.filter(DocumentTemplate.owner_id==u.id)
  return query
 def own_admin_draft(id,u,s):
  row=admin_drafts(u,s).filter(DocumentDraft.id==id).first()
  if not row:raise HTTPException(404,detail='Договор не найден')
  return row[0]
 def admin_draft_out(row,s,stage_cache=None):
  draft,owner,template=row
  if stage_cache is None:stage_cache={}
  if draft.template_version_id not in stage_cache:stage_cache[draft.template_version_id]=version_stages(draft.template_version_id,s,True)
  stages=stage_cache[draft.template_version_id];selected={stage.id for stage in stages};completed=set(draft.completed_stage_ids or [])
  current=next((stage for stage in stages if stage.id in selected and stage.id not in completed),None)
  return {'id':draft.id,'title':draft.title or template.name,'status':draft_status(draft,s),'created_at':draft.created_at,'updated_at':draft.updated_at,'owner':{'id':owner.id,'full_name':owner.full_name,'external_id':owner.external_id},'template':{'id':template.id,'name':template.name},'template_version_id':draft.template_version_id,'selected_stage_ids':[stage.id for stage in stages],'completed_stage_ids':draft.completed_stage_ids or [],'completed_count':len(completed.intersection({stage.id for stage in stages})),'total_stages':len(stages),'current_stage':stage_out(current) if current else None}
 @r.get('/api/v1/admin/contracts')
 def admin_contracts(q:str='',status:str='',template_id:str='',progress:str='',user_id:str='',page:int=1,page_size:int=20,u=Depends(current_dependency),s:DBS=Depends(db)):
  if page<1 or page_size<1 or page_size>100:raise HTTPException(422,detail='Некорректная страница')
  query=admin_drafts(u,s)
  if q.strip():
   pattern=f'%{q.strip()}%';query=query.filter(or_(User.full_name.ilike(pattern),User.external_id.ilike(pattern),DocumentTemplate.name.ilike(pattern),DocumentDraft.title.ilike(pattern),DocumentDraft.id.ilike(pattern)))
  if status:
   effective_status=case(((DocumentDraft.status=='GENERATED') & (func.json_array_length(DocumentDraft.completed_stage_ids)<admin_stage_count(s)),'DRAFT'),else_=DocumentDraft.status)
   query=query.filter(effective_status==status)
  if template_id:query=query.filter(DocumentTemplate.id==template_id)
  if user_id:query=query.filter(User.id==user_id)
  if progress in {'COMPLETED','IN_PROGRESS','NOT_STARTED'}:
   completed=func.json_array_length(DocumentDraft.completed_stage_ids)
   if progress=='COMPLETED':query=query.filter(completed>0,completed==admin_stage_count(s))
   elif progress=='IN_PROGRESS':query=query.filter(completed>0,completed<admin_stage_count(s))
   else:query=query.filter(completed==0)
  total=query.count();rows=query.order_by(DocumentDraft.updated_at.desc(),DocumentDraft.id).offset((page-1)*page_size).limit(page_size).all();cache={}
  return {'items':[admin_draft_out(row,s,cache) for row in rows],'total':total,'page':page,'page_size':page_size}
 @r.get('/api/v1/admin/contracts/{draft_id}')
 def admin_contract_detail(draft_id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  row=admin_drafts(u,s).filter(DocumentDraft.id==draft_id).first()
  if not row:raise HTTPException(404,detail='Договор не найден')
  draft=row[0];result=admin_draft_out(row,s);stages=version_stages(draft.template_version_id,s,True);selected={stage.id for stage in stages};completed=set(draft.completed_stage_ids or []);current=next((stage.id for stage in stages if stage.id in selected and stage.id not in completed),None)
  events=s.query(DraftStageEvent,User).join(User,User.id==DraftStageEvent.actor_id).filter(DraftStageEvent.draft_id==draft.id).order_by(DraftStageEvent.created_at, DraftStageEvent.id).all();last={}
  for event,actor in events:last[event.stage_id]=event
  result['stages']=[{**stage_out(stage),'state':('NOT_CONNECTED' if stage.id not in selected else 'COMPLETED' if stage.id in completed else 'UNLOCKED' if stage.id==current and last.get(stage.id) and last[stage.id].event_type=='UNLOCKED' else 'AVAILABLE' if stage.id==current else 'NOT_STARTED'),'selected':stage.id in selected,'completed_at':next((event.created_at for event,actor in reversed(events) if event.stage_id==stage.id and event.event_type=='COMPLETED'),None) if stage.id in completed else None} for stage in stages]
  result['events']=[{'id':event.id,'stage_id':event.stage_id,'stage_name':next((stage.name for stage in stages if stage.id==event.stage_id),''),'event_type':event.event_type,'created_at':event.created_at,'actor':actor.full_name,'reason':event.reason,'result':'SUCCESS'} for event,actor in reversed(events)]
  result['can_allow_next']=False
  return result
 @r.get('/api/v1/admin/users')
 def admin_contract_users(q:str='',page:int=1,page_size:int=20,u=Depends(current_dependency),s:DBS=Depends(db)):
  if page<1 or page_size<1 or page_size>100:raise HTTPException(422,detail='Некорректная страница')
  query=admin_drafts(u,s)
  if q.strip():query=query.filter(or_(User.full_name.ilike(f'%{q.strip()}%'),User.external_id.ilike(f'%{q.strip()}%')))
  grouped=query.with_entities(User.id,User.full_name,User.external_id,func.count(DocumentDraft.id),func.coalesce(func.sum(func.json_array_length(DocumentDraft.completed_stage_ids)),0),func.coalesce(func.sum(admin_stage_count(s)),0)).group_by(User.id,User.full_name,User.external_id)
  total=grouped.count();rows=grouped.order_by(User.full_name,User.id).offset((page-1)*page_size).limit(page_size).all()
  return {'items':[{'id':id,'full_name':name,'external_id':external,'contract_count':count,'completed_stages':completed,'connected_stages':connected} for id,name,external,count,completed,connected in rows],'total':total,'page':page,'page_size':page_size}
 @r.get('/api/v1/admin/events')
 def admin_contract_events(q:str='',event_type:str='',template_id:str='',user_id:str='',page:int=1,page_size:int=20,u=Depends(current_dependency),s:DBS=Depends(db)):
  if page<1 or page_size<1 or page_size>100:raise HTTPException(422,detail='Некорректная страница')
  require_manager(u);owner=aliased(User);actor=aliased(User)
  query=s.query(DraftStageEvent,DocumentDraft,DocumentTemplate,owner,actor,ContractStage).join(DocumentDraft,DocumentDraft.id==DraftStageEvent.draft_id).join(TemplateVersion,TemplateVersion.id==DocumentDraft.template_version_id).join(DocumentTemplate,DocumentTemplate.id==TemplateVersion.template_id).join(owner,owner.id==DocumentDraft.owner_id).join(actor,actor.id==DraftStageEvent.actor_id).join(ContractStage,ContractStage.id==DraftStageEvent.stage_id).filter(DocumentDraft.deleted_at.is_(None),DocumentTemplate.deleted_at.is_(None))
  if 'administrator' not in roles(u):query=query.filter(DocumentTemplate.owner_id==u.id)
  if q.strip():query=query.filter(or_(owner.full_name.ilike(f'%{q.strip()}%'),owner.external_id.ilike(f'%{q.strip()}%'),DocumentDraft.title.ilike(f'%{q.strip()}%'),DocumentTemplate.name.ilike(f'%{q.strip()}%')))
  if event_type:query=query.filter(DraftStageEvent.event_type==event_type)
  if template_id:query=query.filter(DocumentTemplate.id==template_id)
  if user_id:query=query.filter(owner.id==user_id)
  total=query.count();rows=query.order_by(DraftStageEvent.created_at.desc(),DraftStageEvent.id.desc()).offset((page-1)*page_size).limit(page_size).all()
  return {'items':[{'id':e.id,'draft_id':d.id,'draft_title':d.title or t.name,'owner':{'id':o.id,'full_name':o.full_name,'external_id':o.external_id},'template_name':t.name,'stage_name':stage.name,'event_type':e.event_type,'created_at':e.created_at,'actor':a.full_name,'reason':e.reason,'result':'SUCCESS'} for e,d,t,o,a,stage in rows],'total':total,'page':page,'page_size':page_size}
 @r.get('/api/v1/requisite-sets')
 def requisite_sets(include_archived:bool=False,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u)
  query=s.query(RequisiteSet)
  if not include_archived:query=query.filter_by(status='ACTIVE')
  return [requisite_set_out(item) for item in query.order_by(RequisiteSet.name).all()]
 @r.post('/api/v1/requisite-sets',status_code=201)
 def create_requisite_set(p:RequisiteSetPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_requisite_editor(u);validate_requisite_entries(p.entries)
  if len(p.name.strip())<2:raise HTTPException(422,detail='Укажите название набора')
  if p.revision is not None:raise HTTPException(422,detail='При создании ревизия не указывается')
  item=RequisiteSet(name=p.name.strip(),entries=p.entries,created_by_id=u.id)
  s.add(item)
  try:s.commit()
  except IntegrityError:s.rollback();raise HTTPException(409,detail='Набор с таким названием уже существует')
  return requisite_set_out(item)
 @r.put('/api/v1/requisite-sets/{set_id}')
 def update_requisite_set(set_id:str,p:RequisiteSetPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_requisite_editor(u);validate_requisite_entries(p.entries)
  if len(p.name.strip())<2:raise HTTPException(422,detail='Укажите название набора')
  if p.revision is None:raise HTTPException(422,detail='Укажите текущую ревизию набора')
  existing=s.get(RequisiteSet,set_id)
  if not existing:raise HTTPException(404,detail='Набор не найден')
  if existing.status!='ACTIVE':raise HTTPException(409,detail='Архивный набор нельзя редактировать')
  for field in s.query(QuestionnaireField).all():
   cfg=field.config or {};source=cfg.get('default_source') or {}
   if source.get('set_id')!=set_id:continue
   entry=next((entry for entry in p.entries if entry['key']==source.get('field_key')),None)
   if entry and (error:=validate_answer(field,entry['value'])):raise HTTPException(422,detail=f'Реквизит «{entry["label"]}» не подходит вопросу «{field.label}»: {error}')
  result=s.execute(update(RequisiteSet).where(RequisiteSet.id==set_id,RequisiteSet.revision==p.revision,RequisiteSet.status=='ACTIVE').values(name=p.name.strip(),entries=p.entries,revision=p.revision+1,updated_at=now()))
  if result.rowcount!=1:s.rollback();raise HTTPException(409,detail='Набор изменён другим пользователем. Обновите страницу')
  try:s.commit()
  except IntegrityError:s.rollback();raise HTTPException(409,detail='Набор с таким названием уже существует')
  return requisite_set_out(s.get(RequisiteSet,set_id))
 @r.post('/api/v1/requisite-sets/{set_id}/archive')
 def archive_requisite_set(set_id:str,p:dict,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_requisite_editor(u);revision=p.get('revision')
  if not isinstance(revision,int) or isinstance(revision,bool):raise HTTPException(422,detail='Укажите текущую ревизию набора')
  result=s.execute(update(RequisiteSet).where(RequisiteSet.id==set_id,RequisiteSet.revision==revision,RequisiteSet.status=='ACTIVE').values(status='ARCHIVED',revision=revision+1,updated_at=now()))
  if result.rowcount!=1:s.rollback();raise HTTPException(409,detail='Набор уже изменён или архивирован')
  s.commit();return requisite_set_out(s.get(RequisiteSet,set_id))
 @r.get('/api/v1/contract-catalog')
 def catalog(q:str='',u=Depends(current_dependency),s:DBS=Depends(db)):
  query=s.query(DocumentTemplate).join(TemplateVersion,DocumentTemplate.current_version_id==TemplateVersion.id).filter(DocumentTemplate.status=='ACTIVE',DocumentTemplate.deleted_at.is_(None),TemplateVersion.status=='PUBLISHED')
  if q: query=query.filter(DocumentTemplate.name.ilike(f'%{q}%'))
  return [{**template_out(x,s),'stages':[stage_out(stage) for stage in version_stages(x.current_version_id,s,True)]} for x in query.order_by(DocumentTemplate.name).all()]
 @r.post('/api/v1/contract-drafts',status_code=201)
 def create_draft(payload:dict,u=Depends(current_dependency),s:DBS=Depends(db)):
  t=s.get(DocumentTemplate,payload.get('template_id'))
  if not t or t.deleted_at or t.status!='ACTIVE' or not t.current_version_id: raise HTTPException(404,detail='Опубликованный шаблон не найден')
  v=s.get(TemplateVersion,t.current_version_id); schema=schema_for(v.id,s)
  if not schema or schema.status!='PUBLISHED': raise HTTPException(409,detail='Анкета шаблона не опубликована')
  defaults={}
  for field in s.query(QuestionnaireField).filter_by(schema_id=schema.id).all():
   cfg=field.config or {};value=cfg.get('default_value');source=cfg.get('default_source')
   if source:
    item=s.get(RequisiteSet,source.get('set_id'))
    entry=next((entry for entry in (item.entries if item and item.status=='ACTIVE' else []) if entry['key']==source.get('field_key')),None)
    if entry and entry['value'] not in (None,'') and not validate_answer(field,entry['value']):value=entry['value']
    elif source.get('fallback')!='FIXED':value=None
   if value is not None:defaults[field.field_key]=copy.deepcopy(value)
  d=DocumentDraft(owner_id=u.id,template_version_id=v.id,questionnaire_schema_id=schema.id,answers=defaults,selected_stage_ids=[stage.id for stage in version_stages(v.id,s,True)]); s.add(d); s.commit(); return {'id':d.id,'template':template_out(t,s),'status':draft_status(d,s),'answers':d.answers,'selected_stage_ids':d.selected_stage_ids,'completed_stage_ids':[],'lock_completed_stages':v.lock_completed_stages,'stage_progress':stage_progress(d,v,s),'schema':schema_out(schema,s)}
 @r.get('/api/v1/contract-drafts')
 def drafts(u=Depends(current_dependency),s:DBS=Depends(db)):
  out=[]
  product_children=s.query(GeneratedDocument.draft_id).filter(GeneratedDocument.product_draft_id.is_not(None))
  for d in s.query(DocumentDraft).filter_by(owner_id=u.id).filter(DocumentDraft.deleted_at.is_(None),~DocumentDraft.id.in_(product_children)).order_by(DocumentDraft.updated_at.desc()).all():
   v=s.get(TemplateVersion,d.template_version_id); t=s.get(DocumentTemplate,v.template_id); g=s.query(GeneratedDocument).filter_by(draft_id=d.id).order_by(GeneratedDocument.generation_number.desc()).first(); out.append({'id':d.id,'title':d.title or t.name,'template_name':t.name,'template_version':v.version_number,'status':draft_status(d,s),'has_stages':bool(version_stages(v.id,s,True)),'created_at':d.created_at,'updated_at':d.updated_at,'generated':g.id if g else None,'generated_stale':bool(g and g.created_at<d.updated_at)})
  return out
 @r.get('/api/v1/contract-drafts/{id}')
 def draft(id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=own_draft(id,u,s); v=s.get(TemplateVersion,d.template_version_id); t=s.get(DocumentTemplate,v.template_id); schema=s.get(QuestionnaireSchema,d.questionnaire_schema_id); return {'id':d.id,'title':d.title or t.name,'status':draft_status(d,s),'answers':d.answers,'selected_stage_ids':[stage.id for stage in draft_stage_order(d,s)],'completed_stage_ids':d.completed_stage_ids or [],'stage_selection_frozen':stage_selection_frozen(d,s),'lock_completed_stages':v.lock_completed_stages,'stage_progress':stage_progress(d,v,s),'template':template_out(t,s),'schema':schema_out(schema,s)}
 @r.delete('/api/v1/contract-drafts/{id}')
 def delete_draft(id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=own_draft(id,u,s)
  if s.query(GeneratedDocument).filter(GeneratedDocument.draft_id==d.id,GeneratedDocument.product_draft_id.is_not(None)).first():
   raise HTTPException(409,detail='Удалите договорный продукт из истории')
  d.deleted_at=now(); s.commit(); return {'ok':True}
 @r.post('/api/v1/contract-drafts/{id}/duplicate',status_code=201)
 def duplicate(id:str,payload:dict|None=None,u=Depends(current_dependency),s:DBS=Depends(db)):
  import copy
  source=own_draft(id,u,s); version=s.get(TemplateVersion,source.template_version_id); template=s.get(DocumentTemplate,version.template_id)
  title=validated_draft_title((payload or {}).get('title',f'Копия — {source.title or template.name}'[:200]))
  new=DocumentDraft(owner_id=u.id,template_version_id=source.template_version_id,questionnaire_schema_id=source.questionnaire_schema_id,title=title,answers=copy.deepcopy(source.answers or {}),selected_stage_ids=[stage.id for stage in draft_stage_order(source,s)],completed_stage_ids=[],status='DRAFT')
  s.add(new); s.commit(); return draft(new.id,u,s)
 @r.patch('/api/v1/contract-drafts/{id}/title')
 def rename_draft(id:str,payload:dict,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=own_draft(id,u,s); d.title=validated_draft_title(payload.get('title')); d.updated_at=now(); s.commit(); return {'id':d.id,'title':d.title}
 @r.patch('/api/v1/contract-drafts/{id}/stages')
 def select_draft_stages(id:str,p:StageSelectionPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  own_draft(id,u,s)
  raise HTTPException(410,detail='Выбор этапов отменён. Все этапы шаблона включены в договор и открываются последовательно.')
 @r.post('/api/v1/contract-drafts/{id}/stages/{sid}/complete')
 def complete_draft_stage(id:str,sid:str,p:StageCompletionPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=locked_draft(s,id,u);v=s.get(TemplateVersion,d.template_version_id);ordered=draft_stage_order(d,s)
  if not ordered:raise HTTPException(409,detail='В договоре нет активных этапов')
  stage_ids=[stage.id for stage in ordered]
  if sid not in stage_ids:raise HTTPException(404,detail='Этап не существует в версии этого договора')
  schema=s.get(QuestionnaireSchema,d.questionnaire_schema_id);fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all();groups=s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all()
  known={field.field_key for field in fields}|{group.group_key for group in groups}
  if set(p.answers)-known:raise HTTPException(422,detail='Анкета содержит неизвестные поля')
  if any(field.field_key in p.answers and (field.config or {}).get('calculated') for field in fields):raise HTTPException(422,detail='Вычисляемые поля нельзя изменять')
  check_stage_answer_changes(d,v,s,p.answers)
  if sid in (d.completed_stage_ids or []):return {'id':d.id,'completed_stage_ids':d.completed_stage_ids,'stage_progress':stage_progress(d,v,s),'answers':d.answers}
  if sid!=next((stage_id for stage_id in stage_ids if stage_id not in (d.completed_stage_ids or [])),None):raise HTTPException(409,detail='Завершайте этапы последовательно')
  merged={**(d.answers or {}),**p.answers};scope=stage_ids[:stage_ids.index(sid)+1]
  scope_fields=[field for field in stage_fields(fields,scope,True) if owning_stage(field,ordered) in scope]
  scope_groups=[group for group in stage_groups(groups,scope,True) if owning_stage(group,ordered) in scope]
  scope_answers={field.field_key:merged[field.field_key] for field in scope_fields if field.field_key in merged}
  current_fields=[field for field in scope_fields if owning_stage(field,ordered)==sid]
  current_groups=[group for group in scope_groups if owning_stage(group,ordered)==sid]
  validate_condition_schema(fields)
  errors=validate_active_answers(current_fields,scope_answers)
  errors.update(validate_repeating_answers(current_groups,s,scope_fields,merged,True))
  if errors:raise HTTPException(422,detail={'message':'Этап не завершён: исправьте ответы','fields':errors})
  calculated_document_values(v.id,s,fields,{**scope_answers,**{group.group_key:merged[group.group_key] for group in scope_groups if group.group_key in merged}},scope,True)
  d.answers=merged;d.completed_stage_ids=[*(d.completed_stage_ids or []),sid];d.status='DRAFT';d.updated_at=now()
  s.add(DraftStageEvent(draft_id=d.id,stage_id=sid,actor_id=u.id,event_type='COMPLETED'))
  s.commit();return {'id':d.id,'completed_stage_ids':d.completed_stage_ids,'stage_progress':stage_progress(d,v,s),'answers':d.answers}
 @r.post('/api/v1/contract-drafts/{id}/stages/{sid}/unlock')
 def unlock_draft_stage(id:str,sid:str,p:StageUnlockPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u)
  if len(p.reason.strip())<3:raise HTTPException(422,detail='Укажите причину разблокировки (не менее трёх символов)')
  d=s.query(DocumentDraft).filter_by(id=id).with_for_update().populate_existing().first()
  if not d or d.deleted_at:raise HTTPException(404,detail='Черновик не найден')
  v=s.get(TemplateVersion,d.template_version_id);owned_template(v.template_id,u,s)
  ordered=draft_stage_order(d,s);ids=[stage.id for stage in ordered]
  if sid not in ids or sid not in (d.completed_stage_ids or []):raise HTTPException(409,detail='Этап не завершён')
  affected=[key for key in ids[ids.index(sid):] if key in (d.completed_stage_ids or [])]
  d.completed_stage_ids=[key for key in d.completed_stage_ids if key not in affected];d.status='DRAFT';d.updated_at=now()
  for key in affected:s.add(DraftStageEvent(draft_id=d.id,stage_id=key,actor_id=u.id,event_type='UNLOCKED',reason=p.reason.strip()))
  s.commit();return {'id':d.id,'completed_stage_ids':d.completed_stage_ids,'unlocked_stage_ids':affected,'stage_progress':stage_progress(d,v,s)}
 @r.post('/api/v1/contract-drafts/{id}/stages/allow-next')
 def allow_next_draft_stage(id:str,p:StageAuthorizationPayload|None=Body(default=None),u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u)
  d=own_admin_draft(id,u,s)
  raise HTTPException(410,detail='Разрешение этапов отменено. Следующий этап открывается автоматически после завершения предыдущего.')
 @r.patch('/api/v1/contract-drafts/{id}')
 def save(id:str,payload:AnswersPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=locked_draft(s,id,u); v=s.get(TemplateVersion,d.template_version_id); fields=s.query(QuestionnaireField).filter_by(schema_id=d.questionnaire_schema_id).all(); groups=s.query(RepeatingGroup).filter_by(template_version_id=d.template_version_id,status='ACTIVE').all(); known={x.field_key:x for x in fields}; known.update({x.group_key:x for x in groups})
  validate_condition_schema(fields)
  if set(payload.answers)-set(known): raise HTTPException(422,detail='Анкета содержит неизвестные поля')
  if any(k in payload.answers and (f.config or {}).get('calculated') for k,f in known.items() if isinstance(f,QuestionnaireField)): raise HTTPException(422,detail='Вычисляемые поля нельзя изменять')
  check_stage_answer_changes(d,v,s,payload.answers)
  answers={**(d.answers or {}),**payload.answers}; has_stages=bool(version_stages(d.template_version_id,s));selected=editable_stage_scope(d,s)
  legal_fields=stage_fields(fields,selected,has_stages);legal_groups=stage_groups(groups,selected,has_stages);legal_answers={x.field_key:answers[x.field_key] for x in legal_fields if x.field_key in answers}
  errors={} if selected else validate_active_answers(legal_fields,legal_answers)
  errors.update(validate_repeating_answers(legal_groups,s,legal_fields,answers,not bool(selected)))
  if selected:
   for field in legal_fields:
    value=answers.get(field.field_key)
    if not (field.config or {}).get('calculated') and value not in (None,'') and (message:=validate_answer(field,value)):errors[field.field_key]=message
  if errors: raise HTTPException(422,detail={'message':'Исправьте ответы','fields':errors})

  if answers!=(d.answers or {}):d.answers=answers;d.status='DRAFT';d.updated_at=now()
  s.commit(); return {'id':d.id,'status':draft_status(d,s),'answers':d.answers}
 @r.patch('/api/v1/contract-drafts/{id}/autosave')
 def autosave(id:str,payload:AnswersPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  d=locked_draft(s,id,u); v=s.get(TemplateVersion,d.template_version_id); fields=s.query(QuestionnaireField).filter_by(schema_id=d.questionnaire_schema_id).all(); groups=s.query(RepeatingGroup).filter_by(template_version_id=d.template_version_id,status='ACTIVE').all(); known={x.field_key for x in fields}|{x.group_key for x in groups}
  if set(payload.answers)-known: raise HTTPException(422,detail='Анкета содержит неизвестные поля')
  if any(x.field_key in payload.answers and (x.config or {}).get('calculated') for x in fields): raise HTTPException(422,detail='Вычисляемые поля нельзя изменять')
  check_stage_answer_changes(d,v,s,payload.answers)
  answers={**(d.answers or {}),**payload.answers};has_stages=bool(version_stages(d.template_version_id,s));selected=editable_stage_scope(d,s);legal_fields=stage_fields(fields,selected,has_stages);legal_groups=stage_groups(groups,selected,has_stages);errors=validate_repeating_answers(legal_groups,s,legal_fields,answers,False)
  if errors: raise HTTPException(422,detail={'message':'Не удалось сохранить черновик','fields':errors})
  for field in legal_fields:
   value=answers.get(field.field_key)
   if not (field.config or {}).get('calculated') and value not in (None,'') and (message:=validate_answer(field,value)) and message!='Заполните вариант «Иное»': errors[field.field_key]=message
  if errors: raise HTTPException(422,detail={'message':'Не удалось сохранить черновик','fields':errors})

  if answers!=(d.answers or {}):d.answers=answers;d.status='DRAFT';d.updated_at=now()
  s.commit(); return {'id':d.id,'status':draft_status(d,s),'answers':d.answers}
 @r.post('/api/v1/contract-drafts/{id}/generate',status_code=201)
 def generate(id:str,stage_id:str|None=None,u=Depends(current_dependency),s:DBS=Depends(db)):
  password=require_docx_protection_password()
  d=locked_draft(s,id,u); v=s.get(TemplateVersion,d.template_version_id); fields=s.query(QuestionnaireField).filter_by(schema_id=d.questionnaire_schema_id).all(); validate_condition_schema(fields); answers=d.answers or {};stages=version_stages(v.id,s,True);selected=[stage.id for stage in draft_stage_order(d,s)]
  ordered=draft_stage_order(d,s)
  if ordered:
   completed=set(d.completed_stage_ids or [])
   target_stage_id=stage_id or next((stage.id for stage in reversed(ordered) if stage.id in completed),None)
   target_index=next((index for index,stage in enumerate(ordered) if stage.id==target_stage_id),None)
   if target_index is None or any(stage.id not in completed for stage in ordered[:target_index+1]):raise HTTPException(409,detail='Завершите предыдущие и текущий этапы перед формированием DOCX')
   selected=[stage.id for stage in ordered[:[stage.id for stage in ordered].index(target_stage_id)+1]]
  elif stage_id:raise HTTPException(422,detail='Этап не выбран')
  legal_fields=stage_fields(fields,selected,bool(version_stages(v.id,s)));legal_answers={x.field_key:answers[x.field_key] for x in legal_fields if x.field_key in answers};errors=validate_active_answers(legal_fields,legal_answers)
  groups=stage_groups(s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all(),selected,bool(version_stages(v.id,s))); errors.update(validate_repeating_answers(groups,s,legal_fields,answers,True))
  if errors: raise HTTPException(422,detail={'message':'Заполните обязательные поля','fields':errors})
  bindings=validate_bindings(v,s); regions=validate_regions(v,s,bindings); all_groups=validate_repeating_groups(v,s,bindings,regions); active={x.field_key:x for x in ConditionEngine.active_fields(legal_fields,legal_answers)}; bindings=[x for x in bindings if x.binding_key in active];condition_values=condition_answers(legal_fields,legal_answers); included={x.id for x in regions if stage_applies(x.locator,selected,bool(version_stages(v.id,s))) and ConditionEngine.evaluate(x.include_when,condition_values)};generation_answers={**legal_answers,**{g.group_key:answers[g.group_key] for g in groups if g.group_key in answers}}; _,calculated_values,repeated=calculated_document_values(v.id,s,fields,generation_answers,selected,bool(version_stages(v.id,s))); values=formatted_bindings(bindings,calculated_values,fields); group_fields={x.id:x.fields for x in all_groups}; number=s.query(GeneratedDocument).filter_by(draft_id=d.id).count()+1; root=(Path(settings.storage)/'generated_contracts'/d.id).resolve(); root.mkdir(parents=True,exist_ok=True); target=root/f'{number}.docx'
  try: render_protected_docx(target,password,lambda path:render_docx(v,bindings,values,path,regions,included,all_groups,repeated,group_fields))
  except (ValueError,IndexError,KeyError,CalculationError) as exc: raise HTTPException(422,detail=f'Не удалось безопасно сформировать DOCX: {exc}')
  raw=target.read_bytes(); g=GeneratedDocument(draft_id=d.id,template_version_id=v.id,generation_number=number,path=str(target),sha256=hashlib.sha256(raw).hexdigest(),mime_type=DOCX_MIME,size=len(raw),created_by_id=u.id); s.add(g)
  if not ordered or target_stage_id==ordered[-1].id:d.status='GENERATED'
  s.commit(); return {'id':g.id,'generation_number':number,'filename':f'Договор_{number}.docx','download_url':f'/api/v1/generated-documents/{g.id}/download','stage_id':target_stage_id if ordered else None,'status':draft_status(d,s)}
 @r.get('/api/v1/generated-documents/{id}/download')
 def generated(id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  g=s.get(GeneratedDocument,id)
  if not g: raise HTTPException(404,detail='Документ не найден')
  d=own_draft(g.draft_id,u,s)
  if g.product_draft_id:
   product_draft=s.get(ContractProductDraft,g.product_draft_id)
   if not product_draft or product_draft.deleted_at or product_draft.owner_id!=u.id: raise HTTPException(404,detail='Документ не найден')
  t=s.get(DocumentTemplate,s.get(TemplateVersion,d.template_version_id).template_id); return FileResponse(safe_file(g.path,'generated_contracts',g.sha256),filename=f'{t.name}.docx',media_type=DOCX_MIME)
 @r.get(prefix)
 def templates(u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); query=s.query(DocumentTemplate).filter(DocumentTemplate.deleted_at.is_(None))
  if 'administrator' not in roles(u): query=query.filter_by(owner_id=u.id)
  return [template_out(x,s) for x in query.order_by(DocumentTemplate.updated_at.desc()).all()]
 @r.post(prefix,status_code=201)
 def create_template(payload:CreateTemplate,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); code=payload.code.upper()
  if s.query(DocumentTemplate).filter_by(owner_id=u.id,code=code).first(): raise HTTPException(409,detail='Шаблон с таким кодом уже существует')
  x=DocumentTemplate(owner_id=u.id,code=code,name=payload.name.strip(),category=payload.category.strip(),description=payload.description.strip()); s.add(x); s.flush(); s.add(TemplateAuditEvent(template_id=x.id,actor_id=u.id,event_type='TEMPLATE_CREATED')); s.commit(); return template_out(x,s)
 @r.delete(prefix+'/{tid}')
 def delete_template(tid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); t=owned_template(tid,u,s)
  versions=s.query(TemplateVersion).filter_by(template_id=t.id)
  version_ids=[v.id for v in versions]
  used=bool(version_ids and (s.query(DocumentDraft).filter(DocumentDraft.template_version_id.in_(version_ids)).first() or s.query(ContractProductVariant).filter(ContractProductVariant.template_version_id.in_(version_ids)).first()))
  published=bool(versions.filter(TemplateVersion.status.in_(['PUBLISHED','SUPERSEDED'])).first())
  if t.status!='DRAFT' or published or used: raise HTTPException(409,detail='Шаблон используется. Архивируйте его вместо удаления.')
  t.deleted_at=now(); s.add(TemplateAuditEvent(template_id=t.id,actor_id=u.id,event_type='TEMPLATE_DELETED')); s.commit(); return {'ok':True}
 @r.post(prefix+'/{tid}/archive')
 def archive_template(tid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); t=owned_template(tid,u,s)
  if t.status!='ACTIVE': raise HTTPException(409,detail='Архивировать можно только опубликованный шаблон')
  active_product=s.query(ContractProductVariant).join(ContractProductVersion,ContractProductVariant.product_version_id==ContractProductVersion.id).join(ContractProduct,ContractProductVersion.product_id==ContractProduct.id).filter(ContractProduct.status=='ACTIVE',ContractProduct.deleted_at.is_(None),ContractProductVersion.status=='PUBLISHED',ContractProductVariant.template_version_id==t.current_version_id).first()
  if active_product: raise HTTPException(409,detail='Сначала архивируйте договорный продукт, использующий этот шаблон')
  t.status='ARCHIVED';t.updated_at=now();s.add(TemplateAuditEvent(template_id=t.id,actor_id=u.id,event_type='TEMPLATE_ARCHIVED'));s.commit();return template_out(t,s)
 @r.post(prefix+'/{tid}/restore')
 def restore_template(tid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);t=owned_template(tid,u,s)
  v=s.get(TemplateVersion,t.current_version_id) if t.current_version_id else None
  if t.status!='ARCHIVED' or not v or v.status!='PUBLISHED':raise HTTPException(409,detail='Восстановить можно архивный шаблон с опубликованной версией')
  t.status='ACTIVE';t.updated_at=now();s.add(TemplateAuditEvent(template_id=t.id,actor_id=u.id,event_type='TEMPLATE_RESTORED'));s.commit();return template_out(t,s)
 @r.get(prefix+'/{tid}')
 def get_template(tid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); return template_out(owned_template(tid,u,s),s)
 @r.patch(prefix+'/{tid}')
 def rename_template(tid:str,payload:RenameTemplate,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);t=owned_template(tid,u,s);name=payload.name.strip()
  if len(name)<2:raise HTTPException(422,detail='Название должно содержать от 2 до 240 символов')
  if t.name!=name:
   t.name=name;t.updated_at=now();s.add(TemplateAuditEvent(template_id=t.id,actor_id=u.id,event_type='TEMPLATE_RENAMED'));s.commit()
  return template_out(t,s)
 @r.get(prefix+'/{tid}/versions')
 def versions(tid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); owned_template(tid,u,s); return [version_out(x) for x in s.query(TemplateVersion).filter_by(template_id=tid).order_by(TemplateVersion.version_number.desc()).all()]
 @r.post(prefix+'/{tid}/versions',status_code=201)
 async def upload(tid:str,file:UploadFile=File(...),u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); t=owned_template(tid,u,s); raw=await file.read(); filename=Path(file.filename or '').name; validate_docx(filename,file.content_type or '',raw); last=s.query(TemplateVersion).filter_by(template_id=t.id).order_by(TemplateVersion.version_number.desc()).first(); v=TemplateVersion(template_id=t.id,version_number=last.version_number+1 if last else 1,original_filename=filename,source_path='',source_sha256=hashlib.sha256(raw).hexdigest(),source_size=len(raw),mime_type=DOCX_MIME,structure_fingerprint='',created_by_id=u.id); s.add(v); s.flush(); root=(Path(settings.storage)/'template_sources'/t.id/v.id).resolve(); root.mkdir(parents=True); path=root/'source.docx'; path.write_bytes(raw); path.chmod(0o444); preview=adapter.preview(path); v.source_path=str(path); v.structure_fingerprint=preview['structure_fingerprint']; v.preview_metadata={'adapter':preview['adapter'],'node_count':len(preview['nodes']),'limitations':preview['limitations']}; schema_for(v.id,s,True,u); s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='VERSION_UPLOADED')); s.commit(); return version_out(v)
 @r.get(prefix+'/{tid}/versions/{vid}/preview')
 def preview(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  result=adapter.preview(safe_source(v))
  if result['structure_fingerprint']!=v.structure_fingerprint: raise HTTPException(409,detail='Структура исходного файла изменилась')
  return result
 @r.get(prefix+'/{tid}/versions/{vid}/source')
 def source(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  return FileResponse(safe_source(v),filename=v.original_filename,media_type=DOCX_MIME)
 @r.get(prefix+'/{tid}/versions/{vid}/binding-candidates')
 def binding_candidates(tid:str,vid:str,rf_id:str|None=None,variant:str|None=None,status:str|None=None,operation:str|None=None,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  items=(v.preview_metadata or {}).get('binding_candidates',[])
  filters={'rf_id':rf_id,'variant':variant,'status':status,'operation':operation}
  return [item for item in items if all(value is None or item.get(key)==value for key,value in filters.items())]
 @r.patch(prefix+'/{tid}/versions/{vid}/binding-candidates/{candidate_id}')
 def decide_binding_candidate(tid:str,vid:str,candidate_id:str,p:CandidateDecisionPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  metadata=copy.deepcopy(v.preview_metadata or {}); candidates=metadata.get('binding_candidates',[])
  candidate=next((x for x in candidates if x.get('candidate_id')==candidate_id),None)
  if candidate is None: raise HTTPException(404,detail='Кандидат разметки не найден')
  candidate['review_decision']=p.decision
  candidate['status']='REVIEW_REQUIRED' if p.decision=='REJECTED' else candidate.get('status','CANDIDATE_FOUND')
  metadata['binding_candidates']=candidates; v.preview_metadata=metadata
  s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='BINDING_CANDIDATE_'+p.decision,metadata_json={'candidate_id':candidate_id}))
  s.commit(); return candidate
 @r.post(prefix+'/{tid}/versions/{vid}/binding-candidates/{candidate_id}/materialize')
 def materialize_candidate(tid:str,vid:str,candidate_id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  from app.binding_materialization import BindingMaterializationService,MaterializationError
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  try:return BindingMaterializationService(s,u).materialize(v,candidate_id,manual=True)
  except MaterializationError as exc:s.rollback();raise HTTPException(422,detail=str(exc))
 @r.post(prefix+'/{tid}/versions/{vid}/binding-candidates/auto-materialize')
 def auto_materialize_candidates(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  from app.binding_materialization import BindingMaterializationService,MaterializationError
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  service=BindingMaterializationService(s,u);done=[];blocked=[]
  for item in list((v.preview_metadata or {}).get('binding_candidates',[])):
   try:done.append(service.materialize(v,item['candidate_id'],manual=False)['candidate_id'])
   except MaterializationError as exc:s.rollback();v=s.get(TemplateVersion,vid);blocked.append({'candidate_id':item['candidate_id'],'reason':str(exc)})
  return {'materialized':done,'blocked':blocked}
 @r.post(prefix+'/{tid}/versions/{vid}/binding-candidates/batch-materialize')
 def batch_materialize_candidates(tid:str,vid:str,p:CandidateBatchPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  from app.binding_materialization import BindingMaterializationService,MaterializationError
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  if len(set(p.candidate_ids))!=len(p.candidate_ids):raise HTTPException(422,detail='Список содержит дубликаты')
  service=BindingMaterializationService(s,u);done=[]
  try:
   for candidate_id in p.candidate_ids:done.append(service.materialize(v,candidate_id,manual=True)['candidate_id']);v=s.get(TemplateVersion,vid)
  except MaterializationError as exc:s.rollback();raise HTTPException(422,detail={'message':str(exc),'materialized_before_error':done})
  return {'materialized':done}
 @r.delete(prefix+'/{tid}/versions/{vid}/binding-candidates/{candidate_id}/materialization')
 def rollback_candidate(tid:str,vid:str,candidate_id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  from app.binding_materialization import BindingMaterializationService,MaterializationError
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  try:return BindingMaterializationService(s,u).rollback(v,candidate_id)
  except MaterializationError as exc:s.rollback();raise HTTPException(422,detail=str(exc))
 @r.post(prefix+'/{tid}/versions/{vid}/test-drive',status_code=201)
 def draft_test_drive(tid:str,vid:str,p:AnswersPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  # Частично настроенный DOCX допускается к тестовой генерации.
  # Все существующие привязки и условия проверяются ниже.
  if not s.query(DocumentBinding).filter_by(
   template_version_id=v.id,status='ACTIVE'
  ).first():
   raise HTTPException(422,detail='Создайте хотя бы одну привязку к DOCX')
  schema=schema_for(v.id,s);fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
  known={x.field_key for x in fields}
  known.update(x.group_key for x in s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all())
  if set(p.answers)-known:raise HTTPException(422,detail='Анкета содержит неизвестные поля')
  validate_condition_schema(fields);stages=version_stages(v.id,s,True);selected=validate_stage_ids(v.id,p.selected_stage_ids or [],s,True)
  if stages and not selected:raise HTTPException(422,detail='Выберите этапы для тестового документа')
  legal_fields=stage_fields(fields,selected,bool(version_stages(v.id,s)));legal_answers={x.field_key:p.answers[x.field_key] for x in legal_fields if x.field_key in p.answers};errors=validate_active_answers(legal_fields,legal_answers)
  groups=stage_groups(s.query(RepeatingGroup).filter_by(template_version_id=v.id,status='ACTIVE').all(),selected,bool(version_stages(v.id,s)));errors.update(validate_repeating_answers(groups,s,legal_fields,p.answers,True))
  if errors:raise HTTPException(422,detail={'message':'Исправьте тестовые ответы','fields':errors})
  bindings=validate_bindings(v,s);regions=validate_regions(v,s,bindings);all_groups=validate_repeating_groups(v,s,bindings,regions)
  active={x.field_key:x for x in ConditionEngine.active_fields(legal_fields,legal_answers)};bindings=[x for x in bindings if x.binding_key in active];legal=condition_answers(legal_fields,legal_answers);included={x.id for x in regions if stage_applies(x.locator,selected,bool(version_stages(v.id,s))) and ConditionEngine.evaluate(x.include_when,legal)}
  generation_answers={**legal_answers,**{g.group_key:p.answers[g.group_key] for g in groups if g.group_key in p.answers}};_,calculated,repeated=calculated_document_values(v.id,s,fields,generation_answers,selected,bool(version_stages(v.id,s)));values=formatted_bindings(bindings,calculated,fields);group_fields={x.id:x.fields for x in all_groups}
  document_id=str(uuid.uuid4());root=(Path(settings.storage)/'test_contracts'/v.id).resolve();root.mkdir(parents=True,exist_ok=True);target=root/f'{document_id}.docx'
  try:
   render_docx(v,bindings,values,target,regions,included,all_groups,repeated,group_fields)
   marked=Document(target);marked.core_properties.title='ТЕСТОВЫЙ ДОКУМЕНТ';marked.core_properties.comments='Создано в draft test-drive. Не является официальным договором.'
   for section in marked.sections:
    paragraph=section.header.paragraphs[0] if section.header.paragraphs else section.header.add_paragraph();paragraph.text='ТЕСТОВЫЙ ДОКУМЕНТ · НЕ ДЛЯ ПОДПИСАНИЯ'
   marked.save(target)
  except (ValueError,IndexError,KeyError,CalculationError) as exc:raise HTTPException(422,detail=f'Не удалось сформировать тестовый DOCX: {exc}')
  raw=target.read_bytes();checksum=hashlib.sha256(raw).hexdigest();metadata=copy.deepcopy(v.preview_metadata or {});documents=metadata.get('test_documents',[]);documents.append({'id':document_id,'path':str(target),'sha256':checksum,'configuration_fingerprint':publication_fingerprint(v,s),'created_by_id':u.id,'created_at':now().isoformat()});metadata['test_documents']=documents[-20:];v.preview_metadata=metadata
  s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='DRAFT_TEST_DOCUMENT_GENERATED',metadata_json={'document_id':document_id,'sha256':checksum}));s.commit()
  return {'id':document_id,'test_only':True,'sha256':checksum,'download_url':f'{prefix}/{tid}/versions/{vid}/test-documents/{document_id}/download'}
 @r.get(prefix+'/{tid}/versions/{vid}/test-documents/{document_id}/download')
 def download_test_document(tid:str,vid:str,document_id:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  item=next((x for x in (v.preview_metadata or {}).get('test_documents',[]) if x.get('id')==document_id and (x.get('created_by_id')==u.id or 'administrator' in roles(u))),None)
  if not item:raise HTTPException(404,detail='Тестовый документ не найден')
  return FileResponse(safe_file(item['path'],'test_contracts',item['sha256']),filename=f'ТЕСТОВЫЙ_{t.name}.docx',media_type=DOCX_MIME)
 @r.get(prefix+'/{tid}/versions/{vid}/questionnaire')
 def questionnaire(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  return schema_out(schema_for(v.id,s,True,u),s)
 @r.post(prefix+'/{tid}/versions/{vid}/copy-questions')
 def copy_questions(tid:str,vid:str,p:CopyQuestionsPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); target,t=owned_version(vid,u,s); require_draft(target)
  if t.id!=tid or p.source_version_id==vid: raise HTTPException(422,detail='Выберите другую версию того же шаблона')
  source=s.get(TemplateVersion,p.source_version_id)
  if not source or source.template_id!=tid: raise HTTPException(404,detail='Исходная версия не найдена')
  source_schema=schema_for(source.id,s)
  if not source_schema: raise HTTPException(422,detail='В исходной версии нет анкеты')
  source_fields=s.query(QuestionnaireField).filter_by(schema_id=source_schema.id).order_by(QuestionnaireField.position).all()
  ids=set(p.field_ids) if p.field_ids is not None else {x.id for x in source_fields}
  if not ids or len(ids)!=(len(p.field_ids) if p.field_ids is not None else len(ids)) or ids-{x.id for x in source_fields}:
   raise HTTPException(422,detail='Выберите существующие вопросы без повторов')
  selected=[x for x in source_fields if x.id in ids]
  target_schema=schema_for(target.id,s,True,u)
  existing=s.query(QuestionnaireField).filter_by(schema_id=target_schema.id).all()
  occupied={x.field_key for x in existing}; collisions=occupied & {x.field_key for x in selected}
  if collisions: raise HTTPException(409,detail={'message':'В целевой версии уже есть вопросы с такими ключами','field_keys':sorted(collisions)})
  available=occupied|{x.field_key for x in selected}
  dependencies=set()
  def condition_keys(node):
   if not isinstance(node,dict): return set()
   return ({node['field_key']} if isinstance(node.get('field_key'),str) else set())|set().union(*(condition_keys(child) for child in node.get('conditions',[]) if isinstance(child,dict)))|condition_keys(node.get('condition'))|condition_keys(node.get('previous_condition'))
  for x in selected:
   cfg=x.config or {}
   for condition in (cfg.get('visible_when'),cfg.get('required_when')):
    if condition: dependencies|=condition_keys(condition)
  missing=dependencies-available
  if missing: raise HTTPException(422,detail={'message':'Добавьте зависимые вопросы к выбору','field_keys':sorted(missing)})
  position=max((x.position for x in existing),default=0)
  created=[]
  for x in selected:
   position+=1
   item=QuestionnaireField(schema_id=target_schema.id,field_key=x.field_key,label=x.label,field_type=x.field_type,required=x.required,position=position,config={**copy.deepcopy(x.config or {}),'stage_ids':[]})
   s.add(item);created.append(item)
  s.flush()
  try:
   fields=s.query(QuestionnaireField).filter_by(schema_id=target_schema.id).all()
   validate_condition_schema(fields);validate_calculations(target.id,s)
  except HTTPException: s.rollback();raise
  s.add(TemplateAuditEvent(template_id=t.id,template_version_id=target.id,actor_id=u.id,event_type='QUESTIONS_COPIED',metadata_json={'source_version_id':source.id,'count':len(created)}))
  s.commit()
  return {'count':len(created),'fields':[field_out(x) for x in created]}
 @r.get(prefix+'/{tid}/versions/{vid}/stages')
 def list_stages(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  return [stage_out(x) for x in version_stages(v.id,s)]
 @r.patch(prefix+'/{tid}/versions/{vid}/stage-locking')
 def set_stage_locking(tid:str,vid:str,p:StageLockSettingPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  v.lock_completed_stages=p.enabled
  s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='STAGE_LOCKING_CHANGED',metadata_json={'enabled':p.enabled}))
  s.commit();return version_out(v)
 @r.get(prefix+'/{tid}/versions/{vid}/locked-drafts')
 def locked_version_drafts(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  rows=s.query(DocumentDraft).filter_by(template_version_id=v.id).filter(DocumentDraft.deleted_at.is_(None)).order_by(DocumentDraft.updated_at.desc()).all()
  active=version_stages(v.id,s,True)
  return [{'id':d.id,'title':d.title or t.name,'owner':s.get(User,d.owner_id).external_id,'selected_stage_ids':[stage.id for stage in draft_stage_order(d,s)],'completed_stage_ids':d.completed_stage_ids or [],'stage_progress':stage_progress(d,v,s),'next_stage':None} for d in rows if d.completed_stage_ids]
 @r.post(prefix+'/{tid}/versions/{vid}/stages',status_code=201)
 def create_stage(tid:str,vid:str,p:StagePayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  locked=s.query(TemplateVersion).filter_by(id=v.id).with_for_update().populate_existing().one();require_draft(locked)
  if len(p.name.strip())<2:raise HTTPException(422,detail='Название этапа должно содержать минимум два символа')
  stages=version_stages(v.id,s)
  if len(stages)>=100:raise HTTPException(422,detail='Допускается не более 100 этапов')
  stage=ContractStage(template_version_id=v.id,name=p.name.strip(),description=p.description.strip(),status=p.status,position=max((x.position for x in stages),default=0)+1,created_by_id=u.id)
  s.add(stage);s.flush();s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='CONTRACT_STAGE_CREATED',metadata_json={'stage_id':stage.id}));s.commit();return stage_out(stage)
 @r.patch(prefix+'/{tid}/versions/{vid}/stages/order')
 def order_stages(tid:str,vid:str,p:StageOrderPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  # Serialize edits for this version before reading positions. A row lock on
  # the parent also covers an empty stage list; row locks alone would not.
  locked=s.query(TemplateVersion).filter_by(id=v.id).with_for_update().populate_existing().one()
  require_draft(locked)
  stages=s.query(ContractStage).filter_by(template_version_id=v.id).order_by(ContractStage.position,ContractStage.id).with_for_update().all();by_id={x.id:x for x in stages}
  if len(p.stage_ids)!=len(stages) or len(set(p.stage_ids))!=len(stages) or set(p.stage_ids)!=set(by_id):raise HTTPException(422,detail='Передайте все этапы текущей версии')
  if p.stage_ids==[x.id for x in stages]:return [stage_out(x) for x in stages]
  offset=max((x.position for x in stages),default=0)+1
  try:
   for index,x in enumerate(stages):s.execute(update(ContractStage).where(ContractStage.id==x.id).values(position=offset+index))
   for index,id in enumerate(p.stage_ids):s.execute(update(ContractStage).where(ContractStage.id==id).values(position=index+1))
   s.commit()
  except Exception:s.rollback();raise
  return [stage_out(x) for x in version_stages(v.id,s)]
 @r.patch(prefix+'/{tid}/versions/{vid}/stages/{sid}')
 def update_stage(tid:str,vid:str,sid:str,p:StagePayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v);x=s.get(ContractStage,sid)
  if t.id!=tid or not x or x.template_version_id!=v.id:raise HTTPException(404,detail='Этап не найден')
  if len(p.name.strip())<2:raise HTTPException(422,detail='Название этапа должно содержать минимум два символа')
  x.name=p.name.strip();x.description=p.description.strip();x.status=p.status;s.commit();return stage_out(x)
 @r.delete(prefix+'/{tid}/versions/{vid}/stages/{sid}',status_code=204)
 def delete_stage(tid:str,vid:str,sid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Этап не найден')
  locked=s.query(TemplateVersion).filter_by(id=v.id).with_for_update().populate_existing().one();require_draft(locked)
  x=s.get(ContractStage,sid)
  if t.id!=tid or not x or x.template_version_id!=v.id:raise HTTPException(404,detail='Этап не найден')
  schema=schema_for(v.id,s)
  fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
  regions=s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id).all()
  groups=s.query(RepeatingGroup).filter_by(template_version_id=v.id).all()
  if any(sid in (f.config or {}).get('stage_ids',[]) for f in fields) or any(sid in (r.locator or {}).get('stage_ids',[]) for r in regions) or any(sid in (g.config or {}).get('stage_ids',[]) for g in groups):raise HTTPException(409,detail='Сначала снимите назначения этапа с вопросов и областей Word')
  s.delete(x);s.commit()
 @r.patch(prefix+'/{tid}/versions/{vid}/conditional-regions/{rid}/stages')
 def assign_region_stages(tid:str,vid:str,rid:str,p:StageAssignmentPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v);x=s.get(ConditionalDocumentRegion,rid)
  if t.id!=tid or not x or x.template_version_id!=v.id:raise HTTPException(404,detail='Область не найдена')
  validate_stage_ids(v.id,p.stage_ids,s);x.locator={**x.locator,'stage_ids':p.stage_ids};s.commit();return region_out(x)
 @r.patch(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}/stages')
 def assign_group_stages(tid:str,vid:str,gid:str,p:StageAssignmentPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v);x=s.get(RepeatingGroup,gid)
  if t.id!=tid or not x or x.template_version_id!=v.id:raise HTTPException(404,detail='Группа не найдена')
  validate_stage_ids(v.id,p.stage_ids,s);x.config={**(x.config or {}),'stage_ids':p.stage_ids};s.commit();return repeating_group_out(x,s)
 @r.patch(prefix+'/{tid}/versions/{vid}/fields/order')
 def reorder_fields(tid:str,vid:str,p:FieldOrderPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s);require_draft(v)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  schema=schema_for(v.id,s)
  if not schema:raise HTTPException(422,detail='Анкета не найдена')
  s.query(QuestionnaireSchema).filter_by(id=schema.id).with_for_update().one()
  fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).order_by(QuestionnaireField.position,QuestionnaireField.id).with_for_update().all()
  by_id={field.id:field for field in fields}
  if len(p.field_ids)!=len(fields) or len(set(p.field_ids))!=len(fields) or set(p.field_ids)!=set(by_id):
   raise HTTPException(422,detail='Передайте все вопросы текущей версии без повторов')
  if set(p.group_updates)-set(by_id) or any(not isinstance(name,str) or not name.strip() or len(name.strip())>160 for name in p.group_updates.values()):
   raise HTTPException(422,detail='Укажите существующие вопросы и непустые названия разделов до 160 символов')
  group_at=lambda id:p.group_updates.get(id,(by_id[id].config or {}).get('group') or 'Основные сведения').strip()
  final_groups=[group_at(id) for id in p.field_ids]
  current_groups=[((field.config or {}).get('group') or 'Основные сведения').strip() for field in fields]
  if final_groups!=current_groups:
   seen=set();previous=None
   for name in final_groups:
    if name!=previous:
     if name in seen:raise HTTPException(422,detail='Вопросы одного раздела должны идти подряд')
     seen.add(name);previous=name
  changed_groups={id:name.strip() for id,name in p.group_updates.items() if name.strip()!=((by_id[id].config or {}).get('group') or 'Основные сведения').strip()}
  if p.field_ids==[field.id for field in fields] and not changed_groups:return {'fields':[field_out(field) for field in fields]}
  # Move all rows outside occupied positions before assigning the final order.
  offset=max((field.position for field in fields),default=0)+1
  try:
   for index,field in enumerate(fields):s.execute(update(QuestionnaireField).where(QuestionnaireField.id==field.id).values(position=offset+index))
   for index,id in enumerate(p.field_ids):s.execute(update(QuestionnaireField).where(QuestionnaireField.id==id).values(position=index+1))
   for id,name in changed_groups.items():by_id[id].config={**(by_id[id].config or {}),'group':name}
   s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='QUESTIONS_REORDERED'))
   s.commit()
  except Exception:s.rollback();raise
  return {'fields':[field_out(field) for field in s.query(QuestionnaireField).filter_by(schema_id=schema.id).order_by(QuestionnaireField.position).all()]}

 @r.post(prefix+'/{tid}/versions/{vid}/fields',status_code=201)
 def create_field(tid:str,vid:str,p:FieldPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); validate_field_payload(p); validate_default_source(p,s)
  schema=schema_for(v.id,s)
  if not schema:
   s.query(TemplateVersion).filter_by(id=v.id).with_for_update().one()
   schema=schema_for(v.id,s,True,u)
  s.query(QuestionnaireSchema).filter_by(id=schema.id).with_for_update().one()
  validate_stage_ids(v.id,p.stage_ids,s)
  if len(p.stage_ids)>1:raise HTTPException(422,detail='Вопрос может относиться только к одному этапу')
  existing_fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all()
  if s.query(QuestionnaireField).filter_by(schema_id=schema.id,field_key=p.field_key).first(): raise HTTPException(409,detail='Поле с таким ключом уже существует')
  occupied={field.position for field in existing_fields}
  position=p.position if p.position not in occupied else max(occupied,default=0)+1
  config=field_config(p);config['group']=canonical_group(p.group,existing_fields)
  x=QuestionnaireField(schema_id=schema.id,field_key=p.field_key,label=p.label,field_type=p.field_type,required=p.required,position=position,config=config); s.add(x)
  try:
   s.flush()
   validate_condition_schema(s.query(QuestionnaireField).filter_by(schema_id=schema.id).all())
   validate_regions(v,s)
   validate_calculations(v.id,s)
   s.commit()
  except IntegrityError:
   s.rollback();raise HTTPException(409,detail='Вопрос или его позиция изменились одновременно с вашим запросом. Обновите анкету и повторите сохранение.')
  except HTTPException: s.rollback();raise
  return field_out(x)
 @r.patch(prefix+'/{tid}/versions/{vid}/fields/{fid}')
 def update_field(tid:str,vid:str,fid:str,p:FieldPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); validate_field_payload(p); validate_default_source(p,s); schema=schema_for(v.id,s)
  if schema:s.query(QuestionnaireSchema).filter_by(id=schema.id).with_for_update().one()
  x=s.get(QuestionnaireField,fid)
  validate_stage_ids(v.id,p.stage_ids,s)
  if len(p.stage_ids)>1:raise HTTPException(422,detail='Вопрос может относиться только к одному этапу')
  if not x or not schema or x.schema_id!=schema.id: raise HTTPException(404,detail='Поле не найдено')
  duplicate=s.query(QuestionnaireField).filter(QuestionnaireField.schema_id==schema.id,QuestionnaireField.field_key==p.field_key,QuestionnaireField.id!=x.id).first()
  if duplicate: raise HTTPException(409,detail='Поле с таким ключом уже существует')
  # Field editing does not reorder questions; the dedicated order endpoint owns position.
  if x.field_key!=p.field_key:
   for binding in s.query(DocumentBinding).filter_by(field_id=x.id): binding.binding_key=p.field_key
  config=field_config(p);config['group']=canonical_group(p.group,s.query(QuestionnaireField).filter(QuestionnaireField.schema_id==schema.id,QuestionnaireField.id!=x.id).all())
  x.field_key=p.field_key; x.label=p.label; x.field_type=p.field_type; x.required=p.required; x.config=config
  try:
   s.flush()
   validate_condition_schema(s.query(QuestionnaireField).filter_by(schema_id=schema.id).all())
   validate_regions(v,s)
   validate_calculations(v.id,s)
   s.commit()
  except IntegrityError:
   s.rollback();raise HTTPException(409,detail='Вопрос изменился одновременно с вашим запросом. Обновите анкету и повторите сохранение.')
  except HTTPException: s.rollback();raise
  return field_out(x)
 @r.get(prefix+'/{tid}/versions/{vid}/fields/{fid}/dependencies')
 def field_dependencies(tid:str,vid:str,fid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  schema=schema_for(v.id,s);field=s.get(QuestionnaireField,fid)
  if not field or not schema or field.schema_id!=schema.id:raise HTTPException(404,detail='Вопрос не найден')
  return {'dependencies':question_dependencies(field,v,s)}
 @r.delete(prefix+'/{tid}/versions/{vid}/fields/{fid}',status_code=204)
 def delete_field(tid:str,vid:str,fid:str,p:DeleteFieldPayload|None=Body(default=None),u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); schema=schema_for(v.id,s)
  if schema:s.query(QuestionnaireSchema).filter_by(id=schema.id).with_for_update().one()
  x=s.get(QuestionnaireField,fid)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  if not x or not schema or x.schema_id!=schema.id: raise HTTPException(404,detail='Поле не найдено')
  dependencies=question_dependencies(x,v,s);expected={f"{item['kind']}:{item['id']}" for item in dependencies}
  if expected and (p is None or set(p.confirmed_dependencies)!=expected or len(p.confirmed_dependencies)!=len(expected)):
   raise HTTPException(409,detail={'message':'Связи вопроса изменились. Проверьте их и подтвердите удаление повторно.','dependencies':dependencies})
  if any(item.get('complex') for item in dependencies) and not p.acknowledge_logic_change:
   raise HTTPException(409,detail={'message':'Подтвердите изменение логики условий и вычислений.','dependencies':dependencies})
  key=x.field_key
  try:
   for binding in s.query(DocumentBinding).filter_by(template_version_id=v.id).all():
    if binding.field_id==x.id or binding.binding_key==key:s.delete(binding)
   for other in s.query(QuestionnaireField).filter_by(schema_id=schema.id).all():
    if other.id==x.id:continue
    cfg=copy.deepcopy(other.config or {});changed=False
    for name in ('visible_when','required_when','document_condition'):
     if _references_question(cfg.get(name),key):cfg[name]=_prune_question_condition(cfg[name],key);changed=True
    if any(_references_question(cfg.get(name),key) for name in ('expression','text_expression')):
     cfg.update({'calculated':False,'expression':None,'text_expression':None});changed=True
    if changed:other.config=cfg
   for region in s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id).all():
    if _references_question(region.include_when,key):region.include_when={'operator':'ALWAYS'}
   for group in s.query(RepeatingGroup).filter_by(template_version_id=v.id).all():
    cfg=copy.deepcopy(group.config or {})
    if _references_question(cfg.get('visible_when'),key):cfg['visible_when']=_prune_question_condition(cfg['visible_when'],key);group.config=cfg
    for row_field in s.query(RepeatingGroupField).filter_by(group_id=group.id).all():
     cfg=copy.deepcopy(row_field.config or {});changed=False
     if _references_question(cfg.get('visible_when'),key):cfg['visible_when']=_prune_question_condition(cfg['visible_when'],key);changed=True
     if any(_references_question(cfg.get(name),key) for name in ('expression','text_expression')):
      cfg.update({'calculated':False,'expression':None,'text_expression':None});changed=True
     if changed:row_field.config=cfg
   for mapping in s.query(ContractProductFieldMapping).filter_by(target_field_id=x.id).all():
    variant=s.get(ContractProductVariant,mapping.variant_id);product_version=s.get(ContractProductVersion,variant.product_version_id)
    if product_version.status!='DRAFT':raise HTTPException(409,detail='Вопрос связан с опубликованным договорным продуктом; его конфигурацию нельзя изменять')
    s.delete(mapping)
   s.delete(x);s.flush()
   s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='QUESTION_DELETED',metadata_json={'field_key':key,'dependency_count':len(dependencies)}))
   s.commit()
  except Exception:s.rollback();raise
 @r.get(prefix+'/{tid}/versions/{vid}/bindings')
 def bindings(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); return [binding_out(x) for x in s.query(DocumentBinding).filter_by(template_version_id=v.id).all()]
 @r.post(prefix+'/{tid}/versions/{vid}/bindings',status_code=201)
 def bind(tid:str,vid:str,p:BindingPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); schema=schema_for(v.id,s); field=s.get(QuestionnaireField,p.field_id) if p.field_id else None
  if p.field_id and (not field or not schema or field.schema_id!=schema.id): raise HTTPException(404,detail='Поле анкеты не найдено')
  key=field.field_key if field else p.binding_key
  if not key: raise HTTPException(422,detail='Выберите поле анкеты')
  try:
   validate_binding_format(p.output_format,field); validate_binding_options(p.output_format,p.format_options,field)
   path=safe_source(v); loc=adapter.get_structural_locator(path,adapter.select_range(path,p.locator,p.start,p.end,p.selected_text))
   replace_range(copy.deepcopy(paragraph_for(_part_root(path,loc['part']),loc['node'])),p.start,p.end,'ПРОВЕРКА',not _form_protected(path))
  except (ValueError,CalculationError) as exc: raise HTTPException(422,detail=str(exc))
  # Serialize all binding allocations for this version before checking overlaps
  # and assigning the next occurrence number. COUNT()+1 reuses occupied numbers
  # after deletion and races when two requests create a binding together.
  s.query(TemplateVersion).filter_by(id=v.id).with_for_update().one()
  for old in s.query(DocumentBinding).filter_by(template_version_id=v.id,status='ACTIVE'):
   o=old.locator
   if o.get('node')==loc['node'] and loc['text_start']<o['text_end'] and loc['text_end']>o['text_start']: raise HTTPException(409,detail='Выделенный диапазон пересекается с существующей привязкой')
  n=(s.query(func.max(DocumentBinding.occurrence_index)).filter_by(template_version_id=v.id,binding_key=key).scalar() or 0)+1
  x=DocumentBinding(template_version_id=v.id,field_id=field.id if field else None,binding_key=key,occurrence_index=n,locator=loc,selected_text=p.selected_text,format_config={'format':p.output_format,'options':p.format_options},created_by_id=u.id)
  try:
   s.add(x);s.flush();s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='BINDING_CREATED',metadata_json={'binding_id':x.id}));s.commit()
  except IntegrityError:
   s.rollback();raise HTTPException(409,detail='Привязка была изменена одновременно с вашим запросом. Повторите сохранение.')
  return binding_out(x)
 @r.patch(prefix+'/{tid}/versions/{vid}/bindings/{bid}/format')
 def update_binding_format(tid:str,vid:str,bid:str,p:BindingFormatPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(DocumentBinding,bid)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Привязка не найдена')
  try:
   field=s.get(QuestionnaireField,x.field_id) if x.field_id else None;validate_binding_format(p.output_format,field);validate_binding_options(p.output_format,p.format_options,field)
  except CalculationError as exc: raise HTTPException(422,detail=str(exc))
  x.format_config={'format':p.output_format,'options':p.format_options}; s.commit(); return binding_out(x)
 @r.delete(prefix+'/{tid}/versions/{vid}/bindings/{bid}',status_code=204)
 def delete_binding(tid:str,vid:str,bid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(DocumentBinding,bid)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Привязка не найдена')
  s.delete(x); s.commit()
 @r.get(prefix+'/{tid}/versions/{vid}/conditional-regions')
 def conditional_regions(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  return [region_out(x) for x in s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id).order_by(ConditionalDocumentRegion.created_at).all()]
 @r.post(prefix+'/{tid}/versions/{vid}/conditional-regions',status_code=201)
 def create_region(tid:str,vid:str,p:RegionPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); schema=schema_for(v.id,s); fields=s.query(QuestionnaireField).filter_by(schema_id=schema.id).all() if schema else []
  validate_stage_ids(v.id,p.stage_ids,s)
  if s.query(ConditionalDocumentRegion).filter_by(template_version_id=v.id,region_key=p.region_key).first(): raise HTTPException(409,detail='Область с таким ключом уже существует')
  try:
   ConditionEngine.validate_condition(p.include_when,fields); locator,original=_resolve_region(safe_source(v),p,v.structure_fingerprint)
  except (ConditionConfigurationError,ValueError,IndexError) as exc: raise HTTPException(422,detail=str(exc))
  x=ConditionalDocumentRegion(template_version_id=v.id,region_key=p.region_key,region_type=p.region_type,locator={**locator,'stage_ids':p.stage_ids},include_when=p.include_when,original_text=original,created_by_id=u.id); s.add(x); s.flush()
  try: validate_regions(v,s,validate_bindings(v,s))
  except HTTPException: s.rollback(); raise
  s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='CONDITIONAL_REGION_CREATED',metadata_json={'region_id':x.id,'region_type':x.region_type})); s.commit(); return region_out(x)
 @r.patch(prefix+'/{tid}/versions/{vid}/conditional-regions/{rid}')
 def update_region(tid:str,vid:str,rid:str,p:RegionUpdatePayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(ConditionalDocumentRegion,rid)
  validate_stage_ids(v.id,p.stage_ids,s)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Условная область не найдена')
  duplicate=s.query(ConditionalDocumentRegion).filter(ConditionalDocumentRegion.template_version_id==v.id,ConditionalDocumentRegion.region_key==p.region_key,ConditionalDocumentRegion.id!=x.id).first()
  if duplicate: raise HTTPException(409,detail='Область с таким ключом уже существует')
  fields=s.query(QuestionnaireField).filter_by(schema_id=schema_for(v.id,s).id).all()
  try: ConditionEngine.validate_condition(p.include_when,fields)
  except ConditionConfigurationError as exc: raise HTTPException(422,detail=str(exc))
  x.region_key=p.region_key; x.include_when=p.include_when; x.locator={**x.locator,'stage_ids':p.stage_ids}; s.flush()
  try: validate_regions(v,s,validate_bindings(v,s))
  except HTTPException: s.rollback(); raise
  s.commit(); return region_out(x)
 @r.delete(prefix+'/{tid}/versions/{vid}/conditional-regions/{rid}',status_code=204)
 def delete_region(tid:str,vid:str,rid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(ConditionalDocumentRegion,rid)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Условная область не найдена')
  s.delete(x); s.commit()
 @r.get(prefix+'/{tid}/versions/{vid}/repeating-groups')
 def repeating_groups(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  return [repeating_group_out(x,s) for x in s.query(RepeatingGroup).filter_by(template_version_id=v.id).order_by(RepeatingGroup.position).all()]
 @r.post(prefix+'/{tid}/versions/{vid}/repeating-groups',status_code=201)
 def create_repeating_group(tid:str,vid:str,p:RepeatingGroupPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v)
  validate_stage_ids(v.id,p.stage_ids,s)
  if p.max_items<p.min_items or (p.required and p.max_items<1): raise HTTPException(422,detail='Максимальное количество должно быть не меньше минимального')
  if s.query(RepeatingGroup).filter_by(template_version_id=v.id,group_key=p.group_key).first(): raise HTTPException(409,detail='Группа с таким ключом уже существует')
  if s.query(RepeatingGroup).filter_by(template_version_id=v.id,position=p.position).first(): raise HTTPException(409,detail='Позиция группы уже занята')
  fields=s.query(QuestionnaireField).filter_by(schema_id=schema_for(v.id,s).id).all()
  if p.questionnaire_after_field_id and not any(f.id==p.questionnaire_after_field_id and (f.config or {}).get('group','Общие вопросы')==p.questionnaire_section for f in fields): raise HTTPException(422,detail='Вопрос для размещения группы не найден в выбранном разделе')
  try:
   if p.visible_when is not None: ConditionEngine.validate_condition(p.visible_when,fields)
   locator=_resolve_repeating_row(safe_source(v),p.row_locator,v.structure_fingerprint,p.end_row_locator,p.row_count,p.source_repetitions)
  except (ConditionConfigurationError,ValueError) as exc: raise HTTPException(422,detail=str(exc))
  x=RepeatingGroup(template_version_id=v.id,group_key=p.group_key,name=p.name.strip(),description=p.description.strip(),min_items=p.min_items,max_items=p.max_items,required=p.required,position=p.position,config={'visible_when':p.visible_when,'stage_ids':p.stage_ids,'group':p.questionnaire_section.strip() or 'Общие вопросы','questionnaire_after_position':p.questionnaire_after_position,'questionnaire_after_field_id':p.questionnaire_after_field_id},locator=locator,created_by_id=u.id); s.add(x); s.flush(); s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='REPEATING_GROUP_CREATED',metadata_json={'group_id':x.id})); s.commit(); return repeating_group_out(x,s)
 @r.patch(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}')
 def update_repeating_group(tid:str,vid:str,gid:str,p:RepeatingGroupUpdatePayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(RepeatingGroup,gid)
  validate_stage_ids(v.id,p.stage_ids,s)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Повторяемая группа не найдена')
  if p.max_items<p.min_items: raise HTTPException(422,detail='Максимальное количество должно быть не меньше минимального')
  duplicate=s.query(RepeatingGroup).filter(RepeatingGroup.template_version_id==v.id,RepeatingGroup.group_key==p.group_key,RepeatingGroup.id!=x.id).first(); occupied=s.query(RepeatingGroup).filter(RepeatingGroup.template_version_id==v.id,RepeatingGroup.position==p.position,RepeatingGroup.id!=x.id).first()
  if duplicate: raise HTTPException(409,detail='Группа с таким ключом уже существует')
  if occupied: raise HTTPException(409,detail='Позиция группы уже занята')
  fields=s.query(QuestionnaireField).filter_by(schema_id=schema_for(v.id,s).id).all()
  if p.questionnaire_after_field_id and not any(f.id==p.questionnaire_after_field_id and (f.config or {}).get('group','Общие вопросы')==p.questionnaire_section for f in fields): raise HTTPException(422,detail='Вопрос для размещения группы не найден в выбранном разделе')
  try:
   if p.visible_when is not None: ConditionEngine.validate_condition(p.visible_when,fields)
  except ConditionConfigurationError as exc: raise HTTPException(422,detail=str(exc))
  x.group_key=p.group_key; x.name=p.name.strip(); x.description=p.description.strip(); x.min_items=p.min_items; x.max_items=p.max_items; x.required=p.required; x.position=p.position; x.config={**(x.config or {}),'visible_when':p.visible_when,'stage_ids':p.stage_ids,'group':p.questionnaire_section.strip() or 'Общие вопросы','questionnaire_after_position':p.questionnaire_after_position,'questionnaire_after_field_id':p.questionnaire_after_field_id}; s.commit(); return repeating_group_out(x,s)
 @r.delete(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}',status_code=204)
 def delete_repeating_group(tid:str,vid:str,gid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); x=s.get(RepeatingGroup,gid)
  if not x or x.template_version_id!=v.id: raise HTTPException(404,detail='Повторяемая группа не найдена')
  s.query(RepeatingGroupField).filter_by(group_id=x.id).delete(); s.delete(x); s.commit()
 @r.post(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}/fields',status_code=201)
 def create_repeating_field(tid:str,vid:str,gid:str,p:RepeatingFieldPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); group=s.get(RepeatingGroup,gid); validate_repeating_field_payload(p)
  if not group or group.template_version_id!=v.id: raise HTTPException(404,detail='Повторяемая группа не найдена')
  if s.query(RepeatingGroupField).filter_by(group_id=gid,field_key=p.field_key).first(): raise HTTPException(409,detail='Поле с таким ключом уже существует')
  if s.query(RepeatingGroupField).filter_by(group_id=gid,position=p.position).first(): raise HTTPException(409,detail='Позиция поля уже занята')
  x=RepeatingGroupField(group_id=gid,field_key=p.field_key,label=p.label.strip(),field_type=p.field_type,required=p.required,position=p.position,config=repeating_field_config(p)); s.add(x); s.flush()
  try: validate_calculations(v.id,s)
  except HTTPException: s.rollback(); raise
  s.commit(); return repeating_field_out(x)
 @r.patch(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}/fields/{fid}')
 def update_repeating_field(tid:str,vid:str,gid:str,fid:str,p:RepeatingFieldPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); group=s.get(RepeatingGroup,gid); x=s.get(RepeatingGroupField,fid); validate_repeating_field_payload(p)
  if not group or group.template_version_id!=v.id or not x or x.group_id!=gid: raise HTTPException(404,detail='Поле группы не найдено')
  duplicate=s.query(RepeatingGroupField).filter(RepeatingGroupField.group_id==gid,RepeatingGroupField.field_key==p.field_key,RepeatingGroupField.id!=fid).first(); occupied=s.query(RepeatingGroupField).filter(RepeatingGroupField.group_id==gid,RepeatingGroupField.position==p.position,RepeatingGroupField.id!=fid).first()
  if duplicate: raise HTTPException(409,detail='Поле с таким ключом уже существует')
  if occupied: raise HTTPException(409,detail='Позиция поля уже занята')
  x.field_key=p.field_key; x.label=p.label.strip(); x.field_type=p.field_type; x.required=p.required; x.position=p.position; x.config=repeating_field_config(p); s.flush()
  try: validate_calculations(v.id,s)
  except HTTPException: s.rollback(); raise
  s.commit(); return repeating_field_out(x)
 @r.delete(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}/fields/{fid}',status_code=204)
 def delete_repeating_field(tid:str,vid:str,gid:str,fid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); group=s.get(RepeatingGroup,gid); x=s.get(RepeatingGroupField,fid)
  if not group or group.template_version_id!=v.id or not x or x.group_id!=gid: raise HTTPException(404,detail='Поле группы не найдено')
  s.delete(x); s.flush()
  try: validate_calculations(v.id,s)
  except HTTPException: s.rollback(); raise
  s.commit()
 @r.put(prefix+'/{tid}/versions/{vid}/repeating-groups/{gid}/fields/{fid}/binding')
 def bind_repeating_field(tid:str,vid:str,gid:str,fid:str,p:RepeatingBindingPayload,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); v,t=owned_version(vid,u,s); require_draft(v); group=s.get(RepeatingGroup,gid); field=s.get(RepeatingGroupField,fid)
  if not group or group.template_version_id!=v.id or not field or field.group_id!=gid: raise HTTPException(404,detail='Поле группы не найдено')
  try:
   path=safe_source(v);loc=adapter.get_structural_locator(path,adapter.select_range(path,p.locator,p.start,p.end,p.selected_text))
   replace_range(copy.deepcopy(paragraph_for(_part_root(path,loc['part']),loc['node'])),p.start,p.end,'ПРОВЕРКА',not _form_protected(path))
  except ValueError as exc: raise HTTPException(422,detail=str(exc))
  if not _field_in_primary_group_row(loc['node'],group): raise HTTPException(422,detail='Выделение должно находиться в основном блоке-образце этой группы')
  loc['selected_text']=p.selected_text
  for other in s.query(RepeatingGroupField).filter(RepeatingGroupField.group_id==gid,RepeatingGroupField.id!=fid):
   old=other.locator or {}
   if old.get('node')==loc['node'] and loc['text_start']<old.get('text_end',0) and loc['text_end']>old.get('text_start',0): raise HTTPException(409,detail='Выделение пересекается с другой привязкой строки')
  field.locator=loc; s.commit(); return repeating_field_out(field)

 @r.post(prefix+'/{tid}/versions/{vid}/clone',status_code=201)
 def clone_template_version(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  """Create an editable copy of a published version, retaining configuration."""
  import shutil
  from sqlalchemy import func

  require_manager(u)
  original,t=owned_version(vid,u,s)
  if t.id!=tid:raise HTTPException(404,detail='Версия не найдена')
  if original.status!='PUBLISHED':
   raise HTTPException(409,detail='Копирование доступно для опубликованной версии')

  if s.query(TemplateVersion).filter_by(template_id=t.id,status='DRAFT').first():
   raise HTTPException(409,detail='У шаблона уже есть черновая версия')

  new_id=str(uuid.uuid4())
  source=safe_source(original)
  target=Path(settings.storage)/'template_sources'/(new_id+'.docx')
  target.parent.mkdir(parents=True,exist_ok=True)

  def duplicate(model,obj,**overrides):
   excluded={'id','created_at','updated_at','published_at'}
   values={
    col.name:copy.deepcopy(getattr(obj,col.name))
    for col in model.__table__.columns
    if col.name not in excluded
   }
   values.update(overrides)
   return model(**values)

  id_map={}

  try:
   shutil.copyfile(source,target)

   next_number=(s.query(func.max(TemplateVersion.version_number))
      .filter_by(template_id=t.id).scalar() or 0)+1

   metadata=copy.deepcopy(original.preview_metadata or {})
   metadata.pop('test_documents',None)

   new_version=duplicate(
    TemplateVersion,original,
    id=new_id,
    version_number=next_number,
    status='DRAFT',
    source_path=str(target),
    preview_metadata=metadata,
    created_by_id=u.id,
    published_by_id=None,
    published_at=None,
   )
   s.add(new_version)
   s.flush()

   for old_stage in version_stages(original.id,s):
    new_stage=duplicate(ContractStage,old_stage,template_version_id=new_id,created_by_id=u.id)
    s.add(new_stage);s.flush();id_map[old_stage.id]=new_stage.id

   old_schema=s.query(QuestionnaireSchema).filter_by(
    template_version_id=original.id
   ).order_by(QuestionnaireSchema.schema_version.desc()).first()

   if old_schema:
    new_schema=duplicate(
     QuestionnaireSchema,old_schema,
     template_version_id=new_id,
     status='DRAFT',
     created_by_id=u.id,
    )
    s.add(new_schema)
    s.flush()

    for old_field in s.query(QuestionnaireField).filter_by(
     schema_id=old_schema.id
    ).order_by(QuestionnaireField.position):
     new_field=duplicate(
      QuestionnaireField,old_field,schema_id=new_schema.id,
      config={**(old_field.config or {}),'stage_ids':[id_map[id] for id in (old_field.config or {}).get('stage_ids',[])]}
     )
     s.add(new_field)
     s.flush()
     id_map[old_field.id]=new_field.id

   for old_binding in s.query(DocumentBinding).filter_by(
    template_version_id=original.id
   ):
    new_binding=duplicate(
     DocumentBinding,old_binding,
     template_version_id=new_id,
     field_id=id_map.get(old_binding.field_id,old_binding.field_id),
     created_by_id=u.id,
    )
    s.add(new_binding)
    s.flush()
    id_map[old_binding.id]=new_binding.id

   for old_region in s.query(ConditionalDocumentRegion).filter_by(
    template_version_id=original.id
   ):
    new_region=duplicate(
     ConditionalDocumentRegion,old_region,
     template_version_id=new_id,
     locator={**old_region.locator,'stage_ids':[id_map[id] for id in old_region.locator.get('stage_ids',[])]},
     created_by_id=u.id,
    )
    s.add(new_region)
    s.flush()
    id_map[old_region.id]=new_region.id

   for old_group in s.query(RepeatingGroup).filter_by(
    template_version_id=original.id
   ):
    new_group=duplicate(
     RepeatingGroup,old_group,
     template_version_id=new_id,
     config={**(old_group.config or {}),'stage_ids':[id_map[id] for id in (old_group.config or {}).get('stage_ids',[])]},
     created_by_id=u.id,
    )
    s.add(new_group)
    s.flush()
    id_map[old_group.id]=new_group.id

    for old_group_field in s.query(RepeatingGroupField).filter_by(
     group_id=old_group.id
    ):
     new_group_field=duplicate(
      RepeatingGroupField,old_group_field,
      group_id=new_group.id,
     )
     s.add(new_group_field)
     s.flush()
     id_map[old_group_field.id]=new_group_field.id

   def remap(value):
    if isinstance(value,str):return id_map.get(value,value)
    if isinstance(value,list):return [remap(x) for x in value]
    if isinstance(value,dict):return {k:remap(v) for k,v in value.items()}
    return value

   new_version.preview_metadata=remap(metadata)

   s.add(TemplateAuditEvent(
    template_id=t.id,
    template_version_id=new_id,
    actor_id=u.id,
    event_type='VERSION_CLONED',
    metadata_json={'source_version_id':original.id},
   ))

   s.commit()
   return version_out(new_version)

  except Exception:
   s.rollback()
   target.unlink(missing_ok=True)
   raise

 @r.get(prefix+'/{tid}/versions/{vid}/publication-check')
 def check_publication(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u);v,t=owned_version(vid,u,s)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  return publication_check(v,s)

 @r.post(prefix+'/{tid}/versions/{vid}/publish')
 def publish(tid:str,vid:str,u=Depends(current_dependency),s:DBS=Depends(db)):
  require_manager(u); require_publisher(u); v,t=owned_version(vid,u,s); require_draft(v)
  if t.id!=tid: raise HTTPException(404,detail='Версия не найдена')
  assessment=publication_check(v,s)
  if assessment['errors']: raise HTTPException(422,detail={'message':'Публикация невозможна','errors':assessment['errors'],'warnings':assessment['warnings']})
  schema=schema_for(v.id,s)
  if not assessment['tested_current_revision']:
   # One structural smoke test exercises every binding and one prototype row per
   # group. Empty values are not questionnaire answers or calculation inputs.
   bindings=validate_bindings(v,s); regions=validate_regions(v,s,bindings)
   groups=validate_repeating_groups(v,s,bindings,regions)
   target=Path(v.source_path).parent/f'publish-check-{uuid.uuid4().hex}.docx'
   try:
    render_docx(v,bindings,{item.id:'' for item in bindings},target,regions,{item.id for item in regions},groups,
                {group.group_key:[{'_id':'publish-check'}] for group in groups},
                {group.id:s.query(RepeatingGroupField).filter_by(group_id=group.id).all() for group in groups})
    validate_docx(target.name,DOCX_MIME,target.read_bytes())
   except (ValueError,IndexError,KeyError,CalculationError,HTTPException) as exc:
    raise HTTPException(422,detail=f'Проверка структуры DOCX не пройдена: {exc}')
   finally: target.unlink(missing_ok=True)
  for old in s.query(TemplateVersion).filter(TemplateVersion.template_id==t.id,TemplateVersion.status=='PUBLISHED'): old.status='SUPERSEDED'
  v.status='PUBLISHED'; v.published_by_id=u.id; v.published_at=now(); schema.status='PUBLISHED'; t.status='ACTIVE'; t.current_version_id=v.id; s.add(TemplateAuditEvent(template_id=t.id,template_version_id=v.id,actor_id=u.id,event_type='VERSION_PUBLISHED',metadata_json={'warnings':assessment['warnings']})); s.commit(); return {**version_out(v),'warnings':assessment['warnings']}
 return r
