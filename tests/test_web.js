'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const {createHash}=require('node:crypto');
const root=path.join(__dirname,'..');
const saved=JSON.parse(fs.readFileSync(path.join(root,'web/data.json'),'utf8'));
test('asset URLs change with their contents so cached old code cannot outlive new HTML',()=>{
  const html=fs.readFileSync(path.join(root,'web/index.html'),'utf8');
  for(const name of ['app.js','styles.css']){
    const version=createHash('sha256').update(fs.readFileSync(path.join(root,'web',name))).digest('hex').slice(0,12);
    assert.ok(html.includes(`${name}?v=${version}"`),`${name} URL must use its current content hash`);
  }
});
function runtime(payload=saved,fetcher=()=>new Promise(()=>{}),zone){
  const nodes=new Map();
  let tickFreshness;
  const node=id=>{if(!nodes.has(id))nodes.set(id,{disabled:false,attributes:{},addEventListener(){},setAttribute(name,value){this.attributes[name]=String(value);}});return nodes.get(id);};
  const browserIntl=zone?{NumberFormat:Intl.NumberFormat,DateTimeFormat:function(locale,options){return new Intl.DateTimeFormat(locale,{timeZone:zone,...options});}}:Intl;
  const context=vm.createContext({Intl:browserIntl,Date,Map,Set,console,fixture:structuredClone(payload),setInterval:(fn,ms)=>{if(ms===60000)tickFreshness=fn;return 0;},requestAnimationFrame:fn=>fn(),document:{getElementById:node,querySelectorAll:()=>[],addEventListener(){}},fetch:fetcher});
  vm.runInContext(fs.readFileSync(path.join(root,'web/app.js'),'utf8'),context);
  vm.runInContext('data=fixture',context);
  return {context,run:code=>vm.runInContext(code,context),node,tickFreshness:()=>tickFreshness()};
}
test('saved export passes browser validation before it can replace the current view',()=>{
  assert.equal(runtime().run('validPayload(data)===data'),true);
});
function withSupplement(){
  const payload=structuredClone(saved);
  payload.timezone='UTC';
  payload.supplemental_daily=[{date:'2026-01-01',total:12345}];
  return payload;
}
test('supplemental totals appear in dated Codex usage without inventing a breakdown',()=>{
  const app=runtime(withSupplement());
  assert.equal(app.run('validPayload(data)===data'),true);
  const base=saved.providers.codex.totals;
  app.run("platform='codex'");
  assert.equal(app.run("dailyRows().get('2026-01-01').total"),12345);
  assert.equal(app.run('selectedTotals().total'),base.total+12345);
  for(const key of ['fresh_input','cache_read','cache_write','output'])assert.equal(app.run(`selectedTotals().${key}`),base[key]);
  assert.equal(app.run('selectedTotals().total-[...dailyRows().values()].reduce((sum,row)=>sum+row.total,0)'),0);
  app.run("platform='all'");
  assert.equal(app.run('selectedTotals().total'),saved.totals.total+12345);
  app.run("platform='antigravity'");
  assert.equal(app.run("dailyRows().has('2026-01-01')"),false);
  assert.equal(app.run('selectedTotals().total'),saved.providers.antigravity.totals.total);
  const shared=withSupplement();
  const other=shared.daily.find(r=>r.platform==='antigravity'&&!shared.daily.some(s=>s.platform==='codex'&&s.date===r.date));
  shared.supplemental_daily[0].date=other.date;
  const combined=runtime(shared);
  assert.equal(combined.run('validPayload(data)===data'),true);
  assert.equal(combined.run(`dailyRows().get('${other.date}').total`),other.total+12345);
  assert.equal(combined.run('selectedTotals().total-[...dailyRows().values()].reduce((sum,row)=>sum+row.total,0)'),shared.quality.undated_totals.total);
});
test('supplements reject overlap, incomplete days, unsafe data and ambiguous local coverage',()=>{
  for(const mutate of [
    p=>{p.timezone='Europe/Warsaw';},
    p=>{p.supplemental_daily={};},
    p=>{p.supplemental_daily[0].date='2026-02-30';},
    p=>{p.supplemental_daily[0].date='9999-12-31';},
    p=>{p.supplemental_daily[0].date=p.daily.find(r=>r.platform==='codex').date;},
    p=>{p.supplemental_daily.push({...p.supplemental_daily[0]});},
    p=>{p.supplemental_daily[0].total=0;},
    p=>{p.supplemental_daily[0].total=Number.MAX_SAFE_INTEGER;},
    p=>{p.supplemental_daily[0].account='private';},
    p=>{p.supplemental_daily[0].date=p.generated_at.slice(0,10);},
    p=>{p.providers.codex.last_successful_cutoff='2026-01-01T23:59:59Z';},
    p=>{p.providers.codex.last_successful_cutoff=null;p.providers.codex.execution_status='partial';},
    p=>{p.providers.codex.undated_events=1;},
    p=>{p.quality.conflicted_events=1;},
  ]){
    const payload=withSupplement();mutate(payload);
    assert.throws(()=>runtime(payload).run('validPayload(data)'),/Invalid aggregate data/);
  }
  const boundary=withSupplement();boundary.providers.codex.last_successful_cutoff='2026-01-02T00:00:00Z';
  assert.equal(runtime(boundary).run('validPayload(data)===data'),true);
});
function withAgentMetrics(source=saved){
  const payload=structuredClone(source);
  // These scenarios pin a historical clock independently of later reports.
  delete payload.supplemental_daily;
  // Pin the comparison's successful read; latest cutoffs still cover saved daily rows.
  for(const provider of Object.values(payload.providers)){
    provider.last_successful_cutoff='2026-10-23T09:25:47Z';
  }
  payload.generated_at='2026-10-23T09:30:00Z';
  payload.agents={
    codex:{count:1731,observed_at:'2026-10-23T09:29:47.000000Z',cutoff:'2026-10-23T09:25:47Z',execution_status:'complete',conflicted_sessions:0},
    antigravity:{count:703,observed_at:'2026-10-23T09:29:47Z',cutoff:null,execution_status:'partial',conflicted_sessions:2},
  };
  return payload;
}
test('agent scenarios stay deterministic when daily exports advance',()=>{
  for(const day of ['2026-10-24','2026-10-25','2027-01-01']){
    const rolling=structuredClone(saved);
    for(const provider of Object.values(rolling.providers)){
      provider.latest_cutoff=provider.last_successful_cutoff=`${day}T08:00:00Z`;
    }
    const scenario=withAgentMetrics(rolling);
    const app=runtime(scenario);app.run('renderAgentStats()');
    assert.equal(app.node('codex-agent-meta').hidden,true);
    assert.equal(app.node('antigravity-agent-meta').textContent,'Partial data · 2 conflicts excluded');
    assert.equal(rolling.providers.codex.latest_cutoff,`${day}T08:00:00Z`);
    assert.equal(rolling.providers.codex.last_successful_cutoff,`${day}T08:00:00Z`);
  }
});
test('legacy exports without agent observations remain valid and agent fields stay provider-scoped',()=>{
  const legacy=structuredClone(saved);delete legacy.agents;
  assert.equal(runtime(legacy).run('validPayload(data)===data'),true);
  assert.equal(runtime(withAgentMetrics()).run('validPayload(data)===data'),true);
});
test('agent observations require exact keys, integer-or-null counts, UTC timestamps, and provider cutoff semantics',()=>{
  for(const mutate of [
    p=>{p.agents.extra={};},
    p=>{delete p.agents.codex.count;},
    p=>{p.agents.codex.extra=false;},
    p=>{p.agents.codex.count='1,731';},
    p=>{p.agents.codex.conflicted_sessions=-1;},
    p=>{p.agents.codex.observed_at='2026-10-23T09:29:47+00:00';},
    p=>{p.agents.codex.observed_at='2026-02-30T09:29:47Z';},
    p=>{p.agents.codex.cutoff=null;},
    p=>{p.agents.codex.cutoff='2026-10-23T09:30:00Z';},
    p=>{p.generated_at='2026-10-23T09:29:46Z';},
    p=>{p.agents.antigravity.cutoff='2026-10-23T09:29:47Z';},
    p=>{p.agents.codex.execution_status='unknown';},
    p=>{p.agents.antigravity.execution_status='unobserved';},
    p=>{p.agents.codex.count=null;},
    p=>{p.agents.codex.execution_status='partial';p.agents.codex.count=null;},
  ]){
    const payload=withAgentMetrics();mutate(payload);
    assert.throws(()=>runtime(payload).run('validPayload(data)'),/Invalid aggregate data/);
  }
  const unobserved=withAgentMetrics();
  unobserved.agents.antigravity={count:null,observed_at:null,cutoff:null,execution_status:'unobserved',conflicted_sessions:0};
  assert.equal(runtime(unobserved).run('validPayload(data)===data'),true);
  const partialRetained=withAgentMetrics();partialRetained.agents.codex.execution_status='partial';
  assert.equal(runtime(partialRetained).run('validPayload(data)===data'),true);
  const partialBeforeFirstRead=withAgentMetrics();
  partialBeforeFirstRead.agents.codex={count:null,observed_at:null,cutoff:null,execution_status:'partial',conflicted_sessions:0};
  assert.equal(runtime(partialBeforeFirstRead).run('validPayload(data)===data'),true);
});
test('agent metrics display exact values, their own observation time, and provider filtering',()=>{
  const app=runtime(withAgentMetrics());
  app.run("data=fixture;platform='all';$('range').value='30';renderAgentStats()");
  assert.equal(app.node('agent-stats').hidden,false);
  assert.equal(app.node('codex-agent-count').textContent,'1,731');
  assert.equal(app.node('antigravity-agent-count').textContent,'703');
  assert.equal(app.node('codex-agent-meta').hidden,true);
  assert.equal(app.node('codex-agent-meta').textContent,'');
  assert.ok(app.node('codex-agent-count').title.includes(app.run('timeText(data.agents.codex.observed_at)')));
  assert.ok(app.node('codex-agent-detail').textContent.includes(app.run('timeText(data.agents.codex.cutoff)')));
  assert.equal(app.node('agent-details').hidden,false);
  assert.equal(app.node('antigravity-agent-meta').textContent,'Partial data · 2 conflicts excluded');
  app.run("$('range').value='365';renderAgentStats()");
  assert.equal(app.node('codex-agent-count').textContent,'1,731');
  app.run("platform='codex';renderAgentStats()");
  assert.equal(app.node('codex-agent-stat').hidden,false);
  assert.equal(app.node('antigravity-agent-stat').hidden,true);
  app.run("platform='antigravity';renderAgentStats()");
  assert.equal(app.node('codex-agent-stat').hidden,true);
  assert.equal(app.node('antigravity-agent-stat').hidden,false);
});
test('absent agent metrics hide the row and null counts render as unknown rather than zero',()=>{
  const legacy=structuredClone(saved);delete legacy.agents;
  const app=runtime(legacy);
  app.run('data=fixture;renderAgentStats()');
  assert.equal(app.node('agent-stats').hidden,true);
  const metrics=withAgentMetrics();metrics.agents.antigravity={count:null,observed_at:null,cutoff:null,execution_status:'partial',conflicted_sessions:0};
  const observed=runtime(metrics);
  observed.run('data=fixture;renderAgentStats()');
  assert.equal(observed.node('antigravity-agent-count').textContent,'—');
  assert.equal(observed.node('antigravity-agent-meta').textContent,'Partial data · unavailable');
  assert.match(observed.node('antigravity-agent-detail').textContent,/no usable observation yet/);
});
test('routine agent dates stay in details while older independent snapshots remain visible',()=>{
  const payload=withAgentMetrics();
  payload.agents.antigravity.execution_status='complete';payload.agents.antigravity.conflicted_sessions=0;
  const app=runtime(payload);app.run('renderAgentStats()');
  for(const name of ['codex','antigravity'])assert.equal(app.node(`${name}-agent-meta`).hidden,true);
  app.run("data.agents.codex.observed_at='2026-10-22T09:29:47Z';data.agents.codex.cutoff='2026-10-22T09:25:47Z';renderAgentStats()");
  assert.equal(app.node('codex-agent-meta').textContent,'Older snapshot');
  assert.equal(app.node('codex-agent-meta').hidden,false);
  app.run("data.agents.codex.observed_at='2026-10-23T09:29:47Z';data.agents.codex.cutoff='2026-10-23T09:25:47Z';renderAgentStats()");
  assert.equal(app.node('codex-agent-meta').hidden,true);
  app.run("platform='antigravity';renderAgentStats()");
  assert.equal(app.node('codex-agent-detail').hidden,true);
  assert.equal(app.node('antigravity-agent-detail').hidden,false);
});
test('malformed agent reload preserves the previous assigned data and displayed count',async()=>{
  const good=withAgentMetrics();
  const malformed=withAgentMetrics();malformed.agents.codex.cutoff=null;
  let requests=0;
  const app=runtime(good,()=>++requests===1?new Promise(()=>{}):Promise.resolve({ok:true,json:async()=>malformed}));
  app.node('main-count').textContent='previous view';
  await app.run('load()');
  assert.equal(app.run('data===fixture'),true);
  assert.equal(app.node('main-count').textContent,'previous view');
  assert.equal(app.node('load-state').className,'load-state error');
});
test('completed-day window follows the saved cutoff in its timezone, across DST',()=>{
  const app=runtime();
  assert.equal(app.run("localDay('2026-10-24T22:30:00Z','Europe/Warsaw')"),'2026-10-25');
  assert.equal(app.run("localDay('2026-10-25T23:30:00Z','Europe/Warsaw')"),'2026-10-26');
  app.run("data.timezone='Europe/Warsaw';data.providers.codex.latest_cutoff='2026-10-21T22:30:00Z'; platform='codex'");
  assert.equal(app.run('windowEnd()'),'2026-10-22');
  assert.equal(app.run('recentActivity(dailyRows()).end'),'2026-10-21');
  assert.equal(app.run('recentActivity(dailyRows()).start'),'2026-09-22');
});
test('provider filter uses its own saved read, not last activity or current time',()=>{
  const app=runtime();
  app.run("data.providers.codex.latest_cutoff='2026-10-22T13:00:00Z';data.providers.antigravity.latest_cutoff='2026-10-18T13:00:00Z';platform='antigravity'");
  assert.equal(app.run('windowEnd()'),'2026-10-18');
  assert.equal(app.run('recentActivity(dailyRows()).end'),'2026-10-17');
  app.run("platform='all'");
  assert.equal(app.run('windowEnd()'),'2026-10-22');
});
test('zero-token recorded events count as a recorded day; absent rows remain absent',()=>{
  const app=runtime();
  app.run("data.daily=[{date:'2026-10-20',platform:'codex',total:0,events:1}];data.providers.codex.latest_cutoff='2026-10-22T13:00:00Z';platform='codex'");
  assert.equal(app.run('recentActivity(dailyRows()).days'),1);
  assert.equal(app.run("dailyRows().has('2026-10-21')"),false);
  assert.equal(app.run("dailyRows().get('2026-10-20').observed.includes('antigravity')"),false);
});
test('day details distinguish an absent record from an observed zero',()=>{
  const app=runtime();
  app.run("data.daily=[{date:'2026-10-20',platform:'codex',total:0,events:1}]; data.providers.codex.latest_cutoff='2026-10-22T13:00:00Z'; platform='codex'; plotted=['2026-10-20','2026-10-21']; showDay('2026-10-20',dailyRows())");
  assert.equal(app.node('selected-total').textContent,'0 recorded tokens');
  app.run("showDay('2026-10-21',dailyRows())");
  assert.equal(app.node('selected-total').textContent,'No saved record for this UTC day');
  assert.equal(app.node('selected-date').textContent,'21 Oct 2026 · UTC');
});
test('no saved source read gives an unknown recent-use statistic',()=>{
  const app=runtime();
  app.run('data.providers.codex.latest_cutoff=null;data.providers.antigravity.latest_cutoff=null');
  assert.equal(app.run('recentActivity(dailyRows())'),null);
});
test('freshness uses calendar days in the dataset timezone, including DST',()=>{
  const app=runtime();
  for(const [cutoff,now,expected] of [
    ['2026-10-22T22:30:00Z','2026-10-23T08:00:00Z','Updated today'],
    ['2026-10-22T21:59:00Z','2026-10-22T22:01:00Z','Updated yesterday'],
    ['2026-10-24T22:30:00Z','2026-10-25T23:30:00Z','Updated yesterday'],
    ['2026-03-28T23:30:00Z','2026-03-29T22:30:00Z','Updated yesterday'],
    ['2026-10-20T13:00:00Z','2026-10-23T08:00:00Z','Updated 3 days ago'],
    ['2026-10-23T12:00:00Z','2026-10-23T08:00:00Z','Source read time is in the future'],
  ])assert.equal(app.run(`relativeReadTime('${cutoff}',new Date('${now}'),'Europe/Warsaw')`),expected);
});
test('new exports and failed attempts do not make old provider data appear fresh',()=>{
  const app=runtime();
  app.run("data.generated_at='2026-10-23T08:00:00Z';data.providers.codex.last_successful_cutoff='2026-10-20T13:00:00Z';data.providers.codex.latest_cutoff='2026-10-23T07:00:00Z';data.providers.codex.execution_status='partial';data.providers.antigravity.last_successful_cutoff='2026-10-22T13:00:00Z'");
  assert.equal(app.run("freshnessSummary(new Date('2026-10-23T08:00:00Z'))"),'Updated 3 days ago');
  app.run("platform='antigravity'");
  assert.equal(app.run("freshnessSummary(new Date('2026-10-23T08:00:00Z'))"),'Updated yesterday');
});
test('unobserved and never-successful sources have no invented update date',()=>{
  const app=runtime();
  app.run("data.providers.codex.last_successful_cutoff=null;data.providers.codex.execution_status='partial';platform='codex'");
  assert.equal(app.run('freshnessSummary()'),'No successful source read yet');
  app.run("platform='all';data.providers.antigravity.last_successful_cutoff='2026-10-22T13:00:00Z'");
  assert.equal(app.run('freshnessSummary()'),'Some sources have no successful read yet');
});
test('malformed reload exports fail before data assignment or rendering',()=>{
  for(const mutate of [
    p=>{p.timezone='Invalid/Zone';},
    p=>{delete p.timezone;},
    p=>{p.daily[0].date='2026-02-30';},
    p=>{p.daily.push(p.daily[0]);},
    p=>{delete p.providers.codex.totals.output;},
    p=>{p.providers.codex.latest_cutoff='invalid';},
    p=>{p.quality.undated_totals.total++;},
    p=>{p.totals.total++;},
    p=>{p.providers.codex.execution_status='invented';},
    p=>{p.providers.codex.events--;p.providers.antigravity.events++;},
    p=>{p.quality.coverage_status='qualified';},
  ]){
    const payload=structuredClone(saved);mutate(payload);
    assert.throws(()=>runtime(payload).run('validPayload(data)'),/Invalid aggregate data/);
  }
});

