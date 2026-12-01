import test from 'node:test';import assert from 'node:assert/strict';import {existsSync} from 'node:fs';import {createServer} from 'vite';import {chromium} from 'playwright-core';
const chrome='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
test('review keeps each repeating-group answer with its own item and labels', {skip:!existsSync(chrome),timeout:30000},async()=>{
 const server=await createServer({server:{host:'127.0.0.1',port:0},logLevel:'silent'});await server.listen();const browser=await chromium.launch({executablePath:chrome,headless:true,args:['--no-sandbox']});
 try{const page=await browser.newPage();await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/repeating-review.html`);await page.getByRole('button',{name:'Начать заполнение'}).click();await page.getByRole('button',{name:'Завершить заполнение'}).click();const review=page.locator('.answers-review');await review.getByRole('heading',{name:'Проверьте ответы'}).waitFor();
 const rows=review.locator('div');assert.equal(await rows.count(),2);assert.match(await rows.nth(0).innerText(),/Услуги · 1[\s\S]*Тип услуги: Питание; Описание: Обед/);assert.match(await rows.nth(1).innerText(),/Услуги · 2[\s\S]*Тип услуги: Техника; Описание: Звук/);
 const original=JSON.parse(await page.evaluate(()=>window.__original));assert.deepEqual(original.services[0].kind.selected,['food']);assert.deepEqual(original.services[1].kind.selected,['tech']);assert.equal(await page.evaluate(()=>window.__currentAnswers()),JSON.stringify(original));assert.deepEqual(await page.evaluate(()=>window.__sent),[]);
 }finally{await browser.close();await server.close()}
});
