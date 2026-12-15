'use strict';
const {createHash}=require('node:crypto');
const target='fv4uolehlo50vlqk4p8b';
// RFC 9562 UUIDv5 with the standard URL namespace. One ID per VM and UTC minute.
function startKey(url,ms){
  const ns=Buffer.from('6ba7b8119dad11d180b400c04fd430c8','hex');
  const raw=createHash('sha1').update(ns).update(url+':start#'+Math.floor(ms/60000)).digest();
  raw[6]=(raw[6]&15)|0x50;
  raw[8]=(raw[8]&63)|0x80;
  return [[0,4],[4,6],[6,8],[8,10],[10,16]].map(([a,b])=>raw.toString('hex',a,b)).join('-');
}
exports.handler=async(event,context)=>{
  const id=process.env.INSTANCE_ID,token=context.token?.access_token;
  const log=(v)=>console.log(JSON.stringify(v));
  if(id!==target||!token)throw Error('Invalid target or service identity');
  const url='https://compute.api.cloud.yandex.net/compute/v1/instances/'+id;
  const headers={Authorization:'Bearer '+token,Accept:'application/json'};
  let phase='get';
  try{
    const r=await fetch(url,{headers,signal:AbortSignal.timeout(4000)});
    if(!r.ok)throw Error('HTTP '+r.status);
    const vm=await r.json();
    if(vm.id!==id||!vm.status)throw Error('Invalid instance');
    const result={status:vm.status,action:'none'};
    if(vm.labels?.maintenance==='on')result.action='maintenance';
    else if(vm.status==='STOPPED'&&event?.checkOnly!==true){
      phase='start';
      const key=startKey(url,Date.now());
      const s=await fetch(url+':start',{method:'POST',headers:{...headers,'Idempotency-Key':key,'Content-Type':'application/json'},body:'{}',signal:AbortSignal.timeout(6000)});
      if(!s.ok)throw Error('HTTP '+s.status);
      const op=await s.json();
      if(!op.id||op.error)throw Error('Start rejected');
      result.action='start-requested';
      result.operation=op.id;
    }
    log(result);
    return {statusCode:200,body:JSON.stringify(result)};
  }catch(e){
    const reason=/^HTTP [0-9]{3}$/.test(e.message)?e.message:e.name==='TimeoutError'?'timeout':'failed';
    log({phase,reason,retry:'next-timer'});
    throw Error('Autostart '+phase+' '+reason);
  }
};
