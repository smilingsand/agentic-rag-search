/* Minimal DOM/event harness: exercise production JS without network or packages. */
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
class Node {
  constructor(tag='div'){this.tagName=tag.toUpperCase();this.children=[];this.listeners={};this.value='';this.checked=false;this.disabled=false;this.className='';this.textContent='';this.scrollTop=0;const classes=new Set();this.classList={add:x=>classes.add(x),remove:x=>classes.delete(x),contains:x=>classes.has(x)};}
  append(...nodes){this.children.push(...nodes);if(this.tagName==='SELECT'&&this.children.length&&this.value==='')this.value=this.children[0].value;}
  replaceChildren(...nodes){this.children=[];this.textContent='';if(this.tagName==='SELECT')this.value='';this.append(...nodes);}
  addEventListener(event,callback){this.listeners[event]=callback;}
  querySelectorAll(tag){return this.children.flatMap(n=>[...(n.tagName===tag.toUpperCase()?[n]:[]),...(n.querySelectorAll?.(tag)||[])]);}
  async fire(event,props={}){return this.listeners[event]?.({preventDefault(){},key:'',isComposing:false,...props});}
  requestSubmit(){return this.fire('submit');}
  scrollIntoView(){this.scrolled=true;}
  focus(){this.focused=true;document.activeElement=this;}
  showModal(){this.open=true;}
  close(){this.open=false;this.fire("close");}
}
const nodes=new Map();const document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Node(id==='kb-select'?'select':'div'));return nodes.get(id);},createElement:tag=>new Node(tag),createTextNode:text=>({textContent:text})};
const $=id=>document.getElementById(id);$('answer-mode').value='user';$('top-k').value='5';$('max-matches').value='1';$('context-lines').value='2';
let selected=0,readCount=0,findCount=0,lastAction='',failNext=false,rejectNext=null,duringAsk=null,networkFail=false,askOverride=null;const requests=[],windowEvents={};
const ref={candidate:'candidate',document_id:'d',title:'<script>bad</script>',source:'guide.md',source_type:'md',unit_id:'u',rank:1,score:2.5};
async function fetch(url,options={}){
  const payload=options.body?JSON.parse(options.body):null;requests.push({url,payload});
  if(networkFail){networkFail=false;throw Error('offline');}
  if(url==='/api/knowledge-bases')return {ok:true,json:async()=>({knowledge_bases:[{kb_id:'c-stage',name:'Synthetic C'},{kb_id:'b',name:'Synthetic B'}]})};
  const action=url.split('/').at(-1);lastAction=action;
  if(failNext){failNext=false;return {ok:false,json:async()=>({status:'failed',failure_code:'SESSION_EXPIRED'})};}
  if(rejectNext){const failure_code=rejectNext;rejectNext=null;return {ok:false,json:async()=>({status:'failed',failure_code})};}
  if(action==='ask'&&duringAsk){duringAsk();duringAsk=null;}
  let data;
  if(action==='select')data={view_id:'view'+(++selected),name:payload.kb_id,expires_at:9999999999999999};
  if(action==='search')data={total:payload.query==='zero'?0:1,results:payload.query==='zero'?[]:[ref]};
  if(action==='read')data={...ref,lines:[{number:payload.more?2:1,text:'<img onerror=bad>'}],start_line:payload.more?2:1,end_line:payload.more?2:1,total_lines:2,has_more:!payload.more};
  if(action==='find')data={...ref,matches:payload.query==='zero'?[]:[{start_line:1,start_column:1,end_column:3,matched_text:'<b>',context_start_line:1,context_end_line:2,context_text:'<script>bad</script>'}],returned_matches:payload.query==='zero'?0:1,match_offset:payload.more?1:0,has_more:payload.query!=='zero'&&!payload.more};
  if(action==='ask')data={status:'completed',presentation_status:'success',usage:{total:{llm_attempts:5,token_usage:{total_tokens:75},elapsed_seconds:1}},answer_text:'<script>answer</script> [C1]',sources:[{citation_id:'C1',title:'<img onerror=bad>',start_line:1,end_line:2,kb_id:'c-stage',publication_id:'p1',generation_id:'g1',unit_id:'u',version_id:'v1',revision_id:'r1',asset_sha256:'abc',excerpt:'<svg onload=bad>'}]};
  if(action==='ask'&&askOverride)data=askOverride;
  if(action==='close')data={state:'closed'};
  return {ok:true,json:async()=>({status:'ok',data})};
}
let timerId=0;const timers=new Map(),intervals=new Map();
const text=node=>node.children?.length?node.children.map(text).join(''):node.textContent;
const context={document,fetch,window:{addEventListener:(key,fn)=>windowEvents[key]=fn},setInterval(fn,delay){const id=++timerId;intervals.set(id,{fn,delay});return id;},clearInterval(id){intervals.delete(id);},setTimeout(fn,delay){const id=++timerId;timers.set(id,{fn,delay});return id;},clearTimeout(id){timers.delete(id);},Date,console};
const source=fs.readFileSync('src/agentic_rag/web/static/app.js','utf8');
const html=fs.readFileSync('src/agentic_rag/web/static/index.html','utf8');assert(/<dialog id="basic-tools"/.test(html));assert(html.indexOf('</main>')<html.indexOf('<dialog id="basic-tools"'));assert(html.indexOf('id="ask-answer"')<html.indexOf('id="ask-sources"'));assert(html.indexOf('id="ask-sources"')<html.indexOf('id="ask-status"'));assert(!html.includes('\u8fdc\u7aef\u6a21\u578b\u9ed8\u8ba4\u5173\u95ed'));assert(html.includes('id="kb-select"'));assert(html.includes('class="topbar"'));
assert(!html.includes('\u56fa\u5b9a\u53d1\u5e03\u89c6\u56fe'));assert(!html.includes('\u79df\u7ea6\u5230\u671f'));assert(!html.includes('<footer>'));
assert(/<select id="kb-select" title="\u5207\u6362\u8d44\u6599\u5e93\u4f1a\u6e05\u7a7a\u5f53\u524d\u56de\u7b54\u548c\u68c0\u7d22\u7ed3\u679c"/.test(html));
assert(!html.match(/<p class="steps">/));assert(html.includes('class="hero-description"'));assert(!html.includes('YOUR DOCUMENTS. CLEARER ANSWERS.'));assert(!html.includes('hero-eyebrow'));assert(/id="kb-switch-status" role="status" aria-live="polite"/.test(html));
const css=fs.readFileSync('src/agentic_rag/web/static/app.css','utf8');assert(/\.message-scroll\{[^}]*overflow-y:auto/.test(css));assert(/\.composer-dock\{[^}]*flex:none/.test(css));assert(/\.composer textarea\{height:4\.5em;[^}]*overflow-y:auto;resize:none/.test(css));
assert(!css.includes('.hero-eyebrow'));assert(/\.hero\{padding-top:44px\}/.test(css));assert(!/innerHTML|insertAdjacentHTML|\/api\/chat|localStorage/.test(source));
vm.runInNewContext(source,context);
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  await tick();assert.equal($('kb-switch-status').textContent,'');await $('kb-select').fire('change');assert.equal($('kb-switch-status').textContent,'');assert.equal($('kb-select').children.length,2);assert.equal($('kb-select').children[0].textContent,'Synthetic C');assert.equal($('kb-select').children[0].value,'c-stage');assert.equal($('send').disabled,false);
  assert.equal($('workspace-name').textContent,'Synthetic C');assert.equal($('examples').children.length,3);
  await $('examples').children[0].fire('click');assert.equal($('ask-question').value,'这份资料的主要内容是什么？');assert($('ask-question').focused);
  await $('clear-chat').fire('click');assert.equal($('ask-question').value,'');
  await $('open-tools').fire('click');assert($('basic-tools').open);assert.equal(document.activeElement,$('close-tools'));await $('close-tools').fire('click');assert(!$('basic-tools').open);assert.equal(document.activeElement,$('open-tools'));await $('open-tools').fire('click');await $('basic-tools').fire('click',{target:$('basic-tools')});assert(!$('basic-tools').open);assert.equal(document.activeElement,$('open-tools'));await $('open-tools').fire('click');
  // The first explicit Search opens a verified session; no page-load Session writes.
  $('question').value='needle';await $('search-form').fire('submit');
  let button=$('results').querySelectorAll('button')[0];assert.equal(button.children[0].textContent,'1. <script>bad</script>');
  await button.fire('click');assert.equal($('document-lines').children[0].children[1].textContent,'<img onerror=bad>');
  await $('read-more').fire('click');assert.equal($('document-lines').children.length,2);assert.equal($('read-more').disabled,true);
  $('find-query').value='needle';await $('find-form').fire('submit');await tick();assert.equal($('find-more').disabled,false);
  await $('find-more').fire('click');await tick();assert.equal($('find-results').children.length,2);assert.equal($('find-more').disabled,true);
  $('find-query').value='zero';await $('find-form').fire('submit');await tick();assert($('find-summary').textContent.includes('未找到'));
  await $('close-tools').fire('click');duringAsk=()=>{const timer=[...intervals.values()].at(-1);timer.fn();assert(/^已用时 \d+ 秒$/.test($('ask-usage').textContent));};$('ask-question').value='Explain';const idleIntervals=intervals.size;let prevented=false;const before=requests.length;await $('ask-question').fire('keydown',{key:'Enter',shiftKey:true,preventDefault(){prevented=true;}});await $('ask-question').fire('keydown',{key:'Enter',isComposing:true,preventDefault(){prevented=true;}});assert.equal(prevented,false);assert.equal(requests.length,before);await $('ask-question').fire('keydown',{key:'Enter',preventDefault(){prevented=true;}});assert(prevented);assert($('ask-section').classList.contains('has-question'));await tick();assert.deepEqual(requests.filter(r=>r.url==='/api/query/ask').at(-1).payload,{kb_id:'c-stage',question:'Explain',answer_mode:'user'});assert.equal(duringAsk,null);assert.equal(intervals.size,idleIntervals);assert.equal(text($('ask-answer').children[0]),'<script>answer</script> [C1]');const card=$('ask-sources').children[0];assert.equal(card.tagName,'DETAILS');assert.equal(card.children[1].textContent,'<svg onload=bad>');assert(!card.open);const links=$('ask-answer').querySelectorAll('button');assert.equal(links.length,1);assert.equal(links[0].textContent,'[C1]');await links[0].fire('click');assert(card.open&&card.scrolled);assert.equal(document.activeElement,card.children[0]);assert($('ask-sources').children[0].children[0].textContent.includes('<img onerror=bad>'));assert($('ask-usage').textContent.includes('75'));assert($('ask-status').textContent.includes('\u5df2\u6838\u9a8c'));assert.equal($('notice').textContent,'');await $('open-tools').fire('click');await $('close-tools').fire('click');assert.equal(text($('ask-answer').children[0]),'<script>answer</script> [C1]');
  $('answer-mode').value='structured';
  askOverride={status:'completed',presentation_status:'not_needed',abstained:true,answer_text:'No evidence',sources:[],usage:{total:{llm_attempts:6,token_usage:{total_tokens:24228},elapsed_seconds:45}}};await $('ask-form').fire('submit');assert.equal(requests.filter(r=>r.url==='/api/query/ask').at(-1).payload.answer_mode,'structured');assert($('ask-status').textContent.includes('\u8d44\u6599\u4e0d\u8db3'));assert($('ask-usage').textContent.includes('24,228'));assert.equal($('ask-sources').children.length,0);
  askOverride={status:'failed',failure_code:'AGENT_DISABLED'};await $('ask-form').fire('submit');assert($('ask-status').textContent.includes('\u5c1a\u672a\u542f\u7528'));assert.equal($('ask-usage').textContent,'');assert.equal($('notice').textContent,'');askOverride=null;
  networkFail=true;await $('ask-form').fire('submit');assert.equal($('connection').className,'offline');assert.equal($('ask-answer').children.length,0);assert.equal($('send').disabled,false);
  await $('ask-form').fire('submit');assert.equal($('connection').className,'online');
  $('kb-select').value='b';await $('kb-select').fire('change');assert.equal($('workspace-name').textContent,'Synthetic B');assert.equal($('results').children.length,0);assert.equal($('document-lines').children.length,0);assert.equal($('ask-answer').children.length,0);assert.equal($('ask-sources').children.length,0);assert.equal($('ask-status').textContent,'');assert.equal($('ask-usage').textContent,'');assert.equal(lastAction,'close');assert.equal($('kb-switch-status').textContent,'\u5df2\u5207\u6362\u77e5\u8bc6\u5e93\uff0c\u4e4b\u524d\u7684\u56de\u7b54\u548c\u68c0\u7d22\u7ed3\u679c\u5df2\u6e05\u7a7a\u3002');assert.equal([...timers.values()][0].delay,4000);
  const firstTimer=[...timers.keys()][0];$('kb-select').value='c-stage';await $('kb-select').fire('change');assert(!timers.has(firstTimer));assert.equal(timers.size,1);$('ask-answer').append(new Node('p'));await $('kb-select').fire('change');assert.equal($('ask-answer').children.length,1);assert.equal(timers.size,1);[...timers.values()][0].fn();assert.equal($('kb-switch-status').textContent,'');assert.equal($('ask-answer').children.length,1);$('kb-select').value='b';await $('kb-select').fire('change');assert.equal($('kb-switch-status').textContent,'\u5df2\u5207\u6362\u77e5\u8bc6\u5e93\uff0c\u4e4b\u524d\u7684\u56de\u7b54\u548c\u68c0\u7d22\u7ed3\u679c\u5df2\u6e05\u7a7a\u3002');
  await $('open-tools').fire('click');$('question').value='zero';await $('search-form').fire('submit');assert.equal($('results').children.length,0);
  failNext=true;$('kb-select').value='c-stage';await $('kb-select').fire('change');assert.equal($('kb-switch-status').textContent,'');assert($('tools-notice').textContent.includes('\u8fc7\u671f'));await $('open-kb').fire('click');
  // Rejected input keeps the session, its candidates and the open document.
  $('question').value='needle';await $('search-form').fire('submit');await $('results').querySelectorAll('button')[0].fire('click');
  const opened=requests.filter(r=>r.url==='/api/query/select').length;
  rejectNext='INVALID_FIND_REQUEST';$('find-query').value='bad';await $('find-form').fire('submit');await tick();assert($('tools-notice').textContent.includes('字面关键词'));assert.equal($('results').children.length,1);assert($('document-lines').children.length>0);assert.equal($('close-session').disabled,false);
  rejectNext='INVALID_SEARCH_QUERY';$('question').value='C:/x';await $('search-form').fire('submit');assert($('result-summary').textContent.includes('未完成'));assert.equal($('send').disabled,false);
  $('question').value='needle';await $('search-form').fire('submit');assert.equal($('results').children.length,1);assert.equal(requests.filter(r=>r.url==='/api/query/select').length,opened);
  failNext=true;$('question').value='needle';await $('search-form').fire('submit');assert($('tools-notice').textContent.includes('过期'));assert.equal($('send').disabled,true);
  await $('open-kb').fire('click');await $('close-session').fire('click');assert.equal($('send').disabled,true);
  await $('open-kb').fire('click');windowEvents.pagehide();await tick();assert.equal(lastAction,'close');
  for(const request of requests){if(request.payload){assert(!JSON.stringify(request.payload).includes('publication_id'));assert(!JSON.stringify(request.payload).includes('token'));}}
  console.log('M4.3 + M6-A DOM flow passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
