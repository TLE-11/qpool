'use strict';
const $ = id => document.getElementById(id);
const names = {home:'首页',accounts:'账号与模型',routes:'路由方案',agents:'Agent 接入',sessions:'会话与用量',analytics:'用量分析'};
let state, editingRoute = null, loading = false, currentView = 'home', decisionVersion = 0;
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=String(text);if(cls)n.className=cls;return n;}
function add(n,...children){children.filter(Boolean).forEach(c=>n.append(c));return n;}
function btn(text,fn,cls='quiet'){const b=el('button',text,cls);b.type='button';b.addEventListener('click',()=>Promise.resolve(fn(b)).catch(e=>notice(e.message,true)));return b;}
function badge(text,kind=''){return el('span',text,'badge '+kind);}
function notice(text,error=false){$('notice').hidden=false;$('notice').textContent=text;$('notice').className=error?'error':'';}
function date(value,seconds=false){return value?new Date(typeof value==='number'?value*1000:value).toLocaleString('zh-CN',{hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:seconds?'2-digit':undefined}):'未知';}
async function api(path,data){const options={headers:{'X-Qpool-Request':'1'}};if(data!==undefined){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(data);}const r=await fetch(path,options);const d=await r.json();if(!r.ok)throw new Error(d.error?.message||d.error||'操作失败');return d;}
async function busy(button,action){const text=button.textContent;button.disabled=true;button.textContent='处理中…';try{return await action();}catch(e){notice(e.message,true);throw e;}finally{button.disabled=false;button.textContent=text;}}
function show(view){
  const previous = currentView;
  currentView = Object.hasOwn(names, view) ? view : 'home';
  document.querySelectorAll('.view').forEach(n => n.hidden = n.id !== currentView);
  document.querySelectorAll('nav [data-view]').forEach(n => {
    const active = n.dataset.view === currentView;
    n.classList.toggle('active', active);
    if (active) n.setAttribute('aria-current', 'page');
    else n.removeAttribute('aria-current');
  });
  $('breadcrumb').textContent = names[currentView];
  location.hash = currentView;
  if (state && previous !== currentView && currentView === 'analytics') dashboard.load();
}
function empty(title,text,action){return add(el('div',null,'empty'),el('strong',title),el('p',text),action);}
function channels(){return state.settings.channels.filter(c=>c.type==='native'&&c.native_supported!==false);}
function channelLabel(id){const c=channels().find(c=>c.id===id);if(!c)return '模型已移除';return c.model+' · '+accountLabel(c.account_id);}
function modeLabel(mode){return {fixed:'固定主力组',local:'按任务分流 · 本地规则',model:'模型判断 · HiRoute',decider:'决策服务'}[mode]||mode;}
function renderHome(){
  const n=state.native,connected=channels().length>0,routed=n.routes.length>0,active=!!n.active;
  const verified=['cli','desktop'].filter(key=>{
    const row=n.access?.[key];
    return active&&row?.mode==='qpool'&&row.status==='completed';
  });
  const done=verified.length>0;
  const next=!connected?'accounts':!routed?'routes':'agents';
  $('home-title').textContent=done?'已通过 qpool 完成提问':active?'路由已启用，试一个新聊天':'三步，开始使用 qpool';
  $('home-subtitle').textContent=done?'已验证入口 · '+verified.map(key=>key==='cli'?'专用 CLI':'桌面常驻入口').join('、'):
    active?'在专用 CLI 或桌面常驻入口完成一次 qpool 提问，即可确认接入。':'接入已有账号，选择模型，然后回到你熟悉的 Codex 工作。';
  $('home-next').textContent=active?(done?'查看接入结果 →':'试用并验证 →'):!connected?'接入第一个账号 →':!routed?'创建路由方案 →':'启用 Codex 入口 →';$('home-next').onclick=()=>{show(next);if(next==='accounts'&&!connected)openAccounts();if(next==='routes'&&!routed)openRoute();};
$('steps').replaceChildren();[
 ['连接账号',connected,state.accounts.length+' 个账号 · '+channels().length+' 个可选模型','发现本机登录，读取订阅额度与模型目录。','accounts'],
 ['配置路由',routed,n.routes.length+' 个方案已保存','为常规任务与复杂任务选择合适的模型。','routes'],
 ['接入 Agent',done,done?'已验证 · '+n.active.name:'',active?'用专用 CLI 试一次提问，查看实际执行结果。':'启用路由后，用专用 CLI 试一个新聊天。','agents']
].forEach(([title,done,detail,description,view],i)=>{const card=el('div',null,'step-card');add(card,add(el('div',null,'step-top'),el('span',String(i+1).padStart(2,'0'),'step-num'),badge(done?'已完成':view==='agents'&&active?'待验证':'待设置',done?'good':'')),el('h3',title),el('p',done?detail:description),btn(done?'查看设置 →':'开始设置 →',()=>{show(view);if(view==='accounts'&&!done)openAccounts();if(view==='routes'&&!done)openRoute();}));$('steps').append(card);});renderSessions($('home-sessions'),n.sessions.slice(0,4));}
function renderAccounts(){
 const target=$('account-list');target.replaceChildren();$('account-summary').textContent=state.accounts.length+' 个账号 / '+channels().length+' 个 Codex 路由模型';
 if(!state.accounts.length){target.append(empty('还没有接入账号','连接 Pro / Plus 订阅或 OpenAI 官方 API。',btn('接入账号',openAccounts,'primary')));return;}
 state.accounts.forEach(a=>{
  const ps=state.pools.filter(p=>p.account_id===a.id),cs=channels().filter(c=>c.account_id===a.id),windows=ps.flatMap(p=>p.windows),paid=a.agent==='openai_api';
  const quota=ps.flatMap(p=>p.channels).filter(c=>c.available!==false);
  const ready=quota.some(c=>c.state==='ready'),blocked=quota.filter(c=>c.state==='blocked');
  let label='额度待同步';
  if(paid)label='余额未知';
  else if(ready)label='额度可用';
  else if(blocked.length&&blocked.length===quota.length)
    label=blocked.every(c=>c.why?.includes(': depleted'))?'额度已耗尽':'额度不可用';
  else if(blocked.length)label='部分不可用，其余额度待同步';
  const card=el('div',null,'account-card');
  const note=accountNote(a.id);
  const title=add(el('div'),el('h3',note||a.label),el('p',[note&&a.label,paid?'OpenAI 官方 API · 按量计费':'Codex 订阅',a.id].filter(Boolean).join(' · ')));
  add(card,add(el('div',null,'account-top'),el('span',paid?'API':'⌘','app-icon'),title,badge(label,!paid&&ready?'good':'warn')));
  if(paid)card.append(el('p','API Key 已保存在本机。目录验证不代表余额充足；实际费用以 OpenAI Platform 账单为准。','hint'));
  const grid=el('div',null,'quota-windows');
  windows.filter(w=>w.role==='limit').forEach(w=>{const remaining=w.used_percent===null?null:Math.max(0,100-w.used_percent);const block=el('div',null,'quota-window');const label=({five_hour:'5 小时额度',seven_day:'每周额度'})[w.window_key]||w.window_key;
   add(block,add(el('div',null,'quota-label'),el('span',label),el('strong',remaining===null?'未知':remaining.toFixed(0)+'% 剩余')));const progress=el('progress');progress.max=100;if(remaining!==null)progress.value=remaining;progress.setAttribute('aria-label',label+'剩余额度');block.append(progress);block.append(el('small','重置 '+date(w.resets_at)+' · 同步 '+date(w.last_synced_at)));grid.append(block);});card.append(grid);
  card.append(el('p',cs.length+' 个模型可用于原 Codex · 目录不等同于实际调用权限','hint'));const tags=el('div',null,'model-tags');cs.forEach(c=>tags.append(el('span',c.model,'model-tag')));card.append(tags);
  const inventory=a.model_inventory;
  if(inventory){card.append(el('p','目录同步 '+date(inventory.synced_at),'hint'));if(inventory.excluded.length){const details=el('details');details.append(el('summary','查看 '+inventory.excluded.length+' 个暂不可选模型及原因'));inventory.excluded.forEach(m=>details.append(el('p',m.model+' · '+m.reason,'hint')));card.append(details);}}
  card.append(btn('同步此账号模型',async b=>{const r=await busy(b,()=>api('/api/models/sync',{account_id:a.id}));notice(r.errors.length?r.errors.map(e=>e.error).join('；'):'模型目录已更新',!!r.errors.length);await refresh();},'secondary'),
    btn(note?'修改备注':'添加备注',()=>openNote(a)));target.append(card);
 });
}
function renderRoutes(){const target=$('route-list');target.replaceChildren();if(!state.native.routes.length){target.append(empty('创建第一条路由','选择已接入账号的模型，保存后即可在 Codex 入口启用。',btn('新建路由',()=>openRoute(),'primary')));return;}state.native.routes.forEach(r=>{const card=el('article',null,'route-card');add(card,add(el('div',null,'route-card-head'),el('h2',r.name),badge(state.native.active?.id===r.id?'使用中':'已保存',state.native.active?.id===r.id?'good':'')),el('p',modeLabel(r.mode)+' · '+(r.account_strategy==='earliest_reset'?'优先使用更早重置的订阅':'按组内顺序选择订阅')));if(r.auto_failover)card.append(el('p','额度耗尽后，下一次提问自动切换订阅','hint'));if(r.decision)card.append(el('p','决策：'+(r.decision.provider==='account'?channelLabel(r.decision.channel_id):'HiRoute 服务')+' · 最长 '+r.decision.timeout_seconds+' 秒','hint'));for(const [key,label] of [['regular','常规组'],['primary','主力组']]){if(key==='regular'&&r.mode==='fixed')continue;card.append(add(el('div',null,'route-group'),el('span',label),el('strong',r[key].map(channelLabel).join('；'))));}card.append(add(el('div',null,'route-actions'),btn('编辑方案',()=>openRoute(r),'secondary'),btn('用于 Codex →',()=>{show('agents');$('agent-route').value=r.id;},'quiet')));target.append(card);});}
function renderAccess(n){
  const panel=$('access-status');
  panel.replaceChildren();
  if(!n.access){
    panel.append(el('p','当前网关没有提供接入验证信息，请检查网关版本。','hint'));
    return;
  }
  const labels={cli:'专用 CLI',desktop:'桌面常驻入口',legacy:'旧版或未标记入口'};
  const statuses={running:'请求中',completed:'已完成',failed:'生成失败',interrupted:'结果未确认'};
  for(const entry of Object.keys(labels)){
    const r=n.access[entry];
    if(!r&&entry==='legacy')continue;
    const row=el('div',null,'access-row');
    const summary=add(el('div',null,'access-summary'),el('strong',labels[entry]));
    if(!r){
      const hint=entry==='desktop'&&!n.desktop?.hot_switch?'未接入':entry==='cli'&&!n.active?'待启用':'等待提问';
      panel.append(add(row,summary,el('span',hint,'muted')));
      continue;
    }
    const routed=r.mode==='qpool';
    const success=routed&&r.status==='completed'&&entry!=='legacy';
    summary.append(el('span',routed?'qpool 路由':'原生直通','muted'));
    const result=badge(statuses[r.status]||'结果未确认',success?'good':r.status==='completed'?'':'warn');
    const model=r.actual_model?'实际模型 '+r.actual_model:'所选模型 '+(r.model||'未知')+' · 上游未报告实际模型';
    add(row,summary,result,el('div',receiptAccount(r)+' · '+model,'access-execution'),
      el('small',date(r.started,true)+' · 聊天 '+r.session,'muted'));
    const hint=r.status==='interrupted'?'请先核对聊天输出，避免重复发送。':
      entry==='legacy'?'无法据此验证新版 CLI 或桌面常驻入口。':
      !routed?'请求经过本地网关，使用原生账号和模型。':
      r.status==='failed'?'请在「会话与用量」查看失败记录。':'';
    if(hint)row.append(el('small',hint));
    panel.append(row);
  }
}
function renderAgent(){
  const n=state.native,select=$('agent-route'),previous=select.value;select.replaceChildren();if(!n.routes.length){const o=el('option','请先创建路由方案');o.value='';select.append(o);}n.routes.forEach(r=>{const o=el('option',r.name+' · '+modeLabel(r.mode));o.value=r.id;select.append(o);});select.value=n.routes.some(r=>r.id===previous)?previous:n.active?.id||n.routes[0]?.id||'';
  $('enable-agent').disabled=!n.routes.length||!n.codex_installed;
  $('launch-agent').disabled=!n.active||!n.codex_installed;
  $('copy-entry').disabled=!n.active;
  $('disable-agent').disabled=!n.active;
  $('agent-status').textContent=n.active?'已启用 · '+n.active.name:'未启用';
  $('agent-status').className='badge '+(n.active?'good':'');
  $('entry-command').textContent=n.entry_command||'启用路由后自动生成入口';
  $('dependency-status').textContent='Codex CLI '+(n.codex_installed?'已找到':'未安装')+' · 本地适配器 '+(n.adapter_installed?'已找到':'未安装');if(!$('agent-cwd').value)$('agent-cwd').value=state.cwd;
  const d=n.desktop||{};
  $('connect-desktop').disabled=!n.active||!!d.can_restore||!n.access;
  $('connect-desktop').textContent='接入常驻入口';
  $('install-control').disabled=!d.connected||!d.hot_switch;
  $('desktop-native').disabled=!d.connected||!d.hot_switch||d.switch_mode==='native';
  $('desktop-qpool').disabled=!d.connected||!d.hot_switch||!n.active||d.switch_mode==='qpool';
  $('restore-desktop').disabled=!d.can_restore;
  $('desktop-status').textContent=d.connected?(d.hot_switch?'默认模式：'+(d.switch_mode==='native'?'原生直通':'qpool 路由'):'旧版桌面入口'):'未接入';
  $('desktop-status').className='badge '+(d.connected?'good':'');
  $('desktop-detail').textContent=d.error||('配置：'+(d.config_path||'')+(d.backup_path?' · 备份：'+d.backup_path:''))+(d.legacy_resume_command?' · 旧聊天使用当前原生登录账号继续：'+d.legacy_resume_command:'');
  $('desktop-setup').hidden=!!d.can_restore;
  renderAccess(n);
}
function accountNote(id){
  const notes=state.native.account_notes||{};
  return Object.hasOwn(notes,id)?notes[id]:'';
}
function openNote(account){
  $('note-form').dataset.account=account.id;
  $('note-account').textContent=account.label+' · '+account.id;
  $('account-note').value=accountNote(account.id);
  $('note-error').textContent='';
  $('note-dialog').showModal();
}
$('note-form').onsubmit=e=>{
  e.preventDefault();
  const account_id=e.currentTarget.dataset.account,note=$('account-note').value;
  return submitDialog('note',$('save-note'),async()=>{
    const saved=await api('/api/accounts/note',{account_id,note});
    return saved.note?'已保存账号备注。':'已清除账号备注。';
  });
};
function accountLabel(id){
  const label=state.accounts.find(a=>a.id===id)?.label||id;
  const duplicate=label!==id&&state.accounts.some(a=>a.id!==id&&a.label===label);
  return [accountNote(id),label,duplicate&&id].filter(Boolean).join(' · ');
}
function receiptAccount(row){
  const id=row.account_id;
  if(!id)return row.account||(row.provider==='hiroute'?'外部决策服务':'账号未记录');
  return [accountNote(id),row.account!==id&&row.account,id].filter(Boolean).join(' · ');
}