test('history visibility diagnostics retain missingness and reject private or impossible claims',()=>{
  const value=structuredClone(saved);
  value.history_audit={codex:{retained_events_not_in_latest:1,retained_tokens_not_in_latest:120},antigravity:{retained_events_not_in_latest:0,retained_tokens_not_in_latest:0}};
  value.providers.codex.coverage_status='partial';value.quality.coverage_status='partial';
  assert.equal(runtime(value).run('validPayload(data)===data'),true);
  for(const mutate of [p=>p.history_audit.codex.account='private',p=>p.history_audit.codex.retained_events_not_in_latest=-1,p=>p.history_audit.codex.retained_tokens_not_in_latest=p.totals.total+1,p=>p.providers.codex.coverage_status='qualified']){
    const bad=structuredClone(value);mutate(bad);assert.throws(()=>runtime(bad).run('validPayload(data)'),/Invalid aggregate data/);
  }
});
test('visible freshness includes precise oldest successful read rather than export time',()=>{
  const app=runtime();
  app.run("data.providers.codex.last_successful_cutoff='2026-11-09T08:16:21Z';data.providers.antigravity.last_successful_cutoff='2026-11-10T09:00:00Z';renderFreshness()");
  assert.match(app.node('collected-label').textContent,/through/);
  assert.ok(app.node('collected-label').textContent.includes(app.run("timeText('2026-11-09T08:16:21Z')")));
});

