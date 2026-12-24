'use strict';
const $=id=>document.getElementById(id);
function element(tag,className,text){const node=document.createElement(tag);if(className)node.className=className;if(text!==undefined)node.textContent=text;return node;}
let busy=false,view=null,epoch=0,selected=null,readMore=false,findMore=false,lastFind=null,hasCatalog=false,canAutoOpen=true,selectedKb=null,switchTimer=null;
const failures={SESSION_EXPIRED:'会话已过期或关闭。请重新打开知识库。',SESSION_REQUIRED:'请先打开知识库。',VIEW_CHANGED:'当前视图已改变，请重新打开知识库。',KB_NOT_AVAILABLE:'该知识库不可用。',QUERY_UNAVAILABLE:'查询或完整性校验失败。请重新打开知识库；若持续失败，请检查本地服务。',SESSION_CLOSE_FAILED:'旧会话未能安全关闭，请重试关闭后再打开。',RUN_BUSY:'已有操作正在进行，请稍后重试。',INVALID_QUERY_REQUEST:'输入无效或包含不支持的字段。',INVALID_TOP_K:'返回数量必须是 1 到 20 的整数。',INVALID_READ_REQUEST:'阅读范围无效。',INVALID_SEARCH_QUERY:'请输入有效的正文关键词，不能使用文件路径。',INVALID_FIND_REQUEST:'请输入有效的单行字面关键词。',INVALID_DOCUMENT_POSITION:'请求的行位置无效。',CANDIDATE_NOT_AVAILABLE:'该候选已失效，请重新搜索。',CONTINUATION_NOT_AVAILABLE:'续页已失效，请重新阅读或查找。',DOCUMENT_TOO_LARGE:'文档超过当前读取限制。',READ_OUTPUT_LIMIT_EXCEEDED:'该行超过读取输出限制。',FIND_OUTPUT_LIMIT_EXCEEDED:'单个命中上下文超过输出限制。',CONNECTION_UNAVAILABLE:'连接中断。请检查服务后重新打开知识库。'};
function notice(text,kind=''){const node=$($('basic-tools').open?'tools-notice':'notice');node.textContent=text;node.className=kind;}
function controls(){
  $('kb-select').disabled=busy||!hasCatalog;$('open-kb').disabled=busy||!hasCatalog;$('open-tools').disabled=busy;
  $('close-session').disabled=busy||!view;$('question').disabled=busy||(!view&&!(hasCatalog&&canAutoOpen));$('send').disabled=$('question').disabled;
  $('top-k').disabled=$('question').disabled;
  $('clear-chat').disabled=busy;for(const button of $('examples').querySelectorAll('button'))button.disabled=busy||!hasCatalog;
  $('ask-question').disabled=busy||!hasCatalog;$('ask-send').disabled=$('ask-question').disabled;
  for(const id of ['find-query','case-sensitive','max-matches','context-lines','find-send'])$(id).disabled=busy||!selected||!view;
  $('read-more').disabled=busy||!readMore||!view;$('find-more').disabled=busy||!findMore||!view;
  for(const button of $('results').querySelectorAll('button'))button.disabled=busy||!view;
}
function clearDocument(){selected=null;readMore=false;findMore=false;lastFind=null;$('read-title').textContent='选择候选后阅读';$('document-meta').textContent='';$('read-position').textContent='';$('document-lines').replaceChildren();$('find-results').replaceChildren();$('find-summary').textContent='尚未查找。';$('find-query').value='';}
function clearView(){epoch+=1;view=null;$('results').replaceChildren();$('result-summary').textContent='暂无搜索结果。';clearDocument();$('session-status').textContent='尚未打开会话。';controls();}
// These answers concern the input only; the opened session and page stay usable.
const keepView=new Set(['INVALID_QUERY_REQUEST','INVALID_SEARCH_QUERY','INVALID_TOP_K','INVALID_READ_REQUEST','INVALID_FIND_REQUEST','INVALID_DOCUMENT_POSITION','DOCUMENT_TOO_LARGE','READ_OUTPUT_LIMIT_EXCEEDED','FIND_OUTPUT_LIMIT_EXCEEDED','CANDIDATE_NOT_AVAILABLE','CONTINUATION_NOT_AVAILABLE','RUN_BUSY']);
function fail(error){if(keepView.has(error.code)){if($('result-summary').textContent==='正在搜索…')$('result-summary').textContent='搜索未完成，请修改后重试。';notice(failures[error.code],'error');return;}canAutoOpen=false;clearView();notice(failures[error.code]||'操作未完成，请重新打开知识库。','error');}
async function api(action,payload){
  try{const response=await fetch('/api/query/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),cache:'no-store'});const data=await response.json();$('connection').textContent='本机查询服务已连接';$('connection').className='online';if(!response.ok||data.status!=='ok'){const error=Error();error.code=data.failure_code;throw error;}return data.data;}
  catch(error){if(!error.code){error.code='CONNECTION_UNAVAILABLE';$('connection').textContent='连接不可用';$('connection').className='offline';}throw error;}
}
async function work(message,operation){if(busy)return;busy=true;controls();notice(message,'pending');const current=epoch;try{await operation(current);}catch(error){if(current===epoch)fail(error);}finally{busy=false;controls();}}
function showSession(){const expires=new Date(view.expires_at/1000).toLocaleString();$('session-status').textContent=`当前知识库：${view.name} · 固定发布视图 · 有效期至 ${expires}`;}
async function openSelected(){if(busy)return;const kb=$('kb-select').value;clearView();await work('正在关闭旧会话并校验新知识库…',async current=>{const data=await api('select',{kb_id:kb});if(current!==epoch)return;view=data;showSession();notice('会话已打开，可以搜索。');});}
function drawCandidates(data){$('results').replaceChildren();$('result-summary').textContent=data.total===0?'没有匹配的候选文档。':`共 ${data.total} 个候选，本页 ${data.results.length} 个。点击候选阅读原文。`;for(const hit of data.results){const li=element('li'),button=element('button','candidate');button.type='button';button.append(element('strong','',`${hit.rank}. ${hit.title}`),element('small','',`Score ${hit.score} · ${hit.source_type} · 来源 ${hit.source}`),element('small','',`Document ${hit.document_id} · Unit ${hit.unit_id}`));button.addEventListener('click',()=>choose(hit,button));li.append(button);$('results').append(li);}}
async function choose(hit,button){if(busy||!view)return;clearDocument();selected=hit;for(const b of $('results').querySelectorAll('button'))b.className='candidate';button.className='candidate selected';$('read-title').textContent=hit.title;$('document-meta').textContent=`来源 ${hit.source} · Unit ${hit.unit_id}`;await read(false);}
async function read(more){if(!view||!selected)return;const candidate=selected.candidate;await work('正在核验并读取原文…',async current=>{const data=await api('read',{view_id:view.view_id,candidate,more,max_lines:20,start_line:1});if(current!==epoch||selected?.candidate!==candidate)return;if(!more)$('document-lines').replaceChildren();for(const line of data.lines){const row=element('div','document-line');row.append(element('span','line-number',String(line.number)),element('span','line-text',line.text));$('document-lines').append(row);}readMore=data.has_more;$('read-position').textContent=`本页第 ${data.start_line??0}–${data.end_line??0} 行 / 全文 ${data.total_lines} 行${data.has_more?' · 可继续阅读':' · 已到末尾'}`;notice(data.lines.length?'原文已核验。':'文档正文为空。');});}
async function find(more){if(!view||!selected)return;const candidate=selected.candidate;const options=more?lastFind:{query:$('find-query').value,case_sensitive:$('case-sensitive').checked,max_matches:Number($('max-matches').value),context_lines:Number($('context-lines').value)};if(!options)return;await work('正在字面查找并核验位置…',async current=>{const data=await api('find',{view_id:view.view_id,candidate,more,...options});if(current!==epoch||selected?.candidate!==candidate)return;lastFind=options;if(!more)$('find-results').replaceChildren();for(const match of data.matches){const item=element('article','match');item.append(element('strong','',`第 ${match.start_line} 行，第 ${match.start_column}–${match.end_column} 列：${match.matched_text}`),element('p','muted',`上下文第 ${match.context_start_line}–${match.context_end_line} 行`),element('pre','',match.context_text));$('find-results').append(item);}findMore=data.has_more;$('find-summary').textContent=data.returned_matches===0?'未找到字面匹配。':`本页 ${data.returned_matches} 个命中 · 第 ${data.match_offset+1}–${data.match_offset+data.returned_matches} 个${data.has_more?' · 游标可继续':' · 已到末尾'}`;notice('字面查找完成。');});}
function clearAnswer(){$('ask-usage').textContent='';$('ask-answer').replaceChildren();$('ask-sources').replaceChildren();$('ask-status').textContent='';}
const agentFailures={LLM_DEBUG_CAPTURE_UNSAFE:'本机日志目录保护检查未通过，模型请求未发送；请检查本机目录权限。',LLM_KEY_MISSING:'未配置模型密钥，请由本机管理员设置 LLM_API_KEY。',LLM_CONFIG_INVALID:'模型配置无效，请检查实际配置文件。',LLM_CONFIG_MISSING:'实际模型配置文件缺失。',AGENT_DISABLED:'AI 问答尚未启用，请联系本机管理员。',AGENT_UNAVAILABLE:'模型或证据校验失败，未返回回答。',AGENT_RUN_REJECTED:'未在预算内取得有效回答或证据；请简化问题后重试。',INVALID_QUESTION:'请输入不超过 4000 字的问题。'};
function drawAnswer(data){
  const cards=new Map(),paragraph=element('p');
  for(const cite of data.sources){
    const card=element('details','match citation');
    card.append(element('summary','',`[${cite.citation_id}] ${cite.title} · 第 ${cite.start_line}–${cite.end_line} 行`));
    if(cite.excerpt)card.append(element('pre','',cite.excerpt+(cite.excerpt_truncated?'\n…（片段过长，此处为节选；完整原文请用“检索与原文核对”）':'')));
    $('ask-sources').append(card);cards.set(`[${cite.citation_id}]`,card);
  }
  for(const part of data.answer_text.split(/(\[[^\[\]\r\n]+\])/)){
    const card=cards.get(part);
    if(!card){if(part)paragraph.append(document.createTextNode(part));continue;}
    const link=element('button','citation-link',part);link.type='button';link.title='查看原文片段';
    link.addEventListener('click',()=>{card.open=true;card.scrollIntoView({block:'nearest'});card.children[0].focus();});
    paragraph.append(link);
  }
  $('ask-answer').append(paragraph);
}
async function ask(){
  if(busy||!hasCatalog)return;
  const question=$('ask-question').value.trim(),answerMode=$('answer-mode').value;if(!question)return;
  clearAnswer();
  $('ask-section').classList.add('has-question');
  $('message-scroll').scrollTop=0;
  await work('Agent 正在研究所选知识库…',async current=>{
    $('ask-status').textContent='正在检索和核验证据，请稍候…';
    const started=Date.now(),timer=setInterval(()=>{$('ask-usage').textContent=`已用时 ${Math.round((Date.now()-started)/1000)} 秒`;},1000);
    try{
      const data=await api('ask',{kb_id:$('kb-select').value,question,answer_mode:answerMode});
      if(current!==epoch)return;
      if(data.status!=='completed'){const error=Error();error.code=data.failure_code;error.stop=data.stop_reason;error.run=data.diagnostic_id;throw error;}
      drawAnswer(data);
      $('ask-status').textContent=data.abstained?'资料不足，未生成有据结论。':data.presentation_status==='fallback'?'回答完成 · 已回退到确定性回答':(data.presentation_status==='success'||answerMode==='structured')?'回答完成 · 引用来源已核验':'回答完成 · 展示状态未确认';
      const total=data.usage?.total;
      clearInterval(timer);$('ask-usage').textContent='';
      if(total){const parts=[];if(data.recovered_tool_errors)parts.push(`${data.recovered_tool_errors} 次检索请求被拒后已换方式重试`);if(typeof total.llm_attempts==='number')parts.push(`模型请求 ${total.llm_attempts.toLocaleString()} 次`);if(typeof total.token_usage?.total_tokens==='number')parts.push(`Token ${total.token_usage.total_tokens.toLocaleString()}`);if(typeof total.elapsed_seconds==='number')parts.push(`用时 ${total.elapsed_seconds.toFixed(1)} 秒`);$('ask-usage').textContent=parts.join(' · ');}
      notice('');
    }catch(error){clearInterval(timer);if(current!==epoch)return;$('ask-usage').textContent='';$('ask-status').textContent=(agentFailures[error.code]||failures[error.code]||'问答未完成。')+(typeof error.stop==='string'&&/^[A-Z][A-Z0-9_]{0,79}$/.test(error.stop)?` 原因：${error.stop}`:'')+(typeof error.run==='string'&&/^a52-[0-9a-f]{32}$/.test(error.run)?` 诊断 ID：${error.run}`:'');notice('');}
    finally{clearInterval(timer);}
  });
}
$('open-tools').addEventListener('click',()=>{$('basic-tools').showModal();$('close-tools').focus();});
$('close-tools').addEventListener('click',()=>$('basic-tools').close());
$('basic-tools').addEventListener('click',event=>{if(event.target===$('basic-tools'))$('basic-tools').close();});
$('basic-tools').addEventListener('close',()=>{$('open-tools').focus();});
$('clear-chat').addEventListener('click',()=>{if(busy)return;$('ask-question').value='';clearAnswer();$('ask-section').classList.remove('has-question');notice('');});
$('ask-question').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();if(!busy&&!$('ask-question').disabled)$('ask-form').requestSubmit();}});
function updateWorkspace(){const option=Array.from($('kb-select').children).find(item=>item.value===$('kb-select').value);$('workspace-name').textContent=option?.textContent||'未选择资料库';}
$('ask-form').addEventListener('submit',event=>{event.preventDefault();return ask();});
$('open-kb').addEventListener('click',openSelected);
function clearSwitchStatus(){clearTimeout(switchTimer);switchTimer=null;$('kb-switch-status').textContent='';}
function showSwitchStatus(){clearSwitchStatus();$('kb-switch-status').textContent='已切换知识库，之前的回答和检索结果已清空。';switchTimer=setTimeout(clearSwitchStatus,4000);}
$('kb-select').addEventListener('change',async()=>{const kb=$('kb-select').value;if(busy||!selectedKb||!kb||kb===selectedKb)return;selectedKb=kb;clearSwitchStatus();const prior=view?.view_id;canAutoOpen=true;clearView();clearAnswer();updateWorkspace();if(prior)await work('正在关闭旧会话…',async current=>{await api('close',{view_id:prior});if(current!==epoch||$('kb-select').value!==kb)return;notice('');showSwitchStatus();});else showSwitchStatus();});
$('search-form').addEventListener('submit',async event=>{event.preventDefault();if(busy)return;const query=$('question').value.trim();if(!query)return;if(!view&&canAutoOpen)await openSelected();if(!view)return;await work('正在检索固定知识库…',async current=>{clearDocument();$('results').replaceChildren();$('result-summary').textContent='正在搜索…';const data=await api('search',{view_id:view.view_id,query,top_k:Number($('top-k').value)});if(current!==epoch)return;drawCandidates(data);notice(data.total===0?'搜索完成，零命中。':'搜索完成；候选需要阅读核验。');});});
$('question').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();if(!busy)$('search-form').requestSubmit();}});
$('find-form').addEventListener('submit',event=>{event.preventDefault();find(false);});
$('read-more').addEventListener('click',()=>read(true));$('find-more').addEventListener('click',()=>find(true));
for(const id of ['find-query','case-sensitive','max-matches','context-lines'])$(id).addEventListener('input',()=>{findMore=false;controls();});
$('close-session').addEventListener('click',async()=>{if(!view||busy)return;canAutoOpen=false;const prior=view.view_id;clearView();await work('正在关闭会话…',async()=>{await api('close',{view_id:prior});notice('会话已关闭，内容已清空。');});});
window.addEventListener('pagehide',()=>{if(!view)return;const prior=view.view_id;clearView();fetch('/api/query/close',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({view_id:prior}),keepalive:true}).catch(()=>{});});
setInterval(()=>{if(view&&!busy&&Date.now()>=view.expires_at/1000)fail({code:'SESSION_EXPIRED'});},1000);
async function boot(){try{const response=await fetch('/api/knowledge-bases',{cache:'no-store'});if(!response.ok)throw Error();const data=await response.json();const select=$('kb-select');select.replaceChildren();for(const kb of data.knowledge_bases){const option=element('option','',kb.name);option.value=kb.kb_id;select.append(option);}hasCatalog=data.knowledge_bases.length>0;if(!hasCatalog){const option=element('option','','没有已配置的可信知识库');option.value='';select.append(option);notice('请按启动说明配置可信知识库；尚未连接数据服务。','error');}$('connection').textContent=hasCatalog?'本机查询服务已连接':'本机服务 · 未配置知识库';$('connection').className='online';selectedKb=hasCatalog?select.value:null;updateWorkspace();controls();}catch{$('connection').textContent='连接不可用';$('connection').className='offline';notice(failures.CONNECTION_UNAVAILABLE,'error');}}
for(const question of ['这份资料的主要内容是什么？','有哪些重要条件或限制？','请总结相关条款并列出来源。']){const button=element('button','example-chip',question);button.type='button';button.addEventListener('click',()=>{if(busy||!hasCatalog)return;$('ask-question').value=question;$('ask-question').focus();});$('examples').append(button);}
controls();boot();
