"use strict";
const $ = id => document.getElementById(id);
let state = null, toastTimer, initialLoaded = false;
let auditVisible=false, auditPage=1, auditPages=1, auditTotal=0, auditRequest=0, auditController;
let auditItems=[], auditSearchTimer, auditLastLoaded=0, auditSignature="", detailRequest=0, openEventId=null;
let activeView="dashboard", channelSettings=null, channelDirty=false, channelBusy=false, channelLoadRequest=0;
let channelItems=[], channelEditing=false, channelDeleteId=null, channelLastLoaded=0, channelLoading=false;
const channelRemovedMentionIds=new Set();
const channelNames={aliyun_cms:"阿里云 CMS 电话告警",dingtalk:"钉钉机器人",feishu:"飞书机器人",webhook:"通用 Webhook"};
const observed = new Set();
const escape = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function markdownInline(value) {
  const literal=text=>escape(text.replace(/\\([\\`*_\[\]{}()#+.!<>-])/g,"$1"));
  const text=String(value??""),bold=/(?<!\\)\*\*([^\n]+?)(?<!\\)\*\*/g;
  let rendered="",offset=0,match;
  while((match=bold.exec(text))!==null){rendered+=literal(text.slice(offset,match.index))+"<strong>"+literal(match[1])+"</strong>";offset=match.index+match[0].length;}
  return rendered+literal(text.slice(offset));
}
function renderCustomerMarkdown(value) {
  // Only generated headings, bullet lists and bold text are supported. Every
  // source fragment is escaped; HTML, links, images and scripts remain text.
  const lines=String(value??"").replace(/\r\n?/g,"\n").split("\n");
  let html="",list=false;
  for(const line of lines){
    const heading=/^(#{1,3})\s+(.+)$/.exec(line),bullet=/^\s*[-*]\s+(.+)$/.exec(line);
    if(bullet){if(!list){html+="<ul>";list=true;}html+="<li>"+markdownInline(bullet[1])+"</li>";continue;}
    if(list){html+="</ul>";list=false;}
    if(heading){const level=heading[1].length+1;html+=`<h${level}>${markdownInline(heading[2])}</h${level}>`;}
    else if(line.trim()){html+="<p>"+markdownInline(line)+"</p>";}
  }
  return html+(list?"</ul>":"");
}
const date = value => value ? new Date(value).toLocaleString("zh-CN", {timeZone:"Asia/Shanghai",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}) : "—";
const fullDate = value => value ? new Date(value).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}) : "—";
const eventCategory = () => "非计划性断电";
const eventStatus = event => ({new:"新事件",acknowledged:"已处理",resolved:"已恢复"})[event?.status]||event?.status||"";
function eventReason(event) {
  return event?.reason||"该记录未保存识别依据。";
}
function toast(message) {$("toast").textContent=message;$("toast").hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$("toast").hidden=true,6500);}
async function post(path, body={}) {
  if (!state) throw new Error("控制台未连接，请刷新页面");
  const response=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":state.csrf_token},body:JSON.stringify(body)});
  const result=await response.json();if(!response.ok) throw new Error(result.error || "操作失败");return result;
}
function setBusy(button, busy) {button.disabled=busy;}
async function action(button, path, body, message) {setBusy(button,true);try {await post(path,body);if(message)toast(message);await refresh();}catch(error){toast(error.message);}finally{setBusy(button,false);}}
function showAudit(show) {
  showView(show?"audit":"dashboard");
}
function showView(view) {
  activeView=view;auditVisible=view==="audit";
  $("dashboard-view").hidden=view!=="dashboard";$("mail-audit-section").hidden=view!=="audit";$("notifications-section").hidden=view!=="notifications";
  for(const [id,name] of [["nav-dashboard","dashboard"],["nav-mail-audit","audit"],["nav-notifications","notifications"]])$(id).classList.toggle("active",view===name);
  window.scrollTo({top:0,behavior:"smooth"});
  if(auditVisible){renderAuditCoverage();loadAuditMails();}
  else if(auditController){auditController.abort();auditRequest++;$("audit-loading").hidden=true;}
}
function selectedChannel() {return document.querySelector('input[name="channel"]:checked')?.value||"dingtalk";}
function channelSavedValue(field) {return channelSettings?.channel===selectedChannel()&&Boolean(channelSettings?.[field]);}
function mentionTargets(id) {return [...new Set($(id).value.split(/[\n,，]/).map(value=>value.trim()).filter(Boolean))];}
function savedMentionTargets(field) {
  if(channelSettings?.channel!==selectedChannel())return [];
  return Array.isArray(channelSettings?.[field])?channelSettings[field].filter(target=>target&&typeof target.id==="string"&&typeof target.hint==="string"):[];
}
function renderMentionTargets(container,targets,label) {
  $(container).innerHTML=targets.map(target=>{
    const removed=channelRemovedMentionIds.has(target.id);
    return `<span class="mention-target${removed?" pending-removal":""}"><span>${escape(target.hint)}</span>${removed?'<small>保存后移除</small>':""}<button type="button" data-mention-target="${escape(target.id)}" aria-label="${removed?"撤销移除":"移除"}${escape(label)} ${escape(target.hint)}" ${channelBusy?"disabled":""}>${removed?"撤销":"移除"}</button></span>`;
  }).join("");
  $(container).hidden=!targets.length;
  $(container).querySelectorAll("[data-mention-target]").forEach(button=>button.onclick=()=>{
    if(channelBusy)return;
    const id=button.dataset.mentionTarget;
    if(channelRemovedMentionIds.has(id))channelRemovedMentionIds.delete(id);else channelRemovedMentionIds.add(id);
    markChannelDirty();
  });
}
function updateChannelControls() {
  const selected=selectedChannel(),webhook=selected==="webhook",dingtalk=selected==="dingtalk",cms=selected==="aliyun_cms";
  $("channel-cms-fields").hidden=!cms;$("channel-url-fields").hidden=cms;
  $("channel-bot-fields").hidden=webhook||cms;$("channel-webhook-fields").hidden=!webhook;
  $("channel-url-label").textContent=webhook?"客户 Webhook URL":"机器人 Webhook URL";
  document.querySelectorAll(".channel-option").forEach(option=>option.classList.toggle("selected",option.querySelector("input").checked));
  const entries=[
    ["url","channel-url","channel-clear-url","channel-url-hint","has_url","通知地址"],
    ["signing","channel-signing-secret","channel-clear-signing","channel-signing-hint","has_signing_secret","签名密钥"],
    ["bearer","channel-bearer-token","channel-clear-bearer","channel-bearer-hint","has_bearer_token","Token"],
    ["cms-ak","channel-cms-ak","channel-clear-cms-ak","channel-cms-ak-hint","has_access_key_id","AccessKey ID"],
    ["cms-sk","channel-cms-sk","channel-clear-cms-sk","channel-cms-sk-hint","has_access_key_secret","AccessKey Secret"],
    ["hmac","channel-hmac-secret","channel-clear-hmac","channel-hmac-hint","has_hmac_secret","签名密钥"]
  ];
  for(const [kind,input,clear,hint,key,label] of entries){
    const saved=channelSavedValue(key),clearing=$(clear).checked;
    $(clear).closest("label").hidden=!saved;$(clear).disabled=channelBusy||!saved;$(input).disabled=channelBusy||clearing;
    $(input).placeholder=saved?`已保存${label}，留空保留`:kind==="url"?"输入 https:// 开头的通知地址":kind==="signing"?"未开启加签时可留空":"客户接口需要时填写";
    $(hint).textContent=clearing?`保存后清除${label}`:saved?(kind==="url"?`已保存地址：${channelSettings.url_hint||"已隐藏"}`:`${label}已保存`):`尚未保存${label}`;
  }
  const hasUrl=channelSavedValue("has_url"),clearUrl=$("channel-clear-url").checked;
  $("channel-url").required=!cms&&$("channel-enabled").checked&&!hasUrl&&!clearUrl;
  $("channel-enabled").setCustomValidity(!cms&&$("channel-enabled").checked&&clearUrl?"清除通知地址时，请先关闭自动推送。":"");
  $("channel-bot-help").textContent=selected==="feishu"?"填写飞书自定义机器人安全设置中的签名密钥；未启用签名校验时可留空。":"填写钉钉自定义机器人安全设置中的加签密钥；未开启加签时可留空。";
  const mentionMode=$("channel-mention-mode").value,members=dingtalk&&mentionMode==="members";
  $("channel-mention-fields").hidden=!dingtalk;$("channel-mention-members").hidden=!members;$("channel-mention-mode").disabled=channelBusy||!dingtalk;
  let hasMentionTarget=false;
  for(const [input,container,hint,targetsField,countField,label] of [
    ["channel-mention-mobiles","channel-mention-mobile-targets","channel-mention-mobiles-hint","mention_mobile_targets","mention_mobile_count","手机号"],
    ["channel-mention-user-ids","channel-mention-user-id-targets","channel-mention-user-ids-hint","mention_user_id_targets","mention_user_id_count","用户 ID"],
  ]){
    const targets=savedMentionTargets(targetsField),removed=targets.filter(target=>channelRemovedMentionIds.has(target.id)).length;
    const count=channelSettings?.channel===selected?(Number(channelSettings?.[countField])||0):0;
    const remaining=count-removed,added=mentionTargets(input).length;
    $(input).disabled=channelBusy||!members;
    $(input).placeholder=`仅填写要新增的${label}，每行一个；留空保留现有成员`;
    $(hint).textContent=`已保存 ${count} 位${removed?` · 保存后移除 ${removed} 位`:""}${added?` · 输入 ${added} 项新增成员（重复自动去重）`:""}`;
    renderMentionTargets(container,targets,label);
    hasMentionTarget=hasMentionTarget||added>0||remaining>0;
  }
  const missingMembers=members&&!hasMentionTarget;
  $("channel-mention-mode").setCustomValidity(missingMembers?"请至少保留或新增一个手机号/用户 ID；如需全部移除，请改为“不 @ 成员”。":"");
  $("channel-mention-validation").hidden=!missingMembers;
  $("channel-mention-draft-note").hidden=mentionMode==="members"||!dingtalk;
  $("channel-mention-draft-note").textContent=channelRemovedMentionIds.size||mentionTargets("channel-mention-mobiles").length||mentionTargets("channel-mention-user-ids").length?"成员编辑草稿已保留，将与本次配置一起保存。当前提醒方式不会 @ 指定成员。":"已配置成员仍保留；切回“@ 指定成员”可继续编辑。";
  $("channel-save").disabled=channelBusy||!channelEditing;$("channel-cancel").disabled=channelBusy;$("channel-add").disabled=channelBusy;
  $("channel-reset").disabled=channelBusy||!channelEditing||!channelDirty;
  $("channel-test").disabled=channelBusy||channelDirty||!channelSettings?.id||!channelSettings?.has_url;
  $("channel-edit-status").textContent=channelBusy?"处理中":channelDirty?"未保存":"已保存";
  $("channel-edit-status").className="badge "+(channelDirty?"":"connected");
}
function setChannelBusy(busy) {
  channelBusy=busy;$("channel-form").querySelectorAll("input,textarea,select").forEach(input=>input.disabled=busy);
  updateChannelControls();renderChannelList();
}
function clearChannelInputs() {
  for(const id of ["channel-cms-ak","channel-cms-sk","channel-url","channel-signing-secret","channel-bearer-token","channel-hmac-secret","channel-mention-mobiles","channel-mention-user-ids"])$(id).value="";
  $("channel-url").setCustomValidity("");
  for(const id of ["channel-clear-cms-ak","channel-clear-cms-sk","channel-clear-url","channel-clear-signing","channel-clear-bearer","channel-clear-hmac"])$(id).checked=false;
  channelRemovedMentionIds.clear();
  $("channel-mention-mode").value="none";$("channel-mention-mode").setCustomValidity("");
}
function applyChannelEditorSettings(settings=null) {
  channelSettings=settings?{...settings}:{channel:"dingtalk",enabled:false,timeout_seconds:10,has_url:false};
  channelEditing=true;clearChannelInputs();
  $("channel-cms-event").value=channelSettings.cms_event_name||"PowerWatch_P0_Outage";$("channel-cms-group").value=channelSettings.cms_group_id||"0";
  const channel=channelNames[channelSettings.channel]?channelSettings.channel:"dingtalk";
  $("channel-"+channel).checked=true;$("channel-enabled").checked=Boolean(channelSettings.enabled);$("channel-timeout").value=channelSettings.timeout_seconds??10;
  $("channel-mention-mode").value=channel==="dingtalk"&&["none","all","members"].includes(channelSettings.mention_mode)?channelSettings.mention_mode:"none";
  $("channel-name").value=channelSettings.name||"";$("channel-note").value=channelSettings.note||"";
  $("channel-editor-title").textContent=settings?"编辑通知渠道":"新增通知渠道";
  $("channel-editor").hidden=false;channelDirty=!settings;$("channel-form-message").textContent="";$("channel-form-message").className="";
  $("channel-test-description").textContent=settings?`正在编辑：${settings.name}；测试仅使用已保存配置。`:"新增渠道需先保存，才可发送测试通知。";
  $("channel-test-result").hidden=true;updateChannelControls();renderChannelList();
}
function editChannel(settings=null) {
  applyChannelEditorSettings(settings);
  $("channel-editor").scrollIntoView({behavior:"smooth",block:"start"});$("channel-name").focus({preventScroll:true});
}
function resetChannelEditor() {
  if(channelBusy||!channelEditing)return;
  const id=channelSettings?.id;
  const latest=id?channelItems.find(item=>item.id===id):null;
  if(id&&!latest){closeChannelEditor();toast("该通知渠道已被删除，编辑已关闭");return;}
  applyChannelEditorSettings(latest);toast("未保存的更改已撤销，已恢复当前保存配置");
}
function closeChannelEditor() {
  clearChannelInputs();channelSettings=null;channelEditing=false;channelDirty=false;$("channel-editor").hidden=true;
  $("channel-test-description").textContent="在已保存渠道中点击“测试”，检查接收情况。";updateChannelControls();renderChannelList();
}
function channelRowStatus(item) {
  return item.status==="error"?"推送异常":item.enabled?"已启用":item.has_url?"已暂停":"未配置地址";
}
function channelMentionLabel(item) {
  if(item.channel!=="dingtalk")return "";
  if(item.mention_mode==="all")return "@ 所有人";
  if(item.mention_mode==="members")return `@ 指定成员（手机号 ${Number(item.mention_mobile_count)||0} 位 / 用户 ID ${Number(item.mention_user_id_count)||0} 位）`;
  return "不 @ 成员";
}
function renderChannelList() {
  $("channel-list-total").textContent=channelItems.length;
  if(!channelItems.length){$("channel-list").innerHTML='<div class="empty channel-empty"><span class="empty-icon">↗</span><h3>尚未添加通知渠道</h3><p>可同时配置多个钉钉群、飞书群或客户 Webhook。</p></div>';return;}
  $("channel-list").innerHTML=channelItems.map(item=>{
    const type=channelNames[item.channel]||"通知渠道",symbol=({dingtalk:"钉",feishu:"飞",webhook:"↗"})[item.channel]||"↗",queue=item.queue||{},mention=channelMentionLabel(item);
    const queueText=item.queue?`待推送 ${queue.pending||0} · 重试 ${queue.retrying||0} · 已提交 ${queue.delivered||0}`:"";
    const pendingDelete=channelDeleteId===item.id;
    return `<article class="channel-list-row${channelSettings?.id===item.id?" editing":""}"><div class="channel-list-info"><span class="channel-symbol ${escape(item.channel)}">${symbol}</span><div><div class="channel-list-title"><h3>${escape(item.name||type)}</h3><span class="badge ${item.status==="error"?"error":item.enabled?"connected":""}">${channelRowStatus(item)}</span></div><p>${escape(type)} · ${escape(item.url_hint||"尚未配置地址")}${mention?" · "+escape(mention):""}</p>${item.note?`<p class="channel-note">${escape(item.note)}</p>`:""}${queueText?`<small>${escape(queueText)}</small>`:""}${item.error?`<p class="channel-row-error">${escape(item.error)}</p>`:""}</div></div><div class="channel-row-actions"><button class="button secondary small" data-channel-edit="${escape(item.id)}" ${channelBusy?"disabled":""}>编辑</button><button class="button secondary small" data-channel-toggle="${escape(item.id)}" ${channelBusy||(!item.enabled&&!item.has_url)?"disabled":""}>${item.enabled?"暂停":"启用"}</button><button class="button secondary small" data-channel-test="${escape(item.id)}" ${channelBusy||!item.has_url?"disabled":""}>测试</button><button class="text-button danger-text" data-channel-delete="${escape(item.id)}" ${channelBusy?"disabled":""}>删除</button></div>${pendingDelete?`<div class="channel-delete-prompt"><span>删除“${escape(item.name||type)}”并停止该渠道推送？</span><div><button class="button danger-text small" data-channel-confirm-delete="${escape(item.id)}" ${channelBusy?"disabled":""}>确认删除</button><button class="button secondary small" data-channel-cancel-delete="${escape(item.id)}" ${channelBusy?"disabled":""}>取消</button></div></div>`:""}</article>`;
  }).join("");
  $("channel-list").querySelectorAll("[data-channel-edit]").forEach(button=>button.onclick=()=>editChannel(channelItems.find(item=>item.id===button.dataset.channelEdit)));
  $("channel-list").querySelectorAll("[data-channel-toggle]").forEach(button=>button.onclick=()=>toggleChannel(button.dataset.channelToggle));
  $("channel-list").querySelectorAll("[data-channel-test]").forEach(button=>button.onclick=()=>testChannel(button.dataset.channelTest));
  $("channel-list").querySelectorAll("[data-channel-delete]").forEach(button=>button.onclick=()=>{channelDeleteId=button.dataset.channelDelete;renderChannelList();});
  $("channel-list").querySelectorAll("[data-channel-confirm-delete]").forEach(button=>button.onclick=()=>deleteChannel(button.dataset.channelConfirmDelete));
  $("channel-list").querySelectorAll("[data-channel-cancel-delete]").forEach(button=>button.onclick=()=>{channelDeleteId=null;renderChannelList();});
}
function applyChannelResponse(result) {
  channelItems=Array.isArray(result.channels)?result.channels:result.settings?[result.settings]:[];
  channelLastLoaded=Date.now();renderChannelList();renderChannelStatus(result.state||result.status||{});
}
function renderChannelStatus(status={}) {
  const queue=status.queue||{},configured=channelItems.length>0,enabled=Boolean(status.enabled),failed=status.status==="error";
  const configuredCount=status.configured_count??status.total_channels??channelItems.length,enabledCount=status.enabled_count??status.enabled_channels??channelItems.filter(item=>item.enabled).length;
  $("channel-status-badge").textContent=failed?"推送异常":enabled?"已启用":configured?"已暂停":"未配置";
  $("channel-status-badge").className="badge "+(failed?"error":enabled?"connected":"");
  $("channel-current-name").textContent=configuredCount?`${configuredCount} 个通知渠道 · ${enabledCount} 个启用`:"尚未配置";
  $("channel-current-description").textContent=failed?"部分渠道推送异常，其他渠道仍独立处理。":enabled?"P0 告警向已启用渠道独立推送、独立重试。":configured?"自动推送已关闭；已保存配置仍保留。":"添加客户接收渠道并保存，即可测试连接。";
  $("channel-queue-pending").textContent=queue.pending||0;$("channel-queue-retrying").textContent=queue.retrying||0;$("channel-queue-delivered").textContent=queue.delivered||0;
  $("channel-status-error").hidden=!status.error;$("channel-status-error").textContent=status.error||"";
  if(Array.isArray(status.channels)){
    const statuses=new Map(status.channels.map(item=>[item.id,item]));
    channelItems=channelItems.map(item=>({...item,...(statuses.get(item.id)||{})}));renderChannelList();
  }
}
async function loadNotificationChannels() {
  if(channelBusy||channelLoading)return;
  channelLoading=true;const request=++channelLoadRequest;$("channel-load-error").hidden=true;
  try{
    const response=await fetch("/api/notifications/settings"),result=await response.json();
    if(!response.ok)throw new Error(result.error||"通知渠道配置加载失败");
    if(request!==channelLoadRequest)return;
    applyChannelResponse(result);
    if(channelEditing&&channelSettings?.id&&!channelDirty){
      const latest=channelItems.find(item=>item.id===channelSettings.id);
      if(latest)applyChannelEditorSettings(latest);
      else{closeChannelEditor();toast("该通知渠道已被删除，编辑已关闭");}
    }
    updateChannelControls();
  }catch(error){if(request===channelLoadRequest){channelLastLoaded=Date.now();$("channel-load-error").textContent=`配置加载失败：${error.message}。点击客户通知渠道可重新加载。`;$("channel-load-error").hidden=false;}}
  finally{channelLoading=false;}
}
async function showNotifications() {showView("notifications");renderChannelStatus(state?.notification_channel||{});await loadNotificationChannels();}
function markChannelDirty() {
  channelDirty=true;$("channel-form-message").textContent="更改将在保存后生效";$("channel-form-message").className="";$("channel-test-result").hidden=true;updateChannelControls();
}
async function toggleChannel(id) {
  const item=channelItems.find(channel=>channel.id===id);if(!item||channelBusy)return;
  ++channelLoadRequest;setChannelBusy(true);
  try{const result=await post("/api/notifications/settings",{id,enabled:!item.enabled});applyChannelResponse(result);toast(item.enabled?"该渠道已暂停":"该渠道已启用");await refresh();}
  catch(error){toast(error.message);}finally{setChannelBusy(false);}
}
async function deleteChannel(id) {
  if(channelBusy)return;++channelLoadRequest;setChannelBusy(true);
  try{const result=await post("/api/notifications/delete",{id});applyChannelResponse(result);channelDeleteId=null;if(channelSettings?.id===id)closeChannelEditor();toast("通知渠道已删除");await refresh();}
  catch(error){toast(error.message);}finally{setChannelBusy(false);}
}
async function testChannel(id) {
  const item=channelItems.find(channel=>channel.id===id);if(!item?.has_url||channelBusy)return;
  setChannelBusy(true);$("channel-test-result").hidden=false;$("channel-test-result").textContent=`正在向“${item.name}”发送固定测试通知…`;$("channel-test-result").className="channel-test-result";
  $("channel-test-description").textContent=`本次测试：${item.name}（已保存配置）`;
  try{
    const result=await post("/api/notifications/test",{id}),receipt=result.receipt||{};
    $("channel-test-result").textContent=item.channel==="aliyun_cms"?"CMS 已接收测试事件；是否拨打电话取决于报警规则与静默周期，请在阿里云报警历史和接收手机核对。":receipt.provider_accepted?`“${item.name}”的机器人接口已接受测试消息，请在客户群核对。`:`“${item.name}”测试请求已提交（HTTP ${receipt.http_status||"成功"}），请在客户接收端核对。`;
    $("channel-test-result").className="channel-test-result success";
  }catch(error){$("channel-test-result").textContent=`“${item.name}”测试发送失败：${error.message}`;$("channel-test-result").className="channel-test-result error";}
  finally{setChannelBusy(false);}
}
function renderAuditCoverage() {
  if(!state)return;
  const c=state.coverage||{}, counts=state.mail_counts||{};
  $("audit-mail-total").textContent=counts.total||0;
  $("audit-coverage-status").textContent=!state.connected?"等待邮箱连接":c.full_sync_complete?"全部历史邮件已同步":"历史邮件待补齐";
  $("audit-coverage-status").className="badge "+(c.full_sync_complete?"connected":"");
  const parts=[`本地 ${counts.total||0} 封`];
  if(c.cloud_messages_total!==undefined&&c.cloud_messages_total!==null)parts.push(`Google 邮箱 ${c.cloud_messages_total} 封`);
  if(c.cloud_threads_total!==undefined&&c.cloud_threads_total!==null)parts.push(`${c.cloud_threads_total} 个会话`);
  if(counts.monitor_eligible!==undefined)parts.push(`收件同步 ${counts.monitor_eligible} 封`);
  if(state.settings?.sender_filter_enabled&&counts.recognition_eligible!==undefined)parts.push(`白名单识别 ${counts.recognition_eligible} 封 · 范围过滤 ${counts.scope_filtered} 封`);
  if(state.settings?.sender_filter_enabled)parts.push(`已启用发件人白名单（${state.settings.allowed_senders?.length||0} 个地址）`);
  if(!c.full_sync_complete&&c.expected)parts.push(`本轮补齐 ${c.processed||0} / ${c.expected} 封`);
  const period=c.full_reconcile_hours??state.settings?.full_reconcile_hours??0;
  parts.push(period===0?"已关闭定期全量":`每 ${period} 小时全量核对`);
  if(c.next_full_check_at)parts.push(`下次核对 ${fullDate(c.next_full_check_at)}`);
  if(c.inventory_checked_at)parts.push(`最近核对 ${fullDate(c.inventory_checked_at)}`);
  $("audit-coverage-description").textContent=state.connected?parts.join(" · "):"完成 Gmail 只读授权后，将同步所有文件夹和历史邮件。";
}
const auditLabelNames={INBOX:"收件箱",SENT:"已发送",DRAFT:"草稿",SPAM:"垃圾邮件",TRASH:"已删除",UNREAD:"未读",STARRED:"已加星标",IMPORTANT:"重要",CATEGORY_PERSONAL:"主要",CATEGORY_SOCIAL:"社交",CATEGORY_PROMOTIONS:"推广",CATEGORY_UPDATES:"动态",CATEGORY_FORUMS:"论坛"};
function auditLabels(mail) {
  const labels=Array.isArray(mail.labels)?mail.labels:[];
  const shown=labels.filter(label=>!["UNREAD","IMPORTANT"].includes(label));
  if(!labels.some(label=>["INBOX","SENT","DRAFT","SPAM","TRASH"].includes(label)))shown.unshift("已归档");
  return shown.map(label=>`<span class="audit-folder-tag">${escape(auditLabelNames[label]||label)}</span>`).join("");
}
function auditDecisionClass(mail) {
  if(!mail.monitor_eligible)return "not-monitored";
  if(auditExcluded(mail))return "non-notice";
  if(mail.event?.priority==="P0")return "notice";
  if(mail.scope_skip_reason)return "not-monitored";
  return ({pending:"pending",failed:"failed"})[mail.model_status]||"non-notice";
}
function auditExcluded(mail) {
  return mail.event?.status==="excluded"||mail.decision==="excluded"||mail.manual_review?.status==="excluded";
}
function auditRecognitionConflict(mail) {
  const rule=mail.rule_result,model=mail.model_result;
  if(!model||typeof model.is_notice!=="boolean")return "";
  const rulePriority=rule?.priority==="P0"?"P0":null;
  if(rulePriority&&(!model.is_notice||model.priority!==rulePriority)){
    const modelDecision=model.is_notice?(model.priority||"电力通知"):"非相关";
    const current=mail.event?.priority==="P0"&&!auditExcluded(mail)?"当前告警记录为 P0。":"";
    return `规则判为 ${rulePriority}，模型判为${modelDecision}。${current}`;
  }
  if(mail.event?.priority==="P0"&&!model.is_notice&&!auditExcluded(mail))return "当前保留 P0 告警记录；模型返回非相关。";
  return "";
}
function auditModelEvidence(mail) {
  const result=mail.model_result,attempts=Number(mail.model_attempts)||0;
  const skipped=attempts>0?`已按规则停止后续模型调用（此前失败 ${attempts} 次）`:"已按规则跳过，未调用模型";
  const pending=attempts>0?`等待模型重试（此前失败 ${attempts} 次）`:"等待模型识别，尚未完成";
  const status=({pending,done:"模型调用已完成",failed:`模型调用失败（已失败 ${attempts} 次）`,skipped})[mail.model_status]||"尚未调用模型";
  if(result&&typeof result.is_notice==="boolean"){
    const decision=result.is_notice?(result.category||"电力通知"):(result.category||"非相关");
    const reason=mail.model_reason||result.reason||"该模型结果未保存识别依据。";
    return {status,text:`模型结论：${decision}（is_notice=${result.is_notice}；priority=${result.priority??"null"}）\n依据：${reason}`};
  }
  if(mail.model_status==="skipped")return {status,text:mail.model_skip_reason||skipped+"。"};
  if(mail.model_error)return {status,text:`模型尚未返回有效识别结果。最近错误：${mail.model_error}`};
  return {status,text:mail.model_status==="done"?"模型调用已完成，但此旧记录未保存返回内容。":mail.model_status==="pending"?"已进入模型队列，尚未取得识别结论。":"尚未取得模型识别结果。"};
}
function recognitionEvidenceHTML(mail) {
  const model=auditModelEvidence(mail),conflict=auditRecognitionConflict(mail);
  const rule=mail.scope_skip_reason||mail.rule_reason||mail.rule_result?.reason||"规则未命中电力风险。";
  return `<p class="detail-meta">模型状态：${escape(model.status)}${mail.model_result?.extraction_review?`<br>完整性复核：${escape(({completed:"已完成",failed:"失败，已保留首次有效结果",skipped:"时间预算不足，已保留首次有效结果",disagreed:"判断存在差异，已保留首次告警"})[mail.model_result.extraction_review.status]||"未完成")}`:""}</p><h3>规则识别依据</h3><div class="detail-reason">${escape(rule)}</div><h3>模型识别依据</h3><div class="detail-reason">${escape(model.text)}</div>${conflict?`<h3>识别结果差异</h3><div class="detail-reason">${escape(conflict)}</div>`:""}`;
}
function auditDecision(mail) {
  if(auditExcluded(mail))return "非电力通知";
  if(auditRecognitionConflict(mail))return "规则 / 模型结果不一致";
  if(mail.event?.priority==="P0")return "非计划性断电";
  if(mail.scope_skip_reason&&!mail.event)return "发件人已过滤";
  return mail.decision_label||(!mail.monitor_eligible?"不参与收件监控":mail.model_status==="failed"?"识别失败":mail.model_status==="pending"?"待识别":"非相关邮件");
}
function auditPagination() {
  $("audit-result-count").textContent=`${auditTotal} 封邮件`;
  $("audit-page-label").textContent=`第 ${auditPage} / ${auditPages} 页`;
  $("audit-previous").disabled=auditPage<=1;$("audit-next").disabled=auditPage>=auditPages;
}
function renderAuditMails() {
  auditPagination();
  if(!auditItems.length){$("audit-mail-list").innerHTML=`<div class="empty"><span class="empty-icon">✉</span><h3>${state?.connected?"没有符合条件的邮件":"连接 Gmail，查看邮件核对记录"}</h3><p>可清除搜索或选择全部文件夹；首次补齐期间，邮件会陆续显示。</p></div>`;return;}
  $("audit-mail-list").innerHTML=auditItems.map(mail=>`<button type="button" class="audit-row${(mail.labels||[]).includes("UNREAD")?" unread":""}" data-audit-mail="${escape(mail.id)}" aria-label="核对邮件 ${escape(mail.subject||"无主题")}"><span class="audit-envelope" aria-hidden="true">✉</span><span class="audit-row-main"><span class="event-subject">${escape(mail.subject||"无主题")}</span><span class="audit-sender">${escape(mail.sender||"未知发件人")}</span><span class="audit-tags">${auditLabels(mail)}${mail.scope_skip_reason?'<span class="audit-folder-tag">范围已过滤</span>':""}${mail.model_status==="skipped"?'<span class="audit-folder-tag">规则跳过模型</span>':""}</span></span><span class="audit-decision ${auditDecisionClass(mail)}">${escape(auditDecision(mail))}${mail.event?.priority==="P0"&&!auditExcluded(mail)?" · P0":""}</span><span class="event-time">${fullDate(mail.received_at)}<br>北京时间</span></button>`).join("");
  $("audit-mail-list").querySelectorAll("[data-audit-mail]").forEach(row=>row.onclick=()=>auditMailDetail(row.dataset.auditMail));
}
async function loadAuditMails() {
  if(!auditVisible)return;
  const request=++auditRequest;
  if(auditController)auditController.abort();
  auditController=new AbortController();
  const params=new URLSearchParams({page:String(auditPage),page_size:"50",search:$("audit-search").value.trim(),folder:$("audit-folder").value,classification:$("audit-classification").value});
  $("audit-loading").hidden=false;$("audit-previous").disabled=true;$("audit-next").disabled=true;
  try{
    const response=await fetch(`/api/mails?${params}`,{signal:auditController.signal});
    const result=await response.json();if(!response.ok)throw new Error(result.error||"邮件列表加载失败");
    if(request!==auditRequest)return;
    auditItems=result.items||[];auditTotal=Number(result.total)||0;auditPage=Number(result.page)||1;
    auditPages=Math.max(1,Number(result.pages)||Math.ceil(auditTotal/50));auditLastLoaded=Date.now();renderAuditMails();
  }catch(error){
    if(request!==auditRequest||error.name==="AbortError")return;
    $("audit-mail-list").innerHTML=`<div class="empty"><h3>邮件列表加载失败</h3><p>${escape(error.message)}</p><button class="button secondary small" id="audit-retry">重新加载邮件</button></div>`;
    $("audit-retry").onclick=loadAuditMails;auditPagination();
  }finally{if(request===auditRequest)$("audit-loading").hidden=true;}
}
async function auditMailDetail(id) {
  openEventId=null;
  const request=++detailRequest;
  $("detail-dialog").querySelector("h2").textContent="邮件核对详情";
  $("detail-content").innerHTML='<div class="empty"><h3>正在加载邮件详情…</h3></div>';
  if(!$("detail-dialog").open)$("detail-dialog").showModal();
  try{
    const response=await fetch(`/api/mails/${encodeURIComponent(id)}`),mail=await response.json();
    if(!response.ok)throw new Error(mail.error||"邮件详情加载失败");
    if(request!==detailRequest||!$("detail-dialog").open)return;
    const event=mail.event,excluded=auditExcluded(mail);
    const reviewReason=mail.human_review_reason||mail.manual_review?.reason||(excluded?event?.reason:"");
    const canShowEvent=event?.id&&event.priority==="P0"&&!excluded;
    const monitorStatus=mail.scope_skip_reason?"仅同步，发件人不在识别白名单":mail.monitor_eligible?"参与收件监控":"仅同步，不作为收件告警";
    const url=`https://mail.google.com/mail/u/?authuser=${encodeURIComponent(state?.mailbox||"")}#all/${encodeURIComponent(mail.thread_id||mail.id)}`;
    $("detail-content").innerHTML=`<span class="audit-decision ${auditDecisionClass(mail)}">${escape(auditDecision(mail))}</span><h3 class="detail-subject">${escape(mail.subject||"无主题")}</h3><p class="detail-meta">发件人：${escape(mail.sender)}<br>收到时间：${fullDate(mail.received_at)}（北京时间）<br>监控状态：${escape(monitorStatus)}</p><div class="audit-tags audit-detail-tags">${auditLabels(mail)}</div>${recognitionEvidenceHTML(mail)}${excluded||reviewReason?`<h3>人工核对结论</h3><div class="detail-reason">非机房电力通知。${reviewReason?`\n${escape(reviewReason)}`:""}</div>`:canShowEvent?`<h3>告警状态</h3><div class="detail-reason">${escape(eventStatus(event))}${event.reason?`\n${escape(eventReason(event))}`:""}</div>`:""}<h3>邮件正文</h3><pre class="mail-body">${escape(mail.body||"（无文本正文）")}</pre><div class="detail-actions"><a class="button secondary" href="${url}" target="_blank" rel="noreferrer">查看 Gmail 原邮件 ↗</a>${canShowEvent?'<button class="button primary" id="audit-open-event">查看告警详情</button>':""}</div><p class="fine-print">查看本地缓存不会再次调用模型，也不会修改 Gmail 已读状态。附件 PDF / 图片内容暂不识别。</p>`;
    if(canShowEvent)$("audit-open-event").onclick=()=>detail(event.id,{...event,subject:mail.subject,sender:mail.sender,received_at:mail.received_at,thread_id:mail.thread_id,body:mail.body,recognitionMail:mail});
  }catch(error){if(request===detailRequest&&$("detail-dialog").open)$("detail-content").innerHTML=`<div class="empty"><h3>邮件详情加载失败</h3><p>${escape(error.message)}</p></div>`;}
}
function showSettings() {
  if(!state)return;
  const c=state.settings;$("poll-seconds").value=c.poll_seconds;$("lookback-days").value=c.lookback_days;
  $("full-reconcile-hours").value=c.full_reconcile_hours??0;
  $("trusted-senders").value=c.trusted_senders.join("\n");$("model-enabled").checked=c.model.enabled;
  $("sender-filter-enabled").checked=c.sender_filter_enabled===true;
  $("allowed-senders").value=Array.isArray(c.allowed_senders)?c.allowed_senders.join("\n"):"";
  updateSenderFilterValidation();
  $("model-base-url").value=c.model.base_url;$("model-name").value=c.model.model;$("model-api-key").value="";
  $("model-api-key").placeholder=c.has_api_key?"已保存密钥，留空保留":"输入模型服务 API Key";
  $("credential-note").textContent=state.has_credentials?"OAuth 凭据已导入":"尚未导入 OAuth 凭据";
  $("disconnect-button").hidden=!state.connected;$("settings-dialog").showModal();
}
function updateSenderFilterValidation() {
  const input=$("allowed-senders");
  input.required=$("sender-filter-enabled").checked;
  input.setCustomValidity("");
}
async function connect() {
  if(!state?.has_credentials){showSettings();toast("先导入 Google OAuth 客户端 JSON，再点击连接 Gmail");return;}
  try {const result=await post("/api/oauth/start");if(!result.opened)window.open(result.url,"_blank","noopener");toast("请在系统浏览器完成 Google 只读授权");}catch(error){toast(error.message);}
}
function renderEvents() {
  const query=$("search").value.trim().toLowerCase();
  const collection=state.events.filter(e=>e.priority==="P0"&&e.status!=="excluded");
  const events=collection.filter(e=>!query||(e.subject+e.sender+eventCategory(e)).toLowerCase().includes(query));
  $("event-total").textContent=collection.length;$("result-count").textContent=`${events.length} 条通知`;
  if(!events.length){$("event-list").innerHTML=`<div class="empty"><span class="empty-icon">◈</span><h3>${state.connected?"暂未发现非计划性断电预警":"连接 Gmail，开启邮件监控"}</h3><p>${state.connected?"持续检查新邮件，由规则和模型识别非计划性断电。普通邮件保留在邮件核对中。":"通过一次 Google 只读授权，获取邮件并识别电力风险。可先查看演示，了解完整通知流程。"}</p></div>`;return;}
  $("event-list").innerHTML=events.map(e=>`<div class="event-row" tabindex="0" role="button" data-id="${escape(e.id)}" aria-label="查看 ${escape(e.subject)}"><div><span class="priority ${escape(e.priority)}">${escape(e.priority)}</span></div><div><div class="event-subject">${escape(e.subject)}</div><div class="event-tags"><span>${escape(eventCategory(e))}</span>${e.demo?'<span class="tag demo">演示</span>':""}${e.matched_keywords["模型"]?'<span class="tag">模型识别</span>':""}<span>${escape(e.sender)}</span></div></div><div class="event-time">${date(e.received_at)}<br>北京时间</div><div class="event-status ${e.status}">${eventStatus(e)}</div></div>`).join("");
  document.querySelectorAll(".event-row").forEach(row=>{row.onclick=()=>detail(row.dataset.id);row.onkeydown=event=>{if(event.key==="Enter"||event.key===" "){event.preventDefault();detail(row.dataset.id);}};});
}
function detail(id, suppliedEvent=null) {
  const request=++detailRequest;
  const e=suppliedEvent||state.events.find(x=>x.id===id);if(!e||e.priority!=="P0"||e.status==="excluded")return;
  openEventId=id;
  $("detail-dialog").querySelector("h2").textContent="通知详情";
  const messageLink=e.demo?"":`<a class="button secondary" href="https://mail.google.com/mail/u/?authuser=${encodeURIComponent(state.mailbox)}#all/${encodeURIComponent(e.thread_id)}" target="_blank" rel="noreferrer">查看 Gmail 原邮件 ↗</a>`;
  const recognition=e.demo?`<h3>识别依据</h3><div class="detail-reason">${escape(eventReason(e))}</div>`:e.recognitionMail?recognitionEvidenceHTML(e.recognitionMail):'<p class="detail-meta">正在读取规则与模型识别结果…</p>';
  $("detail-content").innerHTML=`<span class="priority ${e.priority}">${e.priority}</span> <span class="badge">非计划性断电</span> ${e.demo?'<span class="badge">演示事件</span>':""} <h3 class="detail-subject">${escape(e.subject)}</h3><p class="detail-meta">发件人：${escape(e.sender)}<br>收到时间：${date(e.received_at)}（北京时间）<br>发现时间：${date(e.detected_at)}（北京时间）</p><div id="detail-recognition">${recognition}</div>${e.customer_notice?`<h3>客户消息预览</h3><div id="detail-customer-preview" class="customer-markdown">${renderCustomerMarkdown(e.customer_notice.message)}</div><p class="fine-print">此处展示最新提取结果；已发送的群消息保留发送时内容，不会自动补发。缺失信息按尚未提供显示。客户渠道 ${state.notification_channel?.enabled?"已启用；发送状态以接口回执为准":"未启用；以后启用时不会补发历史告警"}。</p>`:""}<h3>邮件正文</h3><pre class="mail-body">${escape(e.body)}</pre><div class="detail-actions"><button class="button primary" id="ack-event">标记已处理</button><button class="button secondary" id="resolve-event">标为已恢复</button><button class="button danger-text" id="exclude-event">标为非相关邮件</button>${messageLink}</div><p class="fine-print">时间及影响范围以原邮件为准。标记处理仅改变本地状态；P0 客户通知自动推送。</p>`;
  $("ack-event").onclick=async()=>{await action($("ack-event"),"/api/events/status",{id,status:"acknowledged"},"事件已标记处理；客户推送不依赖此操作");$("detail-dialog").close();};
  $("resolve-event").onclick=async()=>{await action($("resolve-event"),"/api/events/status",{id,status:"resolved"},"事件已标记恢复");$("detail-dialog").close();};
  $("exclude-event").onclick=async()=>{await action($("exclude-event"),"/api/events/status",{id,status:"excluded"},"已标为非相关邮件，可在邮件核对查看");$("detail-dialog").close();};
  if(!$("detail-dialog").open)$("detail-dialog").showModal();
  if(!e.demo&&!e.recognitionMail)loadEventRecognition(id,request,e);
}
function refreshOpenEventPreview() {
  const preview=$("detail-customer-preview");
  if(!openEventId||!$("detail-dialog").open||!preview)return;
  const event=state.events.find(item=>item.id===openEventId);
  if(!event?.customer_notice)return;
  const html=renderCustomerMarkdown(event.customer_notice.message);
  if(preview.innerHTML!==html)preview.innerHTML=html;
}
async function loadEventRecognition(id, request, event) {
  try{
    const response=await fetch(`/api/mails/${encodeURIComponent(id)}`),mail=await response.json();
    if(!response.ok)throw new Error(mail.error||"邮件识别记录加载失败");
    if(request===detailRequest&&$("detail-dialog").open&&$("detail-recognition"))$("detail-recognition").innerHTML=recognitionEvidenceHTML(mail);
  }catch(error){
    if(request===detailRequest&&$("detail-dialog").open&&$("detail-recognition"))$("detail-recognition").innerHTML=`<h3>已保存的识别依据</h3><div class="detail-reason">${escape(eventReason(event))}</div><p class="fine-print">未能读取模型调用状态：${escape(error.message)}</p>`;
  }
}
function notifyChanges() {
  for(const e of state.events){
    if(e.priority!=="P0"||e.status==="excluded")continue;
    const previous=observed.has(e.id);
    if(initialLoaded&&!e.demo&&e.status==="new"&&!previous){
      toast(`${e.priority} ${eventCategory(e)}：${e.subject}`);
      if("Notification"in window&&Notification.permission==="granted")new Notification(`${e.priority} · ${eventCategory(e)}`,{body:e.subject,tag:e.id});
    }
    observed.add(e.id);
  }initialLoaded=true;
}
async function refresh() {
  try {
    const response=await fetch("/api/state");if(!response.ok)throw new Error("监控服务不可用");state=await response.json();
    const labels={disconnected:"未连接",connecting:"连接中",syncing:"检查中",healthy:"监控运行中",error:"监控异常",stale:"检查已延迟"};
    $("connection-status").textContent=labels[state.status]||state.status;$("connection-status").className="badge "+(state.status==="healthy"?"connected":(["error","stale"].includes(state.status)?"error":""));
    const coverage=state.coverage||{};
    $("connection-description").textContent=state.connected?(coverage.backfilling?`增量监控新邮件 · 全量核对 ${coverage.processed||0} / ${coverage.expected||0}（后台）`:(state.settings.full_reconcile_hours??0)>0?"增量同步新邮件及变化 · 定期全量核对 · 邮件 ID 去重":"增量同步新邮件及变化 · 邮件 ID 去重"):"完成 Google 只读授权后，开始监控新邮件。";
    if(state.settings.sender_filter_enabled)$("connection-description").textContent+=` · 已启用发件人白名单（${state.settings.allowed_senders?.length||0} 个地址）`;
    $("audit-scope-disclosure").textContent=state.settings.sender_filter_enabled?"收件箱、已归档及垃圾邮件中仅识别白名单发件人的来信；其他邮件仍同步，保留在核对列表中，不进入告警或模型识别。已识别邮件不会重复调用模型 API。":"收件箱、已归档及垃圾邮件中的来信参与电力识别；已发送、草稿和已删除邮件用于核对。常规支持工单由前置规则过滤；已识别邮件不会重复调用模型 API。";
    $("monitor-mailbox").textContent=state.mailbox||"未配置监控邮箱";
    $("connect-button").textContent=state.connected?"管理连接":"连接 Gmail ↗";
    $("interval").textContent=state.settings.poll_seconds+" 秒";$("last-success").textContent=date(state.last_success);
    $("count-P0").textContent=state.counts.active.P0||0;
    $("count-scanned").textContent=state.mail_counts?.total??state.counts.scanned;
    const jobs=state.model_jobs;
    const channel=state.notification_channel||{};
    $("notification-description").textContent=channel.enabled?`已启用 ${channel.enabled_count??1} 个客户通知渠道 · 待推送 ${channel.queue?.pending||0} 条 · 已提交 ${channel.queue?.delivered||0} 条；客户业务确认以接口约定为准。`:"客户通知渠道未启用，消息保存在待发队列。配置钉钉、飞书或 webhook 并启用后自动推送。";
    $("notification-stage").textContent=channel.status==="error"?"推送异常":channel.enabled?"渠道已启用":"未启用";
    $("customer-flow").classList.toggle("future",!channel.enabled);
    $("customer-flow-stage").textContent=channel.status==="error"?"推送异常":channel.enabled?"P0 自动推送":"未启用";
    renderChannelStatus(channel);
    if(activeView==="notifications"&&!channelBusy&&Date.now()-channelLastLoaded>15000)loadNotificationChannels();
    const modelSummary=(state.settings.model.enabled?`模型 ${state.settings.model.model} · 已识别 ${jobs.done||0} · 待识别 ${jobs.pending||0} · 失败 ${jobs.failed||0}`:"模型识别未启用")+(jobs.skipped>0?` · 规则跳过 ${jobs.skipped}`:"");
    const mailCounts=state.mail_counts;
    $("model-summary").innerHTML=escape(modelSummary)+(mailCounts?.monitor_eligible!==undefined?`<br>收件同步 ${escape(mailCounts.monitor_eligible)} 封 · ${escape(Math.max(0,mailCounts.total-mailCounts.monitor_eligible))} 封仅同步`:"")+(state.settings?.sender_filter_enabled&&mailCounts?.recognition_eligible!==undefined?`<br>白名单识别 ${escape(mailCounts.recognition_eligible)} 封 · 范围过滤 ${escape(mailCounts.scope_filtered)} 封`:"");
    const errors=[];if(state.last_error)errors.push("监控："+state.last_error);if(state.status==="stale")errors.push("最近检查已延迟，请检查进程和网络。");if(state.model_error&&state.model_error!==state.last_error)errors.push("模型："+state.model_error);if(jobs.failed&&!state.failed_models.length)errors.push(`${jobs.failed} 封邮件识别失败，等待自动退避重试。`);
    $("error-banner").hidden=!errors.length;$("error-banner").textContent=errors.join(" ");
    $("failed-models").hidden=!state.failed_models.length;
    $("failed-models").innerHTML=state.failed_models.length?`<strong>${escape(jobs.failed||state.failed_models.length)} 封邮件识别失败，自动退避重试（展示最近 100 封）</strong><br>`+state.failed_models.map(j=>`<div>${escape(j.message.subject)} · ${escape(j.error)} <a href="https://mail.google.com/mail/u/?authuser=${encodeURIComponent(state.mailbox)}#all/${encodeURIComponent(j.message.thread_id)}" target="_blank" rel="noreferrer">查看原邮件 ↗</a></div>`).join(""):"";
    $("demo-banner").hidden=!state.events.some(x=>x.priority==="P0"&&x.demo);$("sync-button").disabled=!state.connected||state.status==="syncing";
    renderEvents();notifyChanges();refreshOpenEventPreview();
    renderAuditCoverage();
    if(auditVisible){
      const signature=JSON.stringify([state.mail_counts,coverage.inventory_checked_at,coverage.full_sync_complete,jobs.done,jobs.pending,jobs.failed,state.events.map(e=>[e.id,e.status])]);
      if(signature!==auditSignature||Date.now()-auditLastLoaded>15000){auditSignature=signature;loadAuditMails();}
    }
  }catch(error){$("error-banner").hidden=false;$("error-banner").textContent="无法连接本地监控服务，自动监控可能已停止。请检查运行进程。";$("connection-status").textContent="服务离线";$("connection-status").className="badge error";renderChannelStatus({status:"error",error:"无法连接监控服务，请检查运行进程。"});}
}
$("nav-dashboard").onclick=()=>showAudit(false);
$("nav-mail-audit").onclick=()=>showAudit(true);
$("return-dashboard").onclick=()=>showAudit(false);
for(const id of["nav-settings","model-settings-button"])$(id).onclick=showSettings;
$("nav-test").onclick=()=>$("test-dialog").showModal();
for(const id of ["nav-notifications","notification-settings-button"])$(id).onclick=showNotifications;
$("notifications-return-dashboard").onclick=()=>showView("dashboard");
$("channel-form").oninput=markChannelDirty;
$("channel-form").onchange=event=>{
  if(event.target.name==="channel")clearChannelInputs();
  if(event.target.id.startsWith("channel-clear-")&&event.target.checked){
    const fields={"channel-clear-cms-ak":"channel-cms-ak","channel-clear-cms-sk":"channel-cms-sk","channel-clear-url":"channel-url","channel-clear-signing":"channel-signing-secret","channel-clear-bearer":"channel-bearer-token","channel-clear-hmac":"channel-hmac-secret"};
    $(fields[event.target.id]).value="";
  }
  markChannelDirty();
};
$("channel-form").onsubmit=async event=>{
  event.preventDefault();if(channelBusy||!channelEditing)return;
  const url=selectedChannel()==="aliyun_cms"?"":$("channel-url").value.trim();
  if(url){
    try{if(new URL(url).protocol!=="https:")throw new Error();}
    catch{$("channel-url").setCustomValidity("请填写有效的 HTTPS 通知地址");$("channel-url").reportValidity();return;}
  }
  const channel=selectedChannel(),body={name:$("channel-name").value.trim(),note:$("channel-note").value.trim(),enabled:$("channel-enabled").checked,channel,timeout_seconds:Number($("channel-timeout").value)};
  if(channelSettings?.id)body.id=channelSettings.id;
  if(url)body.url=url;if(channel!=="aliyun_cms"&&$("channel-clear-url").checked)body.clear_url=true;
  if(channel==="aliyun_cms"){body.cms_event_name=$("channel-cms-event").value.trim();body.cms_group_id=$("channel-cms-group").value.trim();}
  const credentials=channel==="aliyun_cms"?[["access_key_id","channel-cms-ak","channel-clear-cms-ak"],["access_key_secret","channel-cms-sk","channel-clear-cms-sk"]]:channel==="webhook"?[["bearer_token","channel-bearer-token","channel-clear-bearer"],["hmac_secret","channel-hmac-secret","channel-clear-hmac"]]:[["signing_secret","channel-signing-secret","channel-clear-signing"]];
  for(const [field,input,clear] of credentials){const value=$(input).value.trim();if(value)body[field]=value;if($(clear).checked)body["clear_"+field]=true;}
  if(channel==="dingtalk"){
    body.mention_mode=$("channel-mention-mode").value;
    body.mention_mobiles=mentionTargets("channel-mention-mobiles");body.mention_user_ids=mentionTargets("channel-mention-user-ids");
    body.remove_mention_target_ids=[...channelRemovedMentionIds];
  }
  ++channelLoadRequest;setChannelBusy(true);$("channel-form-message").textContent="正在保存…";$("channel-form-message").className="";
  try{
    const result=await post("/api/notifications/settings",body);applyChannelResponse(result);closeChannelEditor();toast("通知渠道配置已保存");await refresh();
  }catch(error){$("channel-form-message").textContent=error.message;$("channel-form-message").className="error";}
  finally{setChannelBusy(false);}
};
$("channel-url").addEventListener("input",()=>$("channel-url").setCustomValidity(""));
$("channel-add").onclick=()=>{if(!channelBusy)editChannel();};
$("channel-cancel").onclick=()=>{if(!channelBusy)closeChannelEditor();};
$("channel-reset").onclick=resetChannelEditor;
$("channel-test").onclick=()=>{if(!channelDirty&&channelSettings?.id)testChannel(channelSettings.id);};
document.querySelectorAll("[data-close]").forEach(button=>button.onclick=()=>$(button.dataset.close).close());
$("connect-button").onclick=()=>state?.connected?showSettings():connect();
$("sync-button").onclick=()=>action($("sync-button"),"/api/sync",{},"已安排立即检查");
$("demo-button").onclick=()=>action($("demo-button"),"/api/demo",{},"演示邮件已添加，未连接真实邮箱");
$("clear-demo").onclick=()=>action($("clear-demo"),"/api/demo/clear",{},"演示邮件已清除");
$("disconnect-button").onclick=()=>action($("disconnect-button"),"/api/disconnect",{},"已删除本地令牌；可在 Google 账户中撤销授权");
$("rescan-button").onclick=()=>action($("rescan-button"),"/api/rescan",{},"已安排补扫全邮箱；已识别邮件不会重复调用模型");
$("retry-models").onclick=()=>action($("retry-models"),"/api/model/retry",{},"失败任务已重新排队");
$("credentials-file").onchange=async event=>{const file=event.target.files[0];if(!file)return;try{if(file.size>128000)throw new Error("凭据 JSON 文件过大");await post("/api/credentials",JSON.parse(await file.text()));await refresh();$("credential-note").textContent="OAuth 凭据已导入";toast("OAuth 凭据已导入；现在可点击连接 Gmail");$("settings-dialog").close();await connect();}catch(error){toast(error.message);}finally{event.target.value="";}};
$("sender-filter-enabled").onchange=updateSenderFilterValidation;
$("allowed-senders").oninput=()=>$("allowed-senders").setCustomValidity("");
$("settings-form").onsubmit=async event=>{
  event.preventDefault();
  const senderFilterEnabled=$("sender-filter-enabled").checked;
  const allowedSenders=[...new Set($("allowed-senders").value.split(/\n/).map(x=>x.trim().toLowerCase()).filter(Boolean))];
  const senderInput=$("allowed-senders");senderInput.setCustomValidity("");
  if(senderFilterEnabled&&!allowedSenders.length)senderInput.setCustomValidity("开启发件人范围限制时，请至少填写一个有效邮箱地址");
  else if(allowedSenders.length>100)senderInput.setCustomValidity("发件邮箱名单最多填写 100 个地址");
  else if(allowedSenders.some(address=>!/^[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+$/.test(address)))senderInput.setCustomValidity("请填写完整的邮箱地址，每行一个；请勿填写姓名或多个地址");
  if(!senderInput.checkValidity()){senderInput.reportValidity();return;}
  const key=$("model-api-key").value.trim();
  const model={enabled:$("model-enabled").checked,base_url:$("model-base-url").value.trim(),model:$("model-name").value.trim()};if(key)model.api_key=key;
  await action(event.submitter,"/api/settings",{poll_seconds:Number($("poll-seconds").value),full_reconcile_hours:Number($("full-reconcile-hours").value),sync_all_mail:true,lookback_days:Number($("lookback-days").value),sender_filter_enabled:senderFilterEnabled,allowed_senders:allowedSenders,trusted_senders:$("trusted-senders").value.split(/\n/).map(x=>x.trim()).filter(Boolean),model},"设置已保存");
  $("model-api-key").value="";
};
$("test-template").onclick=()=>{$("test-subject").value="Power issue";$("test-body").value="We are actively responding to a curtailment request; It is possible all of your capacity optimized workloads in <zone(s), cell(s)> will be shed within the next 5-30 minutes.\nWe cannot identify at this time how much capacity will be shed or an expected resolution time but will provide updates.";$("test-customer-preview").hidden=true;$("test-result").hidden=true;$("test-diagnostics").hidden=true;$("test-status").hidden=true;};
$("test-form").onsubmit=async event=>{
  event.preventDefault();const button=$("test-submit");setBusy(button,true);
  $("test-customer-preview").hidden=true;$("test-diagnostics").hidden=true;$("test-status").hidden=true;
  try{
    const result=await post("/api/classify-test",{subject:$("test-subject").value,body:$("test-body").value,use_model:$("test-use-model").checked});
    $("test-result").hidden=false;$("test-result").textContent=JSON.stringify(result,null,2);
    $("test-diagnostics").hidden=false;$("test-diagnostics").open=false;
    if(result.customer_notice){$("test-customer-message").innerHTML=renderCustomerMarkdown(result.customer_notice.message);$("test-customer-preview").hidden=false;}
    else{$("test-status").textContent="未识别为本平台处理的非计划性断电，未生成客户推送消息。可展开查看识别依据。";$("test-status").hidden=false;}
  }catch(error){toast(error.message);}finally{setBusy(button,false);}
};
$("notifications-button").onclick=async()=>{if(!("Notification"in window)){toast("此浏览器不支持桌面提醒");return;}const permission=await Notification.requestPermission();toast(permission==="granted"?"已开启桌面提醒；请保持此页面打开":"未取得桌面提醒权限，仍可在控制台查看告警");};
$("search").oninput=()=>state&&renderEvents();
for(const id of["audit-folder","audit-classification"])$(id).onchange=()=>{auditPage=1;loadAuditMails();};
$("audit-search").oninput=()=>{clearTimeout(auditSearchTimer);auditSearchTimer=setTimeout(()=>{auditPage=1;loadAuditMails();},300);};
$("audit-previous").onclick=()=>{if(auditPage>1){auditPage--;loadAuditMails();}};
$("audit-next").onclick=()=>{if(auditPage<auditPages){auditPage++;loadAuditMails();}};
function tick(){$("clock").textContent=new Date().toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false});}tick();setInterval(tick,1000);refresh();setInterval(refresh,3000);
