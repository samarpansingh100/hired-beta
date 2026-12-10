const names={app:'Beta app',postgres:'PostgreSQL',worker:'Analysis worker'};
function label(key,value){
  if(value===null)return 'Check unavailable';
  if(key==='worker')return value?'Process running':'Process not found';
  if(key==='postgres')return value?'Accepting connections':'Not accepting connections';
  return value?'Responding':'Unreachable';
}
function time(value){return new Date(value).toLocaleTimeString();}
async function refresh(){
  try{
    const response=await fetch('/status.json',{cache:'no-store'});
    if(!response.ok)throw Error();
    const data=await response.json();
    for(const key of Object.keys(names)){
      const node=document.getElementById(key), state=data.state[key];
      node.textContent=label(key,state);
      node.dataset.value=state===true?'up':state===false?'down':'unknown';
    }
    document.getElementById('latency').textContent=data.app_ms===null?'HTTP health check':data.app_ms+' ms for this health check';
    document.getElementById('checked').textContent='Last checked '+time(data.checked);
    document.getElementById('events').replaceChildren(...data.events.map(event=>{
      const li=document.createElement('li');
      li.textContent=time(event.at)+' · '+names[event.service]+': '+label(event.service,event.value);
      return li;
    }));
  }catch{
    document.getElementById('checked').textContent='Dashboard not reachable. The displayed checks may be stale.';
  }
  setTimeout(refresh,5000);
}
refresh();