function renderSessions(target,rows){
  const chats=state.native.chats||{},manage=target===$('session-list');
  if(manage)$('manage-chat').hidden=!Object.keys(chats).length;
  target.replaceChildren();
  if(!rows.length){
    target.append(empty('等待第一条真实请求','从 Agent 接入页打开 Codex 后，账号、模型和结果会自动出现在这里。',btn('前往 Agent 接入 →',()=>show('agents'),'quiet')));
    return;
  }
  const table=el('table'),head=el('tr');
  ['时间 / 会话','账号与模型','路由判断','结果','用量'].forEach(t=>head.append(el('th',t)));
  table.append(add(el('thead'),head));
  const body=el('tbody');
  rows.forEach(r=>{
    const tr=el('tr'),session=add(el('td'),el('div',date(r.started)),el('small',r.session));
    if(manage&&chats[r.session]){
      const chat=chats[r.session];
      const button=btn(chat.pending?'切换待生效':'管理聊天',()=>openChat(r.session),'chat-link');
      button.setAttribute('aria-label','管理聊天 '+r.session);
      session.append(button);
    }
    add(tr,session,add(el('td'),el('div',r.actual_model||r.model),el('small',receiptAccount(r),'receipt-account'),el('small',r.account_policy||'旧记录未保存账号标识和选路策略'),!r.actual_model?el('small','所选模型 · 上游未回报模型名'):null),
      add(el('td'),el('div',r.route),el('small',r.decision)));
    const status={running:'请求中',completed:'已完成',failed:'失败',interrupted:'结果未确认'}[r.status]||r.status;
    tr.append(add(el('td'),badge(status,r.status==='completed'?'good':r.status==='running'?'':'bad'),r.error?el('div',r.error,'error-detail'):el('small',r.duration?r.duration.toFixed(1)+' 秒':'—')));
    tr.append(add(el('td'),el('div',r.input_tokens===null?'未知':Number(r.input_tokens).toLocaleString()+' 输入'),el('small',r.output_tokens===null?'':Number(r.output_tokens).toLocaleString()+' 输出')));
    body.append(tr);
  });
  table.append(body);
  target.append(add(el('div',null,'table-wrap'),table));
}