test('travelling changes the visitor read time but never dataset dates, totals or missing-day meaning',()=>{
  const results=[];
  for(const zone of ['Europe/Warsaw','America/Los_Angeles','Asia/Tokyo','Pacific/Kiritimati']) {
    const app=runtime(saved,undefined,zone);
    app.run("data.timezone='UTC'; data.providers.codex.latest_cutoff='2026-10-23T22:35:02Z'; platform='codex'; plotted=['2026-10-23','2026-10-24']; showDay('2026-10-24',dailyRows())");
    results.push(app.run('JSON.stringify({rows:[...dailyRows()],total:selectedTotals().total,end:windowEnd(),basis:dayBasisText()})'));
    assert.equal(app.node('selected-date').textContent,'24 Oct 2026 · UTC');
    assert.equal(app.node('selected-total').textContent,'No saved record for this UTC day');
    assert.ok(app.run("visitorTimeText('2026-10-23T22:35:02Z')").includes(`(${zone})`));
  }
  assert.equal(new Set(results).size,1);
});
test('visitor read time uses the date-specific daylight-saving offset and handles midnight',()=>{
  const app=runtime();
  assert.match(app.run("visitorTimeText('2026-10-23T22:35:02Z','Europe/Warsaw')"),/24 Oct 2026.*00:35:02.*GMT\+2/);
  assert.match(app.run("visitorTimeText('2026-10-25T22:35:02Z','Europe/Warsaw')"),/25 Oct 2026.*23:35:02.*GMT\+1/);
  assert.match(app.run("visitorTimeText('2026-03-29T01:30:00Z','Europe/Warsaw')"),/03:30:00.*GMT\+2/);
  assert.match(app.run("visitorTimeText('2026-10-23T22:35:02Z','Invalid/Zone')"),/UTC.*local time unavailable/);
});
test('freshness labels separate dataset clock from visitor clock and hide local time without a complete read',()=>{
  const app=runtime(saved,undefined,'Asia/Tokyo');
  app.run("renderFreshness()");
  assert.match(app.node('collected-label').textContent,/\(UTC\).*through.*UTC/);
  assert.match(app.node('local-read-time').textContent,/Oldest successful source read in your time:.*Asia\/Tokyo/);
  app.run('data.providers.codex.latest_cutoff=null;data.providers.codex.last_successful_cutoff=null;renderFreshness()');
  assert.equal(app.node('local-read-time').hidden,true);
  assert.equal(app.node('local-read-time').textContent,'');
});

