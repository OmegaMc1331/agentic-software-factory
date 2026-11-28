import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import net from 'node:net';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { browserFailure, KEYBOARD_CASE, launchFactory, requireHttpOk } from './browser-diagnostics.mjs';
const root=process.cwd(), binary=process.env.ASF_P13_BINARY, output=process.env.ASF_P13_OUTPUT;
const publicCi=process.env.ASF_P14_PUBLIC_CI==='1';
const binaryProof=process.env.ASF_P13_BINARY_VERIFICATION;
const journey=process.env.ASF_P13_JOURNEY??'full';
assert.ok(['full','keyboard'].includes(journey));
const registrationCase='UX real project registration and restoration entry';
const notificationCase='NOTIF actual failed Planner, durable event, scoped deep link and read state';
const keyboardCases=new Set([registrationCase,notificationCase,KEYBOARD_CASE]);
assert.ok(binary&&output,'Select a copied embedded binary and a fresh evidence directory');
await fs.mkdir(publicCi?output:path.join(output,'screenshots'),{recursive:true});await assert.rejects(fs.access(path.join(output,'results.json')));
const require=createRequire(path.join(root,'apps/dashboard/package.json'));
const {chromium,firefox,webkit,request}=require('playwright');
const browserEngine=process.env.ASF_BROWSER_ENGINE??'chromium';
assert.ok(['chromium','firefox','webkit'].includes(browserEngine));
const axe=require('axe-core');
const hash=b=>createHash('sha256').update(b).digest('hex');
const result={schema:1,mode:'production-product-browser-controlled-failure-no-model',startedAt:new Date().toISOString(),journey,playwrightVersion:require('playwright/package.json').version,keyboardCheckpoints:[],binarySha256:binaryProof===undefined?hash(await fs.readFile(binary)):JSON.parse(binaryProof).sha256,fixture:await fs.mkdtemp(path.join(os.tmpdir(),'asf-p13-ui-')),tests:[],screenshots:[],accessibility:[],timings:[],pageErrors:[],mutations:[],modelInvocations:0,remoteWrites:0};
let child,browser,context,page,inspector,base,csrf;
let keyboardState, targetLoss;
let closing=false;
function markTargetLoss(kind){if(!closing)targetLoss??=kind;}
function observedTargetLoss(){
  return targetLoss??(browser&&!browser.isConnected()?'browser_disconnected':page?.isClosed()?'page_closed':undefined);
}
const persist=()=>fs.writeFile(path.join(output,'results.json'),JSON.stringify(result,null,2)+'\n');
function git(args,cwd){const r=spawnSync('git',args,{cwd,windowsHide:true,encoding:'utf8',timeout:60000});assert.equal(r.status,0,r.stderr);return r.stdout.trim();}
async function until(fn,what,ms=45000){const start=performance.now();while(performance.now()-start<ms){const v=await fn();if(v)return v;await new Promise(r=>setTimeout(r,200));}throw Error('Timed out: '+what);}
async function api(url,method='GET',data){const r=await inspector.fetch(base+'/api'+url,{method,headers:{Origin:base,'X-Factory-CSRF':csrf},...(data===undefined?{}:{data})});requireHttpOk(r);return r.json();}
const get=(p,s)=>api(`/projects/${p.id}/${s}`);
async function test(name,fn){if(journey==='keyboard'&&!keyboardCases.has(name))return;const at=performance.now();try{await fn();result.tests.push({name,status:'PASS',ms:performance.now()-at});}catch(e){result.tests.push({name,status:'FAILED',ms:performance.now()-at,error:browserFailure(e, name===KEYBOARD_CASE?keyboardState:undefined,observedTargetLoss())});throw e;}finally{await persist();}}
async function shot(name){if(publicCi)return;const file=`screenshots/${name}.png`;await page.screenshot({path:path.join(output,file)});result.screenshots.push({file,sha256:hash(await fs.readFile(path.join(output,file)))});await persist();}
async function settled(){await until(async()=>(await page.locator('.ws-status').innerText()).includes('Workspace saved'),'durable workspace presentation');}
async function view(name){await page.getByRole('button',{name:'Views',exact:true}).click();await page.getByRole('menuitem',{name,exact:true}).click();}
async function command(query){const began=performance.now();await page.getByRole('button',{name:'Commands',exact:true}).click();await page.getByLabel('Search commands',{exact:true}).fill(query);await page.getByLabel('Search commands',{exact:true}).press('Enter');result.timings.push({name:'palette action dispatch: '+query,ms:performance.now()-began});}
async function select(p){const began=performance.now();await page.getByLabel('Open registered project').selectOption(p.id);await settled();result.timings.push({name:'project presentation switch through durable save',ms:performance.now()-began});}
async function openFile(relative){await command('Quick open file');const search=page.locator('.files-search:visible').last();await search.getByLabel('Find file',{exact:true}).fill(relative);await search.getByRole('button',{name:'Search',exact:true}).click();await search.locator('.files-search-hit').filter({hasText:relative}).first().click();await page.getByRole('textbox',{name:`Source editor ${relative}`,exact:true}).last().waitFor();}
async function audit(name){await page.evaluate(axe.source);const data=await page.evaluate(async()=>axe.run(document,{runOnly:{type:'tag',values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}}));result.accessibility.push({name,violations:data.violations.map(v=>({id:v.id,impact:v.impact,help:v.help,nodes:v.nodes.map(n=>({target:n.target,summary:n.failureSummary}))})),passes:data.passes.length,incomplete:data.incomplete.length,incompleteChecks:data.incomplete.map(v=>({id:v.id,help:v.help,targets:v.nodes.map(n=>n.target)}))});await persist();}
async function fixture(name){const folder=path.join(result.fixture,name);await fs.mkdir(folder,{recursive:true});await fs.writeFile(path.join(folder,'.gitignore'),'.factory/\n__pycache__/\n');await fs.writeFile(path.join(folder,'sample.py'),Array.from({length:35},(_,i)=>`VALUE_${i+1} = ${i+1}\n`).join(''));await fs.writeFile(path.join(folder,'README.md'),'Disposable product acceptance fixture. No remote.\n');for(const args of [['init','-q','-b','main'],['config','user.name','ASF P13 fixture'],['config','user.email','p13@example.invalid'],['config','core.autocrlf','false'],['config','commit.gpgsign','false'],['add','.'],['commit','-qm','disposable product baseline']])git(args,folder);const init=await launchFactory(binary,binaryProof,(exe,fds)=>spawnSync(exe,['init'],{cwd:folder,windowsHide:true,encoding:'utf8',stdio:['ignore','pipe','pipe',...fds]}));assert.equal(init.status,0,init.stderr);await fs.writeFile(path.join(folder,'.factory/unavailable.py'),'import sys\nsys.stderr.write("controlled provider unavailable; no model request\\n")\nsys.exit(2)\n');let config='';for(const role of ['planner','worker','reviewer'])config+=`[agents.${role}]\ncommand="python"\nargs=${JSON.stringify([path.join(folder,'.factory/unavailable.py')])}\nprompt_transport="stdin"\n[[role_assignments]]\nrole="${role}"\nagent="${role}"\npreferred=true\n`;await fs.writeFile(path.join(folder,'.factory/config.toml'),config);return{root:folder,head:git(['rev-parse','HEAD'],folder)};}
try{
  result.projects={A:await fixture('A'),B:await fixture('B')};
  const port=await new Promise(resolve=>{const server=net.createServer();server.listen(0,'127.0.0.1',()=>{const p=server.address().port;server.close(()=>resolve(p));});});base=`http://127.0.0.1:${port}`;
  const log=await fs.open(path.join(output,'server.log'),'w');try{child=await launchFactory(binary,binaryProof,(exe,fds)=>spawn(exe,['start','--no-browser','--no-default-project','--port',String(port),'--registry',path.join(result.fixture,'registry.sqlite3'),'--allow-project-root',result.fixture],{cwd:result.projects.A.root,windowsHide:true,stdio:['ignore',log.fd,log.fd,...fds]}));}finally{await log.close();}result.serverPid=child.pid;
  await until(async()=>{try{return(await fetch(base+'/api/health')).ok;}catch{return false;}},'owned Rust server');
  inspector=await request.newContext();let auth=await inspector.post(base+'/api/auth/session',{headers:{Origin:base},data:{}});requireHttpOk(auth);csrf=(await auth.json()).csrfToken;
  browser=await ({chromium,firefox,webkit}[browserEngine]).launch(browserEngine==='chromium'?{channel:process.env.ASF_BROWSER_CHANNEL??(process.platform==='win32'?'msedge':undefined),headless:true,args:['--disable-gpu','--disable-extensions','--disable-background-networking']}:{headless:true});result.browser={engine:browserEngine,version:browser.version()};context=await browser.newContext({viewport:{width:1600,height:900},reducedMotion:'reduce'});page=await context.newPage();browser.on('disconnected',()=>markTargetLoss('browser_disconnected'));context.on('close',()=>markTargetLoss('context_closed'));page.on('close',()=>markTargetLoss('page_closed'));page.on('crash',()=>markTargetLoss('page_crashed'));page.on('pageerror',e=>result.pageErrors.push(browserFailure(e)));page.on('request',r=>{if(!['GET','HEAD'].includes(r.method()))result.mutations.push({method:r.method(),path:new URL(r.url()).pathname,at:new Date().toISOString()});});
  await test('UX first-run empty workspace and global Settings',async()=>{const began=performance.now();await page.goto(base+'/workspace.html');await page.getByText('Open a project',{exact:true}).waitFor();result.timings.push({name:'initial empty workspace navigation to useful view',ms:performance.now()-began});result.initialBrowser=await page.evaluate(()=>({paint:performance.getEntriesByType('paint').map(p=>({name:p.name,ms:p.startTime})),heap:performance.memory?.usedJSHeapSize}));await page.getByRole('button',{name:'Open Settings',exact:true}).click();await page.getByRole('dialog',{name:'Application settings',exact:true}).waitFor();await page.getByLabel('Search settings').fill('indentation');await page.getByRole('button',{name:/Editor Application/}).click();assert.equal(await page.getByLabel('Editor font size').inputValue(),'13');await shot('first-run-settings');await page.keyboard.press('Escape');});
  await test(registrationCase,async()=>{await page.goto(base+'/projects.html');await page.getByRole('button',{name:'Register',exact:true}).click();const dialog=page.getByRole('dialog',{name:'Register repository',exact:true});await dialog.getByLabel('Repository directory',{exact:true}).fill(result.projects.A.root);await dialog.getByLabel('Display name',{exact:true}).fill('A very long registered project name for product acceptance');await dialog.getByLabel('I trust this repository and its configured local tools',{exact:true}).check();await dialog.getByRole('button',{name:'Register repository',exact:true}).click();await until(async()=>(await api('/projects')).length===1,'project registration');const entries=await api('/projects');result.projects.A.id=entries[0].project_id;await api(`/projects/${result.projects.A.id}/open`,'POST',{});const b=await api('/projects/register','POST',{path:result.projects.B.root,trust_project:true});result.projects.B.id=b.project_id;await api(`/projects/${b.project_id}/open`,'POST',{});await page.goto(base+'/workspace.html');await select(result.projects.A);await shot('workspace-project');});
  const a=result.projects.A,b=result.projects.B;
  await test('CMD keyboard palette focus, reference and real context',async()=>{const button=page.getByRole('button',{name:'Commands',exact:true});await button.focus();await page.keyboard.press('Control+Shift+p');await page.getByLabel('Search commands').waitFor();await page.getByLabel('Search commands').fill('settings');await shot('command-palette');await page.getByLabel('Search commands').press('Escape');await until(()=>button.evaluate(e=>document.activeElement===e),'palette focus restoration');await command('Open Settings');const settings=page.locator('.product-settings:visible').last();await settings.getByLabel('Search settings').fill('indentation');await settings.getByRole('button',{name:/Editor Application/}).click();await settings.getByLabel('Editor font size').fill('16');await settings.getByRole('button',{name:'Save application preferences',exact:true}).click();await settings.getByText('Application preferences saved by the server.',{exact:true}).waitFor();assert.equal((await api('/application/preferences')).preferences.editor_font_size,16);await shot('settings-search-editor');});
  await test('UX CodeMirror save, preferences and real Source Control',async()=>{await openFile('sample.py');const editor=page.getByRole('textbox',{name:'Source editor sample.py',exact:true}).last();result.fontBefore=await editor.evaluate(e=>Array.from({length:4},()=>{const row={class:e.className,font:getComputedStyle(e).fontSize};e=e.parentElement;return row}));await persist();await until(()=>editor.evaluate(e=>getComputedStyle(e).fontSize==='16px'),'acknowledged editor font preference',16000);a.changed=(await fs.readFile(path.join(a.root,'sample.py'),'utf8')).replace('VALUE_2 = 2','VALUE_2 = 200').replace('VALUE_30 = 30','VALUE_30 = 3000');await editor.click();await editor.press('Control+a');await page.keyboard.insertText(a.changed);await editor.press('Control+s');await until(async()=>(await fs.readFile(path.join(a.root,'sample.py'),'utf8'))===a.changed,'actual saved disk text');await command('Open Source Control');const sc=page.locator('.asf-source:visible').last();await sc.getByRole('button',{name:'Refresh repository',exact:true}).click();await sc.getByRole('button',{name:/M\s*sample.py/}).click();await sc.getByRole('button',{name:'Stage hunk 1',exact:true}).first().click();await until(()=>git(['diff','--cached'],a.root).includes('VALUE_2 = 200'),'first selected hunk staged');assert.ok(git(['diff'],a.root).includes('VALUE_30 = 3000'));await sc.getByText('1 staged paths \u00b7 only index contents will be committed',{exact:true}).waitFor();await shot('source-control-hunk');await sc.getByLabel('Commit message',{exact:true}).fill('P13 exact staged hunk');await sc.getByRole('button',{name:'Commit staged changes',exact:true}).click();await until(()=>git(['rev-parse','HEAD'],a.root)!==a.head,'actual local commit');a.localCommit=git(['rev-parse','HEAD'],a.root);assert.ok(!git(['show','HEAD:sample.py'],a.root).includes('VALUE_30 = 3000'));});
  await test(notificationCase,async()=>{await command('New mission');const chat=page.locator('.chat-panel:visible').last();await chat.getByLabel('Mission objective',{exact:true}).fill('Controlled unavailable-provider product acceptance. Do not modify source or publish.');const [posted]=await Promise.all([page.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/messages')),chat.getByRole('button',{name:'Plan and start mission',exact:true}).click()]);assert.equal(posted.status(),202);a.sessionId=posted.request().postDataJSON().workspace_session_id;await until(async()=>{const runs=await get(a,'runs');const entries=Array.isArray(runs)?runs:runs.items;const failed=entries?.find(r=>r.status==='failed');if(failed)a.runId=failed.id;return failed;},'actual failed Planner mission');const feed=await until(async()=>{const p=await get(a,'notifications?limit=50');return p.items.some(n=>n.run_id===a.runId)&&p;},'durable failed mission notification');a.notification=feed.items.find(n=>n.run_id===a.runId);assert.equal((await get(b,'notifications')).unread,0);await command('Open notifications');const center=page.getByRole('region',{name:'Notification center'});await center.getByRole('button',{name:'Refresh notifications',exact:true}).click();await center.getByText('Mission failed',{exact:true}).waitFor();await shot('failed-mission-notification');await center.getByRole('button',{name:'Open related mission',exact:true}).first().click();await until(async()=>(await get(a,'notifications')).items.find(n=>n.id===a.notification.id)?.read_at,'acknowledged notification read state');await page.getByText('Run status: failed',{exact:true}).last().waitFor();const target=page.locator('.ws-view:visible').filter({has:page.getByRole('heading',{name:/^Controlled unavailable-provider product acceptance\./})}).last();await target.waitFor();assert.equal(await target.getAttribute('data-project-id'),a.id);await shot('notification-target-mission');});
  await test('UX cross-project switch, all presets and current views',async()=>{for(const name of ['Agents','Memory','Extensions','Development terminal']){await view(name);await shot(name.toLowerCase().replaceAll(' ','-'));}for(const name of ['Focus','Code','Agents','Review']){await page.getByRole('button',{name,exact:true}).first().click();await settled();await shot('preset-'+name.toLowerCase());}await select(b);await command('Open notifications');await page.getByText('No notifications on this page',{exact:true}).waitFor();await shot('project-b-isolation');await select(a);});
  await test('SET backend persistence, safe reload and no replayed mission',async()=>{const before=await get(a,`runs/${a.runId}`),head=git(['rev-parse','HEAD'],a.root);await settled();const restoreBegan=performance.now();await page.reload();await settled();result.timings.push({name:'populated workspace reload through durable presentation save',ms:performance.now()-restoreBegan});assert.equal((await api('/application/preferences')).preferences.editor_font_size,16);const after=await get(a,`runs/${a.runId}`);assert.deepEqual(after.sessions.map(s=>s.id),before.sessions.map(s=>s.id));assert.equal(git(['rev-parse','HEAD'],a.root),head);assert.ok((await get(a,'notifications')).items.find(n=>n.id===a.notification.id)?.read_at);await shot('restored-workspace');});
  await test('SET acknowledged default layout applies to a new session and preserves existing sessions',async()=>{await command('Open Settings');const settings=page.locator('.product-settings:visible').last();await settings.getByLabel('Search settings').fill('General');await settings.getByRole('button',{name:/General Application/}).click();await settings.getByLabel('Default layout for new sessions').selectOption('Review');await settings.getByRole('button',{name:'Save application preferences',exact:true}).click();await until(async()=>(await api('/application/preferences')).preferences.default_layout==='Review','default layout acknowledged');const docs=await api('/workspaces');const before=await api('/workspaces/'+docs[0].id);const count=before.document.sessions.length;await page.getByRole('button',{name:'New workspace session',exact:true}).click();await settled();const after=await api('/workspaces/'+docs[0].id);assert.equal(after.document.sessions.length,count+1);assert.equal(after.document.sessions.find(s=>s.id===after.document.activeSessionId).preset,'Review');for(const session of before.document.sessions)assert.ok(after.document.sessions.some(s=>s.id===session.id));});
  await test('A11Y themes, five desktop sizes and truthful current UI',async()=>{await command('Open Settings');for(const theme of ['dark','light']){await page.getByLabel('Theme',{exact:true}).selectOption(theme);await until(()=>page.evaluate(t=>document.documentElement.dataset.asfTheme===t,theme),'applied acknowledged theme');for(const [width,height]of[[1920,1080],[1600,900],[1440,900],[1280,800],[1024,768]]){await page.setViewportSize({width,height});await page.waitForTimeout(250);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'no global horizontal overflow');await shot(`${theme}-${width}`);}await audit(theme+' Settings');}await page.setViewportSize({width:1600,height:900});await page.getByLabel('Theme',{exact:true}).selectOption('dark');await command('Open notifications');await audit('notification center');await page.getByRole('button',{name:'Commands',exact:true}).click();await audit('command palette');await page.getByLabel('Search commands').press('Escape');});
  await test('A11Y actual major workspace surfaces',async()=>{for(const name of ['Explorer','Agents','Memory','Source Control','Extensions','Progress','Orchestrator','Development terminal']){await view(name);await page.waitForTimeout(750);await audit(name);assert.equal(await page.getByText('This view could not be displayed',{exact:true}).count(),0);}});
  if(journey==='full'){
  result.resourceSamples=[];for(let i=0;i<6;i++){const at=performance.now();await command('Open Settings');await command('Open Memory');await command('Open notifications');result.timings.push({name:'three warm panel navigations',ms:performance.now()-at});result.resourceSamples.push(await page.evaluate(()=>({heap:performance.memory?.usedJSHeapSize,domNodes:document.getElementsByTagName('*').length})));}
  result.openCloseSamples=[];for(let i=0;i<6;i++){await command('Open Memory');await page.locator('.asf-memory:visible').last().waitFor();await command('Close current presentation tab');await until(async()=>(await page.locator('.asf-memory:visible').count())===0,'memory view unmounted after explicit presentation close');result.openCloseSamples.push(await page.evaluate(()=>({heap:performance.memory?.usedJSHeapSize,domNodes:document.getElementsByTagName('*').length})));}
  }
  await test(KEYBOARD_CASE, async () => {
    let action = 'none';
    const mark = (checkpoint, role = 'none') => {
      keyboardState = { checkpoint, role, action, focusReached: false, tabCount: 0 };
      if(!result.keyboardCheckpoints.includes(checkpoint))result.keyboardCheckpoints.push(checkpoint);
    };
    const tabTo = async locator => {
      await locator.first().waitFor();
      for (let n = 0; n < 180; n++) {
        keyboardState.tabCount = n;
        if (await locator.evaluateAll(elements => elements[0] === document.activeElement)) {
          keyboardState.focusReached = true;
          return;
        }
        await page.keyboard.press('Tab');
      }
      keyboardState.tabCount = 180;
      throw Error('Keyboard target was not reachable');
    };
    const keys = async (commandAction, query) => {
      action = commandAction;
      mark('palette_activation', 'search');
      await page.keyboard.press('Control+Shift+p');
      const search = page.getByLabel('Search commands');
      await search.waitFor();
      mark('palette_focus', 'search');
      await until(() => search.evaluate(e => document.activeElement === e), 'palette keyboard focus');
      keyboardState.focusReached = true;
      mark('palette_query', 'search');
      await page.keyboard.type(query);
      await until(() => search.inputValue().then(value => value === query), 'typed palette query');
      mark('palette_selection', 'search');
      const list = page.getByRole('listbox', { name: 'Workspace commands' });
      const titles = await list.locator('[role="option"] strong').allTextContents();
      const selected = titles.indexOf(query);
      assert.ok(selected >= 0, 'Actual command is searchable');
      for (let n = 0; n < selected; n++) await page.keyboard.press('ArrowDown');
      await until(() => list.getByRole('option').nth(selected).getAttribute('aria-selected').then(
        value => value === 'true'), 'keyboard selected command');
      result.keyboardTrace ??= [];
      result.keyboardTrace.push({ query, titles, selected });
      await persist();
      await page.keyboard.press('Enter');
    };

    await keys('switch_project', 'Switch project: B');
    mark('project_switch');
    await until(() => page.locator('#project-' + b.id).getAttribute('aria-selected').then(
      value => value === 'true'), 'keyboard project switch');

    await keys('quick_open', 'Quick open file');
    const search = page.locator('.files-search:visible').last();
    mark('quick_open_search', 'search');
    await tabTo(search.getByLabel('Find file', {exact: true}));
    await page.keyboard.type('sample.py');
    mark('root_ready', 'search');
    await until(() => search.getByRole('button', {name: 'Search', exact: true}).isEnabled(),
      'authorized search root and query ready');
    await page.keyboard.press('Enter');
    mark('result_selection', 'result');
    const hit = search.locator('.files-search-hit').filter({hasText: 'sample.py'}).first();
    await hit.waitFor();
    await tabTo(hit);
    await page.keyboard.press('Enter');
    mark('editor_focus', 'editor');
    const editor = page.getByRole('textbox', {name: 'Source editor sample.py', exact: true}).last();
    await editor.waitFor();
    await tabTo(editor);
    mark('editor_input', 'editor');
    await page.keyboard.press('Control+End');
    await page.keyboard.press('Enter');
    await page.keyboard.type('# Keyboard-only saved draft');
    mark('disk_save', 'editor');
    await page.keyboard.press('Control+s');
    await until(async () => (await fs.readFile(path.join(b.root, 'sample.py'), 'utf8'))
      .includes('# Keyboard-only saved draft'), 'keyboard save reaches project B disk');
    mark('editor_tab_mode', 'editor');
    await page.keyboard.press('Control+m');

    await keys('settings', 'Open Settings');
    const settings = page.locator('.product-settings:visible').last();
    mark('settings_search', 'search');
    await tabTo(settings.getByLabel('Search settings'));
    await page.keyboard.type('indentation');
    const category = settings.getByRole('button', {name: /Editor Application/});
    mark('settings_category', 'button');
    await tabTo(category);
    await page.keyboard.press('Enter');
    mark('settings_category_focus', 'settings');
    const size = settings.getByLabel('Editor font size');
    await until(() => size.evaluate(e => e === document.activeElement), 'settings category moves focus');
    keyboardState.focusReached = true;
    mark('preference_update', 'settings');
    await page.keyboard.press('Control+a');
    await page.keyboard.type('17');
    await tabTo(settings.getByRole('button', {name: 'Save application preferences', exact: true}));
    await page.keyboard.press('Enter');
    await until(async () => (await api('/application/preferences')).preferences.editor_font_size === 17,
      'keyboard setting acknowledgement');
    mark('save_focus_restore', 'settings');
    await page.getByText('Application preferences saved by the server.', {exact: true}).waitFor();
    await until(() => size.evaluate(e => e === document.activeElement), 'focus restored after save action removal');

    await keys('conversation', 'Focus orchestrator conversation');
    mark('conversation_create', 'button');
    const create = page.locator('.chat-panel:visible').last().getByRole('button',
      {name: 'New conversation', exact: true});
    await tabTo(create);
    await page.keyboard.press('Enter');
    mark('composer_focus', 'composer');
    const composer = page.getByLabel('Message to orchestrator', {exact: true}).last();
    await composer.waitFor();
    await tabTo(composer);
    await page.keyboard.type('Keyboard journey draft. Do not send.');

    await keys('return_project', 'Switch project: A very long registered project name for product acceptance');
    mark('project_return');
    await until(() => page.locator('#project-' + a.id).getAttribute('aria-selected').then(
      value => value === 'true'), 'keyboard return to owning project');
    await keys('notifications', 'Open notifications');
    mark('notification_navigation', 'button');
    const open = page.getByRole('button', {name: 'Open related mission', exact: true}).last();
    await open.waitFor();
    await tabTo(open);
    await page.keyboard.press('Enter');
    await page.getByText('Run status: failed', {exact: true}).last().waitFor();
    await shot('keyboard-only-completed');
  });
  const violations=result.accessibility.flatMap(a=>a.violations);assert.deepEqual(violations,[],'Automated accessibility violations must be resolved or specifically explained before qualification');assert.deepEqual(result.pageErrors,[]);assert.equal(result.mutations.filter(r=>/\/source-control\/(delivery|github)/.test(r.path)).length,0);result.status='PASS';
}catch(e){result.status='FAILED';result.error=browserFailure(e,undefined,observedTargetLoss());if(page)await shot('failure').catch(()=>{});process.exitCode=1;}
finally{closing=true;result.browserTargetLoss=observedTargetLoss()??null;await browser?.close();await inspector?.dispose();if(child?.exitCode===null){const exited=new Promise(r=>child.once('exit',r));child.kill();await exited;}result.cleanup={ownedServerExited:child?child.exitCode!==null||child.signalCode!==null:true};result.finishedAt=new Date().toISOString();await persist();console.log(JSON.stringify({status:result.status,tests:result.tests.length,error:result.error}));}