let editingChats;
function chatLabel(id,chat){
  return [id,accountLabel(chat.account_id),chat.model,chat.pending?'切换待生效':''].filter(Boolean).join(' · ');
}
function openChat(session){
  editingChats=state.native.chats;
  const chats=editingChats,select=$('chat-session');
  select.replaceChildren();
  const ids=new Set([...state.native.sessions.map(r=>r.session),...Object.keys(chats)]);
  for(const id of ids){
    const chat=chats[id];
    if(!chat)continue;
    select.append(new Option(chatLabel(id,chat),id));
  }
  if(session)select.value=session;
  $('chat-dialog').showModal();
  showChat();
}
function showChat(){
  const chat=editingChats[$('chat-session').value],target=$('chat-target');
  $('chat-error').textContent='';
  $('chat-mode-panel').hidden=chat.mode==null;
  const defaultMode=state.native.desktop?.switch_mode;
  $('chat-mode').options[0].textContent='跟随默认'+(defaultMode?'（'+(defaultMode==='qpool'?'qpool 路由':'原生直通')+'）':'');
  $('chat-mode').value=chat.mode||'default';
  $('chat-binding').textContent=bindingLabel(chat);
  $('chat-pending').hidden=!chat.pending;
  $('chat-pending-detail').textContent=chat.pending?'下一次 qpool 新提问将切换到 '+accountLabel(chat.pending)+'。':'';
  $('chat-consent').checked=false;
  target.replaceChildren();
  for(const id of chat.targets)target.append(new Option(accountLabel(id),id));
  $('chat-migration').hidden=!!chat.pending||!chat.account_id||!chat.targets.length;
  checkChat();
}

