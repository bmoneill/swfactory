// Deploy banner: polls /deploy/status, follows a deploy or restart, and reloads when it finishes.
(function(){
 var el=document.getElementById('deploy-banner'); if(!el) return;
 var was=false, hold=0;
 function title(s){
  var r=s.action==='restart';
  return {queued:r?'Restart requested':'Deploy requested',building:'Building and testing the new release',
          restarting:r?'Restarting the factory':'Restarting onto the new release',healthy:r?'Restarted':'Deployed',
          failed:r?'Restart failed':'Deploy failed',rolled_back:'Deploy rolled back'}[s.state]||s.state;
 }
 function show(msg,cls){el.hidden=false;el.className='flash '+cls;el.textContent=msg;}
 function next(ms){setTimeout(poll,ms);}
 try{var done=sessionStorage.getItem('deploy-done');
     if(done){sessionStorage.removeItem('deploy-done');show(done,'ok');hold=Date.now()+10000;}}catch(e){}
 function poll(){
  fetch('/deploy/status',{credentials:'same-origin'})
   .then(function(r){if(!r.ok) throw 0; return r.json();})
   .then(function(s){
     var label=title(s)+(s.sha?' '+s.sha:'')+(s.message?': '+s.message:'');
     if(s.active){was=true;show(label,'warn');return next(2000);}
     if(was){
       was=false;
       // A deploy or restart finished: this server is a new process, so reload to show its pages.
       if(s.state==='healthy'){try{sessionStorage.setItem('deploy-done',label);}catch(e){} return location.reload();}
       if(s.state==='failed'||s.state==='rolled_back'){show(label,'bad');return next(15000);}
     }
     if(s.state==='queued'){show(label,'warn');}               // requested, but no supervisor is reporting
     else if(s.recent&&(s.state==='failed'||s.state==='rolled_back')){show(label,'bad');}
     else if(Date.now()>hold){el.hidden=true;}
     next(15000);
   })
   .catch(function(){if(was){show('The factory is restarting; this page will reload when it is back.','warn');next(2000);}else{next(15000);}});
 }
 poll();
})();
