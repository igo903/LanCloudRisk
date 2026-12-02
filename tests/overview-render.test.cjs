const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
function setup(){
 const context=vm.createContext({console,URL,Intl,localStorage:{getItem(){return null},setItem(){}},window:{},document:{querySelector(){return null}}});
 // Load the real renderers and their shared data/model dependencies in page order.
 for(const name of ['data.js','engine.js','app.js','views.js','research-views.js','strategy-views.js','evidence-views.js','risk-engine.js','risk-views.js','market-cards.js']){
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../dist',name),'utf8'),context,{filename:name});
 }
 const run=code=>vm.runInContext(code,context);
 run("mode='uploaded';uploaded={data_kind:'uploaded',instruments:{},external:[],geopolitics:{method:'public-evidence-v2',items:[]}};");
 return {run,context};
}
test('the full overview renders all eight card/table layout combinations with real child renderers',()=>{
 const {run}=setup();
 for(const external of ['cards','table'])for(const domestic of ['cards','table'])for(const watch of ['cards','table']){
  run(`state.riskLayouts=${JSON.stringify({external,domestic,watch})}`);
  const html=run('riskOverview()');
  for(const id of ['risk-external','risk-domestic','risk-watch','risk-method'])assert.ok(html.includes(`id="${id}"`),`${external}/${domestic}/${watch}: ${id}`);
  assert.match(html,/B1 · 政治/);assert.match(html,/B2 · 战争/);
  if(watch==='cards'){
   assert.match(html,/class="risk-watch-grid"/);assert.match(html,/class="risk-stock"/);
  }else assert.match(html,/data-risk-table="watch"/);
  assert.ok(html.includes('href="#research/002281"'));
  assert.ok(html.includes("openWatchRiskDetails('002281')"));
 }
});
test('watch risk cards retain missing-data states, research links and scoring-dialog actions',()=>{
 const {run}=setup(),html=run('riskWatchDisplay(riskSnapshot().watch)');
 assert.match(html,/价格证据不足/);assert.match(html,/证据不足/);
 assert.match(html,/aria-haspopup="dialog"/);assert.match(html,/七维评分、缺失项与依据/);
 assert.doesNotMatch(html,/<details/);
});
test('an empty watchlist and a legacy geopolitical snapshot still render the complete overview',()=>{
 const {run}=setup();run("WATCH_CODES.splice(0,WATCH_CODES.length);uploaded.geopolitics={as_of:'2026-11-01',items:[]}");
 const html=run('riskOverview()');assert.match(html,/id="risk-watch"/);assert.match(html,/请刷新行情/);
 assert.match(html,/class="risk-watch-grid"><\/div>/);
});

test('Shanghai Composite appears in risk and market views with every requested interval return',()=>{
 const {run}=setup();
 run(`uploaded.shanghai_index={name:'上证指数',source:'测试指数日线',bars:Array.from({length:221},(_,i)=>{const date=new Date(Date.UTC(2026,0,1+i));const close=100+i;return {date:date.toISOString().slice(0,10),open:close,high:close+1,low:close-1,close,vol:1000,completed:true}})}`);
 assert.equal(run('riskSnapshot().dom.rows.length'),7);
 assert.deepEqual(Array.from(run('riskSnapshot().dom.rows.map(row=>row.weight)')),[10,15,15,15,15,15,15]);
 for(const days of [3,5,10,20,60,120,220])assert.ok(Math.abs(run(`E.metrics(domesticBars(SHANGHAI_INDEX)).ret${days}`)-(320/(320-days)-1)*100)<1e-9);
 run("state.riskLayouts={domestic:'table'}");
 const table=run('riskDomesticDisplay(riskSnapshot().dom.rows)');
 assert.match(table,/上证指数/);assert.match(table,/SH\.000001/);assert.match(table,/本地权重10%/);assert.match(table,/本地权重15%/);
 for(const days of [3,5,10,20,60,120,220])assert.ok(table.includes(`data-risk-sort="domestic-ret${days}"`));
 run("state.riskLayouts={domestic:'cards'}");
 const cards=run('riskDomesticDisplay(riskSnapshot().dom.rows)');
 assert.match(cards,/本地权重 10%/);assert.match(cards,/本地权重 15%/);
 for(const days of [3,5,10,20,60,120,220])assert.match(cards,new RegExp(days+'日涨跌'));
 const market=run('marketBenchDisplay()');
 assert.match(market,/上证指数与六类ETF/);assert.match(market,/data-code="SH\.000001"/);
 run("state.marketLayout='table'");
 const marketTable=run('marketBenchmarkTable()');
 for(const days of [3,5,10,20,60,120,220])assert.ok(marketTable.includes(`data-risk-sort="marketBench-ret${days}"`));
});

test('each overview layer shows three-day news with source, interpretation and missing state',()=>{
 const {run}=setup();
 run(`uploaded.financial_news={method:'daily-financial-news-v1',source:'fixture',fetched_at:'2026-11-30T10:00:00+08:00',groups:{external:{label:'外围风险',items:[{title:'美联储政策线索',published_at:'2026-11-30T09:00:00+08:00',source:'测试新闻',url:'https://example.test/news',topic:'利率与汇率',interpretation:'核对利率预期。',limitation:'仅为线索'}]},domestic:{label:'A股指数风险',items:[]},watch:{label:'自选风险',items:[]}}}`);
 const html=run('riskOverview()');
 assert.equal((html.match(/近三日重大财经新闻解读/g)||[]).length,3);
 assert.match(html,/美联储政策线索/);assert.match(html,/风险传导解读/);assert.match(html,/https:\/\/example\.test\/news/);
 assert.match(html,/当前暂无近三日可核验的重大财经新闻/);
});
