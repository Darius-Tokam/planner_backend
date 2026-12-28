async function pageClose(b){for(const c of b.contexts()){for(const p of c.pages())await p.close();await c.close()}}
const path=require('node:path');
const fs=require('node:fs');
const output=fs.mkdtempSync(path.join(require('node:os').tmpdir(),'mail-ui-'));
console.log('Captures',output);
const {webkit,chromium}=require(path.resolve('node_modules/playwright'));
const {pathToFileURL}=require('node:url');
(async()=>{
 let passed=0;process.on('exit',()=>{ if(passed!==2)process.exitCode=1; });const {preview}=await import(pathToFileURL(path.resolve('node_modules/vite/dist/node/index.js')));
 process.env.VITE_API_URL='/api';
 const vite=await preview({build:{outDir:process.env.MAIL_BROWSER_BUILD},logLevel:'error',preview:{port:56349,host:'127.0.0.1',strictPort:true,proxy:{'/api':{target:'http://127.0.0.1:56348',changeOrigin:true}}}});
 console.log('preview ready');
 try{
 for(const engine of [chromium,webkit]){
   console.log('testing',engine.name());const browser=await engine.launch();
   try{
    const page=await browser.newPage({viewport:{width:390,height:844},locale:'fr-CA',colorScheme:'dark'});
    page.setDefaultTimeout(13000);
    await page.addInitScript(({a,r})=>{localStorage.setItem('access_token',a);localStorage.setItem('refresh_token',r)}, {a:process.env.QA_ACCESS,r:process.env.QA_REFRESH});
    page.on('pageerror',e=>console.log('pageerror',e.name,e.message.substring(0,95)));
    page.on('response',r=>{if(r.status()>=400) console.log('http',r.status(),new URL(r.url()).pathname)});
    await page.route('**/*',r=>r.request().url().startsWith('http://127.0.0.1:56349/')?r.continue():r.abort());
    try{
      await page.goto('http://127.0.0.1:56349/chat',{waitUntil:'domcontentloaded'});console.log('loaded');
      const button=(name)=>page.getByRole('button',{name,exact:true}).first();
      await page.getByRole('button',{name:/Courriels, .* à vérifier/}).waitFor();
      if(engine===webkit){
        await page.waitForTimeout(1700);
        const skip=page.getByText('Passer le tour');
        if(await skip.isVisible())await skip.click();
      }
      await page.getByRole('button',{name:/Courriels, .* à vérifier/}).click();
      await page.getByRole('article').first().waitFor();await page.waitForTimeout(1250);if(await page.getByText('Passer le tour').isVisible())throw Error('onboarding obscures mail');
      for (const width of [320,390,1024]){
        await page.setViewportSize({width,height:844});
        await page.waitForTimeout(350);
        const sizes=await page.getByRole('dialog').evaluate(d=>[d.clientWidth,d.scrollWidth,document.documentElement.scrollWidth]);
        console.log(engine.name(),width,sizes);
        if(sizes[1]>sizes[0]+1||sizes[2]>width+1)throw Error('overflow');
        await page.screenshot({path:path.join(output,engine.name()+width+'.png')});
      }
      await page.setViewportSize({width:390,height:844});
      await button('Modifier').click();
      await button('Recalculer').click();
      await page.getByText('Proposition recalculée.').waitFor();
      await button('Ajouter').click();
      await page.getByText('Planning mis à jour.').waitFor();
      await button('Ajoutés').click();
      await button('Annuler l’action').click();
      await button('Confirmer').click();
      await page.getByText('Action annulée.').waitFor();
      await button('Boîtes').click();
      await button('Configurer').click();
      await page.getByText('Messages envoyés').waitFor();
      await page.screenshot({path:path.join(output,engine.name()+'options.png')});
      passed++; console.log('PASS',engine.name());
    }catch(e){console.log(e.message.slice(0,430));await page.screenshot({path:path.join(output,'error.png'),timeout:5000}); console.log((await page.locator('body').innerText()).slice(0,380));throw e;}
   }finally{await pageClose(browser);await Promise.race([browser.close(),new Promise((_,rej)=>setTimeout(()=>rej(new Error('browser shutdown timeout')),15000))])}
 }
 }finally{await vite.close()}
})().catch(e=>{console.log(e.message.slice(0,460));process.exitCode=1});