function bindingLabel(chat){
  if(!chat.account_id)return '此聊天尚未绑定 qpool 执行账号。';
  const note=!chat.pending&&chat.targets?.length===0?'暂无手动切换目标':'';
  return [accountLabel(chat.account_id),chat.model,note].filter(Boolean).join(' · ');
}

function requestResult(kind,status){
  if(kind==='retry'&&status==='completed')return '重试成功';
  const name={first:'首次请求',retry:'重试',tool:'工具续接请求',continuation:'续接请求'}[kind]||'请求';
  const result={running:'进行中',completed:'已完成',failed:'失败',interrupted:'结果未确认'};
  return name+(result[status]||'状态未知');
}

function turnDetails(at,firstStatus,followups,more){
  const first=requestResult('first',firstStatus);
  const row=(time,label)=>add(el('li'),el('span',date(time,true)),el('span',label));
  const list=add(el('ol'),row(at,first));
  if(more)list.append(el('li','已省略中间的部分请求'));
  for(const step of followups)list.append(row(step.at,requestResult(step.kind,step.status)));
  return add(el('details',null,'turn-requests'),el('summary',first+' · 查看同轮明细'),list);
}

function historyEntry({at,kind,source,target,model,status,reason,action,first_status,followups,more_followups}){
  const head=el('div',null,'history-head');
  const from=source&&accountLabel(source),to=target&&accountLabel(target);
  const method={auto:'自动',manual:'手动'}[kind];
  const latest=status!=='rejected'&&followups?.at(-1);
  let account=to;
  if(status==='rejected'){
    head.append(badge((method||'')+'切换未生效 · 请求未发出','warn'));
    account=[from&&'原账号 '+from,to&&'候选 '+to].filter(Boolean).join(' · ');
  }else{
    if(method){
      head.append(badge('已'+method+'切换','good'));
      account=(from?from+' → ':'切换至 ')+(to||'账号未记录');
    }
    const labels={running:'请求中',completed:'已完成',failed:'生成失败',interrupted:'结果未确认'};
    const label=latest?requestResult(latest.kind,status):labels[status]||'未知';
    head.append(badge(label,status==='completed'?'good':status==='failed'?'bad':''));
  }
  head.append(el('span',latest?'始于 '+date(at,true):date(at,true)));
  return add(el('article'),head,el('strong',account||'账号未记录'),
    model&&el('div',model,'hint'),reason&&el('p',reason),action&&el('p',action,'hint'),
    latest&&turnDetails(at,first_status,followups,more_followups));
}

function renderChatHistory(history){
  const list=$('history-list');
  list.replaceChildren();
  $('chat-history').hidden=!history?.length;
  if(!history?.length)return;
  list.append(historyEntry(history[0]));
  if(history.length>1){
    list.append(add(el('details'),el('summary','查看更早的 '+(history.length-1)+' 条记录'),
      ...history.slice(1).map(historyEntry)));
  }
}

function quotaDetail({reason,resets_at,recover_at}){
  if(recover_at)return reason+' · 预计最早恢复 '+date(recover_at,true)+'，届时请同步额度确认';
  return [reason,resets_at?'下次重置 '+date(resets_at):''].filter(Boolean).join(' · ');
}

let chatCheckVersion=0;
$('check-again').onclick=checkChat;
async function checkChat(){
  const session=$('chat-session').value,chat=editingChats[session];
  const result=$('chat-check'),version=++chatCheckVersion;
  const current=()=>version===chatCheckVersion&&$('chat-dialog').open;
  renderChatHistory();
  result.textContent='正在读取本地记录…';
  try{
    const {message,options,history,current:changed}=await api('/api/sessions/failover',{
      session,account_id:chat.account_id,model:chat.model
    });
    if(!current())return;
    $('chat-session').selectedOptions[0].text=chatLabel(session,changed||chat);
    $('chat-binding').textContent=bindingLabel(changed||chat);
    if(changed){
      $('chat-migration').hidden=$('chat-pending').hidden=true;
      $('chat-consent').checked=false;
    }
    renderChatHistory(history);
    result.replaceChildren(el('p',message));
    const labels={selected:'预计首选',available:'可备用',blocked:'不可用',excluded:'未匹配',unknown:'待确认'};
    for(const option of options){
      const {account_id,state:status}=option;
      result.append(add(el('div',null,'preview-option'),
        badge(labels[status],['selected','available'].includes(status)?'good':'warn'),
        add(el('div'),el('strong',accountLabel(account_id)),el('p',quotaDetail(option),'hint'))));
    }
  }catch(error){
    if(current())result.textContent='未能完成预检。'+error.message;
  }
}
$('manage-chat').onclick=()=>openChat();
$('chat-session').onchange=showChat;
$('chat-target').onchange=()=>{$('chat-consent').checked=false;};
function changeChat(button,path,data,message){
  const session=$('chat-session').value;
  return submitDialog('chat',button,async()=>{
    await api(path,{session,...data});
    return session+' · '+message;
  });
}
$('save-chat-mode').onclick=e=>changeChat(e.currentTarget,'/api/sessions/mode',
  {mode:$('chat-mode').value},'已保存此聊天的模式，下一次提问生效。');
