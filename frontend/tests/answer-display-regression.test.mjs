import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'vite';

test('answer display respects question types and keeps original values', async () => {
 const server=await createServer({server:{middlewareMode:true},appType:'custom',logLevel:'silent'});
 try {
  const {choiceText}=await server.ssrLoadModule('/src/choices.ts');
  const field=(type,config={})=>({field_type:type,config});
  assert.equal(choiceText(field('BOOLEAN'),true),'Да');
  assert.equal(choiceText(field('BOOLEAN'),false),'Нет');
  assert.equal(choiceText(field('INTEGER'),1),'1');
  assert.equal(choiceText(field('TEXT'),'Исходный текст'),'Исходный текст');
  assert.equal(choiceText(field('DATE'),'2026-12-01'),'01.12.2026');
  const options={option_items:[{key:'1',label:'Первый'},{key:'2',label:'Второй'}]};
  assert.equal(choiceText(field('SINGLE_SELECT',options),'1'),'Первый');
  const value={selected:['1','2','missing'],other_text:''};const original=JSON.stringify(value);
  assert.equal(choiceText(field('MULTI_SELECT',options),value),'Первый, Второй, missing');
  assert.equal(JSON.stringify(value),original);
 } finally { await server.close(); }
});
