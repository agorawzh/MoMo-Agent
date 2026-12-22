const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = path.join(__dirname,'../../Apps/iPhoneApp/Features/Assistant/Rendering/Web');
const context = vm.createContext({ Intl, console });
for (const file of ['vendor/marked.js','vendor/remend.js','chat-core.js']) {
  vm.runInContext(fs.readFileSync(path.join(web,file),'utf8'),context,{ filename:file });
}
const core = context.MoMoChatCore;
core.installRecordingSourceLinks(context.marked);
let passed = 0;
function test(name, block) { block(); passed++; console.log('PASS',name); }

const sourceURL = 'momoagent://source/d64b7800-be32-49ed-b6f1-7530ebf8c1be/6b1b8ca7-8855-3eb4-756b-05400adf5599?version=78&generation=0';
test('bare recording citations render as compact links with exact version and punctuation',() => {
  const html = context.marked.parse(`原文。来源：${sourceURL}。\n\n(${sourceURL}), 下一段。`);
  assert.equal((html.match(/class="recording-source"/g) || []).length,2);
  assert.equal((html.match(/查看录音/g) || []).length,2);
  assert.ok(html.includes('version=78&amp;generation=0'));
  assert.ok(html.includes('</a>。') && html.includes('</a>), 下一段。'));
});
test('Markdown citation labels and literal code keep their meaning',() => {
  const html = context.marked.parse(`[14:24 的讨论](${sourceURL})\n\n\`${sourceURL}\`\n\n\`\`\`text\n${sourceURL}\n\`\`\``);
  assert.equal((html.match(/<a /g) || []).length,1);
  assert.ok(html.includes('>14:24 的讨论</a>'));
  assert.equal((html.match(/<code/g) || []).length,2);
  assert.ok(!html.includes('查看录音'));
});
test('malformed, incomplete and out-of-range citations never become source links',() => {
  for (const invalid of [sourceURL+'#fragment',sourceURL+'&extra=1',sourceURL+'/extra',
    sourceURL.replace('version=78','version=078'),sourceURL.replace('version=78','version=0'),
    sourceURL.replace('generation=0','generation=-1'),sourceURL.replace('version=78','version=9223372036854775808'),
    sourceURL.replace('d64b7800','notauuid'),sourceURL.slice(0,-1)]) {
    assert.equal(core.isRecordingSourceURL(invalid),false,invalid);
    assert.ok(!context.marked.parse(invalid).includes('class="recording-source"'),invalid);
  }
  assert.equal(core.isRecordingSourceURL(sourceURL.replace('version=78&generation=0','generation=0&version=78')),true);
});
test('streaming source URLs settle into a link and preserve preceding chunks',() => {
  const document = new core.MarkdownStream(context.marked);
  const first = document.update('前文保留。\n\n来源：',true)[0];
  for (let i=1;i<=sourceURL.length;i++) document.update('前文保留。\n\n来源：'+sourceURL.slice(0,i),true);
  const final = document.update('前文保留。\n\n来源：'+sourceURL,false);
  assert.equal(first.id,final[0].id);
  assert.equal(first.html,final[0].html);
  assert.equal((final.map(c=>c.html).join('').match(/查看录音/g)||[]).length,1);
});