$('chat-migration').onsubmit=e=>{
  e.preventDefault();
  const chat=editingChats[$('chat-session').value];
  if(!$('chat-consent').checked||!chat.targets.includes($('chat-target').value)||chat.pending)return;
  return changeChat($('schedule-migration'),'/api/sessions/migrate',
    {target_account_id:$('chat-target').value,source_account_id:chat.account_id,confirm:true},
    '已安排切换订阅，下一次 qpool 新提问生效。');
};
$('cancel-migration').onclick=e=>changeChat(e.currentTarget,'/api/sessions/migrate/cancel',
  {target_account_id:editingChats[$('chat-session').value].pending},'已撤销待生效的订阅切换。');

async function refresh(manual = false){
  if (loading) {
    if (manual && state && currentView === 'analytics') dashboard.load();
    return;
  }
  loading = true;
  const first = !state;
  try {
    state = await api('/api/state');
    if (state.native.audit_error) notice(state.native.audit_error, true);
    renderHome();
    renderAccounts();
    renderRoutes();
    renderAgent();
    renderSessions($('session-list'), state.native.sessions);
    renderDecisions();
    if ((first || manual) && currentView === 'analytics') dashboard.load();
  } catch (error) {
    notice('无法连接本地服务：' + error.message, true);
  } finally {
    loading = false;
  }
}
async function discover(){ $('source-message').textContent='正在发现本机 Codex 登录…';try{const data=await api('/api/accounts/discover',{});$('source-list').replaceChildren();$('source-message').textContent=data.sources.length?'找到 '+data.sources.length+' 个登录。接入时会校验额度并加载模型。':'未找到可用登录，可以点击“登录另一个账号”。';data.sources.forEach(s=>{const b=btn(s.connected?'已接入':s.reconnect?'重新关联此登录':'接入此账号',async button=>{try{await busy(button,()=>api('/api/accounts/connect',{source_id:s.id}));$('source-message').textContent='账号已接入，额度和模型已载入。';await refresh();await discover();notice('账号接入成功，现在可以创建路由。');}catch(e){$('source-message').textContent=e.message;}},'primary');b.disabled=s.connected;$('source-list').append(add(el('div',null,'source-item'),el('span','⌘','app-icon'),add(el('div'),el('h3',s.hint+' · '+s.plan),el('p',s.location),el('p','账号 '+s.identity,'hint')),b));});}catch(e){$('source-message').textContent=e.message;}}
async function openAccounts(){if(!$('account-dialog').open)$('account-dialog').showModal();await discover();}
let editingActive=false,activeRevision,selectedGroups;

function openRoute(route=null){
  if(!channels().length){notice('先接入一个账号，才能选择路由模型。');show('accounts');openAccounts();return;}
  editingRoute=route?.id||null;
  editingActive=!!route&&state.native.active?.id===route.id;
  activeRevision=state.native.active_revision;
  $('route-dialog-title').textContent=editingActive?'编辑当前方案':route?'编辑路由':'新建路由';
  $('route-name').value=route?.name||'日常开发';
  $('route-allow-api').checked=route?.allow_api===true;
  $('account-strategy').value=route?.account_strategy||'ordered';
  $('auto-failover').checked=route?.auto_failover===true;
  $('route-save-hint').textContent=editingActive?'当前轮继续用原方案，新规则从下一轮生效。若有请求正在传输，本次不会应用，请在请求结束后重试。':'保存并启用后，请打开新的 Codex 会话。';
  $('save-route').textContent=editingActive?'应用到当前方案':'保存路由';
  $('save-route').className=editingActive?'primary':'secondary';
  $('save-enable-route').hidden=editingActive;
  $('save-enable-route').disabled=editingActive;
  const mode=route?.mode==='decider'?'model':route?.mode||'model';
  document.querySelectorAll('[name="route-mode"]').forEach(i=>i.checked=i.value===mode);
  selectedGroups={regular:[...(route?.regular||[])],primary:[...(route?.primary||[])]};
  renderPickers();
  fillDecision(route);
  updateMode();
  $('route-dialog').showModal();
}

let coverageVersion=0,coverageTimer;
function showFailoverAccounts(){
  const panel=$('route-check'),version=++coverageVersion;
  clearTimeout(coverageTimer);
  panel.hidden=!$('auto-failover').checked;
  if(panel.hidden)return;
  const selected=new Set(selectedGroups.primary);
  const ids=new Set(channels().filter(c=>selected.has(c.id)).map(c=>c.account_id));
  const labels=state.accounts.filter(a=>a.agent==='codex'&&ids.has(a.id)).map(a=>accountLabel(a.id));
  const list=$('coverage-list'),count=$('coverage-count');
  count.replaceChildren();
  list.replaceChildren();
  $('failover-accounts').textContent=labels.length<2?'请在主力组选择至少两个订阅账号。':'可共享历史的订阅账号包括 '+labels.join('、');
  if(labels.length<2)return;

  const current=()=>version===coverageVersion&&$('route-dialog').open;
  list.textContent='正在检查模型…';
  coverageTimer=setTimeout(async()=>{
    if(!current())return;
    try{
      const {primary,regular}=modelGroups();
      const {models}=await api('/api/routes/failover',{primary,regular});
      if(!current())return;
      const gaps=models.filter(m=>m.accounts.length===1);
      list.replaceChildren();
      if(!models.length){
        list.textContent='没有可检查的订阅模型，请核对模型目录。';
        return;
      }
      count.append(badge((models.length-gaps.length)+' / '+models.length+' 有备用',gaps.length?'warn':'good'));
      for(const {model,accounts} of gaps){
        list.append(add(el('div',null,'preview-option'),badge('缺备用','warn'),
          add(el('div'),el('strong',model),el('p','仅 '+accountLabel(accounts[0])+' 已选','hint'))));
      }
      list.append(el('p',gaps.length
        ?'可在主力组的另一个订阅账号下勾选同款模型。缺少备用的模型仍可保存，额度耗尽时无法自动切换。'
        :'每个模型均有其他订阅可选。这里只检查配置，不检查实时额度。','hint'));
    }catch(error){
      if(current())list.textContent='未能检查备用模型。'+error.message;
    }
  },150);
}
$('auto-failover').onchange=showFailoverAccounts;