test('fresh report and partial provider read are distinct from the last successful read',()=>{
  const data=structuredClone(saved);
  data.timezone='UTC';
  data.generated_at='2026-12-26T13:34:19Z';
  Object.assign(data.providers.codex,{execution_status:'complete',latest_cutoff:'2026-12-26T12:53:11Z',last_successful_cutoff:'2026-12-26T12:53:11Z'});
  Object.assign(data.providers.antigravity,{execution_status:'partial',latest_cutoff:'2026-12-26T12:53:11Z',last_successful_cutoff:'2026-11-19T09:06:19Z'});
  const app=runtime(data);
  const original=app.run('JSON.stringify(selectedTotals())');
  app.run('renderFreshness()');
  assert.match(app.node('report-generated').textContent,/Report generated .*26 Dec 2026.*13:34:19.*UTC/);
  const lines=app.node('collected-label').textContent.split('\n');
  assert.equal(lines.length,2);
  assert.match(lines[0],/Codex.*through .*26 Dec 2026.*12:53:11/);
  assert.match(lines[1],/Antigravity.*partial read .*26 Dec 2026.*last successful read through .*19 Nov 2026.*09:06:19/i);
  assert.doesNotMatch(lines.join(' '),/Updated \d+ days ago/);
  assert.equal(app.run('JSON.stringify(selectedTotals())'),original);
  app.run("platform='codex';renderFreshness()");
  assert.doesNotMatch(app.node('collected-label').textContent,/Antigravity|19 Nov/);
  assert.doesNotMatch(app.node('local-read-time').textContent,/19 Nov/);
});

test('missing success or unavailable diagnostics never promote an attempt to a successful read',()=>{
  const app=runtime();
  for(const status of ['partial','unknown','unobserved']) {
    app.run(`platform='antigravity';Object.assign(data.providers.antigravity,{execution_status:'${status}',latest_cutoff:'2026-12-26T12:53:11Z',last_successful_cutoff:null});renderFreshness()`);
    const statusText=app.node('collected-label').textContent;
    assert.doesNotMatch(statusText,/through/);
    assert.match(statusText,/no successful read/i);
    assert.equal(app.node('local-read-time').hidden,true);
  }
});

