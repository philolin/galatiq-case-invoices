
(function(){
var o=document.getElementById('f-outcome'),t=document.getElementById('f-team'),s=document.getElementById('f-sort'),
n=document.getElementById('f-count'),body=document.querySelector('table.queue tbody');
var rows=[].slice.call(body.querySelectorAll('tr[data-file]'));rows.forEach(function(r,i){r.dataset.pos=i});
function show(el){return(!o.value||el.dataset.view===o.value)&&(!t.value||el.dataset.team===t.value)}
function go(){
rows.sort(function(a,b){
if(s.value==='due'){var x=a.dataset.due||'9999',y=b.dataset.due||'9999';if(x!==y)return x<y?-1:1}
return a.dataset.pos-b.dataset.pos}).forEach(function(r){body.appendChild(r)});
var shown=0;
document.querySelectorAll('[data-view]').forEach(function(el){var ok=show(el);el.hidden=!ok;
if(ok&&el.tagName==='TR')shown++});
document.querySelectorAll('[data-group]').forEach(function(h){
var any=document.querySelector('.inv[data-view="'+h.dataset.group+'"]:not([hidden])');h.hidden=!any});
n.textContent='Showing '+shown+' of '+rows.length+' invoices';
}
[o,t,s].forEach(function(c){c.addEventListener('change',go)});go();
})();