function renderPickers(){
  showFailoverAccounts();
  const all=channels().map(c=>c.id);
  for(const group of ['regular','primary']){
    const chosen=selectedGroups[group],other=group==='regular'?'primary':'regular';
    const picker=$(group+'-models');
    const dragType='application/x-qpool-model';
    let dragging=null;
    function move(from,to){
      if(from===to||to<0||to>=chosen.length)return;
      chosen.splice(to,0,chosen.splice(from,1)[0]);
      routeChanged();
      renderPickers();
      const moved=picker.children[to];
      (moved.querySelector(to<from?'.move-up:enabled':'.move-down:enabled')||moved.querySelector('input')).focus();
    }
    function makeDraggable(row,index){
      // Each picker owns its drag state. Never interpret external text or another group's index.
      row.draggable=true;
      row.ondragstart=e=>{
        if(e.target!==row||!e.dataTransfer)return;
        dragging=index;
        e.dataTransfer.effectAllowed='move';
        e.dataTransfer.setData(dragType,String(index));
      };
      row.ondragend=()=>{dragging=null;};
      row.ondragover=e=>{
        if(dragging===null||dragging===index||!e.dataTransfer?.types.includes(dragType))return;
        e.preventDefault();
        e.dataTransfer.dropEffect='move';
        row.dataset.drop=dragging<index?'after':'before';
      };
      row.ondragleave=()=>{delete row.dataset.drop;};
      row.ondrop=e=>{
        delete row.dataset.drop;
        if(dragging===null||e.dataTransfer?.getData(dragType)!==String(dragging))return;
        e.preventDefault();
        move(dragging,index);
        dragging=null;
      };
    }
    picker.replaceChildren();
    const ids=[...chosen,...all.filter(id=>!chosen.includes(id))];
    ids.forEach((id,index)=>{
      const checked=index<chosen.length;
      const c=state.settings.channels.find(c=>c.id===id);
      const name=c?.model||id,account=c?accountLabel(c.account_id):'';
      const input=el('input');
      input.type='checkbox';
      input.value=id;
      input.checked=checked;
      input.setAttribute('aria-label',group+' '+name+' '+(c?.account_id||''));
      const label=add(el('label',null,'model-choice'),input,
        add(el('span'),el('span',name),el('small',all.includes(id)?account:account+' 已不可用，请取消勾选')));
      const row=add(el('div',null,'model-row'),label);
      input.onchange=()=>{
        if(input.checked){
          selectedGroups[other]=selectedGroups[other].filter(item=>item!==id);
          chosen.push(id);
        }else chosen.splice(index,1);
        renderPickers();
        const replacement=[...picker.querySelectorAll('input')].find(i=>i.value===id);
        replacement?.focus();
      };
      if(checked){
        if(chosen.length>1)makeDraggable(row,index);
        const up=btn('↑',()=>move(index,index-1),'move-up'),down=btn('↓',()=>move(index,index+1),'move-down');
        up.disabled=index===0;
        down.disabled=index===chosen.length-1;
        up.setAttribute('aria-label','上移 '+name+' '+account);
        down.setAttribute('aria-label','下移 '+name+' '+account);
        add(row,el('span',index+1,'model-rank'),up,down);
      }
      picker.append(row);
    });
  }
}

function updateMode(){
  const mode=document.querySelector('[name="route-mode"]:checked').value,fixed=mode==='fixed';
  $('regular-column').hidden=fixed;
  showFailoverAccounts();
  $('decision-config').hidden=mode!=='model';
  $('local-preview').hidden=mode!=='local';
  $('preview-task').disabled=mode!=='local';
  $('preview-task').value='';
  $('preview-group').value=fixed?'primary':'regular';
  updateDecisionProvider();
  routeChanged();
}

function routeChanged(){
  decisionVersion++;
  $('preview-tested').hidden=true;
  updatePreviewGroup();
  $('route-error').textContent='';
  $('decision-test-result').replaceChildren();
  $('route-preview-result').replaceChildren();
}

function modelGroups(){
  const mode=document.querySelector('[name="route-mode"]:checked').value;
  return {mode,regular:mode==='fixed'?[]:selectedGroups.regular,primary:selectedGroups.primary};
}

function routeData(){
  const data={id:editingRoute,name:$('route-name').value,allow_api:$('route-allow-api').checked,
    account_strategy:$('account-strategy').value,auto_failover:$('auto-failover').checked,
    ...modelGroups()};
  if(data.mode==='model')data.decision=decisionData();
  return data;
}

function previewResult({group,options,error}){
  const result=$('route-preview-result');
  result.replaceChildren();
  if(group)result.append(el('strong',group==='regular'?'常规组':'主力组'));
  if(error)result.append(el('p',error,'error-text'));
  const labels={selected:'预计选用',available:'可用',blocked:'已排除',unknown:'未知'};
  for(const option of options){
    const {account_id,model,state:status}=option;
    result.append(add(el('div',null,'preview-option'),
      badge(labels[status]||status,status==='selected'?'good':status==='available'?'':'warn'),
      add(el('div'),el('strong',model+' · '+accountLabel(account_id)),el('p',quotaDetail(option),'hint'))));
  }
}
function updatePreviewGroup(){
  const automatic=!$('preview-task').disabled&&!!$('preview-task').value.trim();
  $('preview-group').hidden=automatic;
  $('preview-group').disabled=automatic||$('regular-column').hidden;
}