test('a future read is flagged in the visible source line, with no invented local read time',()=>{
  const app=runtime();
  app.run("platform='codex';data.providers.codex.last_successful_cutoff='2999-01-01T10:00:00Z';renderFreshness()");
  assert.match(app.node('collected-label').textContent,/Source read time is in the future/);
  assert.equal(app.node('local-read-time').hidden,true);
});

test('the headline qualifies incomplete coverage and breaks down exactly the selected total',()=>{
  const fixture=withSupplement();
  fixture.providers.antigravity.execution_status='partial';
  fixture.providers.antigravity.coverage_status='partial';
  fixture.providers.codex.coverage_status='qualified';
  fixture.providers.codex.execution_status='complete';
  fixture.quality.coverage_status='partial';
  const app=runtime(fixture);
  const number=new Intl.NumberFormat('en-US');
  for(const name of ['all','codex','antigravity','all']){
    app.run("platform='"+name+"';renderFreshness()");
    const summary=app.node('coverage-label').textContent;
    const values=app.node('total-components').textContent;
    if(name!=='codex')assert.match(summary,/Partial history/);
    else assert.doesNotMatch(summary,/Antigravity|partial read/i);
    assert.match(summary,/accounts|history/i);
    const total=app.run('selectedTotals().total');
    assert.match(values,new RegExp('Total +'+number.format(total)+'$'));
    if(name==='antigravity') assert.doesNotMatch(values,/Codex|12,345/);
    else assert.ok(values.includes('Codex daily reports  12,345'));
    if(name==='codex')assert.doesNotMatch(values,/Antigravity/);
    else assert.ok(values.includes('Antigravity  '+number.format(fixture.providers.antigravity.totals.total)));
    assert.doesNotMatch(app.node('collected-label').title,/Updated \d+ days ago/);
  }
});
test('a later report never implies a new successful read or full historical coverage',()=>{
  const app=runtime();
  app.run("platform='antigravity';data.supplemental_daily=[];Object.assign(data.providers.antigravity,{execution_status:'unknown',coverage_status:'partial',last_successful_cutoff:null});renderFreshness()");
  assert.match(app.node('coverage-label').textContent,/Partial history/);
  assert.match(app.node('collected-label').textContent,/no successful read/);
  assert.doesNotMatch(app.node('total-components').textContent,/daily reports/);
  assert.doesNotMatch(app.node('coverage-label').textContent,/complete history|all accounts covered/i);
});

test('a freshness tick preserves provider-specific reads, partial status and the current filter',()=>{
  const payload=structuredClone(saved);
  payload.timezone='UTC';
  payload.generated_at='2025-01-03T13:00:00Z';
  Object.assign(payload.providers.codex,{execution_status:'complete',latest_cutoff:'2025-01-03T12:00:00Z',last_successful_cutoff:'2025-01-03T12:00:00Z'});
  Object.assign(payload.providers.antigravity,{execution_status:'partial',latest_cutoff:'2025-01-03T11:00:00Z',last_successful_cutoff:'2024-12-10T09:00:00Z'});
  const app=runtime(payload);
  for(const name of ['all','codex','antigravity']){
    app.run("platform='"+name+"';renderFreshness()");
    const line=app.node('collected-label'),expected=line.textContent;
    if(name!=='codex')assert.match(expected,/Antigravity.*partial read .*3 Jan 2025.*last successful read through .*10 Dec 2024/);
    if(name!=='antigravity')assert.match(expected,/Codex.*last successful read through .*3 Jan 2025/);
    if(name==='codex')assert.doesNotMatch(expected,/Antigravity/);
    line.textContent='placeholder';
    app.tickFreshness();
    assert.equal(line.textContent,expected);
    assert.equal(line.title,expected);
  }
});
function boundaryPayload(){
  const totals=n=>({fresh_input:n,cache_read:0,cache_write:0,output:0,total:n});
  const provider=(label,cutoff)=>({label,latest_cutoff:cutoff,last_successful_cutoff:cutoff,
    latest_capture_completed_at:cutoff,events:1,undated_events:0,source_errors:0,
    execution_status:'complete',coverage_status:'qualified',totals:totals(1)});
  return {schema_version:1,generated_at:'2026-03-30T12:00:00Z',timezone:'Europe/Warsaw',events:2,
    providers:{codex:provider('Codex','2026-03-28T23:00:00Z'),antigravity:provider('Antigravity','2026-03-29T22:00:00Z')},
    daily:[{platform:'codex',date:'2026-03-29',events:1,...totals(1)},{platform:'antigravity',date:'2026-03-30',events:1,...totals(1)}],
    quality:{coverage_status:'qualified',source_errors:0,conflicted_events:0,undated_events:0,undated_totals:totals(0),dated_totals:totals(2)},
    totals:totals(2)};
}
test('each provider has its own local cutoff day at midnight across DST, independent of row order',()=>{
  for(const reverse of [false,true]){
    const payload=boundaryPayload();
    if(reverse)payload.daily.reverse();
    const app=runtime(payload);
    assert.equal(app.run('validPayload(data)===data'),true);
    for(const name of ['codex','antigravity']){
      const original=payload.providers[name].latest_cutoff;
      const earlier=new Date(Date.parse(original)-1).toISOString();
      app.run("data.providers."+name+".latest_cutoff='"+earlier+"'");
      assert.throws(()=>app.run('validPayload(data)'),/Invalid aggregate data/);
      app.run("data.providers."+name+".latest_cutoff='"+original+"'");
      assert.equal(app.run('validPayload(data)===data'),true);
    }
    app.run("data.timezone='UTC'");
    assert.throws(()=>app.run('validPayload(data)'),/Invalid aggregate data/);
  }
});

