(function(){
document.documentElement.classList.add('js');
var main=document.querySelector('main'),o=document.getElementById('f-outcome'),t=document.getElementById('f-team'),
s=document.getElementById('f-sort'),n=document.getElementById('f-count'),body=document.querySelector('table.queue tbody'),
reader=document.getElementById('reader'),pos=reader.querySelector('.pos');
var rows=[].slice.call(body.querySelectorAll('tr[data-file]'));rows.forEach(function(r,i){r.dataset.pos=i});

function show(el){return(!o.value||el.dataset.view===o.value)&&(!t.value||el.dataset.team===t.value)}
function filter(){
rows.sort(function(a,b){
if(s.value==='due'){var x=a.dataset.due||'9999',y=b.dataset.due||'9999';if(x!==y)return x<y?-1:1}
return a.dataset.pos-b.dataset.pos}).forEach(function(r){body.appendChild(r)});
var shown=0;
document.querySelectorAll('[data-view]').forEach(function(el){var ok=show(el);el.hidden=!ok;
if(ok&&el.tagName==='TR')shown++});
n.textContent='Showing '+shown+' of '+rows.length+' invoices';
}
[o,t,s].forEach(function(c){c.addEventListener('change',filter)});filter();

document.querySelectorAll('.tile').forEach(function(a){a.addEventListener('click',function(ev){
ev.preventDefault();o.value=a.getAttribute('href').slice(1);t.value='';filter();
document.getElementById('queue').scrollIntoView()})});

function blob(doc){
if(!doc.url){var b=atob(doc.dataset.b64),a=new Uint8Array(b.length);for(var i=0;i<b.length;i++)a[i]=b.charCodeAt(i);
doc.url=URL.createObjectURL(new Blob([a],{type:doc.dataset.type}))}
return doc.url}
document.querySelectorAll('.doc .open').forEach(function(a){a.addEventListener('click',function(ev){
ev.preventDefault();window.open(blob(a.closest('.doc')),'_blank')})});

// One invoice at a time: #card-<file> shows that invoice beside its original, in the table's current order.
var current=null;
function order(){
var list=rows.filter(function(r){return !r.hidden});
return current&&list.indexOf(row(current))<0?rows:list}
function row(card){return body.querySelector('tr[data-file="'+card.dataset.file+'"]')}
function card(tr){return document.querySelector('.inv[data-file="'+tr.dataset.file+'"]')}
function route(){
var id=location.hash.slice(1),next=id.indexOf('card-')===0&&document.getElementById(id);
if(current)current.classList.remove('current');
if(!next){
main.classList.remove('reading');reader.hidden=true;
rows.forEach(function(x){x.classList.remove('seen')});
var r=current&&row(current);if(r){r.classList.add('seen');r.scrollIntoView({block:'center'})}
current=null;return}
current=next;main.classList.add('reading');reader.hidden=false;current.classList.add('current');
var list=order(),i=list.indexOf(row(current)),badge=current.querySelector('[data-testid=decision]');
pos.textContent='Invoice '+(i+1)+' of '+list.length+(badge?' · '+badge.textContent:'');
reader.querySelector('[data-go="-1"]').disabled=i<=0;reader.querySelector('[data-go="1"]').disabled=i>=list.length-1;
var doc=current.querySelector('.doc[data-b64]'),frame=doc&&doc.querySelector('iframe.pdf');
if(frame&&!frame.src)frame.src=blob(doc)+'#navpanes=0&view=FitH';
window.scrollTo(0,0)}
function go(step){
if(!current)return;var list=order(),i=list.indexOf(row(current))+step;
if(i>=0&&i<list.length){location.hash=card(list[i]).id;route()}}
body.addEventListener('click',function(ev){var tr=ev.target.closest('tr[data-file]');
if(tr&&!ev.target.closest('a'))location.hash=card(tr).id});
reader.querySelectorAll('[data-go]').forEach(function(b){b.addEventListener('click',function(){go(+b.dataset.go)})});
document.addEventListener('keydown',function(ev){
if(!current||ev.altKey||ev.ctrlKey||ev.metaKey||/INPUT|TEXTAREA|SELECT/.test(ev.target.tagName))return;
if(ev.key==='ArrowRight'){go(1);ev.preventDefault()}
else if(ev.key==='ArrowLeft'){go(-1);ev.preventDefault()}
else if(ev.key==='Escape'){location.hash='queue'}});
window.addEventListener('hashchange',route);route();
})();