async function runPreview(testModel=false){
  const test=$('test-model'),preview=$('preview-route'),direct=$('preview-tested');
  if(test.disabled||preview.disabled||!$('route-dialog').open)return;
  if(testModel&&$('decision-config').hidden)return;
  if(!testModel&&!$('route-form').reportValidity())return;
  const version=decisionVersion,route=routeData();
  const result=$(testModel?'decision-test-result':'route-preview-result');
  test.disabled=preview.disabled=direct.disabled=true;
  if(testModel){
    direct.hidden=true;
    $('route-preview-result').replaceChildren();
  }
  result.textContent=testModel?'正在调用决策模型…':'正在试算…';
  try{
    if(testModel){
      const response=await api('/api/decision/model-test',{
        decision:route.decision,task:$('decision-task').value,allow_api:route.allow_api
      });
      if(version!==decisionVersion||!$('route-dialog').open)return;
      result.replaceChildren(decisionSummary(response));
      $('preview-group').value=response.group;
      direct.hidden=false;
    }else{
      const task=$('preview-task').value;
      const request=route.mode==='local'&&task.trim()?{route,task}:{route,group:$('preview-group').value};
      const response=await api('/api/routes/preview',request);
      if(version===decisionVersion&&$('route-dialog').open)previewResult(response);
    }
  }catch(error){
    if(version===decisionVersion)result.replaceChildren(el('p',error.message,'error-text'));
  }finally{
    test.disabled=preview.disabled=direct.disabled=false;
    if(!testModel&&version===decisionVersion&&$('route-dialog').open)result.scrollIntoView({block:'nearest'});
  }
}
$('preview-route').onclick=()=>runPreview();
$('preview-tested').onclick=()=>{if(!$('preview-tested').hidden)return runPreview();};
$('test-model').onclick=()=>runPreview(true);

function updateDecisionProvider(){const active=document.querySelector('[name="route-mode"]:checked').value==='model';const account=$('decision-provider').value==='account';$('decision-account-fields').hidden=!account;$('decision-service-fields').hidden=account;['decision-channel','decision-threshold'].forEach(id=>$(id).disabled=!active||!account);['decision-endpoint','decision-auth-env'].forEach(id=>$(id).disabled=!active||account);$('decision-timeout').disabled=!active;}
function fillDecision(route){const d=route?.decision||(route?.mode==='decider'?{provider:'hiroute',...state.settings.routing}:{});$('decision-provider').value=d.provider||'account';$('decision-channel').replaceChildren();channels().forEach(c=>{const o=el('option',channelLabel(c.id));o.value=c.id;$('decision-channel').append(o);});$('decision-channel').value=d.channel_id||channels().find(c=>c.model.includes('luna'))?.id||channels()[0]?.id||'';$('decision-threshold').value=d.simple_threshold??.8;$('decision-policy').value=d.task_policy||'balanced';$('decision-timeout').value=d.timeout_seconds??20;$('decision-endpoint').value=d.endpoint||'';$('decision-auth-env').value=d.auth_env||'';$('decision-test-result').replaceChildren();}
function decisionData(){const provider=$('decision-provider').value;return provider==='account'?{provider,channel_id:$('decision-channel').value,simple_threshold:Number($('decision-threshold').value),timeout_seconds:Number($('decision-timeout').value),...($('decision-policy').value==='balanced'?{}:{task_policy:$('decision-policy').value})}:{provider,endpoint:$('decision-endpoint').value.trim(),auth_env:$('decision-auth-env').value.trim(),timeout_seconds:Number($('decision-timeout').value)};}
function decisionSummary(d){const node=el('div',null,'decision-result');node.append(badge(d.fallback?'保守回退':'真实判断完成',d.fallback?'warn':'good'),el('p',(d.group==='regular'?'常规组':'主力组')+' · '+d.reason));if(d.simple_probability!==null&&d.simple_probability!==undefined)node.append(el('p','简单概率 '+(d.simple_probability*100).toFixed(1)+'% · 门槛 '+(d.simple_threshold*100).toFixed(0)+'%'));node.append(el('p',(d.actual_model||d.model||'HiRoute 服务')+' · '+d.duration_ms+' ms · '+(d.input_tokens===null?'用量未知':d.input_tokens+' 输入 / '+d.output_tokens+' 输出 Token'),'hint'));return node;}
function renderDecisions(){const target=$('decision-list');target.replaceChildren();const records=state.native.decisions||[];if(!records.length){target.append(empty('尚无模型判断','启用模型判断路由，或在路由编辑页测试决策模型。'));return;}const table=el('table'),head=el('tr');['时间 / 来源','决策模型','选组 / 简单概率','状态与耗时','判断用量'].forEach(t=>head.append(el('th',t)));table.append(add(el('thead'),head));const body=el('tbody');records.slice(0,30).forEach(d=>{const tr=el('tr');add(tr,add(el('td'),el('div',date(d.created)),el('small',d.scope==='test'?'页面测试':d.route)),add(el('td'),el('div',d.actual_model||d.model||'HiRoute 服务'),el('small',receiptAccount(d),'receipt-account')),add(el('td'),el('div',d.group==='regular'?'常规组':'主力组'),el('small',d.simple_probability===null?'概率未返回':(d.simple_probability*100).toFixed(1)+'% / 门槛 '+(d.simple_threshold*100).toFixed(0)+'%')),add(el('td'),badge(d.fallback?'保守回退':'模型判断',d.fallback?'warn':'good'),el('small',d.duration_ms+' ms'),el('small',d.reason)),add(el('td'),el('div',d.input_tokens===null?'未知':d.input_tokens+' 输入'),el('small',d.output_tokens===null?'':d.output_tokens+' 输出')));body.append(tr);});table.append(body);target.append(add(el('div',null,'table-wrap'),table));}
const policyLabel=el('label','任务分工规则');policyLabel.htmlFor='decision-policy';
const policySelect=el('select');policySelect.id='decision-policy';
[['balanced','按通用任务难度'],['development_primary','开发／方案／Review 走 Astra，测试与失败分析走 6.1 Sol']].forEach(([value,label])=>{const option=el('option',label);option.value=value;policySelect.append(option);});
$('decision-account-fields').append(policyLabel,policySelect);
$('decision-provider').addEventListener('change',updateDecisionProvider);
$('route-form').addEventListener('input',routeChanged);
document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>show(b.dataset.view)));document.querySelectorAll('[data-close]').forEach(b=>b.addEventListener('click',()=>$(b.dataset.close).close()));document.querySelectorAll('[name="route-mode"]').forEach(i=>i.addEventListener('change',updateMode));
document.querySelectorAll('[data-days]').forEach(b=>b.onclick=()=>dashboard.load(Number(b.dataset.days)));
$('refresh').onclick=()=>refresh(true);
$('add-account').onclick=openAccounts;$('discover').onclick=discover;$('new-route').onclick=()=>openRoute();
$('login').onclick=async()=>{try{const result=await busy($('login'),()=>api('/api/accounts/login',{}));$('source-message').textContent=result.message;}catch(e){$('source-message').textContent=e.message;}};
async function submitDialog(name,button,save){
  const dialog=$(name+'-dialog');
  if(dialog.inert)return;
  const preventClose=e=>e.preventDefault();
  dialog.addEventListener('cancel',preventClose);
  dialog.inert=true;
  $(name+'-error').textContent='';
  try{
    const message=await busy(button,save);
    dialog.close();
    notice(message);
    await refresh();
  }catch(error){
    $(name+'-error').textContent=error.message;
  }finally{
    dialog.inert=false;
    dialog.removeEventListener('cancel',preventClose);
  }
}
$('route-form').onsubmit=async e=>{
  e.preventDefault();
  const enable=!editingActive&&e.submitter?.id==='save-enable-route';
  const data=routeData();
  await submitDialog('route',e.submitter||$('save-route'),async()=>{
    if(editingActive){
      await api('/api/routes/apply',{...data,expected_revision:activeRevision});
      return '已应用到当前方案。当前轮保留原规则，下一轮按新规则执行。';
    }
    const route=await api('/api/routes/save',{...data,require_inactive:true});
    if(!enable)return '路由已保存，前往 Agent 接入启用。';
    editingRoute=route.id;
    try{await api('/api/agent/enable',{route_id:route.id});}
    catch(error){throw new Error('方案已保存，启用未确认。'+error.message);}
    show('agents');
    $('agent-route').value=route.id;
    return '路由已保存并启用，请打开新的 Codex 会话。';
  });
};
$('enable-agent').onclick=async()=>{try{await busy($('enable-agent'),()=>api('/api/agent/enable',{route_id:$('agent-route').value}));await refresh();notice('路由已启用。可用专用 CLI 试一个新聊天。');}catch(e){}};
$('disable-agent').onclick=async()=>{try{await api('/api/agent/disable',{});await refresh();notice('qpool 入口已停用。已发出的请求可能继续完成。');}catch(e){notice(e.message,true);}};
$('copy-entry').onclick=async()=>{try{await navigator.clipboard.writeText(state.native.entry_command);notice('启动命令已复制，在项目目录中粘贴即可使用。');}catch(e){notice('复制失败，可选中下方启动命令复制。',true);}};
$('launch-agent').onclick=async()=>{try{await busy($('launch-agent'),()=>api('/api/agent/launch',{cwd:$('agent-cwd').value}));notice('已请求打开新终端，请在 CLI 中提问，再回到这里查看接入结果。');}catch(e){}};
$('sync').onclick=async()=>{try{const r=await busy($('sync'),()=>api('/api/sync',{}));notice('已更新 '+r.synced+' 条额度。'+r.errors.join('；'),!!r.errors.length);await refresh();}catch(e){}};
$('sync-models').onclick=async()=>{try{const r=await busy($('sync-models'),()=>api('/api/models/sync',{}));notice('已同步 '+r.synced.length+' 个账号模型目录。'+r.errors.map(e=>e.error).join('；'),!!r.errors.length);await refresh();}catch(e){}};
$('add-api').onclick=()=>{$('account-dialog').close();$('api-destination').textContent='保存位置：'+state.native.api_key_directory+'（仅当前系统用户可读写）';$('api-error').textContent='';$('api-dialog').showModal();};
$('api-dialog').addEventListener('close',()=>{$('api-key').value='';$('api-consent').checked=false;});
$('api-form').onsubmit=async e=>{e.preventDefault();const data={api_key:$('api-key').value,label:$('api-label').value,consent:$('api-consent').checked};$('api-key').value='';try{await busy($('connect-api'),()=>api('/api/accounts/api-connect',data));$('api-dialog').close();await refresh();show('accounts');notice('OpenAI API 已接入，可在路由和决策模型中选择。');}catch(e){$('api-error').textContent=e.message;}finally{data.api_key='';}};
window.addEventListener('hashchange',()=>show(location.hash.slice(1)));show(location.hash.slice(1));refresh();setInterval(()=>{if(!document.hidden&&!document.querySelector('dialog[open]'))refresh();},5000);