function visitorReads(codex={},antigravity={}){
  const payload=boundaryPayload();
  payload.timezone='UTC';
  payload.generated_at='2026-12-26T13:00:00Z';
  payload.quality.coverage_status='partial';
  const recent='2026-12-26T12:53:11Z';
  for(const [name,changes] of Object.entries({codex,antigravity})){
    const source=payload.providers[name];
    Object.assign(source,{latest_cutoff:recent,last_successful_cutoff:recent,
      latest_capture_completed_at:payload.generated_at,coverage_status:'partial'},changes);
    payload.quality.source_errors+=source.source_errors;
  }
  const app=runtime(payload,undefined,'UTC');
  app.run("Date=class extends Date {static now(){return Date.parse('2026-12-27T00:00:00Z')} constructor(...args){super(...(args.length?args:[Date.now()]))}}");
  assert.equal(app.run('validPayload(data)===data'),true);
  return platform=>{
    app.context.selection=platform;
    app.run('platform=selection;renderFreshness()');
    const summary=app.node('read-summary'),detail=app.node('collected-label'),local=app.node('local-read-time');
    assert.equal(detail.title,detail.textContent);
    return {text:summary.textContent,warning:summary.attributes['data-warning'],lines:detail.textContent.split('\n'),
      hidden:local.hidden,clock:local.textContent};
  };
}

test('visitor summary keeps the older partial success beside the recent success in either provider order',()=>{
  const older={execution_status:'partial',source_errors:1,last_successful_cutoff:'2026-11-19T09:06:19Z'};
  for(const first of [true,false]){
    const select=first?visitorReads(older,{}):visitorReads({},older);
    const all=select('all');
    assert.equal(all.warning,'true');
    assert.match(all.text,first?/Codex partial read, 1 source error/:/Antigravity partial read, 1 source error/);
    assert.match(all.text,first?/Codex 19 Nov 2026.*09:06.*Antigravity 26 Dec 2026.*12:53/:/Codex 26 Dec 2026.*12:53.*Antigravity 19 Nov 2026.*09:06/);
    assert.match(all.lines[first?0:1],/partial read .*26 Dec 2026.*12:53:11.*1 source error.*last successful read through .*19 Nov 2026.*09:06:19.*partial history/);
    assert.equal(all.hidden,false);
    assert.match(all.clock,/19 Nov 2026.*09:06:19/);
    const fresh=select(first?'antigravity':'codex');
    assert.equal(fresh.warning,'false');
    assert.match(fresh.text,/^Read · 26 Dec 2026.*12:53/);
    assert.doesNotMatch(fresh.lines.join(' '),/19 Nov|partial read|source error/);
    const partial=select(first?'codex':'antigravity');
    assert.match(partial.text,/Last successful read · 19 Nov 2026.*09:06/);
    assert.doesNotMatch(partial.text,/26 Dec/);
    assert.deepEqual(select('all'),all);
  }
});

test('missing success never inherits a fresh attempt or the other provider clock',()=>{
  for(const [execution_status,source_errors,issue] of [
    ['complete',2,/2 source errors/],['partial',0,/partial read/],['unknown',0,/diagnostics unavailable/]
  ]){
    const select=visitorReads({execution_status,source_errors,last_successful_cutoff:null});
    const mixed=select('all');
    assert.match(mixed.text,/Codex no successful read · Antigravity 26 Dec 2026/);
    assert.match(mixed.lines[0],issue);
    assert.match(mixed.lines[0],/no successful read recorded/);
    for(const state of [mixed,select('codex')]){
      assert.equal(state.warning,'true');
      assert.match(state.text,issue);
      assert.equal(state.hidden,true);
      assert.equal(state.clock,'');
    }
    assert.match(select('codex').text,/No successful read$/);
    assert.equal(select('antigravity').hidden,false);
  }
});

test('distinct microseconds survive in both visitor fields while equal instants share a summary',()=>{
  const at=digits=>{
    const stamp='2026-12-26T12:53:11.'+digits+'Z';
    return {latest_cutoff:stamp,last_successful_cutoff:stamp};
  };
  const mixed=visitorReads(at('123401'),at('123400'))('all');
  assert.match(mixed.text,/Codex .*12:53:11\.123401 UTC.*Antigravity .*12:53:11\.1234 UTC/);
  assert.match(mixed.lines[0],/12:53:11\.123401 UTC/);
  assert.match(mixed.lines[1],/12:53:11\.1234 UTC/);
  const equal=visitorReads(at('1234'),at('123400'))('all');
  assert.match(equal.text,/^Read · 26 Dec 2026/);
  assert.equal(equal.warning,'false');
  assert.equal(equal.lines.length,2);
});

test('a future success warns without hiding the valid provider or leaving a stale local time',()=>{
  const future='2026-12-27T00:01:00Z';
  const select=visitorReads({},{latest_cutoff:future,last_successful_cutoff:future});
  assert.equal(select('codex').hidden,false);
  const mixed=select('all');
  assert.match(mixed.text,/Codex 26 Dec 2026.*12:53.*Antigravity read time in the future/);
  assert.match(mixed.lines[1],/Source read time is in the future/);
  assert.doesNotMatch(mixed.lines[1],/last successful read through/);
  assert.equal(mixed.warning,'true');
  assert.equal(mixed.hidden,true);
  assert.equal(mixed.clock,'');
  assert.match(select('antigravity').text,/read time in the future/);
  assert.equal(select('codex').warning,'false');
});

test('a newer attempt warns even when the last successful read was less than 48 hours ago',()=>{
  const select=visitorReads({last_successful_cutoff:'2026-12-26T12:53:10.999999Z'});
  const both=select('all');
  assert.match(both.text,/Codex newer attempt.*Codex .*12:53:10\.999999 UTC.*Antigravity .*12:53:11 UTC/);
  assert.equal(both.warning,'true');
  assert.match(both.lines[0],/newer attempt .*12:53:11 UTC.*last successful read through .*12:53:10\.999999 UTC/);
  assert.equal(select('codex').warning,'true');
  assert.equal(select('antigravity').warning,'false');
});

for(const execution_status of ['unknown','complete']){
  for(const hasSuccess of [true,false]){
    test(`attempt detail with ${execution_status} diagnostics and ${hasSuccess?'an earlier':'no'} success`,()=>{
      const mixed=visitorReads({execution_status,source_errors:1,
        latest_cutoff:'2026-12-26T12:53:11.123402Z',
        last_successful_cutoff:hasSuccess?'2026-12-26T12:53:11.123401Z':null})('all');
      const line=mixed.lines[0];
      assert.doesNotMatch(mixed.text,/12:53:11\.123402/);
      assert.doesNotMatch(line,/last successful read through [^·]*12:53:11\.123402/);
      if(hasSuccess){
        assert.match(mixed.text,/12:53:11\.123401 UTC/);
        assert.match(line,/last successful read through [^·]*12:53:11\.123401 UTC/);
      }else{
        assert.match(mixed.text,/no successful read/);
        assert.match(line,/no successful read recorded/);
        assert.equal(mixed.hidden,true);
      }
      assert.match(line,/attempt [^·]*26 Dec 2026[^·]*12:53:11\.123402 UTC/);
    });
  }
}

