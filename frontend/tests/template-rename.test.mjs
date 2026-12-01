import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { createServer } from 'vite';
import { chromium } from 'playwright-core';
const chrome='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
test('template rename saves, cancels and preserves input on error',{skip:!existsSync(chrome),timeout:30000},async()=>{
 const server=await createServer({server:{host:'127.0.0.1',port:0},logLevel:'silent'});await server.listen();const browser=await chromium.launch({executablePath:chrome,headless:true,args:['--no-sandbox']});
 try{const page=await browser.newPage();await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/template-stage6.html`);
 await page.getByRole('button',{name:/Тестовый договор/}).first().click();
 await page.getByRole('button',{name:'Изменить название шаблона'}).click();const input=page.getByLabel('Название шаблона');await input.fill('Отмена');await page.getByRole('button',{name:'Отмена',exact:true}).click();
 assert.equal(await page.getByRole('heading',{name:/Тестовый договор/}).count(),1);
 await page.getByRole('button',{name:'Изменить название шаблона'}).click();await input.fill('Новое название');await page.evaluate(()=>window.__renameFail=true);await page.getByRole('button',{name:'Сохранить',exact:true}).click();await page.getByText('Не удалось сохранить название').waitFor();assert.equal(await input.inputValue(),'Новое название');
 await page.evaluate(()=>window.__renameFail=false);await page.getByRole('button',{name:'Сохранить',exact:true}).click();await page.getByRole('heading',{name:/Новое название/}).waitFor();await page.getByRole('button',{name:/К списку шаблонов/}).click();assert.equal(await page.getByRole('button',{name:/Новое название/}).count(),1);
 }finally{await browser.close();await server.close()}
});