$('connect-desktop').onclick=async()=>{
  const switch_mode=$('desktop-initial-mode').value;
  try{
    const d=await busy($('connect-desktop'),()=>api('/api/desktop/hot-connect-mode',{switch_mode}));
    await refresh();
    notice('桌面默认模式为'+(d.switch_mode==='native'?'原生直通':'qpool 路由')+'。等当前任务结束后重新加载 Codex，再提问验证。');
  }catch(e){}
};
$('install-control').onclick=async()=>{try{const result=await busy($('install-control'),()=>api('/api/desktop/control/install',{}));$('control-detail').textContent='退出桌面后运行：'+JSON.stringify(result.launcher)+'。以后通过此入口启动，聊天中切换无需重启。';notice('模型同步入口已生成；当前桌面未重启。');}catch(e){}};
for(const mode of ['native','qpool'])$('desktop-'+mode).onclick=async()=>{try{await busy($('desktop-'+mode),()=>api('/api/desktop/mode',{mode}));await refresh();notice('桌面默认模式已改为'+(mode==='native'?'原生直通':'qpool 路由')+'。跟随默认的聊天从下一次提问生效。');}catch(e){}};
$('restore-desktop').onclick=async()=>{try{const d=await busy($('restore-desktop'),()=>api('/api/desktop/restore',{}));await refresh();notice(d.compatibility_provider?'已恢复原生默认配置。旧聊天请用兼容命令打开：'+d.legacy_resume_command+'；使用当前原生登录账号。':'常驻入口已断开，请重启 Codex 以恢复直接连接。普通模式切换请使用原生/qpool按钮。');}catch(e){}};