test('a completed attempt alone does not establish a successful source read',()=>{
  const missing={execution_status:'complete',source_errors:0,last_successful_cutoff:null};
  for(const name of ['codex','antigravity']){
    const select=name==='codex'?visitorReads(missing):visitorReads({},missing);
    for(const choice of ['all',name]){
      const view=select(choice);
      assert.equal(view.warning,'true');
      assert.match(view.text,/no successful read/i);
      assert.equal(view.hidden,true);
      assert.equal(view.clock,'');
      const detail=view.lines.find(line=>line.toLowerCase().startsWith(name));
      assert.match(detail,/latest attempt 26 Dec 2026/);
      assert.match(detail,/no successful read recorded/);
      assert.doesNotMatch(detail,/last successful read through/);
    }
  }
});

// Synthetic report and clock, independent of the dates in the shipping export.
const reportNow='2026-12-27T15:45:00.250Z';
const recentRead='2026-12-27T14:12:34.123401Z';
function readAt(stamp){
  return {latest_cutoff:stamp,last_successful_cutoff:stamp};
}
function readFixture(codex={},antigravity={}){
  const payload=boundaryPayload();
  payload.timezone='UTC';
  payload.generated_at=reportNow;
  for(const [name,changes] of Object.entries({codex,antigravity})){
    const source=Object.assign(payload.providers[name],readAt(recentRead),
      {latest_capture_completed_at:reportNow},changes);
    payload.quality.source_errors+=source.source_errors;
    if(source.coverage_status!=='qualified'||source.execution_status!=='complete'||source.source_errors)
      payload.quality.coverage_status='partial';
  }
  return payload;
}
function fixedView(payload){
  const app=runtime(payload,undefined,'UTC');
  app.context.nowMs=Date.parse(reportNow);
  app.run('Date=class extends Date {static now(){return nowMs} constructor(...args){super(...(args.length?args:[nowMs]))}}');
  assert.equal(app.run('validPayload(data)===data'),true);
  function show(selection){
    app.context.selection=selection;
    app.run('platform=selection;renderFreshness()');
    const summary=app.node('read-summary'),coverage=app.node('coverage-label');
    return {warning:summary.attributes['data-warning'],text:summary.textContent,
      coverage:coverage.textContent,detail:app.node('collected-label').textContent,
      local:{...app.node('local-read-time')},parts:app.node('total-components').textContent};
  }
  return {app,show};
}

for(const [age,stamp,warn] of [
  ['36h minus 1 microsecond','2026-12-26T03:45:00.250001Z',false],
  ['exactly 36h','2026-12-26T03:45:00.250000Z',false],
  ['36h plus 1 microsecond','2026-12-26T03:45:00.249999Z',true],
  ['40h','2026-12-25T23:45:00.250Z',true],
  ['48h','2026-12-25T15:45:00.250Z',true],
  ['over 48h','2026-12-25T15:45:00.249Z',true],
]){
  test('age warning follows the selected successful read at '+age,()=>{
    const {show}=fixedView(readFixture({},readAt(stamp)));
    assert.equal(show('codex').warning,'false');
    assert.equal(show('antigravity').warning,String(warn));
    const both=show('all');
    assert.equal(both.warning,String(warn));
    assert.equal(/\bstale\b/i.test(both.text),warn);
    assert.equal(/\bstale\b/i.test(show('antigravity').text),warn);
    assert.doesNotMatch(show('codex').text,/\bstale\b/i);
    assert.match(both.detail,/Codex.*14:12:34\.123401/);
    assert.ok(both.detail.split('\n').some(line=>/Antigravity/.test(line)&&line.includes(stamp.slice(11,19))));
    assert.doesNotMatch(both.coverage,/partial/i);
    assert.equal(show('codex').warning,'false');
  });
}
test('crossing 36h on a freshness tick changes age independently of partial history',()=>{
  const {app,show}=fixedView(readFixture({...readAt('2026-12-26T03:45:00.25Z'),coverage_status:'partial'}));
  const view=show('codex');
  assert.equal(view.warning,'false');
  assert.match(view.coverage,/partial/i);
  app.context.nowMs++;
  app.tickFreshness();
  assert.equal(app.node('read-summary').attributes['data-warning'],'true');
  assert.match(app.node('read-summary').textContent,/\bstale\b/i);
  assert.equal(app.node('coverage-label').textContent,view.coverage);
  assert.equal(app.node('collected-label').textContent,view.detail);
});