test('grapheme-safe catchup preserves emoji, combining marks and CJK',() => {
  const target = '你好👨‍👩‍👧‍👦e\u0301🇨🇳'.repeat(300);
  let shown = '', rounds = 0;
  const boundaries = new Set([0]); let offset = 0;
  core.graphemes(target).forEach(value => { offset += value.length; boundaries.add(offset); });
  while (shown !== target) {
    const next = core.advance(shown,target);
    assert.equal(next.delay,0);
    assert.ok(boundaries.has(next.text.length));
    assert.ok(next.text.length > shown.length);
    shown = next.text; assert.ok(++rounds < 150);
  }
});
test('new tail never splits a grapheme extended by a later network chunk',() => {
  for (const [previous,next,prefix] of [['e','e\u0301',''],['👨','👨‍👩‍👧‍👦',''],['好👍','好👍🏽','好']]) {
    assert.equal(core.stablePrefix(previous,next),prefix);
    assert.equal(core.advance(previous,next).text,next);
  }
});
test('unfinished Markdown remains literal until the closing delimiter arrives',() => {
  const document = new core.MarkdownStream(context.marked);
  const partial = document.update('确认 **时间',true).map(x=>x.html).join('');
  assert.ok(!partial.includes('<strong>') && partial.includes('**时间'));
  const fence = new core.MarkdownStream(context.marked).update('```swift\nlet value = 1',true).map(x=>x.html).join('');
  assert.ok(!fence.includes('<pre>') && fence.includes('```swift'));
  assert.ok(document.update('确认 **时间**',true).map(x=>x.html).join('').includes('<strong>时间</strong>'));
});
test('content correction replaces the displayed prefix',() => {
  assert.equal(core.advance('旧内容','修订后的内容').text,'修订后的内容');
});
test('scroll intent unpins upward, repins only at the bottom',() => {
  const pin = new core.PinState();
  pin.observe(900,100,1000); assert.equal(pin.pinned,true);
  pin.observe(400,100,1000); assert.equal(pin.pinned,false);
  pin.observe(410,100,1000); assert.equal(pin.pinned,false);
  pin.observe(894,100,1000); assert.equal(pin.pinned,true);
  pin.observe(894,100,1500); assert.equal(pin.pinned,true,'Content growth is not an upward gesture');
  pin.observe(880,100,980); assert.equal(pin.pinned,true,'A layout clamp at the new bottom keeps following');
});
test('a delayed native offset followed by the actual bottom restores following',() => {
  const pin = new core.PinState();
  pin.observe(1825,740,2565);
  pin.observe(0,740,2565); assert.equal(pin.pinned,false);
  pin.observe(500,740,2565); assert.equal(pin.pinned,false,'Returning only partway down is still reading');
  pin.observe(1825,740,2565); assert.equal(pin.pinned,true);
  pin.observe(500,740,2565); assert.equal(pin.pinned,false,'A subsequent upward reading move still wins');
});
test('tool-only rounds become one assistant turn in source order',() => {
  const messages = [
    {id:'u',turnID:'u',role:'user',state:'complete',blocks:[{id:'ut',type:'text',text:'**literal**'}]},
    {id:'a1',turnID:'u',role:'assistant',state:'complete',blocks:[{id:'c',type:'tool',tool:{id:'c',name:'read_transcript',state:'succeeded'}}]},
    {id:'a2',turnID:'u',role:'assistant',state:'streaming',blocks:[{id:'t',type:'text',text:'回复'}]}
  ];
  const turns = core.turns(messages);
  assert.equal(turns.length,2); assert.equal(turns[0].text,'**literal**');
  assert.equal(turns[1].parts[0].type,'process');
  assert.equal(turns[1].parts[1].streaming,true);
  messages[2].state = 'complete';
  assert.equal(core.turns(messages)[1].id,turns[1].id);
});
test('summary distinguishes successful, failed and interrupted calls',() => {
  const steps = ['succeeded','failed','interrupted'].map(state => ({ type:'tool',tool:{state,name:'read_transcript'} }));
  assert.equal(core.processSummary(steps,false),'已完成 1 项操作 · 1 项失败 · 1 项已中断');
  assert.equal(core.processSummary([{type:'tool',tool:{state:'running',name:'read_transcript'}}],false),'1 项未确认完成');
});
test('memory tool presentation distinguishes reading from a confirmed update',() => {
  assert.equal(core.toolLabel({name:'memory',input:'{"action":"read"}',state:'running'}),'查看记忆');
  assert.equal(core.toolLabel({name:'memory',input:'{"action":"read"}',state:'succeeded'}),'已查看记忆');
  assert.equal(core.toolLabel({name:'memory',input:'{"action":"add"}',state:'running'}),'更新记忆');
  assert.equal(core.toolLabel({name:'memory',input:'{"operations":[{"action":"remove","old_text":"旧值"}]}',state:'succeeded'}),'已更新记忆');
});
test('reply completion distinguishes model round boundaries from the final answer',() => {
  const reply = (state,parts) => ({state,parts});
  const tools = [{type:'process',steps:[]}], text = [...tools,{type:'text',text:'回答完成。'}];
  assert.equal(core.replyFinished(reply('complete',tools),true),false);
  assert.equal(core.replyFinished(reply('streaming',text),true),false);
  assert.equal(core.replyFinished(reply('complete',text),true),true);
  assert.equal(core.replyFinished(reply('complete',tools),false),true);
  for (const state of ['failed','stopped','truncated'])
    assert.equal(core.replyFinished(reply(state,tools),true),true);
});
test('adjacent text blocks preserve exact text and one stable prose identity',() => {
  const turns = core.turns([{ id:'a',turnID:'u',role:'assistant',state:'streaming',blocks:[
    {id:'first',type:'text',text:'你好'}, {id:'space',type:'text',text:' '}, {id:'second',type:'text',text:'世界。'}
  ] }]);
  assert.equal(turns[0].text,'你好 世界。');
  assert.equal(turns[0].parts.length,1);
  assert.equal(turns[0].parts[0].id,'first');
  assert.equal(turns[0].parts[0].streaming,true);
});
test('stable Markdown chunks are reused as the tail grows',() => {
  const document = new core.MarkdownStream(context.marked);
  const first = document.update('第一段。\n\n第二段',true);
  const second = document.update('第一段。\n\n第二段越来越长。\n\n- 列表',true);
  assert.equal(first[0],second[0]);
  const final = document.update('第一段。\n\n第二段越来越长。\n\n- 列表',false);
  assert.ok(final.map(chunk=>chunk.html).join('').includes('<li>列表</li>'));
});
test('open fences, tables, reference links and incomplete links settle correctly',() => {
  for (const source of ['```swift\nlet x = 1','| a | b |\n| --- | --- |\n| x | y |',
    '[来源](momoagent://source/unfinished','确认 **时间']) {
    const document = new core.MarkdownStream(context.marked);
    for (let i=1;i<=source.length;i++) document.update(source.slice(0,i),true);
    assert.ok(document.update(source,false).length > 0);
  }
  const reference = '[资料][id]\n\n[id]: https://example.com';
  const document = new core.MarkdownStream(context.marked);
  document.update('[资料][id]\n\n',true);
  assert.ok(document.update(reference,false).map(x=>x.html).join('').includes('href="https://example.com"'));
});
test('stopped rendering flushes exact received content and can restart',() => {
  const document = new core.MarkdownStream(context.marked);
  document.update('原文\n\n**正在',true);
  const stopped = document.update('原文\n\n**正在',false);
  assert.ok(stopped.map(x=>x.html).join('').includes('正在'));
  assert.equal(document.update('另一个会话',false).length,1);
});
test('system receipt state controls the visible outcome even when tool transport succeeded',() => {
  const actionID = '4BC82BC1-9EF7-4AF4-BEAE-44BF62F24731';
  const tool = state => ({name:'create_calendar_event',input:'{}',state:'succeeded',output:JSON.stringify({actionID,state})});
  assert.equal(core.toolLabel(tool('outcome_unknown')),'结果待核对');
  assert.equal(core.processSummary([{type:'tool',tool:tool('outcome_unknown')}],false),'1 项结果待核对');
  assert.equal(core.processSummary([{type:'tool',tool:tool('conflict')}],false),'1 项系统内容已变化');
  assert.equal(core.processSummary([{type:'tool',tool:tool('succeeded')}],false),'已完成 1 项操作');
  assert.equal(core.actionReceipt({...tool('succeeded'),name:'search_transcripts'}),null,'Only native write results can become action cards');
  assert.equal(core.actionReceipt({...tool('succeeded'),output:'{"actionID":"invalid","state":"succeeded"}'}),null);
});
test('response activity follows the current reply through waiting, reasoning, tool execution and writing',() => {
  const user = {id:'u',role:'user',parts:[]};
  const reply = (parts,state='streaming') => ({id:'a',role:'assistant',state,parts});
  const thinking = {type:'process',steps:[{id:'r',type:'reasoning',text:'核对资料'}]};
  const call = state => ({type:'process',steps:[{type:'tool',tool:{name:'read_transcript',state}}]});
  assert.equal(core.responseActivity([user],true),'waiting');
  assert.equal(core.responseActivity([user,reply([thinking])],true),'thinking');
  assert.equal(core.responseActivity([user,reply([thinking,call('running')])],true),'tool');
  assert.equal(core.responseActivity([user,reply([call('succeeded')],'complete')],true),'waiting');
  assert.equal(core.responseActivity([user,reply([{type:'text',text:'开始回答',streaming:true}])],true),'writing');
  assert.equal(core.responseActivity([user,reply([{type:'text',text:'完整回答',streaming:false}],'complete')],true),'idle');
  assert.equal(core.responseActivity([user],false),'idle');
  assert.equal(core.responseActivity([user,reply([],'failed')],true),'idle');
});
test('compaction has its own real phases and gives way to resumed streaming',() => {
  const user = {id:'u',role:'user',parts:[]};
  const reply = {id:'a',role:'assistant',state:'streaming',parts:[{type:'text',text:'The full reply',streaming:true}]};
  assert.equal(core.responseActivity([user],true,'compacting'),'compacting');
  assert.equal(core.responseActivity([user,reply],true,'compacting'),'compacting');
  assert.equal(core.responseActivity([user],true,'compacted'),'compacted');
  assert.equal(core.responseActivity([user,reply],true,'compacted'),'writing');
  assert.equal(core.responseActivity([user],false,'compacting'),'idle');
  assert.equal(core.responseActivity([user],false,'failed'),'contextFailed');
  assert.equal(core.responseActivity([user],true,'idle'),'waiting');
  assert(core.contextActivityLabel('compacting').includes('整理较早的对话'));
  assert(core.contextActivityLabel('compacted').includes('继续回复'));
  assert(core.contextActivityLabel('contextFailed').includes('聊天记录已保留'));
  assert.equal(core.contextActivityLabel('writing'),null);
});
test('an old tool cannot keep a completed new reply busy',() => {
  const old = {id:'old',role:'assistant',parts:[{type:'process',steps:[{type:'tool',tool:{state:'running'}}]}]};
  const current = {id:'new',role:'assistant',state:'complete',parts:[{type:'text',text:'新回答',streaming:false}]};
  assert.equal(core.responseActivity([old,{role:'user',id:'u',parts:[]},current],true),'idle');
});
test('tool result presentation preserves exact passages and page boundaries',() => {
  const output = JSON.stringify({passages:[{text:'原文第一段。'},{text:'原文第二段。'}],hasMore:true});
  const outcome = core.toolOutcome({name:'read_transcript',output});
  assert.equal(outcome.summary,'本次返回 2 段原文');
  assert.equal(outcome.text,'原文第一段。\n\n原文第二段。');
  assert.equal(outcome.more,true);
  assert.equal(core.toolOutcome({name:'read_transcript',output:'未返回 JSON'}),null);
  assert.equal(core.toolOutcome({name:'read_transcript',output:'null'}),null);
  assert.equal(core.toolOutcome({name:'read_transcript',output:'{"passages":[null]}'}),null);
  assert.equal(core.toolOutcome({name:'search_transcripts',output:'{"passages":[]}'}).summary,'本次没有找到相关原文');
});
test('failed run notices remain system rows beside later successful replies', () => {
  const message = (id, turnID, role, text) => ({id, turnID, role, state:'complete', blocks:[{id:id + ':text',type:'text',text}]});
  const earlier = [message('user-1','run-1','user','First request'), message('ack-1','run-1','assistant','Working on it'),
    message('run-status-run-1','run-1','system','Request failed')];
  const first = core.turns(earlier);
  const later = core.turns([...earlier, message('user-2','run-2','user','Another request'), message('answer-2','run-2','assistant','Done')]);
  assert.equal(first[2].role,'system'); assert.equal(first[2].id,'run-status-run-1');
  assert.equal(later[2].id,first[2].id); assert.equal(later[2].text,'Request failed');
  assert.equal(later[1].text,'Working on it'); assert.equal(later[4].text,'Done');
});
test('interleaved replies from one task keep separate stable rows and exact read IDs', () => {
  const message = (id, run, role) => ({id,turnID:run,role,state:'complete',blocks:[{id:id+':text',type:'text',text:id}]});
  const history = [message('u1','run1','user'),message('ack1','run1','assistant'),
    message('u2','run2','user'),message('ack2','run2','assistant'),
    message('final1','run1','assistant'),message('more1','run1','assistant'),message('final2','run2','assistant')];
  const rows = core.turns(history);
  assert.equal(rows.length,6);
  assert.equal(new Set(rows.map(row=>row.id)).size,rows.length);
  assert.deepEqual(Array.from(rows[1].messageIDs),['ack1']);
  assert.deepEqual(Array.from(rows[4].messageIDs),['final1','more1']);
  assert.notEqual(rows[1].id,rows[4].id);
  assert.deepEqual(core.turns(history.concat(message('u3','run3','user'))).slice(0,6).map(row=>row.id),rows.map(row=>row.id));
});
test('Dots timestamp markers group within 30 minutes, split across calendar days, and ignore system rows', () => {
  const day1Late = new Date(2026, 10, 2, 23, 50, 0).getTime();
  const day1Soon = new Date(2026, 10, 2, 23, 58, 0).getTime();
  const day2Early = new Date(2026, 10, 3, 0, 5, 0).getTime();
  const day2Under30 = new Date(2026, 10, 3, 0, 34, 59).getTime();
  const day2At30 = new Date(2026, 10, 3, 0, 35, 0).getTime();
  assert.equal(core.shouldShowTimestampMarker(null, day1Late), true);
  assert.equal(core.shouldShowTimestampMarker(day1Late, day1Soon), false);
  assert.equal(core.shouldShowTimestampMarker(day1Late, day2Early), true, 'Cross-midnight within 30m still emits a date divider');
  assert.equal(core.shouldShowTimestampMarker(day2Early, day2Under30), false);
  assert.equal(core.shouldShowTimestampMarker(day2Early, day2At30), true);
  assert.equal(core.shouldShowTimestampMarker(day2Early, null), false);

  const now = new Date(2026, 10, 3, 15, 30, 0).getTime();
  const todayLabel = core.formatTimestampMarker(new Date(2026, 10, 3, 14, 5, 0).getTime(), now);
  const yesterdayLabel = core.formatTimestampMarker(new Date(2026, 10, 2, 9, 20, 0).getTime(), now);
  const sameYearLabel = core.formatTimestampMarker(new Date(2026, 9, 15, 11, 45, 0).getTime(), now);
  const priorYearLabel = core.formatTimestampMarker(new Date(2025, 4, 8, 16, 10, 0).getTime(), now);
  assert.ok(todayLabel.startsWith('今天 ') && todayLabel.includes('05'), todayLabel);
  assert.ok(yesterdayLabel.startsWith('昨天 ') && yesterdayLabel.includes('20'), yesterdayLabel);
  assert.ok(!sameYearLabel.includes('2026') && sameYearLabel.includes('15'), sameYearLabel);
  assert.ok(priorYearLabel.includes('2025'), priorYearLabel);

  const grouped = core.turns([
    { id: 'u1', turnID: 'r1', role: 'user', state: 'complete', sentAtMs: day1Late, blocks: [{ id: 'b1', type: 'text', text: 'Q' }] },
    { id: 'a1', turnID: 'r1', role: 'assistant', state: 'complete', sentAtMs: day2Early, blocks: [{ id: 'b2', type: 'tool', tool: { id: 't1', name: 'read_transcript', state: 'succeeded' } }] },
    { id: 'a2', turnID: 'r1', role: 'assistant', state: 'complete', sentAtMs: day2At30, blocks: [{ id: 'b3', type: 'text', text: 'A' }] },
    { id: 'sys', turnID: 'sys', role: 'system', state: 'complete', sentAtMs: day2At30, blocks: [{ id: 'b4', type: 'text', text: 'status' }] }
  ]);
  assert.equal(grouped[0].sentAtMs, day1Late);
  assert.equal(grouped[1].sentAtMs, day2Early, 'Multi-round assistant turn preserves its initial timestamp');
  assert.equal(grouped[2].sentAtMs, null, 'System rows never carry turn timestamps');
});
test('momo-choices parser and reply formatter support single and multi select', () => {
  const spec = core.parseChoiceSpec(JSON.stringify({
    title: '要记进提醒事项吗？',
    multi: true,
    options: [
      { label: '发杭州客户复盘 PPT', detail: '周五 11:00 前', reply: '把「发杭州客户复盘 PPT（周五 11:00 前）」记进提醒事项' },
      { label: '定团队聚餐包间', detail: '周五 17:00 前' }
    ]
  }));
  assert.ok(spec && spec.id.startsWith('choice-'));
  assert.equal(spec.multi, true);
  assert.equal(spec.options.length, 2);
  assert.equal(core.formatChoiceReply(spec, [0]), '把「发杭州客户复盘 PPT（周五 11:00 前）」记进提醒事项');
  assert.equal(core.formatChoiceReply(spec, [1, 0]), '1. 把「发杭州客户复盘 PPT（周五 11:00 前）」记进提醒事项\n2. 定团队聚餐包间');
  assert.equal(core.parseChoiceSpec('{broken json'), null);
});
test('chat.js escapes raw HTML momo-choices blocks while CommonMark fences and JSON escapes still parse', () => {
  const chatJS = fs.readFileSync(path.join(web, 'chat.js'), 'utf8');
  assert.ok(chatJS.includes('html(token) { return escape(token.text); }'),
    'chat.js must keep marked raw-HTML escaping enabled');
  const iso = vm.createContext({ Intl, console });
  vm.runInContext(fs.readFileSync(path.join(web, 'vendor/marked.js'), 'utf8'), iso, { filename: 'vendor/marked.js' });
  const escape = text => text.replace(/[&<>"']/g, c => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[c]));
  iso.marked.use({ renderer: { html(token) { return escape(token.text); } } });

  const rawHTML = '<pre><code class="language-momo-choices">{"options":[{"label":"OK","reply":"x"}]}</code></pre>';
  const escaped = iso.marked.parse(rawHTML);
  assert.ok(escaped.includes('&lt;pre&gt;&lt;code'), 'Raw HTML choice block must stay escaped text');
  assert.ok(!escaped.includes('<pre><code'), 'Raw HTML choice block must not render as live <pre><code>');

  const escapedInfo = '```momo\\-choices\n{"options":[{"label":"OK","reply":"x"}]}\n```';
  assert.ok(iso.marked.parse(escapedInfo).includes('<code class="language-momo-choices">'),
    'CommonMark backslash-escaped info string decodes to language-momo-choices');
  const entityInfo = '```momo&#45;choices\n{"options":[{"label":"OK","reply":"x"}]}\n```';
  assert.ok(iso.marked.parse(entityInfo).includes('<code class="language-momo&#45;choices">'),
    'CommonMark HTML entity in info string reaches the code class attribute');
  const blockquoteUnicode = '> ```momo-choices\n> {"options":[{"label":"OK","reply":"\\u6211\\u786e\\u8ba4"}]}\n> ```';
  const bqHTML = iso.marked.parse(blockquoteUnicode);
  assert.ok(bqHTML.includes('<code class="language-momo-choices">'));
  const unicodeSpec = core.parseChoiceSpec('{"options":[{"label":"OK","reply":"\\u6211\\u786e\\u8ba4"}]}');
  assert.equal(core.formatChoiceReply(unicodeSpec, [0]), '我确认');
});
test('dual-form momo-choices supports binary decision cards, stable cardKey, and choiceDecision payloads', () => {
  const binary = core.parseChoiceSpec(JSON.stringify({
    id: 'prop_calendar_poc_0415',
    kind: 'decision',
    topic: 'calendar_sync',
    title: '把明天 17:00 的客户 POC 评审同步进 Apple 日历？',
    detail: '已核对明天 17:00 空闲',
    reply: '把明天 17:00 的客户 POC 评审加进 Apple 日历'
  }));
  assert.equal(binary.mode, 'binary');
  assert.equal(binary.kind, 'decision');
  assert.equal(binary.options.length, 0);
  assert.equal(binary.submitLabel, '推进');
  assert.equal(binary.dismissLabel, '不推进');
  assert.equal(binary.doneSubmitBadge, '已推进');
  assert.equal(core.resolveChoiceCardKey(binary, 0), 'prop_calendar_poc_0415');
  assert.equal(core.choiceStateKey('assistant-1', core.resolveChoiceCardKey(binary, 0)), 'assistant-1:prop_calendar_poc_0415');

  const proceedBinary = core.buildChoiceDecisionPayload(binary, {
    sessionID: 'main',
    messageID: 'assistant-1',
    cardKey: core.resolveChoiceCardKey(binary, 0),
    disposition: 'proceed',
    sendReply: true,
    updateReason: true
  });
  assert.equal(proceedBinary.disposition, 'proceed');
  assert.equal(proceedBinary.sendReply, true);
  assert.equal(proceedBinary.updateReason, false);
  assert.deepEqual(Array.from(proceedBinary.selectedOptionIDs), ['proceed']);
  assert.deepEqual(Array.from(proceedBinary.selectedLabels), ['推进']);
  assert.equal(proceedBinary.replyText, '把明天 17:00 的客户 POC 评审加进 Apple 日历');

  const declineReason = core.buildChoiceDecisionPayload(binary, {
    sessionID: 'main',
    messageID: 'assistant-1',
    cardKey: core.resolveChoiceCardKey(binary, 0),
    disposition: 'decline',
    reason: '临时改线下了',
    sendReply: true,
    updateReason: true
  });
  assert.equal(declineReason.disposition, 'decline');
  assert.equal(declineReason.sendReply, false, 'Decline must never send a chat reply');
  assert.equal(declineReason.updateReason, true);
  assert.equal(declineReason.reason, '临时改线下了');
  assert.equal(declineReason.replyText, '');

  const binaryWithLegacyOpts = core.parseChoiceSpec(JSON.stringify({
    kind: 'decision',
    title: '发会议纪要给参会人',
    options: [{ id: 'go', label: '推进', reply: '发吧' }]
  }));
  assert.equal(binaryWithLegacyOpts.mode, 'binary');
  assert.equal(binaryWithLegacyOpts.kind, 'decision');
  assert.equal(binaryWithLegacyOpts.options.length, 0);
  assert.equal(binaryWithLegacyOpts.reply, '发吧');
  assert.equal(core.resolveChoiceCardKey(binaryWithLegacyOpts, 2), 'card-2');

  // P2-3: only kind==='decision' goes binary; empty-options legacy/choice cards or reply-less decisions are dropped.
  assert.equal(core.parseChoiceSpec(JSON.stringify({ title: '帮我加个日程提醒？' })), null);
  assert.equal(core.parseChoiceSpec(JSON.stringify({ kind: 'choice', title: '无选项', options: [] })), null);
  assert.equal(core.parseChoiceSpec(JSON.stringify({ kind: 'decision', title: '无 reply 坏卡' })), null);
  assert.equal(core.parseChoiceSpec('{}'), null);

  // P1-1: host escalation action_confirm cards preserve kind='action_confirm' and mode='choice'.
  const hostConfirm = core.parseChoiceSpec(JSON.stringify({
    kind: 'action_confirm',
    title: '是否确认继续？',
    multi: false,
    options: [{ label: '允许执行：git push', reply: '我确认授权执行这一项：[#a1b2c3d4e5f6] git push' }]
  }));
  assert.equal(hostConfirm.mode, 'choice');
  assert.equal(hostConfirm.kind, 'action_confirm');
  assert.equal(hostConfirm.options.length, 1);

  // P1-8, P2-1, P2-9 static WebView contract assertions:
  const chatJS = fs.readFileSync(path.join(web, 'chat.js'), 'utf8');
  const chatCSS = fs.readFileSync(path.join(web, 'chat.css'), 'utf8');
  const androidBridgeJS = fs.readFileSync(path.join(__dirname, '../../Apps/AndroidApp/app/src/main/assets/chat/android-bridge.js'), 'utf8');
  assert.ok(!chatJS.includes('> 400'), 'P2-1: optimistic thumbs-up must not rely on fragile 400ms timer');
  assert.ok(chatJS.includes('feedbackSyncEpoch'), 'P2-1: optimistic thumbs-up settles via feedbackSyncEpoch');
  assert.ok(chatJS.includes("action.dataset.action === 'copy'") && chatJS.includes("'copy-code'"), 'P1-8: Android copy & copy-code actions preserved');
  assert.ok(chatCSS.includes(':root:not([data-platform="android"]) body'), 'P1-8: Android text selection must not be disabled');
  assert.ok(androidBridgeJS.includes("dataset.platform = 'android'"), 'P1-8: android-bridge marks data-platform=android');
  assert.ok(
    androidBridgeJS.includes("'bubbleRegions'") && androidBridgeJS.includes("'pressedBubble'") && androidBridgeJS.includes("'syncEntryScroll'"),
    'P2-9: android-bridge drops high-frequency iOS-only events'
  );
  // iOS WKWebView inline decline-reason anti-zoom & touch keyboard hygiene:
  const basePillInputIdx = chatCSS.indexOf('.pill-composer input {');
  const coarseAntiZoomIdx = chatCSS.indexOf('font-size: 16px;', basePillInputIdx);
  assert.ok(basePillInputIdx > 0 && coarseAntiZoomIdx > basePillInputIdx, 'iOS coarse-pointer .pill-composer input must override base font-size with 16px to prevent WKWebView auto-zoom');
  assert.ok(chatJS.includes('!coarsePointer.matches'), 'choiceDismiss must not auto-focus decline input on coarse-pointer touch devices');
  assert.ok(chatJS.includes("scrollIntoView({ block: 'center', behavior })"), 'focusing decline input must smoothly scroll into center view');
  assert.ok(chatJS.includes('blurDeclineReasonInput('), 'outside tap/click must blur focused decline reason input');

  // v9 MoMo Pebble Paper & Ink iMessage Tapback Redesign + Mac Bug #1/#3 contracts:
  assert.ok(!chatJS.includes('feedbackThumbUp'), 'v9: legacy bottom AI-toolbar thumbs-up button must be removed');
  assert.ok(!chatJS.includes('data-reply') && !chatJS.includes("t('回复')"), 'v9: floating action card must not render a fake reply button');
  for (const rid of ['thumbs_up', 'heart', 'thumbs_down', 'spark', 'smile']) {
    assert.ok(chatJS.includes(`'${rid}'`) || chatJS.includes(`${rid}:`), `v9: reaction ${rid} must be registered in chat.js`);
    assert.ok(chatCSS.includes(`[data-rid="${rid}"]`), `v9: reaction ${rid} duotone tint must be styled in chat.css`);
  }
  assert.ok(chatCSS.includes('.momo-tapback-chip') && chatCSS.includes('top: -11px;') && chatCSS.includes('right: 10px;'), 'v9: Pebble Tapback Chip positioned top-right');
  assert.ok(chatCSS.includes('.momo-float-stack') && chatCSS.includes('.momo-float-stack.flip-up') && chatCSS.includes('.turn.popover-open'), 'v9: zero-reflow split floating overlay with flip-up and stacking lift');
  assert.ok(chatCSS.includes('.react-slot:hover svg { transform: scale(1.22) translateY(-1px); }'), 'v9: hover zero-clipping scales only inner SVG, never the 34x34 circular slot');
  assert.ok(chatJS.includes("action.dataset.action === 'openReactionPopover'") && chatJS.includes("action.dataset.action === 'pickReaction'") && chatJS.includes("action.dataset.action === 'tapbackChip'") && chatJS.includes("action.dataset.action === 'popoverCopy'"), 'v9: side-trigger, reaction picker, chip toggle, and real copy actions wired');
  // Mac Bug #1: standalone choice card decline input must expand full width outside @media (pointer: coarse).
  const declineFullWidthRule = '.assistant .prose:has(.pill-composer) { width: 100%; }';
  const declineFullWidthIdx = chatCSS.indexOf(declineFullWidthRule);
  const declineCoarseMediaIdx = chatCSS.indexOf('@media (pointer: coarse)', basePillInputIdx);
  assert.ok(declineFullWidthIdx > 0 && declineFullWidthIdx < declineCoarseMediaIdx, 'Mac Bug #1: .assistant .prose:has(.pill-composer) must be in common scope before @media (pointer: coarse)');
  assert.ok(chatCSS.includes('.assistant-bubble-wrap:has(.pill-composer)'), 'Mac Bug #1: .assistant-bubble-wrap must also expand when containing .pill-composer');
  // Observation #3: binary choice card proceed must omit duplicate doneText matching spec.title.
  assert.ok(chatJS.includes("const omitDuplicate = spec.mode === 'binary' && (!rawSummary || rawSummary === titleText);"), 'Observation #3: binary card proceed omits duplicate title text');

  const multiChoice = core.parseChoiceSpec(JSON.stringify({
    topic: 'release',
    title: '要怎么处理这条待办？',
    multi: false,
    options: [
      { id: 'keep', label: '确认保留', detail: '下轮发布后再核对', reply: '确认保留这条待办' },
      { id: 'done', label: '直接标为完成', reply: '直接标为完成' }
    ]
  }));
  assert.equal(multiChoice.mode, 'choice');
  assert.equal(multiChoice.multi, false);
  assert.equal(multiChoice.submitLabel, '确认执行');
  assert.equal(multiChoice.dismissLabel, '先不用');
  assert.equal(multiChoice.doneSubmitBadge, '已确认');
  assert.equal(core.resolveChoiceCardKey(multiChoice, 1), 'card-1');

  const choiceProceed = core.buildChoiceDecisionPayload(multiChoice, {
    sessionID: 'main',
    messageID: 'assistant-2',
    cardKey: 'card-1',
    disposition: 'proceed',
    selectedIndices: [0]
  });
  assert.deepEqual(Array.from(choiceProceed.selectedOptionIDs), ['keep']);
  assert.deepEqual(Array.from(choiceProceed.selectedLabels), ['确认保留']);
  assert.deepEqual(Array.from(choiceProceed.unselectedLabels), ['直接标为完成']);
  assert.equal(choiceProceed.replyText, '确认保留这条待办');
  assert.equal(choiceProceed.sendReply, true);
});
test('memory note inline path matcher supports core preferences, learnings and nested markdown paths', () => {
  for (const valid of ['PROACTIVE_PREFERENCES.md', 'LEARNINGS.md', 'MEMORY.md', 'USER.md', 'BRIEFING.md', 'projects/momo/plan.md', 'topics/语音.md', 'people/张三.md', 'journal/2026-12-14.md']) {
    assert.equal(core.isMemoryNotePath(valid), true, valid);
  }
  for (const invalid of ['', 'plain.md', '../MEMORY.md', './projects/a.md', '/etc/passwd.md', 'projects//a.md', 'projects/a b.md', 'projects/a.txt']) {
    assert.equal(core.isMemoryNotePath(invalid), false, invalid);
  }
  for (const reaction of ['thumbs_up', 'heart', 'thumbs_down', 'spark', 'smile']) {
    const turns = core.turns([{
      id: `assistant-${reaction}`,
      turnID: `run-${reaction}`,
      role: 'assistant',
      state: 'complete',
      reaction,
      blocks: [{ id: `b-${reaction}`, type: 'text', text: '已记录' }]
    }]);
    assert.equal(turns[0].reaction, reaction);
  }
});
test('marked.js + parseChoiceSpec ignore nested/indented example fences and non-card JSON when assigning card order', () => {
  const iso = vm.createContext({ Intl, console });
  vm.runInContext(fs.readFileSync(path.join(web, 'vendor/marked.js'), 'utf8'), iso, { filename: 'vendor/marked.js' });
  const escape = text => text.replace(/[&<>"']/g, c => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[c]));
  iso.marked.use({ renderer: { html(token) { return escape(token.text); } } });

  function extractRenderedCards(markdown) {
    const html = iso.marked.parse(markdown);
    const re = /<pre><code class="language-momo-choices">([\s\S]*?)<\/code><\/pre>/g;
    const decode = s => s
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'")
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&amp;/g, '&');
    const cards = [];
    let match;
    while ((match = re.exec(html)) !== null) {
      const spec = core.parseChoiceSpec(decode(match[1]));
      if (spec) cards.push(spec);
    }
    return cards;
  }

  const realCard = '{"title":"Confirm","options":[{"label":"Allow","reply":"yes"}]}';
  const outerFourTicks = [
    '````markdown',
    '```momo-choices',
    '{"title":"Example","options":[{"label":"Demo","reply":"demo"}]}',
    '```',
    '````',
    '',
    '```momo-choices',
    realCard,
    '```',
  ].join('\n');
  const outerCards = extractRenderedCards(outerFourTicks);
  assert.equal(outerCards.length, 1, 'Outer 4-backtick block must hide inner momo-choices example');
  assert.equal(outerCards[0].title, 'Confirm');

  const indentedCode = [
    '    ```momo-choices',
    '    {"title":"Indented","options":[{"label":"Demo","reply":"demo"}]}',
    '    ```',
    '',
    '```momo-choices',
    realCard,
    '```',
  ].join('\n');
  const indentedCards = extractRenderedCards(indentedCode);
  assert.equal(indentedCards.length, 1, '4-space indented code block must not count as a momo-choices card');
  assert.equal(indentedCards[0].title, 'Confirm');

  const tildeFence = '~~~momo-choices\n' + realCard + '\n~~~';
  const tildeCards = extractRenderedCards(tildeFence);
  assert.equal(tildeCards.length, 1, 'CommonMark tilde fence must render as momo-choices');
  assert.equal(tildeCards[0].title, 'Confirm');

  const nonCardBeforeReal = [
    '```momo-choices',
    '{"not_a_card": true}',
    '```',
    '',
    '```momo-choices',
    realCard,
    '```',
  ].join('\n');
  const validCards = extractRenderedCards(nonCardBeforeReal);
  assert.equal(validCards.length, 1, 'Invalid non-card JSON must not shift valid card index');
  assert.equal(validCards[0].title, 'Confirm');

  const blockquotedCard = [
    '> ```momo-choices',
    '> {"id":"action-confirm-0123456789ab","kind":"action_confirm","title":"Host Confirm","options":[{"label":"Allow","reply":"yes"}]}',
    '> ```',
  ].join('\n');
  const bqCards = extractRenderedCards(blockquotedCard);
  assert.equal(bqCards.length, 1, 'Blockquoted momo-choices renders as card-0 in marked.js');
  assert.equal(bqCards[0].kind, 'action_confirm');
  assert.equal(core.resolveChoiceCardKey(bqCards[0], 0), 'action-confirm-0123456789ab');
});
test('collectBubbleRegions reports tapback chipRect and setBubbleHidden hides both bubble and tapback chip', () => {
  const chatJS = fs.readFileSync(path.join(web, 'chat.js'), 'utf8');
  const chatCSS = fs.readFileSync(path.join(web, 'chat.css'), 'utf8');

  assert.ok(chatCSS.includes('[data-context-hidden="true"] { opacity: 0 !important; visibility: hidden !important; }'),
    'chat.css must hide data-context-hidden elements with opacity: 0 and visibility: hidden');
  assert.ok(chatJS.includes('const chipRect = measureTapbackChipRect(bubble, docRect.left, docRect.top);'),
    'pointerdown pressedBubble must also report chipRect so fast iOS long-press includes the floating chip');
  assert.ok(chatJS.includes('item.chipRect ? [Math.round(item.chipRect.x)'),
    'flushBubbleRegions signature must include chipRect so adding/removing a reaction flushes updated bounds');

  function extractFunction(src, name) {
    const start = src.indexOf(`function ${name}(`);
    assert.ok(start >= 0, `missing function ${name} in chat.js`);
    let i = src.indexOf('{', start);
    assert.ok(i >= 0, `missing body for ${name}`);
    let depth = 0;
    for (; i < src.length; i++) {
      const ch = src[i];
      if (ch === '{') depth++;
      else if (ch === '}') {
        depth--;
        if (depth === 0) return src.slice(start, i + 1);
      }
    }
    throw new Error(`unterminated function ${name}`);
  }

  function makeFakeNode({ bubbleId, messageId, copyText, isUser = false, rect, chip = null }) {
    const attrs = new Map();
    const wrap = isUser ? null : {
      querySelector(sel) { return sel === '.momo-tapback-chip' ? chip : null; }
    };
    return {
      dataset: { bubbleId, messageId, copyText },
      classList: { contains(cls) { return cls === 'user-bubble' ? isUser : false; } },
      getBoundingClientRect() { return rect; },
      querySelectorAll() { return []; },
      closest(sel) { return sel === '.assistant-bubble-wrap' ? wrap : null; },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      removeAttribute(k) { attrs.delete(k); },
      getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; }
    };
  }

  function makeFakeChip(rect, hidden = false) {
    const attrs = new Map();
    return {
      hidden,
      getBoundingClientRect() { return rect; },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      removeAttribute(k) { attrs.delete(k); },
      getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; }
    };
  }

  const visibleChip = makeFakeChip({ left: 315, top: 259, right: 344, bottom: 284, width: 29, height: 25 });
  const hiddenChip = makeFakeChip({ left: 315, top: 500, right: 344, bottom: 525, width: 29, height: 25 }, true);
  const bubbleWithChip = makeFakeNode({
    bubbleId: 'm2:reply:body',
    messageId: 'm2',
    copyText: '周三下午空闲',
    rect: { left: 28, top: 270, right: 354, bottom: 490, width: 326, height: 220 },
    chip: visibleChip
  });
  const bubbleWithoutChip = makeFakeNode({
    bubbleId: 'm3:reply:body',
    messageId: 'm3',
    copyText: '无角标消息',
    rect: { left: 28, top: 511, right: 300, bottom: 580, width: 272, height: 69 },
    chip: hiddenChip
  });
  const userBubble = makeFakeNode({
    bubbleId: 'u1:user',
    messageId: '',
    copyText: '核对周三周会',
    isUser: true,
    rect: { left: 120, top: 180, right: 360, bottom: 224, width: 240, height: 44 }
  });
  const nodesById = new Map([
    [bubbleWithChip.dataset.bubbleId, bubbleWithChip],
    [bubbleWithoutChip.dataset.bubbleId, bubbleWithoutChip],
    [userBubble.dataset.bubbleId, userBubble]
  ]);
  const fakeRows = [
    { getBoundingClientRect: () => ({ top: 180, bottom: 224 }), querySelectorAll: () => [userBubble] },
    { getBoundingClientRect: () => ({ top: 259, bottom: 490 }), querySelectorAll: () => [bubbleWithChip] },
    { getBoundingClientRect: () => ({ top: 511, bottom: 580 }), querySelectorAll: () => [bubbleWithoutChip] }
  ];
  const harness = vm.createContext({
    latest: { sessionID: 'test' },
    window: { innerHeight: 844 },
    document: { documentElement: { getBoundingClientRect: () => ({ left: 0, top: -120 }) } },
    CSS: { escape: s => s },
    root: {
      children: fakeRows,
      querySelector(sel) {
        const m = /^\[data-bubble-id="(.+)"\]$/.exec(sel);
        return m ? (nodesById.get(m[1]) || null) : null;
      }
    },
    firstVisibleTurnIndex: () => 0
  });
  const snippet = [
    extractFunction(chatJS, 'measureTapbackChipRect'),
    extractFunction(chatJS, 'collectBubbleRegions'),
    extractFunction(chatJS, 'setBubbleHidden'),
    '({ collectBubbleRegions, setBubbleHidden })'
  ].join('\n');
  const { collectBubbleRegions, setBubbleHidden } = vm.runInContext(snippet, harness, { filename: 'chat-bubble-harness.js' });

  const regions = collectBubbleRegions();
  assert.equal(regions.length, 3);
  assert.equal(regions[0].chipRect, null, 'User bubble never reports chipRect');
  assert.deepEqual({ ...regions[1].chipRect }, {
    x: 313,
    y: 257,
    docX: 313,
    docY: 377,
    w: 33,
    h: 29
  }, 'Assistant bubble with visible tapback chip reports viewport & doc chipRect with 2px paper-ring padding');
  assert.equal(regions[2].chipRect, null, 'Hidden tapback chip must not report chipRect');

  setBubbleHidden('m2:reply:body', true);
  assert.equal(bubbleWithChip.getAttribute('data-context-hidden'), 'true');
  assert.equal(visibleChip.getAttribute('data-context-hidden'), 'true',
    'setBubbleHidden(true) must hide sibling .momo-tapback-chip alongside .prose');

  setBubbleHidden('m2:reply:body', false);
  assert.equal(bubbleWithChip.getAttribute('data-context-hidden'), null);
  assert.equal(visibleChip.getAttribute('data-context-hidden'), null,
    'setBubbleHidden(false) must restore both .prose and sibling .momo-tapback-chip');
});

test('NB2: multi-message assistant turns preserve per-part messageID, messageState, and reaction attribution', () => {
  const result = core.turns([
    {
      id: 'm1',
      turnID: 'run-42',
      role: 'assistant',
      state: 'complete',
      reaction: 'thumbs_up',
      blocks: [{ id: 'm1:t', type: 'text', text: '正在帮你查明天的日程…' }]
    },
    {
      id: 'm2',
      turnID: 'run-42',
      role: 'assistant',
      state: 'complete',
      reaction: null,
      blocks: [{ id: 'm2:t', type: 'text', text: '明天 17:00 有产品评审。' }]
    }
  ]);
  assert.equal(result.length, 1, 'Same turnID merges into one assistant turn');
  assert.equal(result[0].parts.length, 2, 'Both interim m1 and final m2 remain distinct prose parts');
  assert.equal(result[0].parts[0].messageID, 'm1');
  assert.equal(result[0].parts[0].messageState, 'complete');
  assert.equal(result[0].parts[0].reaction, 'thumbs_up', 'm1 reaction must survive after m2 lands');
  assert.equal(result[0].parts[1].messageID, 'm2');
  assert.equal(result[0].parts[1].messageState, 'complete');
  assert.equal(result[0].parts[1].reaction, null);

  // Also verify chat.js binds piece.node.dataset.messageId to part.messageID (not turn.messageID)
  // and toggles .has-pill-composer for older Android WebViews (NB5).
  const chatJS = fs.readFileSync(path.join(web, 'chat.js'), 'utf8');
  const chatCSS = fs.readFileSync(path.join(web, 'chat.css'), 'utf8');
  assert.ok(chatJS.includes('const partMessageID = String(part.messageID || turn.messageID || \'\');'));
  assert.ok(chatJS.includes('piece.node.dataset.messageId = partMessageID;'));
  assert.ok(chatJS.includes('view.feedbackPieces = feedbackPieces;'));
  assert.ok(chatJS.includes('syncPillComposerClasses(card)'));
  assert.ok(chatCSS.includes('.assistant-bubble-wrap.has-pill-composer {'));
  assert.ok(chatCSS.includes('.assistant .prose.has-pill-composer { width: 100%; }'));
});

test('focusNotification arms guarded message entry scroll on iOS and Android chat.js', () => {
  const vm = require('node:vm');
  function extractFunction(src, name) {
    const start = src.indexOf(`function ${name}(`);
    assert.ok(start >= 0, `missing function ${name}`);
    let i = src.indexOf('{', start);
    assert.ok(i >= 0, `missing body for ${name}`);
    let depth = 0;
    for (; i < src.length; i++) {
      const ch = src[i];
      if (ch === '{') depth++;
      else if (ch === '}') {
        depth--;
        if (depth === 0) return src.slice(start, i + 1);
      }
    }
    throw new Error(`unterminated function ${name}`);
  }
  const files = [
    path.join(web, 'chat.js'),
    path.join(__dirname, '../../Apps/AndroidApp/app/src/main/assets/chat/chat.js')
  ];
  for (const filePath of files) {
    const src = fs.readFileSync(filePath, 'utf8');
    const guardedCalls = [];
    const immediateScrolls = [];
    const harness = vm.createContext({
      focusedRequest: null,
      openingChat: true,
      pin: { pinned: true, top: 0 },
      scrollY: 0,
      messageAnchor: id => (id === 'msg-1778' ? { getBoundingClientRect: () => ({ top: 1200 }) } : null),
      cancelScrollIntent: () => {},
      armEntryGuard: (kind, id) => { guardedCalls.push({ kind, id }); },
      internalScrollTo: top => { immediateScrolls.push(top); },
      maximumScrollTop: () => 2000,
      headerInset: () => 60,
      scheduleReadingPosition: () => {}
    });
    const snippet = [
      extractFunction(src, 'showMessage'),
      extractFunction(src, 'focusNotification'),
      '({ focusNotification, getState: () => ({ focusedRequest, openingChat }) })'
    ].join('\n');
    const api = vm.runInContext(snippet, harness, { filename: path.basename(filePath) });
    api.focusNotification({ requestID: 'req-1778', messageID: 'msg-1778' });
    assert.equal(api.getState().focusedRequest, 'req-1778', `${filePath}: focusedRequest must record handled requestID`);
    assert.equal(api.getState().openingChat, false, `${filePath}: focusNotification must clear openingChat`);
    assert.deepEqual(guardedCalls, [{ kind: 'message', id: 'msg-1778' }],
      `${filePath}: focusNotification must use guardEntry=true (armEntryGuard) so cold/late WebKit layout and native scrollView sync never clamp the new message off-screen`);
    assert.equal(immediateScrolls.length, 0,
      `${filePath}: focusNotification must delegate scroll placement to armEntryGuard instead of one-shot unguarded internalScrollTo`);
  }
});
console.log(`${passed} renderer core tests passed`);
