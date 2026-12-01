import test from 'node:test';
import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';
const chrome='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
test('personal draft rename saves, cancels and preserves answers and active stage', {skip:!existsSync(chrome),timeout:30000}, async()=>{
 const server=await createServer({server:{host:'127.0.0.1',port:0},logLevel:'silent'});await server.listen();const browser=await chromium.launch({executablePath:chrome,headless:true,args:['--no-sandbox']});
 try{const page=await browser.newPage();await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/contract-stages-employee.html?resumed=1&persist=1&draft=draft-1`);
 const nav=page.getByRole('navigation',{name:'Этапы договора'});const input=page.getByLabel('Вопрос проведения');await input.fill('Ответ второго этапа');
 const edit=page.getByRole('button',{name:'Изменить название договора'});assert.equal(await edit.count(),1);await edit.click();const title=page.getByLabel('Название договора');await title.fill('Отмена');await page.getByRole('button',{name:'Отмена',exact:true}).click();assert.equal(await page.getByRole('heading',{name:/Договор по этапам/}).count(),1);
 await edit.click();await title.fill('Личный договор');await page.getByRole('button',{name:'Сохранить',exact:true}).click();await page.getByRole('heading',{name:/Личный договор/}).waitFor();assert.equal(await input.inputValue(),'Ответ второго этапа');assert.equal(await nav.getByRole('button',{name:/Проведение/}).getAttribute('aria-current'),'step');
 await edit.click();await title.fill('Ошибка');await page.evaluate(()=>window.__failRename=true);await page.getByRole('button',{name:'Сохранить',exact:true}).click();await page.getByText('Ошибка переименования').waitFor();assert.equal(await title.inputValue(),'Ошибка');await page.getByRole('button',{name:'Отмена',exact:true}).click();assert.equal(await page.getByRole('heading',{name:/Личный договор/}).count(),1);
 await page.waitForFunction(()=>window.__savedAnswers?.only_b==='Ответ второго этапа');
 await page.reload();await page.getByRole('heading',{name:/Личный договор/}).waitFor();assert.equal(await page.getByLabel('Вопрос проведения').inputValue(),'Ответ второго этапа');assert.equal(await nav.getByRole('button',{name:/Проведение/}).getAttribute('aria-current'),'step');
 assert.ok(await page.evaluate(()=>window.__apiCalls.every(call=>!call.path.startsWith('/document-templates'))));
 }finally{await browser.close();await server.close()}
});
