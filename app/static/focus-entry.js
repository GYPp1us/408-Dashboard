(() => {
  'use strict';
  const $ = s => document.querySelector(s);
  const esc = v => String(v ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const own = () => document.body.dataset.role !== 'guest' && /^[1-9]\d*$/.test(document.body.dataset.viewerId||'');
  const storage = () => `mutsumiFocusSlotsV071:${document.body.dataset.viewerId}`;
  const times = [30,60,120,180], timeLabel = n => ({30:'30m',60:'1h',120:'2h',180:'3h'})[n];
  const itemLabel = item => [item?.subject,item?.name].filter(Boolean).join('-') || item?.label || '';
  let hooks={},items=[],count=4,slots=null,tab='quick',launchMode='quick',launchTime=60,signature='';
  let rules=[],catalogDay='',loading=false,catalogStamp='',reloadAgain=false;
  const feedback=new Map();let feedbackContext='';
  const errorText={checkin_outside_time_window:'现在不在打卡时间段内。',checkin_location_required:'需要本次定位才能验证地点。',checkin_location_accuracy_required:'请重新定位以获取位置精度。',checkin_location_too_inaccurate:'定位精度不足，请重新定位或调整地点半径。',checkin_outside_location:'当前位置不在设定地点范围内。',checkin_location_and_nfc_mutually_exclusive:'地理位置与 NFC 实体卡互斥，请二选一。',checkin_nfc_required:'该打卡已启用 NFC 实体卡验证，请将手机贴近已绑定卡片。',checkin_nfc_not_enabled:'请先启用并保存 NFC 实体卡验证。',nfc_tag_not_found:'找不到该 NFC 卡片记录。',nfc_tag_uid_mismatch:'卡片硬件 UID 不匹配。',too_many_nfc_tags:'单条规则最多绑定 10 张 NFC 卡片。',invalid_nfc_label:'卡片备注最多 40 字。',invalid_nfc_uid:'卡片 UID 格式不正确。',invalid_checkin_time_window:'请设置有效的时间段，支持跨午夜。',invalid_checkin_location:'请输入有效的经纬度。',invalid_checkin_radius:'半径需要 50～10000 米。',invalid_checkin_name:'名称需要 1～40 个字。',authentication_required:'请先登录。'};
  async function api(url,options={}) { const r=await fetch(url,{...options,headers:{'Content-Type':'application/json',...options.headers}}),data=await r.json();if(!r.ok)throw new Error(errorText[data.error]||'操作失败，请检查输入后重试。');return data; }
  const message = text => {const node=$('#entry-status');if(node)node.textContent=text;};
  function save(){try{localStorage.setItem(storage(),JSON.stringify(slots));}catch(_){}}
  function prepareSlots(ids){
    if(!slots){try{slots=JSON.parse(localStorage.getItem(storage())||'null');}catch(_){}if(!slots||!Array.isArray(slots.quick)||!Array.isArray(slots.timed)){const all=[...new Set([...ids,...items.map(i=>Number(i.id))])];slots={quick:all.slice(0,count).map(id=>({id,minutes:0})),timed:all.slice(0,count).map((id,i)=>({id,minutes:times[i%4]}))};}}
    for(const group of ['quick','timed'])for(let i=0;i<count;i++){const slot=slots[group][i];if(!slot||!items.some(item=>Number(item.id)===slot.id))slots[group][i]=null;else if(group==='timed'&&!times.includes(slot.minutes))slot.minutes=60;}save();
  }
  function paper(value,attr){return `<div class="score-strip entry-duration-strip" role="listbox" tabindex="0" aria-label="选择定时时长">${times.map(n=>`<button type="button" class="score-strip-option${n===value?' is-selected':''}" role="option" aria-selected="${n===value}" ${attr}="${n}">${timeLabel(n)}</button>`).join('')}</div>`;}
  function bindPaper(host,attr,changed){
    const choose=button=>{if(!button)return;host.querySelectorAll(`[${attr}]`).forEach(b=>{b.classList.toggle('is-selected',b===button);b.setAttribute('aria-selected',String(b===button));});host.scrollTo({left:Math.max(0,button.offsetLeft+button.offsetWidth/2-host.clientWidth/2),behavior:'smooth'});changed(Number(button.getAttribute(attr)));};
    host.addEventListener('click',e=>choose(e.target.closest(`[${attr}]`)));
    host.addEventListener('keydown',e=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;e.preventDefault();const buttons=[...host.querySelectorAll(`[${attr}]`)],i=buttons.findIndex(b=>b.classList.contains('is-selected'));choose(buttons[e.key==='Home'?0:e.key==='End'?3:Math.max(0,Math.min(3,i+(e.key==='ArrowRight'?1:-1)))]);});
    let start=null;host.addEventListener('pointerdown',e=>{start={x:e.clientX,left:host.scrollLeft};});host.addEventListener('pointermove',e=>{if(start&&e.buttons)host.scrollLeft=start.left-(e.clientX-start.x)/(window.MutsumiViewport?.elementScale(host)||1);});
    host.addEventListener('pointerup',()=>{if(!start)return;start=null;const middle=host.getBoundingClientRect().left+host.getBoundingClientRect().width/2;choose([...host.querySelectorAll(`[${attr}]`)].sort((a,b)=>Math.abs(a.getBoundingClientRect().left+a.getBoundingClientRect().width/2-middle)-Math.abs(b.getBoundingClientRect().left+b.getBoundingClientRect().width/2-middle))[0]);});host.addEventListener('pointercancel',()=>{start=null;});
  }
  function ensure(){
    if(!own()||!$('#focus-modes'))return;
    if(!$('#focus-entry-tabs')){
      const nav=document.createElement('div');nav.id='focus-entry-tabs';nav.className='entry-tabs';nav.setAttribute('role','tablist');nav.setAttribute('aria-label','专注入口');nav.innerHTML=[['quick','快速专注'],['timed','定时专注'],['checkin','打卡']].map(([id,name])=>`<button id="entry-tab-${id}" type="button" role="tab" data-entry-tab="${id}" aria-controls="${id==='checkin'?'checkin-entry':'focus-modes'}">${name}</button>`).join('');$('#focus-modes').before(nav);
      nav.onclick=e=>{const b=e.target.closest('[data-entry-tab]');if(b){tab=b.dataset.entryTab;paint();}};nav.onkeydown=e=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;e.preventDefault();const names=['quick','timed','checkin'],i=names.indexOf(tab);tab=names[e.key==='Home'?0:e.key==='End'?2:(i+(e.key==='ArrowRight'?1:2))%3];paint();$(`#entry-tab-${tab}`).focus();};
      const check=document.createElement('section');check.id='checkin-entry';check.setAttribute('role','tabpanel');check.setAttribute('aria-labelledby','entry-tab-checkin');check.innerHTML='<div id="checkin-list"></div><button id="new-checkin" type="button" class="ui-button ui-button--secondary">新增打卡</button>';$('#focus-modes').after(check);$('#new-checkin').onclick=()=>editRule();const note=document.createElement('p');note.id='entry-status';note.className='entry-status';note.setAttribute('role','status');check.after(note);$('#focus-modes').setAttribute('role','tabpanel');
    }
    if(!$('#focus-duration-band')&&$('#focus-launch-form')){const band=document.createElement('section');band.id='focus-duration-band';band.className='score-paper-strip';band.innerHTML='<div class="score-paper-label"><span>时长</span><b id="focus-duration-value">1h</b></div>'+paper(launchTime,'data-entry-time');$('#focus-launch-form .score-paper-bands').append(band);bindPaper(band.querySelector('.score-strip'),'data-entry-time',n=>{launchTime=n;$('#focus-duration-value').textContent=timeLabel(n);hooks.preview?.();});const select=document.createElement('select');select.id='entry-target-slot';select.setAttribute('aria-label','换入栏位');$('#toggle-focus-pin')?.before(select);}
  }
  function paint(){
    if(!$('#focus-entry-tabs'))return;const settled=Boolean(hooks.data?.()?.daily_settlement);$('#focus-entry-tabs').querySelectorAll('button').forEach(b=>{const active=b.dataset.entryTab===tab;b.setAttribute('aria-selected',String(active));b.tabIndex=active?0:-1;});$('#checkin-entry').hidden=tab!=='checkin';$('#focus-modes').hidden=tab==='checkin'||settled;$('#focus-modes').setAttribute('aria-labelledby',`entry-tab-${tab==='timed'?'timed':'quick'}`);const actions=$('.focus-launch-actions');if(actions)actions.hidden=tab==='checkin'||settled;
    if(tab==='checkin'){loadRules();renderRules();return;}const current=slots[tab].slice(0,count),next=JSON.stringify([tab,current,items.map(i=>[i.id,i.label,i.subject,i.name])]);if(next===signature)return;signature=next;$('#focus-modes').querySelectorAll('.drag-launch').forEach(t=>hooks.dispose?.(t));
    $('#focus-modes').innerHTML=current.map((slot,i)=>{const item=slot&&items.find(item=>Number(item.id)===slot.id);if(!item)return `<div class="mode entry-slot" data-detail-kind="entry" data-detail-key="${tab}:${i}"><button type="button" class="entry-empty" data-empty-slot="${i}">换入专注 · 栏位 ${i+1}</button></div>`;const text=itemLabel(item)+(tab==='timed'?'-'+slot.minutes+'分钟':'');return `<div class="mode entry-slot" data-detail-kind="entry" data-detail-key="${tab}:${i}" title="长按管理栏位"><div class="drag-launch" data-focus-item-id="${item.id}" data-planned-minutes="${slot.minutes}" data-focus-item="${esc(text)}"><div class="drag-fill"></div><span class="drag-label">${esc(text)}</span><span class="drag-thumb" role="button" tabindex="0" aria-label="滑动启动 ${esc(text)}">→</span></div></div>`;}).join('');$('#focus-modes').querySelectorAll('[data-empty-slot]').forEach(b=>{b.onclick=()=>window.DashboardDetails.open({kind:'entry',key:`${tab}:${b.dataset.emptySlot}`});});hooks.bind?.();
  }
  function assign(group,index,id,minutes){if(!own()||!items.some(i=>Number(i.id)===id))throw new Error('该事项已不存在。');const previous=slots[group][index],duplicate=slots[group].findIndex((s,i)=>i!==index&&s?.id===id&&s.minutes===minutes);if(duplicate>=0)slots[group][duplicate]=previous;slots[group][index]={id,minutes};save();signature='';paint();}
  function details(){
    window.DashboardDetails?.register('entry',async data=>{const [group,raw]=data.key.split(':'),index=Number(raw),slot=slots[group]?.[index];if(!own()||!['quick','timed'].includes(group)||!Number.isInteger(index)||index<0||index>=count)throw new Error('栏位已改变，请重新打开。');let minutes=slot?.minutes||60;
      return {title:`${group==='timed'?'定时':'快速'}专注 · 栏位 ${index+1}`,html:`<form class="entry-form" id="entry-slot-form"><label>换入事项<select id="entry-slot-item">${items.map(item=>`<option value="${item.id}" ${Number(item.id)===slot?.id?'selected':''}>${esc(itemLabel(item))}</option>`).join('')}</select></label>${group==='timed'?'<div class="score-paper-label"><span>栏位时长</span></div>'+paper(minutes,'data-slot-time'):''}<div class="detail-actions"><button type="submit" class="ui-button ui-button--primary">换入此栏位</button><button type="button" class="ui-button ui-button--secondary" id="entry-remove-slot">换出</button></div><p class="entry-status">栏位数量保持不变；已有相同事项与时长时，两栏交换。</p></form>`,onReady(root){const strip=root.querySelector('.score-strip');if(strip)bindPaper(strip,'data-slot-time',n=>{minutes=n;});root.querySelector('form').onsubmit=e=>{e.preventDefault();assign(group,index,Number(root.querySelector('select').value),group==='timed'?minutes:0);window.DashboardDetails.close();};root.querySelector('#entry-remove-slot').onclick=()=>{slots[group][index]=null;save();signature='';paint();window.DashboardDetails.close();};}};});
    window.DashboardDetails?.register('checkin-day',async data=>{const row=hooks.data?.()?.checkin_heatmap?.find(r=>r.date===data.date);let records=[];if(own())records=(await api(`/api/checkins/history?date=${encodeURIComponent(data.date)}`)).records;return {title:`${data.date} · 打卡`,html:`<div class="detail-metrics"><div class="detail-metric"><span>已完成 / 应完成</span><strong>${row?.completed||0} / ${row?.total||0}</strong></div><div class="detail-metric"><span>完成度</span><strong>${row?.total?Math.round(row.completion*100)+'%':'未配置'}</strong></div></div>${records.map(r=>`<p>${esc(r.name)} · ${esc(r.time)}</p>`).join('')}`};});
  }
  function locationOnce(){if(!navigator.geolocation)return Promise.reject(new Error('当前环境无法定位。'));return new Promise((resolve,reject)=>navigator.geolocation.getCurrentPosition(p=>resolve({latitude:p.coords.latitude,longitude:p.coords.longitude,accuracy:p.coords.accuracy}),e=>reject(new Error(e.code===1?'需要允许本次定位才能验证地点。':'暂时无法定位，请稍后重试。')),{enableHighAccuracy:true,timeout:15000,maximumAge:0}));}
  async function loadRules(force=false){if(!own())return;if(loading){if(force)reloadAgain=true;return;}if(!force&&catalogDay===String(hooks.data?.()?.now||'').slice(0,10))return;loading=true;try{const result=await api('/api/checkins');rules=result.checkin_items;catalogDay=result.date;renderRules();}catch(e){message(e.message);}finally{loading=false;if(reloadAgain){reloadAgain=false;loadRules(true);}}}
  function ruleStatus(rule){const status=feedback.get(rule.id);return rule.completed_at?{state:'success',text:status?.state==='success'?status.text:'今天已完成'}:status||{state:'idle',text:''};}
  function conditionText(rule){
    const base=rule.time_start?`${rule.time_start}–${rule.time_end}`:'任意时间';
    if(rule.nfc_enabled){
      const count=(rule.nfc_tags||[]).length;
      return `${base} · ${count?`NFC 卡片 (${count} 张)`:'NFC 卡片（待写卡）'}`;
    }
    return `${base}${rule.latitude!==null?' · '+(rule.place_label||'指定地点')+' '+rule.radius_meters+'m':''}`;
  }
  function paintRule(track,rule){
    const status=ruleStatus(rule),busy=status.state==='pending',done=status.state==='success',nfcOnly=Boolean(rule.nfc_enabled)&&!done;
    const text=status.text||conditionText(rule),thumb=track.querySelector('.drag-thumb');
    track.classList.toggle('is-nfc-locked',nfcOnly);
    track.dataset.feedback=status.state;track.setAttribute('aria-busy',String(busy));track.setAttribute('aria-disabled',String(busy||done||nfcOnly));
    track.title=`${rule.name} · ${text}`;track.setAttribute('aria-label',track.title);
    track.querySelector('.drag-label').innerHTML=`<b>${esc(rule.name)}${done?' · 已打卡':status.state==='failure'?' · 未完成':nfcOnly?' · 贴卡打卡':''}</b><small>${esc(text)}</small>`;
    thumb.innerHTML=done?window.StatusIcons.completion():busy?'…':status.state==='failure'?'!':nfcOnly?'NFC':'→';thumb.tabIndex=done||nfcOnly?-1:0;
    thumb.setAttribute('aria-label',done?`${rule.name}已完成`:nfcOnly?`${rule.name}需刷 NFC 卡片打卡`:`滑动打卡 ${rule.name}`);
  }
  async function submitRule(id){
    const rule=rules.find(r=>r.id===id);if(!rule||rule.completed_at||rule.nfc_enabled||feedback.get(id)?.state==='pending')return;
    const context=feedbackContext;feedback.set(id,{state:'pending',text:rule.latitude!==null?'正在定位…':'正在验证…'});
    const paint=()=>{const track=$(`#checkin-list [data-checkin="${id}"]`);if(track&&feedbackContext===context)paintRule(track,rule);};paint();
    try{
      const position=rule.latitude!==null?await locationOnce():{};
      if(feedbackContext!==context)return;
      const result=await api('/api/checkins/frame',{method:'POST',body:JSON.stringify({source:'app',state:'checkin',checkin_item_id:id,...position})});
      if(feedbackContext!==context)return;
      rule.completed_at=result.accepted_at;feedback.set(id,{state:'success',text:result.changed?'打卡成功':'今天已完成'});paint();
      // A refresh failure must not turn an accepted check-in into a failure.
      loadRules(true);Promise.resolve(hooks.refresh?.()).catch(()=>{});
    }catch(error){if(feedbackContext===context){feedback.set(id,{state:'failure',text:error.message});paint();}}
  }
  function bindRules(host){
    host.querySelectorAll('[data-checkin]').forEach(track=>{
      const rule=rules.find(r=>r.id===Number(track.dataset.checkin));paintRule(track,rule);
      const id=rule.id;
      track.onclick=()=>{
        const latest=rules.find(r=>r.id===id);
        if(!latest||latest.completed_at||!latest.nfc_enabled)return;
        if(!(latest.nfc_tags||[]).length)editRule(latest,'请先写入一张 NFC 实体卡。');
        else message(`「${latest.name}」需贴近已绑定的 NFC 卡片打卡，贴卡后将通过原子岛确认。`);
      };
      hooks.slider?.(track,()=>{const latest=rules.find(r=>r.id===id);return Boolean(latest)&&!latest.completed_at&&!latest.nfc_enabled&&feedback.get(id)?.state!=='pending';},()=>submitRule(id),max=>rules.find(r=>r.id===id)?.completed_at?max:0);
    });
  }
  function renderRules(){
    const host=$('#checkin-list');if(!host)return;
    const locked=Boolean(hooks.data?.()?.main_phase?.is_locked);
    const addBtn=$('#checkin-add');if(addBtn)addBtn.hidden=locked;
    const context=`${document.body.dataset.viewerId}:${String(hooks.data?.()?.now||'').slice(0,10)}:${locked}`;
    if(context!==feedbackContext){feedback.clear();feedbackContext=context;}
    const sig=JSON.stringify([locked,rules.map(({completed_at,...rule})=>rule)]);if(host.dataset.signature===sig){bindRules(host);return;}host.dataset.signature=sig;
    host.querySelectorAll('.checkin-launch').forEach(track=>hooks.dispose?.(track));
    host.innerHTML=locked
      ?'<p class="entry-status">主线已收官，原打卡规则已归档；开启下一主线时可一键复用（含 NFC 贴纸绑定）。</p>'
      :(rules.length?rules.map(rule=>`<div class="checkin-row"><div class="drag-launch checkin-launch" data-checkin="${rule.id}" role="group" aria-live="polite"><div class="drag-fill"></div><span class="drag-label"></span><span class="drag-thumb" role="button" tabindex="0">→</span></div><button type="button" class="ui-button ui-button--quiet" data-edit-checkin="${rule.id}">编辑</button></div>`).join(''):'<p class="entry-status">每天每项一次；可按需启用时间段、地理位置或 NFC 实体卡验证。</p>');
    bindRules(host);
    host.querySelectorAll('[data-edit-checkin]').forEach(button=>button.onclick=()=>editRule(rules.find(r=>r.id===Number(button.dataset.editCheckin))));
  }
  let pendingNfcWrite=null;
  function abortPendingNfcWrite(silent=false){
    const pending=pendingNfcWrite;
    if(!pending)return;
    pendingNfcWrite=null;
    try{window.MutsumiAndroid?.cancelNfcWrite?.();}catch(_){}
    fetch(`/api/checkins/nfc-tags/${pending.tagId}`,{method:'DELETE',headers:{'Content-Type':'application/json'}}).catch(()=>{});
    if(!silent)pending.onSettled?.('已取消写入 NFC 卡片。');
  }
  window.MutsumiNfc={
    async onWriteResult(raw){
      const pending=pendingNfcWrite;
      pendingNfcWrite=null;
      let data=raw;
      if(typeof raw==='string'){try{data=JSON.parse(raw);}catch(_){data={ok:false,error:'写入结果解析失败'};}}
      if(!pending)return;
      if(data?.ok){
        try{
          if(data.uid)await api(`/api/checkins/nfc-tags/${pending.tagId}`,{method:'PATCH',body:JSON.stringify({tag_uid:data.uid})});
          await loadRules(true);
          const refreshed=rules.find(r=>r.id===pending.ruleId);
          pending.onSuccess?.(refreshed,data.uid||'');
        }catch(error){
          fetch(`/api/checkins/nfc-tags/${pending.tagId}`,{method:'DELETE',headers:{'Content-Type':'application/json'}}).catch(()=>{});
          pending.onSettled?.(error.message||'卡片绑定失败，请重试。');
        }
      }else{
        fetch(`/api/checkins/nfc-tags/${pending.tagId}`,{method:'DELETE',headers:{'Content-Type':'application/json'}}).catch(()=>{});
        pending.onSettled?.(data?.cancelled?'已取消写入 NFC 卡片。':(data?.error||'写入失败，请将贴纸贴稳手机背面后重试。'));
      }
    },
  };
  function nfcUidShort(uid){return uid?`UID ${uid.length>8?'····'+uid.slice(-8):uid}`:'未锁定 UID';}
  function editRule(rule={},initialNote=''){
    let dialog=$('#checkin-edit-dialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='checkin-edit-dialog';dialog.className='entry-dialog native-glass-card';document.body.append(dialog);dialog.addEventListener('close',()=>abortPendingNfcWrite(true));}
    abortPendingNfcWrite(true);
    const mode=rule.nfc_enabled?'nfc':rule.latitude!=null?'location':'none';
    const tags=Array.isArray(rule.nfc_tags)?rule.nfc_tags:[];
    const nativeNfc=window.MutsumiAndroid?.getNfcStatus?.()||'web';
    const tagRows=tags.map((tag,idx)=>`<div class="checkin-nfc-tag"><div><strong>${esc(tag.label||`NFC 卡片 #${idx+1}`)}</strong><small>${esc(nfcUidShort(tag.tag_uid))}</small></div><button type="button" class="ui-button ui-button--quiet ui-button--sm" data-revoke-nfc-tag="${tag.id}">吊销</button></div>`).join('');
    let writerHtml='';
    if(!rule.id||!rule.nfc_enabled){
      writerHtml='<p class="checkin-nfc-hint">保存规则并启用 NFC 实体卡后，即可在此写入空白 NFC 贴纸（支持 NTAG213/215/216）。</p>';
    }else if(nativeNfc==='ready'){
      writerHtml=`<div class="checkin-nfc-writer" id="checkin-nfc-writer-idle"><input id="checkin-nfc-label" type="text" maxlength="40" placeholder="卡片备注（如：图书馆桌角 / 床头）"><button type="button" class="ui-button ui-button--primary ui-button--sm" id="checkin-write-nfc">写入 NFC 卡片</button></div><div class="checkin-nfc-waiting" id="checkin-nfc-waiting" hidden><span>请将 NFC 贴纸贴近手机背面…</span><button type="button" class="ui-button ui-button--quiet ui-button--sm" id="checkin-cancel-nfc">取消</button></div>`;
    }else if(nativeNfc==='disabled'){
      writerHtml='<p class="checkin-nfc-hint">手机 NFC 尚未开启，开启后即可写入实体卡片。</p><button type="button" class="ui-button ui-button--secondary ui-button--sm" id="checkin-open-nfc-settings">打开系统 NFC 设置</button>';
    }else if(nativeNfc==='unsupported'){
      writerHtml='<p class="checkin-nfc-hint">当前设备不支持 NFC 硬件，但可在此管理或吊销已绑定卡片。</p>';
    }else{
      writerHtml='<p class="checkin-nfc-hint">请在 Android 客户端（Mutsumi Focus）中写入 NFC 实体卡；网页端可随时管理或吊销已绑卡片。</p>';
    }
    dialog.innerHTML=`<form class="entry-form"><div class="entry-dialog-head"><h2>${rule.id?'编辑':'新增'}打卡</h2><button type="button" class="ui-button ui-button--quiet" id="close-checkin-edit">关闭</button></div><label>名称<input name="name" required maxlength="40" value="${esc(rule.name||'')}"></label><label class="entry-condition"><input id="checkin-use-time" type="checkbox" ${rule.time_start?'checked':''}> 限定时间段</label><div id="checkin-time-fields" class="entry-field-pair"><label>开始<input name="time_start" type="time" value="${rule.time_start||'08:00'}"></label><label>结束<input name="time_end" type="time" value="${rule.time_end||'10:00'}"></label></div><div class="entry-verify-group"><span>验证方式（地理位置与 NFC 互斥）</span><div class="entry-verify-tabs" role="radiogroup" aria-label="打卡验证方式"><label class="entry-verify-option"><input type="radio" name="verify_mode" value="none" ${mode==='none'?'checked':''}>不限方式</label><label class="entry-verify-option"><input type="radio" name="verify_mode" value="location" ${mode==='location'?'checked':''}>地理位置</label><label class="entry-verify-option"><input type="radio" name="verify_mode" value="nfc" ${mode==='nfc'?'checked':''}>NFC 实体卡</label></div></div><div id="checkin-location-fields"><label>地点名称<input name="place_label" maxlength="60" value="${esc(rule.place_label||'')}"></label><div class="entry-field-pair"><label>纬度<input name="latitude" type="number" step="any" min="-90" max="90" value="${rule.latitude??''}"></label><label>经度<input name="longitude" type="number" step="any" min="-180" max="180" value="${rule.longitude??''}"></label></div><label>半径（米）<input name="radius_meters" type="number" min="50" max="10000" value="${rule.radius_meters||200}"></label><button type="button" class="ui-button ui-button--secondary" id="checkin-current-location">使用当前位置</button></div><div id="checkin-nfc-fields" class="checkin-nfc-box"><p class="checkin-nfc-hint">启用后禁止手动点击打卡，贴近已绑定的 NFC 贴纸即可纯原子岛确认打卡，不进入应用。</p>${tags.length?`<div class="checkin-nfc-list">${tagRows}</div>`:''}${writerHtml}</div><p id="checkin-edit-status" class="entry-status" role="status">${esc(initialNote)}</p><div class="detail-actions"><button type="submit" class="ui-button ui-button--primary">保存打卡</button>${rule.id?'<button type="button" class="ui-button ui-button--secondary" id="archive-checkin">移出打卡</button>':''}</div></form>`;
    const currentMode=()=>dialog.querySelector('input[name=verify_mode]:checked')?.value||'none';
    const update=()=>{
      const m=currentMode();
      dialog.querySelector('#checkin-time-fields').hidden=!dialog.querySelector('#checkin-use-time').checked;
      dialog.querySelector('#checkin-location-fields').hidden=m!=='location';
      dialog.querySelector('#checkin-nfc-fields').hidden=m!=='nfc';
      for(const name of ['latitude','longitude'])dialog.querySelector(`[name=${name}]`).required=m==='location';
    };
    dialog.querySelector('#checkin-use-time').onchange=update;
    dialog.querySelectorAll('input[name=verify_mode]').forEach(r=>r.onchange=update);
    update();
    dialog.querySelector('#close-checkin-edit').onclick=()=>dialog.close();
    dialog.querySelector('#checkin-current-location').onclick=async()=>{try{const p=await locationOnce();dialog.querySelector('[name=latitude]').value=p.latitude;dialog.querySelector('[name=longitude]').value=p.longitude;dialog.querySelector('#checkin-edit-status').textContent=`定位精度约 ${Math.round(p.accuracy)} 米。`;}catch(e){dialog.querySelector('#checkin-edit-status').textContent=e.message;}};
    dialog.querySelector('#checkin-open-nfc-settings')?.addEventListener('click',()=>window.MutsumiAndroid?.openNfcSettings?.());
    dialog.querySelectorAll('[data-revoke-nfc-tag]').forEach(btn=>btn.addEventListener('click',async()=>{
      btn.disabled=true;
      try{
        await api(`/api/checkins/nfc-tags/${btn.dataset.revokeNfcTag}`,{method:'DELETE'});
        await loadRules(true);
        const refreshed=rules.find(r=>r.id===rule.id);
        if(refreshed)editRule(refreshed,'已吊销该 NFC 卡片。');
      }catch(e){dialog.querySelector('#checkin-edit-status').textContent=e.message;btn.disabled=false;}
    }));
    dialog.querySelector('#checkin-write-nfc')?.addEventListener('click',async()=>{
      if(pendingNfcWrite)return;
      const status=dialog.querySelector('#checkin-edit-status');
      const idle=dialog.querySelector('#checkin-nfc-writer-idle');
      const waiting=dialog.querySelector('#checkin-nfc-waiting');
      const label=dialog.querySelector('#checkin-nfc-label')?.value.trim()||'';
      status.textContent='正在准备写卡令牌…';
      try{
        const issued=await api(`/api/checkins/${rule.id}/nfc-tags`,{method:'POST',body:JSON.stringify({label})});
        pendingNfcWrite={
          tagId:issued.id,
          ruleId:rule.id,
          onSuccess(refreshed,uid){
            if(refreshed)editRule(refreshed,`写入成功！已绑定实体卡（${nfcUidShort(uid)}），贴卡即可原子岛打卡。`);
          },
          onSettled(text){
            if(idle)idle.hidden=false;
            if(waiting)waiting.hidden=true;
            if(status)status.textContent=text;
          },
        };
        if(idle)idle.hidden=true;
        if(waiting)waiting.hidden=false;
        status.textContent='请将空白 NFC 贴纸贴近手机背面，保持 1 秒不要移动…';
        window.MutsumiAndroid?.startNfcWrite?.(issued.id,issued.uri,rule.name||'',label);
      }catch(e){status.textContent=e.message;}
    });
    dialog.querySelector('#checkin-cancel-nfc')?.addEventListener('click',()=>abortPendingNfcWrite(false));
    dialog.querySelector('form').onsubmit=async e=>{
      e.preventDefault();
      const values=new FormData(e.currentTarget),time=dialog.querySelector('#checkin-use-time').checked,m=currentMode(),place=m==='location',nfc=m==='nfc';
      const body={name:values.get('name'),time_start:time?values.get('time_start'):null,time_end:time?values.get('time_end'):null,place_label:place?values.get('place_label'):'',latitude:place&&values.get('latitude')!==''?Number(values.get('latitude')):null,longitude:place&&values.get('longitude')!==''?Number(values.get('longitude')):null,radius_meters:Number(values.get('radius_meters')),nfc_enabled:nfc};
      const submit=e.currentTarget.querySelector('[type=submit]');submit.disabled=true;
      try{
        const saved=await api(rule.id?`/api/checkins/${rule.id}`:'/api/checkins',{method:rule.id?'PUT':'POST',body:JSON.stringify(body)});
        const savedId=rule.id||saved.id;
        await loadRules(true);
        await hooks.refresh?.();
        const refreshed=rules.find(r=>r.id===savedId);
        if(nfc&&refreshed&&!(refreshed.nfc_tags||[]).length){
          editRule(refreshed,'规则已保存，现在可以写入 NFC 卡片啦。');
        }else{
          dialog.close();
        }
      }catch(error){dialog.querySelector('#checkin-edit-status').textContent=error.message;submit.disabled=false;}
    };
    dialog.querySelector('#archive-checkin')?.addEventListener('click',async()=>{try{await api(`/api/checkins/${rule.id}`,{method:'DELETE'});dialog.close();await loadRules(true);await hooks.refresh?.();}catch(e){dialog.querySelector('#checkin-edit-status').textContent=e.message;}});
    if(!dialog.open)dialog.showModal();
  }
  window.FocusEntry={render(modes,options){items=modes;hooks=options;count=options.count;prepareSlots(options.quickIds||[]);ensure();details();paint();},
    prepareLaunch(){ensure();if(!slots)return;launchMode=tab==='timed'?'timed':'quick';$('#focus-duration-band')?.toggleAttribute('hidden',launchMode!=='timed');$('#focus-launch-title').textContent=launchMode==='timed'?'启动其他定时专注':'启动其他专注';const select=$('#entry-target-slot');if(select)select.innerHTML=slots[launchMode].slice(0,count).map((s,i)=>`<option value="${i}">栏位 ${i+1}${s?' · '+esc(itemLabel(items.find(item=>Number(item.id)===s.id)))+(launchMode==='timed'?' · '+s.minutes+'分钟':''):' · 空'}</option>`).join('');},
    launchMinutes:()=>launchMode==='timed'?launchTime:0,
    updateLaunch(item){const pin=$('#toggle-focus-pin');if(pin){pin.textContent='换入栏位';pin.removeAttribute('aria-pressed');pin.disabled=!item;}if($('#focus-entry-preview')&&item)$('#focus-entry-preview').textContent=itemLabel(item)+(launchMode==='timed'?'-'+launchTime+'分钟':'');},
    assignLaunch(item){assign(launchMode,Number($('#entry-target-slot').value),Number(item.id),launchMode==='timed'?launchTime:0);message('栏位已换入。');}};
  document.addEventListener('dashboard:updated',e=>{if(!own())return;paint();const stamp=JSON.stringify([e.detail?.checkin_heatmap?.at(-1),String(e.detail?.now||'').slice(0,10)]);if(stamp!==catalogStamp){catalogStamp=stamp;catalogDay='';if(tab==='checkin')loadRules(true);}});
  document.addEventListener('DOMContentLoaded',()=>{for(const action of ['link','prompt','rotate'])$('#checkin-reporter-'+action)?.addEventListener('click',async()=>{try{const d=await api('/api/checkin-reporter/connection'+(action==='rotate'?'/rotate':''),{method:'POST',body:'{}'}),text=action==='prompt'?`每日打卡：GET ${d.catalog_url} 读取 checkin_items；POST ${d.report_url}，JSON {"source":"your_app","state":"checkin","checkin_item_id":目录ID}。限定地点时附 latitude、longitude、accuracy（米）。停止触发可发 state=idle。使用服务器接收时间和账户时区；两条件都启用时都要满足。重复帧每日每项只完成一次。key 长期有效，仅手动更换撤销，与专注上报 key 独立。`:d.report_url;if(action!=='rotate')await navigator.clipboard.writeText(text);$('#checkin-reporter-note').textContent=action==='rotate'?'打卡 key 已更换；旧链接立即失效。':action==='prompt'?'接入提示已复制。':'上报链接已复制。';}catch(e){$('#checkin-reporter-note').textContent=e.message;}});});
})();
