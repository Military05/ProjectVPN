const assert=require('node:assert/strict'),{handler}=require('./index.js');
const id=process.env.INSTANCE_ID='fv4uolehlo50vlqk4p8b';
let vm={id,status:'RUNNING'},posts=[],err=0;const ctx={token:{access_token:'mock'}};
global.fetch=async (url,opts)=>{if(url.endsWith(':start')){posts.push(opts.headers['Idempotency-Key']);if(err)return {ok:false,status:err};return {ok:true,json:async()=>({id:'test'})}}return {ok:true,json:async()=>vm}};
(async()=>{for(const status of ['RUNNING','STARTING','STOPPING','RESTARTING','UPDATING','PROVISIONING','ERROR']){vm.status=status;await handler({},ctx)}
vm.status='STOPPED';vm.labels={maintenance:'on'};await handler({},ctx);vm.labels={};await handler({checkOnly:true},ctx);assert.equal(posts.length,0);Date.now=()=>120005;await Promise.all([handler({},ctx),handler({},ctx)]);assert.equal(posts[0],posts[1]);assert.equal(posts[0],'6d0f0db8-ab0b-5a45-9d02-0920305bc629');err=429;await assert.rejects(handler({},ctx));err=0;Date.now=()=>180005;await handler({},ctx);assert.notEqual(posts[2],posts[3]);process.env.INSTANCE_ID='elsewhere';await assert.rejects(handler({},ctx));console.log('function tests passed')})()
