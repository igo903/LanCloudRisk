'use strict';
const RiskEngine=(()=>{
 const mean=a=>a.reduce((s,v)=>s+v,0)/a.length;
 const std=a=>a.length?Math.sqrt(mean(a.map(v=>(v-mean(a))**2))):null;
 const valid=v=>typeof v==='number'&&Number.isFinite(v);
 const validDate=s=>typeof s==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(s)&&Number.isFinite(Date.parse(s+'T00:00:00Z'))&&new Date(s+'T00:00:00Z').toISOString().slice(0,10)===s;
 const ema=(a,n)=>{let e=a[0];return a.map(v=>(e=v*2/(n+1)+e*(1-2/(n+1))))};
 const ma=(a,n)=>a.map((_,i)=>mean(a.slice(Math.max(0,i-n+1),i+1)));
 const clone=x=>JSON.parse(JSON.stringify(x));
 function synthetic(asset){let seed=Number(asset.code)+19,p=asset.base*.72;const dates=[];let day=new Date('2026-10-29T00:00:00Z');while(dates.length<(asset.shortHistory?69:asset.code==='159338'?330:560)){if(day.getUTCDay()!==0&&day.getUTCDay()!==6)dates.unshift(day.toISOString().slice(0,10));day.setUTCDate(day.getUTCDate()-1)}const b=dates.map((date,i)=>{seed=(seed*1664525+1013904223)>>>0;const r=seed/4294967296;let open=p*(1+(r-.5)*.014),close=open*(1+Math.sin(i*.13+Number(asset.code)%7)*.008+(r-.47)*.025+.0006),high=Math.max(open,close)*(1.004+r*.014),low=Math.min(open,close)*(.996-r*.014);p=close;return {date,open,close,high,low,intradayAverage:(open+high+low+close)/4,vol:1000000+r*2500000,netFlow:asset.type==='stock'?(r-.52)*5e8:null}});const ratio=asset.base/b.at(-1).close;b.forEach(x=>['open','close','high','low','intradayAverage'].forEach(k=>x[k]*=ratio));return b}
 function demoFundamentals(a){if(a.type==='etf')return null;const j=WATCH_CODES.indexOf(a.code);return {pe:[52,39,28,68,43,17][j],pb:[5.6,3.1,4.1,4.8,9.2,1.7][j],ps:[7.1,4.2,4.9,6.1,14.2,1.8][j],revenueGrowth:[28,13,46,18,35,-9][j],profitGrowth:[32,18,57,24,41,-18][j],roe:[13.2,10.6,15.8,6.1,26.3,8.8][j],cashRatio:[.92,1.08,.83,1.2,1.35,.72][j],debt:[.18,.22,.37,.28,.07,.26][j],marketCap:[1200,2200,18000,9000,1300,260][j],epsStd:.2+j*.045,revenueCagr:[22,11,38,15,26,8][j],profitCagr:[26,14,42,17,31,-4][j],marginDelta:[2,1,4,1.2,3,-2][j],forwardRevenue:[25,16,36,21,32,5][j],epsRevision:[5,-2,8,3,6,-5][j],turnover3m:[3,2.2,5.1,1.8,4.2,2.5][j],ebitEv:[.045,.052,.065,.03,.07,.036][j],fcfEv:[.02,.031,-.012,.006,.046,.013][j],ebitdaEv:[.065,.078,.112,.082,.09,.074][j],grossMargin:[28,24,38,21,80,18][j],rdCapitalization:[8,12,6,10,3,0][j],sbcRevenue:[2,1,3,1.5,4,.5][j],conceptRevenue:null,source:'合成财务示例（非公司披露）',period:'演示会计期间'} }
 const demo={as_of:'2026-10-29',data_kind:'synthetic',instruments:Object.fromEntries(CATALOG.map(a=>[a.code,{source:'确定性合成示例 · 非真实行情/财报',as_of:'2026-10-29',adjustment:'synthetic',completed:true,bars:synthetic(a),fundamentals:demoFundamentals(a)}]))};
 function series(data,code,{includeLive=false}={}){const r=data.instruments?.[code];if(!r?.bars)return [];if(includeLive)return r.bars;return r.bars.filter((b,i)=>typeof b.completed==='boolean'?b.completed:r.completed===true||i<r.bars.length-1)}
 function metrics(b){if(b.length<2)return null;const closes=b.map(x=>x.close),last=b.at(-1),ret=n=>{const base=b.at(-1-n)?.close;return valid(base)&&base>0&&valid(last.close)&&last.close>0?(last.close/base-1)*100:null};const returns=closes.slice(1).map((c,i)=>c/closes[i]-1);const look=closes.slice(-60),hi=Math.max(...look);return {price:last.close,change:(last.close/b.at(-2).close-1)*100,ma10:b.length>=10?mean(closes.slice(-10)):null,ma20:b.length>=20?mean(closes.slice(-20)):null,ma60:b.length>=60?mean(closes.slice(-60)):null,ret3:ret(3),ret5:ret(5),ret10:ret(10),ret20:ret(20),ret60:ret(60),ret120:ret(120),ret220:ret(220),drawdown:(last.close/hi-1)*100,vol20:returns.length>=20?std(returns.slice(-20))*Math.sqrt(252)*100:null,vol252:returns.length>=252?std(returns.slice(-252))*Math.sqrt(252)*100:null,momentum12:closes.length>=253?(closes.at(-22)/closes.at(-253)-1)*100:null,downside:returns.length>=252?Math.sqrt(mean(returns.slice(-252).map(r=>Math.min(r,0)**2)))*Math.sqrt(252)*100:null,vr:b.length>=6?last.vol/mean(b.slice(-6,-1).map(x=>x.vol)):null} }
 function beta(b,benchmark){const common=new Map(benchmark.map(x=>[x.date,x.close]));const weeks=[];let prevWeek='';for(const x of b){const d=new Date(x.date+'T00:00:00Z');const week=Math.floor((d.getTime()/864e5+3)/7);if(common.has(x.date)){if(week===prevWeek)weeks[weeks.length-1]=[x.close,common.get(x.date)];else weeks.push([x.close,common.get(x.date)]);prevWeek=week}}if(weeks.length<105)return null;const seg=weeks.slice(-105),a=[],m=[];for(let i=1;i<seg.length;i++){a.push(seg[i][0]/seg[i-1][0]-1);m.push(seg[i][1]/seg[i-1][1]-1)}const ma=mean(a),mm=mean(m),den=m.reduce((s,v)=>s+(v-mm)**2,0);return den?a.reduce((s,v,i)=>s+(v-ma)*(m[i]-mm),0)/den:null}
 function indicator(b,n=3,n1=3){const c=b.map(x=>x.close),e=ema(ema(ema(c,n),n),n),short=e.map((v,i)=>2*v-(i?e[i-1]:v)),mid=ma(short,n1),ma20=ma(c,20),ma60=ma(c,60);return b.map((x,i)=>{const seg=c.slice(Math.max(0,i-19),i+1),vols=b.slice(Math.max(0,i-5),i).map(v=>v.vol),rng=x.high-x.low;return {...x,short:short[i],mid:mid[i],ma20:ma20[i],ma60:ma60[i],width:ma20[i]?4*std(seg)/ma20[i]:0,vr:vols.length&&mean(vols)>0?x.vol/mean(vols):null,pos:rng>0?(x.close-x.low)/rng:.5}})}
 function signals(b,{enhanced=false}={}){if(b.length<61)return [];const fast=indicator(b,3,3),slow=indicator(b,5,5),out=[];for(let i=60;i<b.length;i++){const x=fast[i],prev=fast[i-1],s=slow[i],ps=slow[i-1],cross=x.short>x.mid&&prev.short<=prev.mid,death=x.short<x.mid&&prev.short>=prev.mid,death5=s.short<s.mid&&ps.short>=ps.mid;const flow=valid(x.netFlow)?x.netFlow/1e8:null,mf=flow===null?null:Math.max(-2,Math.min(2,flow/5));const flow3=b.slice(i-2,i+1).map(row=>row.netFlow),flowTrend=flow3.every(valid)&&flow3.every(value=>value>0)&&flow3[1]>flow3[0]&&flow3[2]>flow3[1]?'inflow':flow3.every(valid)&&flow3.every(value=>value<0)&&flow3[1]<flow3[0]&&flow3[2]<flow3[1]?'outflow':null;const pc=x.close/b[i-5].close-1,vc=x.vol/b[i-5].vol-1,vpd=pc>0&&vc<0?-1:pc<0&&vc<0?1:pc>0&&vc>0?.5:0,avg=mean(fast.slice(i-20,i).map(v=>v.width)),exp=avg?x.width/avg:1,baseScore=mf===null?null:.4*mf+.3*vpd+.3*(exp-1)*2,score=baseScore===null?null:baseScore+(flowTrend==='inflow'?.6:flowTrend==='outflow'?-.6:0);let type=null,grade=null,reason='',filtered=false,upgrade=null;
 if(cross){type='buy';grade=x.pos<.5?'C':x.pos>=.8&&x.vr>=1.2&&x.close>x.ma60?'A':'B';reason='N3 SHORTL上穿MIDL';if(flowTrend==='inflow'&&grade==='C'){grade='B';reason+='；连续3日主力净流入为正且逐日递增，C级提高为B级'}else if(flowTrend==='inflow'&&grade==='B')reason+='；连续3日主力净流入为正且逐日递增，提高B级权重';if(enhanced&&score!==null&&grade==='A'&&score<-.5){filtered=true;reason+='；三因子低于−0.5，过滤'}}
 else if(enhanced&&flow!==null&&flow>2&&x.short<x.mid&&x.pos>=.8&&x.vr>=1&&Math.abs(x.short-x.mid)<6){type='buy';grade='B';reason='资金增强候选（绝对阈值沿用skill，未校准）'}
 if(type==='buy'&&grade==='B'&&i>=120){const priorHigh=Math.max(...b.slice(i-120,i).map(row=>row.close)),decline=(1-x.close/priorHigh)*100,priorBullish=b[i-1].close>b[i-1].open&&b[i-2].close>b[i-2].open;if(decline>40&&priorBullish){grade='A';upgrade={from:'B',prior120High:priorHigh,decline120:decline,priorBullishDays:2};reason+=`；B级升级A级：较前120日最高收盘回落${decline.toFixed(1)}%，且前2日均收阳`}}
 if(!type&&((enhanced&&death&&flow!==null&&flow< -3)||(flowTrend==='outflow'&&death)||death5)){type='sell';grade=x.pos<=.4||x.vr>=1.5||(enhanced&&death&&flow!==null&&flow< -3)||flowTrend==='outflow'?'strong':'normal';if(enhanced&&vpd<0&&mf!==null&&mf<0)grade='strong';reason=death5?'N5 SHORTL下穿MIDL':'N3死叉与资金流出确认';if(flowTrend==='outflow')reason+='；连续3日主力净流出为负且逐日扩大，提高哭脸卖出权重'}
 if(type)out.push({i,date:x.date,type,grade,reason,filtered,price:x.close,vr:x.vr,pos:x.pos,score,baseScore,mf,vpd,exp,flowTrend,flowTrendValues:flowTrend?flow3:null,...(upgrade?{upgradedFrom:'B',upgrade}:{}),provisional:x.completed===false,observed_at:x.observed_at||null,enhancedApplied:enhanced&&mf!==null})}return out}
 function factorRows(data,weights,selectedAssets=null){const assets=selectedAssets===null?CATALOG.filter(x=>x.type==='stock'&&x.watch&&(x.market||'CN')==='CN'):selectedAssets.filter(x=>x.type==='stock'),all=assets.map(a=>{const f=data.instruments?.[a.code]?.fundamentals||{},m=metrics(series(data,a.code));return {asset:a,raw:{...f,invPb:valid(f.pb)&&f.pb>0?1/f.pb:null,momentum12:m?.momentum12??null,vol252:m?.vol252??null,downside:m?.downside??null,beta104:beta(series(data,a.code),(a.market||'CN')==='CN'?series(data,'510300'):(data.external||[]).find(r=>r.symbol===(a.market==='US'?'usQQQ':'hkHSTECH'))?.history||[])},scores:{},missing:[]}});const pct=(vals,v,d)=>{if(vals.length<3||!valid(v))return null;const sorted=[...vals].sort((a,b)=>a-b),q=p=>sorted[Math.floor((sorted.length-1)*p)],lo=q(.025),hi=q(.975),x=Math.max(lo,Math.min(hi,v)),clipped=vals.map(v=>Math.max(lo,Math.min(hi,v))),less=clipped.filter(v=>d*v<d*x).length,equal=clipped.filter(v=>v===x).length;return (less+(equal+1)/2)/vals.length*100};
 for(const def of FACTOR_DEFS){for(const row of all){let sum=0,complete=true;for(const [key,w,dir,label] of def.parts){const vals=all.filter(r=>(r.asset.market||'CN')===(row.asset.market||'CN')).filter(r=>!(def.id==='value'&&!(r.raw.pe>0&&r.raw.pb>0))).map(r=>r.raw[key]).filter(valid);const val=def.id==='value'&&!(row.raw.pe>0&&row.raw.pb>0)?null:row.raw[key];const score=pct(vals,val,dir);if(score===null){complete=false;row.missing.push(label)}else sum+=score*w}row.scores[def.id]=complete?sum:null}}
 const total=weights.reduce((a,b)=>a+b,0);for(const row of all){row.coverage=total?FACTOR_DEFS.reduce((s,d,i)=>s+(row.scores[d.id]!==null?weights[i]:0),0)/total:0;row.total=total&&weights.every((w,i)=>!w||row.scores[FACTOR_DEFS[i].id]!==null)?FACTOR_DEFS.reduce((s,d,i)=>s+(row.scores[d.id]??0)*weights[i],0)/total:null}return all.sort((a,b)=>(b.total??-1)-(a.total??-1))}
 function validateCatalog(items){
  if(!Array.isArray(items)||items.length>200)throw Error('证券目录最多200条');
  const seen=new Set();
  return items.map(item=>{
   if(!item||!['CN','HK','US'].includes(item.market)||!['stock','etf'].includes(item.type))throw Error('证券目录市场或类型无效');
   const symbol=String(item.symbol||''),id=item.market==='CN'?symbol:item.market+'.'+symbol;
   if(item.code!==id||!({CN:/^\d{6}$/,HK:/^\d{5}$/,US:/^[A-Z][A-Z0-9.-]{0,14}$/}[item.market]).test(symbol)||seen.has(id))throw Error('证券标识无效或重复');
   if(typeof item.name!=='string'||!item.name.trim()||item.name.length>100||/[<>\x00-\x1f]/.test(item.name))throw Error('证券名称无效');
   const currency=/^[A-Z]{3}$/.test(item.currency||'')?item.currency:({CN:'CNY',HK:'HKD',US:'USD'})[item.market];seen.add(id);
   return {code:id,symbol,name:item.name,market:item.market,type:item.type,currency,watch:item.watch===true,benchmark:BENCH_CODES.includes(id),listed:validDate(item.listed)?item.listed:null,...(typeof item.verified_name==='string'?{verified_name:item.verified_name.slice(0,100)}:{})};
  });
 }
 function validateSnapshot(obj){if(!obj||typeof obj!=='object'||!obj.instruments||typeof obj.instruments!=='object'||Array.isArray(obj.instruments))throw Error('需要 instruments 对象');const declared=obj.catalog?validateCatalog(obj.catalog):null,registry=declared||CATALOG;const clean={data_kind:'uploaded',as_of:obj.as_of||null,instruments:{},...(declared?{catalog:declared,watchlist_revision:obj.watchlist_revision||0}:{})};for(const [code,r] of Object.entries(obj.instruments)){if(!registry.some(a=>a.code===code))throw Error('不在当前标的清单：'+code);if(!r||!r.source||typeof r.source!=='string'||r.source.length>250)throw Error(code+' 缺少来源');if(!validDate(r.as_of)||r.as_of>new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date()))throw Error(code+' 数据日期无效');if(!Array.isArray(r.bars)||r.bars.length>2000)throw Error(code+' bars最多2000条');if(!['qfq','hfq','none','provider'].includes(r.adjustment))throw Error(code+' 需声明复权口径 qfq/hfq/none');let prev='';const asset=registry.find(a=>a.code===code);const bars=r.bars.map(x=>{if(!validDate(x.date)||x.date<=prev||x.date>r.as_of)throw Error(code+' 日期须升序、无重复且不晚于快照日期');if(asset.listed&&x.date<asset.listed)throw Error(code+' 含上市前价格');prev=x.date;for(const k of ['open','high','low','close','vol'])if(!valid(x[k])||(k==='vol'?x[k]<0:x[k]<=0))throw Error(code+' OHLC/成交量无效');if(x.low>Math.min(x.open,x.close)||x.high<Math.max(x.open,x.close))throw Error(code+' OHLC关系不一致');const average=valid(x.intradayAverage)&&x.intradayAverage>=x.low&&x.intradayAverage<=x.high?x.intradayAverage:null;return {date:x.date,open:x.open,high:x.high,low:x.low,close:x.close,vol:x.vol,netFlow:valid(x.netFlow)?x.netFlow:null,intradayAverage:average,intradayAverageSource:average&&typeof x.intradayAverageSource==='string'?x.intradayAverageSource.slice(0,100):null,...(typeof x.completed==='boolean'?{completed:x.completed}:{}),observed_at:typeof x.observed_at==='string'?x.observed_at:null,bar_source:typeof x.bar_source==='string'?x.bar_source:null}});const fundamentals={};if(r.fundamentals){for(const [key,val] of Object.entries(r.fundamentals)){if(typeof val==='string')fundamentals[key]=val.slice(0,key.endsWith('_url')?2000:250);else if(val===null||valid(val))fundamentals[key]=val}}clean.instruments[code]={source:r.source,as_of:r.as_of,adjustment:r.adjustment,completed:r.completed===true,bars,fundamentals,...(r.research_evidence&&typeof r.research_evidence==='object'?{research_evidence:JSON.parse(JSON.stringify(r.research_evidence))}:{})};}return clean}
 function summarizeOrders(input){let units=0,basis=0,buyCount=0,realizedProfit=0,fillCount=0,firstTradeDate=null;const orders=input.map(order=>{const o={...order,cycleReturn:null,cycleBuyCount:null,cycleBuyCost:null,cycleNetProceeds:null,cycleProfit:null};if(o.status!=='模拟成交'||!valid(o.price)||o.price<=0||!valid(o.qty)||o.qty<=0)return o;const cost=valid(o.cost)?o.cost:0;if(o.type==='buy'){units+=o.qty;basis+=o.qty*o.price+cost;buyCount++}else if(o.type==='sell'&&units>0&&o.qty<=units){const allocated=basis*o.qty/units,received=o.qty*o.price-cost,profit=received-allocated;o.cycleBuyCount=buyCount;o.cycleBuyCost=allocated;o.cycleNetProceeds=received;o.cycleProfit=profit;o.cycleReturn=allocated>0?profit/allocated*100:null;realizedProfit+=profit;units-=o.qty;basis-=allocated;if(units===0){basis=0;buyCount=0}}else return o;fillCount++;firstTradeDate??=o.date;return o});return {orders,realizedProfit,openCost:basis,openUnits:units,fillCount,firstTradeDate}}
 function signalPlan(data,code,p){
  const raw=series(data,code).filter(b=>!p.end||b.date<=p.end),baseline=signals(raw,{enhanced:p.enhanced});
  if(!p.wyckoff)return {raw,signals:baseline,wyckoff:null};
  const result=WyckoffEngine.integrate(raw,baseline);return {raw,signals:result.signals,wyckoff:{...result,rows:result.rows.filter(x=>x.date>=p.start&&x.date<=p.end)}};
 }
 function backtest(data,code,p){
 const {raw,signals:all,wyckoff}=signalPlan(data,code,p);
 const inRange=x=>x.date>=p.start&&x.date<=p.end;
 const bars=raw.filter(inRange),confirmedByDate=new Set(raw.map(b=>b.date));
 const chartBars=series(data,code,{includeLive:true});
 const confirmedSignals=all.filter(inRange);
 const provisionalSignals=chartBars.some(b=>inRange(b)&&!confirmedByDate.has(b.date))
  ?signals(chartBars.filter(b=>b.date<=p.end).map(b=>({...b,completed:confirmedByDate.has(b.date)})),{enhanced:p.enhanced}).filter(s=>s.provisional&&inRange(s)):[];
 const marketByCode=new Map(CATALOG.map(a=>[a.code,a.market||'CN']));
 const market=marketByCode.get(code)||'CN';
 // Use observed dates in the same market, so a missing or provisional bar never rolls an order forward.
 const ownDates=new Set(chartBars.map(b=>b.date)),sessionDates=new Set(ownDates);
 for(const [other,record] of Object.entries(data.instruments||{})){
  if(other!==code&&marketByCode.get(other)!==market)continue;
  if(other!==code)for(const b of series(data,other,{includeLive:true}))sessionDates.add(b.date);
  const quote=record?.latest_quote;
  if(validDate(quote?.date)&&valid(quote.open)&&quote.open>0)sessionDates.add(quote.date);
 }
 const sessions=[...sessionDates].sort(),nextSession=new Map(sessions.map((date,i)=>[date,sessions[i+1]??null]));
 const benchMaps=p.marketGate&&market==='CN'
  ?BENCH_CODES.map(c=>new Map(series(data,c).map((b,i,arr)=>[b.date,i>=9?{close:b.close,ma10:mean(arr.slice(i-9,i+1).map(x=>x.close))}:null]))):null;
 const orders=[],scheduled=new Map();
 const shownSignals=[...confirmedSignals,...provisionalSignals].sort((a,b)=>a.date.localeCompare(b.date));
 for(const s of shownSignals){
  const executionMode=s.type==='buy'&&s.grade==='A'?(p.aExecution==='signal_open'?'signal_open':'next_open'):p.execution;
  const date=s.provisional?null:(executionMode==='vwap'||executionMode==='signal_open')?s.date:nextSession.get(s.date)??null;
  const order={signal:s.date,date,type:s.type,grade:s.grade,executionMode,status:'未成交/跳过',reason:'',price:null,qty:0,cost:null,positionPct:null};
  orders.push(order);
  if(s.provisional){order.status='待信号确认';order.reason='盘中信号会随刷新变化；收盘确认后才进入历史回测';continue;}
  if(s.filtered)order.reason=s.filterReason||'三因子过滤';
  else if(s.grade==='C')order.reason='C级默认跳过';
  else if(s.type==='buy'&&benchMaps){
   const benchmarks=benchMaps.map(m=>m.get(s.date));
   if(benchmarks.some(x=>!x))order.reason='六ETF历史不足，暂停该笔新增模拟';
   else if(benchmarks.filter(x=>x.close<x.ma10).length>=4)order.reason='六ETF中至少4只低于MA10，过滤买入';
  }
  if(order.reason)continue;
  if(date&&date>p.end){order.status='区间外';order.reason=(executionMode==='vwap'||executionMode==='signal_open'?'信号日':'下一交易日')+'超出当前回测结束日';}
  else if(!date||!confirmedByDate.has(date)){
   const historicalGap=date&&sessions.at(-1)>date;
   order.status=historicalGap?'未成交/跳过':(executionMode==='vwap'||executionMode==='signal_open'?'待执行日线':'待次日日线');
   order.reason=!date?'等待执行日的收盘日线'
    :ownDates.has(date)?'执行日日线尚未确认收盘':'当前快照缺少执行日的本标的日线';
   if(historicalGap)order.reason+='，订单未顺延';
  }else scheduled.set(date,{s,order,executionMode});
 }
 if(!bars.length)return {error:'所选区间没有已确认收盘日线',bars,signals:confirmedSignals,provisionalSignals,orders,wyckoff};
 const fee=p.fee/10000,slip=p.slip/10000;
 let cash=p.capital,units=0,peak=cash,dd=0;
 const net=[],hold=[];
 for(const b of bars){
  const execution=scheduled.get(b.date);
  if(execution){
   const {s,order,executionMode}=execution;
   const buy=s.type==='buy';
   let reason='',price=null,qty=0,cost=null,positionPct=null;
   if(!buy&&!units)reason='空仓，无可卖模拟单位';
   if(!reason&&buy&&cash<=0)reason='已满仓（100%），跳过买入';
   if(!reason&&buy&&p.position===100&&units>0)reason='已按100%研究仓位建仓，跳过买入';
   if(!reason){
    if(b.vol<=0||b.high===b.low)reason='无量或单一价格，保守不成交';
    else if(executionMode==='vwap'){
     if(!valid(b.intradayAverage)||b.intradayAverage<b.low||b.intradayAverage>b.high)reason='信号当日缺少可核验成交额/成交量，无法计算分时均价';
     else price=b.intradayAverage*(buy?1+slip:1-slip);
    }else if(['open','next_open','signal_open'].includes(executionMode))price=b.open*(buy?1+slip:1-slip);
    else{
     const limit=s.price*(buy?1-p.limit/100:1+p.limit/100);
     if(buy)price=b.open<=limit?Math.min(b.open*(1+slip),limit):b.low<limit?limit:null;
     else price=b.open>=limit?Math.max(b.open*(1-slip),limit):b.high>limit?limit:null;
     if(price===null)reason='次日未穿越限价，保留未成交';
    }
   }
   if(price!==null){
    if(buy){
     const lotCost=price*p.lot*(1+fee);
     const budget=Math.min(cash,(cash+units*price)*(p.position/100));
     qty=Math.floor(budget/lotCost)*p.lot;
     if(qty<=0){
      reason=cash<lotCost?'剩余现金不足一个研究交易单位（含费用）':'单次研究仓位不足一个交易单位（含费用）';
      price=null;
     }
    }else qty=units;
    if(price!==null){
     const gross=qty*price;
     cost=gross*fee;
     if(buy){cash=Math.max(0,cash-(gross+cost));units+=qty;}
     else {cash+=gross-cost;units=0;}
     const value=units*price;
     positionPct=100*value/(cash+value);
    }
   }
   const executionReason=executionMode==='vwap'?`研究成交假设（分时均价来源：${b.intradayAverageSource||'日线成交额/成交量'}）`:executionMode==='signal_open'?'研究对照情景（信号日开盘，包含前视偏差）':'研究成交假设';
   Object.assign(order,{status:price===null?'未成交/跳过':'模拟成交',reason:reason||executionReason,price,qty,cost,positionPct});
  }
  const equity=cash+units*b.close;
  peak=Math.max(peak,equity);dd=Math.max(dd,(peak-equity)/peak*100);
  net.push((equity/p.capital-1)*100);hold.push((b.close/bars[0].open-1)*100);
 }
 const summary=summarizeOrders(orders),last=bars.at(-1);
 const trades=summary.orders.filter(o=>o.status==='模拟成交').map(({signal,date,type,grade,price,qty,cost,cycleReturn})=>
  ({signal,date,type,grade,price,qty,cost,pnl:cycleReturn}));
 const completed=trades.filter(t=>t.pnl!==null);
 const openValue=summary.openUnits*last.close,openProfit=openValue-summary.openCost;
 const openPosition=summary.openUnits>0&&summary.openCost>0?{units:summary.openUnits,cost:summary.openCost,value:openValue,profit:openProfit,return:openProfit/summary.openCost*100,price:last.close,date:last.date,buyDate:trades.findLast(t=>t.type==='buy')?.date}:null;
 return {bars,wyckoff,signals:confirmedSignals,provisionalSignals,net,hold,trades,...summary,openPosition,cash,units,capital:p.capital,ret:net.at(-1),dd,completed:completed.length,win:completed.length?completed.filter(t=>t.pnl>0).length/completed.length*100:null,lastEquity:cash+units*last.close}}
 return {mean,std,valid,ema,ma,clone,demo,series,metrics,indicator,signals,factorRows,validateCatalog,validateSnapshot,summarizeOrders,signalPlan,backtest};
})();
if(typeof module!=='undefined')module.exports=RiskEngine;