test('fresh partial coverage is visible before expanding details and follows the selected tool',()=>{
  const {app,show}=fixedView(readFixture({coverage_status:'partial'}));
  const html=fs.readFileSync(path.join(root,'web/index.html'),'utf8');
  const collapsed=html.replace(/<details\b[^>]*>[\s\S]*?<\/details>/gi,'');
  assert.match(collapsed,/<[^>]*\bid=["']coverage-label["'][^>]*>/i);
  for(const name of ['all','codex','antigravity','all']){
    const view=show(name);
    assert.equal(view.warning,'false');
    assert.ok(!app.node('coverage-label').hidden);
    if(name==='antigravity')assert.doesNotMatch(view.coverage,/partial/i);
    else {
      assert.match(view.coverage,/partial (history|coverage|data)/i);
      assert.doesNotMatch(view.coverage,/stale|older|ago|cache|machines?|devices?/i);
    }
  }
});

test('a later attempt within one millisecond leaves the precise earlier success in place',()=>{
  const {show}=fixedView(readFixture({latest_cutoff:'2026-12-27T14:12:34.123402Z'},
    readAt('2026-12-27T14:12:34.1234Z')));
  const mixed=show('all');
  assert.equal(mixed.warning,'true');
  assert.match(mixed.text,/Codex.*newer attempt/i);
  assert.match(mixed.text,/Codex.*14:12:34\.123401.*Antigravity.*14:12:34\.1234/);
  assert.doesNotMatch(mixed.text,/123402/);
  assert.match(mixed.detail,/Codex.*newer attempt.*14:12:34\.123402.*success.*14:12:34\.123401/i);
  assert.equal(show('antigravity').warning,'false');
  assert.equal(show('codex').warning,'true');
});

for(const [issue,changes,reason] of [
  ['missing success',{last_successful_cutoff:null},/no successful read/i],
  ['missing diagnostics and reads',{execution_status:'unknown',coverage_status:'unknown',...readAt(null),
    latest_capture_completed_at:null},/no successful read/i],
  ['future success',readAt('2026-12-27T15:45:00.251Z'),/future/i],
]){
  test(issue+' clears the visitor clock without losing the other successful read',()=>{
    const {show}=fixedView(readFixture({},changes));
    assert.equal(show('codex').local.hidden,false);
    const mixed=show('all');
    assert.match(mixed.text,/Codex.*14:12/);
    assert.match(mixed.detail,/Codex.*14:12:34\.123401/);
    assert.match(mixed.detail.split('\n').find(line=>/Antigravity/.test(line)),reason);
    for(const view of [mixed,show('antigravity')]){
      assert.match(view.text,reason);
      assert.equal(view.warning,'true');
      assert.equal(view.local.hidden,true);
      assert.equal(view.local.textContent,'');
    }
    assert.equal(show('codex').warning,'false');
  });
}

test('a partial read with a source error keeps its older success alongside a valid daily supplement',()=>{
  const payload=readFixture({},{execution_status:'partial',coverage_status:'partial',source_errors:1,
    last_successful_cutoff:'2026-12-25T11:22:33.456789Z'});
  payload.supplemental_daily=[{date:'2026-03-28',total:73}];
  const {app,show}=fixedView(payload);
  const mixed=show('all');
  assert.equal(mixed.warning,'true');
  assert.match(mixed.detail,/Antigravity.*partial.*14:12:34\.123401.*error.*success.*11:22:33\.456789/i);
  assert.match(mixed.local.textContent,/11:22:33/);
  assert.match(mixed.parts,/Codex.*report.*73/i);
  assert.match(mixed.parts,/Total\s+75\b/i);
  assert.equal(app.run('selectedTotals().cache_read'),0);
  assert.equal(app.run('dailyRows().get("2026-03-28").total'),73);
  const other=show('antigravity');
  assert.doesNotMatch(other.parts,/report|73/i);
  assert.equal(app.run('dailyRows().has("2026-03-28")'),false);
  assert.equal(show('codex').warning,'false');
  assert.equal(app.run('selectedTotals().total'),74);
});

test('invalid and failed reloads preserve the last valid read and daily report',async()=>{
  const good=readFixture();
  good.supplemental_daily=[{date:'2026-03-28',total:73}];
  const {app,show}=fixedView(good);
  const before=show('all');
  for(const mutate of [
    p=>{p.providers.codex.last_successful_cutoff=null;},
    p=>{p.supplemental_daily[0].date='2026-03-29';},
    p=>{p.providers.codex.source_errors=p.quality.source_errors=1;p.quality.coverage_status='partial';},
    null,
  ]){
    const bad=structuredClone(good);
    if(mutate){
      mutate(bad);
      app.context.bad=bad;
      assert.throws(()=>app.run('validPayload(bad)'),/Invalid aggregate/);
    }
    app.context.fetch=async()=>({ok:!!mutate,json:async()=>bad});
    await app.run('load()');
    assert.equal(app.node('load-state').hidden,false);
    assert.match(app.node('load-state').textContent,/previous|reload|try again/i);
    assert.equal(app.node('read-summary').textContent,before.text);
    assert.equal(app.node('total-components').textContent,before.parts);
    assert.equal(app.run('selectedTotals().total'),75);
  }
});

// Check the meaning and placement of the disclosures, allowing different wording.
function disclosureText(){
  const {app,show}=fixedView(readFixture({coverage_status:'partial'}));
  const view=show('all');
  const html=fs.readFileSync(path.join(root,'web/index.html'),'utf8').replace(/<!--[\s\S]*?-->/g,'');
  const text=markup=>markup.replace(/<[^>]*>/g,' ').replace(/\s+/g,' ').trim();
  const details=[];
  const front=html.replace(/<details\b([^>]*)>([\s\S]*?)<\/details>/gi,(_,attrs,body)=>{
    if(/\bopen\b/i.test(attrs))return body;
    const summary=body.match(/<summary\b[^>]*>[\s\S]*?<\/summary>/i)?.[0]||'';
    const copy=body.replace(summary,'').replace(/<[^>]*\bid=["']([^"']+)["'][^>]*>/gi,
      (tag,id)=>tag+' '+(app.node(id).hidden?'':app.node(id).textContent||''));
    details.push(text(copy));
    return summary;
  });
  return {details,front:text(front)+' '+view.coverage+' '+view.text};
}
test('details explain differences in individual source times and possible missing sources',()=>{
  const {details,front}=disclosureText();
  const source=/\b(sources?|machines?|devices?|computers?|systems?)\b/i;
  const varied=/differ|vary|varies|older|earlier|other times|not.*same time/i;
  const missing=/miss|exclud|absent|omit|unavailable|left out|not (?:be )?(?:included|covered|read|appear)|lack/i;
  assert.ok(details.some(copy=>source.test(copy)&&varied.test(copy)&&missing.test(copy)),
    'Explain differing read times and missing sources inside details');
  assert.doesNotMatch(front,/machines?|devices?|missing sources?|sources? (?:can|may) /i);
});
test('details qualify zero cache reads and preserve the daily category caveat',()=>{
  const {details,front}=disclosureText();
  const zero=/\b(?:zero|0)\b/i;
  const unknown=/unreported|unknown|unavailable|missing|no .{0,40}(?:report|data|counter)|not .{0,24}(?:report|record|provid)|n['’]t .{0,20}(?:report|record|provid)/i;
  assert.ok(details.some(copy=>/cache|reused context/i.test(copy)&&zero.test(copy)&&unknown.test(copy)),
    'Explain that zero can mean unreported cache reads inside details');
  assert.ok(details.some(copy=>/daily reports?.{0,70}(?:categor|breakdown)/i.test(copy)));
  assert.doesNotMatch(front,/\bcache\b|reused context/i);
});
