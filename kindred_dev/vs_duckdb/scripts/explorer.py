"""Generate an offline report with embedded local SQL and no external dependencies."""

import csv
import json
import re

from prepare import BASE, REPO

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Doris 和 DuckDB · 本地 Parquet 热测</title>
<style>
*{box-sizing:border-box}body{background:#f4f6f7;margin:0;color:#172e38;font:15px/1.55 system-ui,sans-serif}
main{max-width:1200px;margin:32px auto;padding:0 22px}h1{font-size:30px;letter-spacing:-.7px;margin:3px 0}
p{margin:6px 0 18px;color:#526872}b{color:#105654}input,select,button{font:inherit;color:inherit;background:white}
select,input{border:1px solid #c6d0d6;border-radius:6px;padding:7px 9px;max-width:100%}
nav{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}input{flex:1;min-width:180px}
#metrics{display:flex;gap:30px;flex-wrap:wrap;background:#142f3b;color:#d0e5ef;padding:20px;border-radius:10px}
#metrics strong{display:block;font-size:24px;color:white}.d{color:#a44218}.u{color:#00756d}
.scroll{overflow:auto;max-height:65vh;border:1px solid #dce4e7;border-radius:9px;background:white}
table{font-variant-numeric:tabular-nums;border-collapse:separate;border-spacing:0;width:100%;white-space:nowrap}
td,th{padding:9px 12px;text-align:right;border-bottom:1px solid #e8eff2}
td:nth-child(-n+2),th:nth-child(-n+2){text-align:left}th{position:sticky;top:0;background:#e9eff1;z-index:1}
button{border:0;cursor:pointer;background:none;font-weight:650;padding:0;text-decoration:underline}
tr:hover{background:#f7fafb}pre{white-space:pre-wrap;overflow-wrap:anywhere;text-align:left;margin:4px 0}
.bar{display:inline-block;width:126px;height:10px;background:#eff3f5;position:relative;margin-left:12px}
.bar:before{content:"";position:absolute;left:50%;height:100%;border-left:1px solid #7a8e98}
i{position:absolute;top:0;height:100%;background:currentColor}small{font-weight:650;letter-spacing:2px}
</style>
<main>
<small>YIHUDB　/　4 核　/　8 GiB　/　原始 SQL</small>
<h1>Doris 和 DuckDB 的热查询耗时</h1>
<p>按查询 ID 查看 SQL 和计时范围。仅汇总两端结果一致、四轮计时完整且通过缓存审计的查询。</p>
<nav><select id="filter" aria-label="用例范围">
<option value="pq">Parquet 查询</option><option value="all">全部用例</option>
<option value="family">F01–F49</option><option value="off">有 OFFSET</option>
<option value="rest">Parquet 无 OFFSET</option><option value="fail">未纳入排名</option>
<option value="d">Doris 更快</option><option value="u">DuckDB 更快</option></select>
<input id="find" aria-label="搜索" placeholder="搜索 Q381、JOIN、家族名或错误">
<select id="sort" aria-label="排序"><option value="gap">按耗时差绝对值</option><option value="id">按用例编号</option>
<option value="high">按比值从高到低</option><option value="low">按比值从低到高</option></select></nav>
<div id="metrics"></div>
<p>比值为 Doris ÷ DuckDB。<b class="d">向左表示 Doris 更快</b>，<b class="u">向右表示 DuckDB 更快</b>。条长使用对数刻度，中心为 1 倍。</p>
<div class="scroll"><table><thead><tr><th>用例</th><th>家族</th><th>Doris 毫秒</th><th>DuckDB 毫秒</th>
<th>耗时比与方向</th><th>返回行数</th></tr></thead><tbody id="rows"></tbody></table></div>
</main>
<script>
const records=__DATA__;
const $=id=>document.getElementById(id), fmt=n=>Number(n).toLocaleString('zh-CN',{maximumFractionDigits:2});
const label={different:'结果不一致',error:'执行错误',hot:'温控中断',excluded:'核验未通过'};
function paint(){
 const term=$('find').value.toLowerCase(),mode=$('filter').value;
 let list=records.filter(r=>{
    let pq=r.family!=='常量等无表查询';
    return ({pq,all:true,family:r.family.startsWith('F'),off:r.off,rest:pq&&!r.off,fail:!r.x,d:r.x&&r.x<1,u:r.x>1})[mode] &&
      [r.id,r.family,r.sql,r.reason].join(' ').toLowerCase().includes(term);
 });
 const order=$('sort').value;
 const gap=r=>Math.abs(r.d-r.u);
 list.sort((a,b)=>order==='id'?a.id.slice(1)-b.id.slice(1):
    !!a.x!==!!b.x?Number(!!b.x)-Number(!!a.x):order==='gap'?gap(b)-gap(a):order==='high'?b.x-a.x:a.x-b.x);
 const good=list.filter(r=>r.x),sum=k=>good.reduce((acc,r)=>acc+r[k],0)/1000;
 const m=$('metrics');m.replaceChildren();
 for(let [k,n] of [['可比 / 筛选',good.length+' / '+list.length],['Doris 合计',fmt(sum('d'))+' 秒'],
  ['DuckDB 合计',fmt(sum('u'))+' 秒'],['总耗时比',good.length?fmt(sum('d')/sum('u'))+' ×':'—'],
  ['更快条数 · Doris / DuckDB',good.filter(r=>r.x<1).length+' / '+good.filter(r=>r.x>1).length]]){
    const box=document.createElement('div'),number=document.createElement('strong');number.textContent=n;box.append(k,number);m.append(box);
 }
 const body=$('rows');body.replaceChildren();
 for(const r of list){
  const tr=body.insertRow(),btn=document.createElement('button');btn.textContent=r.id;tr.insertCell().append(btn);
  tr.insertCell().textContent=r.family;
  if(r.x){
    tr.insertCell().textContent=fmt(r.d);tr.insertCell().textContent=fmt(r.u);
    let td=tr.insertCell(),size=Math.min(50,Math.abs(Math.log2(r.x))*7);
    td.className=r.x<1?'d':'u';td.textContent=Number(r.x).toFixed(3)+' ×';
    const bar=document.createElement('span'),fill=document.createElement('i');bar.className='bar';
    fill.style.width=size+'%';fill.style.left=(r.x<1?50-size:50)+'%';bar.append(fill);td.append(bar);
    tr.insertCell().textContent=fmt(r.rows);
  }else{const td=tr.insertCell();td.colSpan=4;td.textContent=label[r.status]}
  btn.onclick=()=>{
    if(tr.nextElementSibling?.classList.contains('detail')){tr.nextElementSibling.remove();return}
    const detail=body.insertRow(tr.sectionRowIndex+1),td=detail.insertCell(),pre=document.createElement('pre');
    detail.className='detail';td.colSpan=6;pre.textContent=r.sql+'\n\n'+(r.reason||r.range);td.append(pre);
  };
 }
}
for(let id of ['find','filter','sort'])$(id).oninput=paint;
paint();
</script></html>"""


def build():
    records = []
    with (BASE / "result/queries.csv").open() as f:
        for r in csv.DictReader(f):
            sql = (
                (REPO.parent / "yihudb/test/queries_full" / (r["id"] + ".sql")).read_text().strip()
            )
            view = {k: r[k] for k in ("id", "family", "status", "reason")}
            view.update(
                sql=sql,
                off=bool(re.search(r"\boffset\b", sql, re.IGNORECASE)),
                rows=r["result_rows"],
                x=float(r["doris_over_duck"] or 0),
                d=float(r["doris_ms"] or 0),
                u=float(r["duck_ms"] or 0),
            )
            if view["x"]:
                view["range"] = "　".join(
                    f"{title} {float(r[k + '_min_ms']):.2f}–{float(r[k + '_max_ms']):.2f} ms"
                    for k, title in [("doris", "Doris"), ("duck", "DuckDB")]
                )
            records.append(view)
    data = json.dumps(records, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    (BASE / "docs/explorer.html").write_text(PAGE.replace("__DATA__", data))


if __name__ == "__main__":
    build()
