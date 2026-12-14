import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, mkdir, writeFile, rm, readFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';
import './ts-extension-resolver.mjs';
const { CompatibleNativeProvider: ShellAgentSessionProvider } = await import('./fixtures/compatible-native-provider.mjs');
const { ShellTmuxSender } = await import('../src/adapters/shell-tmux-sender.ts');
const { MeshTaskStore } = await import('../src/mcp/mesh-task-store.ts');
const { MeshTaskCoordinator } = await import('../src/mcp/mesh-task-coordinator.ts');
const { WorkspaceWorkerRouter } = await import('../src/mcp/workspace-worker.ts');
const { startIsolatedWorker } = await import('../src/mcp/workspace-worker-server.ts');
const { TmuxTransportAdapter } = await import('../src/adapters/tmux-transport-adapter.ts');
const { CapacityQueueStore } = await import('../src/core/capacity-queue-store.ts');
const id='11111111-1111-4111-8111-111111111111';
const scope={workspaceId:'workspace.example',sessionId:id};
const receipt=state=>({state,reason_code:'fixture',attempted:state==='refused'?false:true,retryable:false,timestamp:new Date().toISOString(),evidence_kind:'transport_receipt'});
async function dir(t){const root=await mkdtemp(join(tmpdir(),'mesh-review-'));t.after(()=>rm(root,{recursive:true,force:true}));return root;}
function provider(run, extra={}) {return new ShellAgentSessionProvider({agentId:'agent.example',agentType:'claude',agentSessionPath:'/bridge/agent-session.sh',agentSendPath:'/bridge/agent-send.sh',agentNativeCallPath:'/bridge/agent-native-call.mjs',workspaceRoots:{[scope.workspaceId]:['/workspace']},run,...extra});}

test('configured cloud checks share in-flight work and refresh subsequent requests',async()=>{
 let checks=0;
 const run=async(command,args)=>{assert.equal(command,'ionice');assert.deepEqual(args.slice(0,6),['-c','3','nice','-n','19','python3']);assert.ok(args.includes('--resolve-complete'));checks++;await new Promise(r=>setTimeout(r,5));return {code:0,stdout:'{"candidates":[]}',stderr:''};};
 const options={cloudSessions:{[scope.workspaceId]:['session_example']}};const p=provider(run,options),peer=provider(run,options);
 assert.deepEqual(await Promise.all([p.resolve({...scope,sessionId:'cse_example'}),p.resolve({...scope,sessionId:'session_example'})]),['session_example','session_example']);
 await p.resolve({...scope,sessionId:'https://claude.ai/code/session_example'});await peer.resolve({...scope,sessionId:'session_example'});assert.equal(checks,3);
});
test('configured cloud check failure stays unknown and retryable',async()=>{
 const p=provider(async()=>({code:124,stdout:'',stderr:'private'}),{cloudSessions:{[scope.workspaceId]:['session_example']}});
 await assert.rejects(p.resolve({...scope,sessionId:'session_example'}),e=>e.code==='session_selector_unknown'&&e.retryable===true);
});
test('candidate authorization has one aggregate deadline',async()=>{
 const p=provider(async(command)=>command==='python3'?{code:0,stdout:JSON.stringify({candidates:[id]}),stderr:''}:{code:0,stdout:JSON.stringify({agent_type:'claude',sessions:[{session_id:id,cwd:'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''},{resolutionTimeoutMs:25});
 const start=Date.now();await assert.rejects(p.resolve({...scope,sessionId:'session_example',authorize:()=>new Promise(()=>{})}),{code:'session_selector_unknown'});assert.ok(Date.now()-start<500);
});
for (const urgent of [false,true]) test(`ordinary receipt-shaped JSON remains the exact reply urgent=${urgent}`,async()=>{
 const text=JSON.stringify({status:'queued',sessionId:'data',correlationId:'content',delivery:{attempted:false}});
 const p=provider(async(command,args)=>args[2]==='inspect'?{code:0,stdout:JSON.stringify({agent_type:'codex',sessions:[{session_id:id,cwd:'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''}:args[2]==='writer-status'?{code:0,stdout:JSON.stringify({agent:'codex',sessionId:id,writers:[{pid:1,kind:'codex'}]}),stderr:''}:{code:0,stdout:text,stderr:''},{agentType:'codex'});
 const sent=await p.send({...scope,message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'k',urgent});assert.equal(sent.reply,text);
});
test('pre-paste correlation rejection is refused and post-submit exit 66 stays a collector error',async()=>{
 for(const [code,state] of [[82,'refused'],[66,undefined],[66,'refused']]){const sender=new ShellTmuxSender({agentSendPath:'/bridge/send',agentType:'codex',run:async()=>({code,stdout:'',stderr:state==='refused'?'UNCORRELATED-OUTPUT: current correlation already exists before send; prompt was not pasted':'UNCORRELATED-OUTPUT: agent produced output without the expected result markers'})});const sent=await sender.send({target_agent_id:'agent.example',tmux_target:'example',prompt:'hello',message_id:'m',context_id:'c',idempotency_key:'k'});assert.equal(sent.delivery?.state,state);if(state==='refused')assert.equal(sent.delivery.attempted,false);else assert.equal(sent.result_error_code,'result_uncorrelated');}
});
test('restart recovers a durable reply and read receipt atomically without execute',async t=>{
 const root=await dir(t);const store=new MeshTaskStore({stateDir:root});const {task}=await store.create({principalId:'owner',principalKind:'user',requesterId:'agent.sender',targetAgentId:'agent.example',...scope,domainId:'domain.example',message:'hello',labels:[],idempotencyKey:'one'});await store.update({...task,status:'working',delivery:receipt('read')});let sends=0;
 const c=new MeshTaskCoordinator({store,execute:async()=>{sends++;throw Error('must not send');},recover:async()=>({text:'durable reply',delivery:receipt('read')})});await c.resume();for(let n=0;n<100&&await c.nonterminalTaskCount();n++)await new Promise(r=>setTimeout(r,5));const result=await store.get(task.task_id);assert.equal(result.status,'completed');assert.equal(result.result.text,'durable reply');assert.equal(result.delivery.state,'read');assert.equal(sends,0);const events=(await readFile(join(root,'mcp-task-events.ndjson'),'utf8')).trim().split('\n').map(JSON.parse);assert.equal(events.filter(e=>e.data.status==='completed').length,1);
});
for(const legacy of [false,true])for(const state of ['reply','queued','refused','interrupted'])test(`broker evidence legacy=${legacy} outcome=${state}`,async t=>{
 const root=await dir(t);const config={id:'worker.example',principalId:'owner',agentId:'agent.example',workspaceId:scope.workspaceId,accessMode:'workspace-write',socketPath:join(root,'worker.sock'),control:root,repository:'/workspace',provider:'claude'};
 const task={schema:'agent-mesh.mcp-task.v1',task_id:'task',message_id:'m',context_id:'c',principal_id:'owner',target_agent_id:'agent.example',workspace_id:scope.workspaceId,worker_id:config.id,access_mode:config.accessMode,session_mode:'fresh',session_id:id,message:'hello',idempotency_key:'key'};
 let sends=0;
 const server=legacy?createServer(async(req,res)=>{for await(const _ of req){};res.end(JSON.stringify({taskId:task.task_id,workerId:config.id,accessMode:config.accessMode,sessionId:id,...(state==='reply'?{text:'answer'}:{error:state==='interrupted'?'delivery_uncertain':'result_no_output'})}));}):await startIsolatedWorker(config,{send:async()=>{sends++;if(state==='interrupted')throw Error('private');return state==='reply'?{ok:true,reply:'answer'}:{ok:state==='queued',delivery:receipt(state)};}});
 if(legacy)await new Promise(r=>server.listen(config.socketPath,r));t.after(()=>new Promise(r=>server.close(r)));
 const router=new WorkspaceWorkerRouter([config]);const updates=[];let output;try{output=await router.execute(task,{bindSession:async()=>{},recordDelivery:async d=>updates.push(d)});}catch{}
 assert.equal(updates.at(-1)?.state,state==='reply'?'read':legacy||state==='interrupted'?'unknown':state);
 if(state==='reply')assert.equal(output.text,'answer');
 if(!legacy){const recovered=await router.recover(task);if(state==='reply')assert.equal(recovered.text,'answer');assert.equal(sends,1);const journal=await readFile(join(root,'worker-events.ndjson'),'utf8');assert.match(journal,/"delivery"/);}
});
test('uncertain capacity send closes its queue item and never retries',async t=>{
 const root=await dir(t);let allow=false,sends=0;
 const capacity={provider:'example',harness:'example',workClass:'L2'};const route={target_agent_id:'agent.example',tmux_target:'example',enable_real_send:true,capacity};
 const a=new TmuxTransportAdapter({stateDir:root,routes:[route],capacityBroker:{admit:async()=>({decision:allow?'admit':'defer',retryAt:0,decisionId:'fixture',configHash:'fixture',workClass:'L2',concurrencyTarget:1,reasons:[]})},sender:{send:async()=>{sends++;throw Error('uncertain');}}});
 const envelope={message_id:'m',conversation_id:'c',correlation_id:'task',content:{text:'hello'},ttl:3,hop_count:0,idempotency_key:'k',from:'agent.sender',to:'agent.example'};const delivery={id:'d',message_id:'m',target_agent_id:'agent.example'};
 await a.dispatch(delivery,envelope);allow=true;await a.drainCapacityQueue();assert.equal((await new CapacityQueueStore({stateDir:root}).waiting()).length,0);await a.drainCapacityQueue();assert.equal(sends,1);
});

test('actual bridge pre-paste branch uses a distinct refusal exit',async()=>{
 const {spawnSync}=await import('node:child_process');const source=await readFile(new URL('../../tmux-bridge/bin/agent-send.sh',import.meta.url),'utf8');const start=source.indexOf('if [[ "$AGENT_NAME" == codex && -n "$RESULT_TOKEN" ]]; then');const end=source.indexOf('\nfi',start)+3;assert.ok(start>0&&end>start);const result=spawnSync('bash',['-c','mtmux() { echo "$RESULT_BEGIN"; }; '+source.slice(start,end)],{env:{...process.env,AGENT_NAME:'codex',RESULT_TOKEN:'token',RESULT_BEGIN:'BEGIN',RESULT_END:'END',PROTOCOL_ANCHOR:'ANCHOR',TARGET:'synthetic'},encoding:'utf8'});assert.equal(result.status,82);assert.match(result.stderr,/prompt was not pasted/);
});

test('audit recovery requires the exact adapter, task and message and never submits',async()=>{
 const {recoverMeshTask}=await import('../src/mcp/mesh-mcp.ts');const task={task_id:'task',message_id:'message',session_id:id};let submits=0;
 const gateway={submitEnvelope:async()=>{submits++;throw Error('must not send');},listAudit:async query=>{assert.equal(query.message_id,'message');return [{details:{adapter_id:'agent-session-transport',adapter_details:{correlation_id:'other',reply:'wrong'}}},{details:{adapter_id:'tmux-transport',adapter_details:{correlation_id:'task',reply:'wrong adapter'}}},{details:{adapter_id:'agent-session-transport',adapter_details:{correlation_id:'task',reply:'persisted'}}}];}};
 const result=await recoverMeshTask(gateway,task);assert.equal(result.text,'persisted');assert.equal(result.delivery.state,'read');assert.equal(submits,0);
});
for (const legacyJournal of [false,true]) test(`broker restart recovers its journal after the native session was bound legacy=${legacyJournal}`,async t=>{
 const root=await dir(t);const config={id:'worker.example',principalId:'owner',agentId:'agent.example',workspaceId:scope.workspaceId,accessMode:'workspace-write',socketPath:join(root,'worker.sock'),control:root,repository:'/workspace',provider:'codex'};
 const request={schema:'agent-mesh.mcp-task.v1',task_id:'task',message_id:'m',context_id:'c',principal_id:'owner',target_agent_id:'agent.example',workspace_id:scope.workspaceId,worker_id:config.id,access_mode:config.accessMode,session_mode:'fresh',session_id:id,message:'hello',idempotency_key:'key'};
 const native='22222222-2222-4222-8222-222222222222';let sends=0;let server=await startIsolatedWorker(config,{send:async()=>{sends++;return {ok:true,reply:'journal reply',session_id:native};}});t.after(()=>new Promise(r=>server.close(r)));const router=new WorkspaceWorkerRouter([config]);await router.execute(request,{bindSession:async()=>{},recordDelivery:async()=>{}});await new Promise(r=>server.close(r));
 if(legacyJournal){const journal=join(root,'worker-events.ndjson');const entries=(await readFile(journal,'utf8')).trim().split('\n').map(JSON.parse);for(const entry of entries){delete entry.requestSessionId;delete entry.delivery;if(entry.receipt)delete entry.receipt.delivery;}await writeFile(journal,entries.map(JSON.stringify).join('\n')+'\n');}
 server=await startIsolatedWorker(config,{send:async()=>{sends++;throw Error('must not send');}});
 const recovered=await router.recover(legacyJournal?request:{...request,session_id:native});assert.equal(recovered.text,'journal reply');assert.equal(recovered.sessionId,native);assert.equal(sends,1);
});

test('an interrupted capacity claim becomes terminal without a send',async t=>{
 const {TmuxDispatchStore}=await import('../src/core/tmux-dispatch-store.ts');const root=await dir(t);let allow=false,sends=0;const capacity={provider:'example',harness:'example',workClass:'L2'};const a=new TmuxTransportAdapter({stateDir:root,routes:[{target_agent_id:'agent.example',tmux_target:'example',enable_real_send:true,capacity}],capacityBroker:{admit:async()=>({decision:allow?'admit':'defer',retryAt:0,decisionId:'fixture',configHash:'fixture',workClass:'L2',concurrencyTarget:1,reasons:[]})},sender:{send:async()=>{sends++;return {ok:true,reply:'unexpected'};}}});
 const envelope={message_id:'m',conversation_id:'c',correlation_id:'task',content:{text:'hello'},ttl:3,hop_count:0,idempotency_key:'k',from:'agent.sender',to:'agent.example'};const delivery={id:'d',message_id:'m',target_agent_id:'agent.example'};await a.dispatch(delivery,envelope);await new TmuxDispatchStore({stateDir:root}).claim('k');allow=true;const [result]=await a.drainCapacityQueue();assert.equal(result.status,'unknown');assert.equal((await new CapacityQueueStore({stateDir:root}).waiting()).length,0);await a.drainCapacityQueue();assert.equal(sends,0);
});

test('configured cloud collision beyond the local budget resolves locally under workspace and principal checks',async t=>{
 const {execFileSync}=await import('node:child_process');const root=await dir(t);const projects=join(root,'projects');await mkdir(join(projects,'example'),{recursive:true});const old=join(projects,'example',`${id}.jsonl`);await writeFile(old,' '.repeat(64*1024)+'\n'+JSON.stringify({type:'bridge-session',sessionId:id,bridgeSessionId:'session_example'})+'\n'+' '.repeat(64*1024));for(let n=0;n<20;n++)await writeFile(join(projects,'example',`${String(n).padStart(8,'0')}-1111-4111-8111-111111111111.jsonl`),' '.repeat(128*1024));
 let checks=0,outside=false;const resolver=new URL('../../tmux-bridge/bin/session-link-sources.py',import.meta.url).pathname;const p=provider(async(command,args)=>{
  if(command==='ionice'){checks++;const stdout=execFileSync('python3',['-B',resolver,...args.slice(7)],{encoding:'utf8',env:{...process.env,HOME:root,CLAUDE_SESSION_ROOT:projects,CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph')}});return {code:0,stdout,stderr:''};}
  assert.equal(args[2],'inspect');return {code:0,stdout:JSON.stringify({agent_type:'claude',sessions:[{session_id:id,cwd:outside?'/outside':'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''};
 },{cloudSessions:{[scope.workspaceId]:['session_example']}});
 assert.equal(await p.resolve({...scope,sessionId:'session_example'}),id);await assert.rejects(p.resolve({...scope,sessionId:'cse_example',authorize:async()=>false}),{code:'session_selector_unknown'});outside=true;await assert.rejects(p.resolve({...scope,sessionId:'session_example'}),{code:'session_selector_unknown'});assert.equal(checks,3);
});

test('a started broker journal entry is not replayed after interruption',async t=>{
 const {createHash}=await import('node:crypto');const root=await dir(t);const config={id:'worker.example',principalId:'owner',agentId:'agent.example',workspaceId:scope.workspaceId,accessMode:'workspace-write',socketPath:join(root,'worker.sock'),control:root,repository:'/workspace',provider:'codex'};const task={schema:'agent-mesh.mcp-task.v1',task_id:'task',message_id:'m',context_id:'c',principal_id:'owner',target_agent_id:'agent.example',workspace_id:scope.workspaceId,worker_id:config.id,access_mode:config.accessMode,session_mode:'fresh',session_id:id,message:'hello',idempotency_key:'key'};
 const input=createHash('sha256').update(JSON.stringify([task.task_id,task.principal_id,task.target_agent_id,task.workspace_id,task.workspace_path,task.worker_id,task.access_mode,task.session_id,task.session_mode,task.message_id,task.context_id,task.message,task.idempotency_key])).digest('hex');await writeFile(join(root,'worker-events.ndjson'),JSON.stringify({taskId:task.task_id,input,requestSessionId:id,sessionId:id,status:'started',delivery:receipt('accepted')})+'\n');let sends=0;const server=await startIsolatedWorker(config,{send:async()=>{sends++;throw Error('must not send');}});t.after(()=>new Promise(r=>server.close(r)));const router=new WorkspaceWorkerRouter([config]);let delivery;assert.equal((await router.execute(task,{bindSession:async()=>{},recordDelivery:async d=>{delivery=d;}})).error.code,'delivery_uncertain');assert.equal(delivery.state,'unknown');assert.equal((await router.recover(task)).delivery.state,'unknown');assert.equal(sends,0);
});

test('original durable task identity survives a later native binding for legacy journal recovery',async t=>{
 const root=await dir(t);const store=new MeshTaskStore({stateDir:root});const {task}=await store.create({principalId:'owner',principalKind:'user',requesterId:'agent.sender',targetAgentId:'agent.example',workspaceId:scope.workspaceId,domainId:'domain.example',message:'hello',labels:[],idempotencyKey:'original',sessionMode:'fresh',sessionProvider:'codex'});const native='22222222-2222-4222-8222-222222222222';await store.update({...task,status:'working',session_id:native});assert.equal((await store.getInitial(task.task_id)).session_id,task.session_id);assert.equal((await store.get(task.task_id)).session_id,native);
});

test('execution refuses a saved cloud destination that now resolves locally',async()=>{
 let sends=0;const p=provider(async(command,args)=>command==='ionice'?{code:0,stdout:JSON.stringify({candidates:[id]}),stderr:''}:args[2]==='inspect'?{code:0,stdout:JSON.stringify({agent_type:'claude',sessions:[{session_id:id,cwd:'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''}:args[2]==='writer-status'?{code:0,stdout:JSON.stringify({agent:'claude',sessionId:id,discovery:{complete:true},writers:[{pid:1,kind:'claude-cli'}]}),stderr:''}:(sends++,{code:0,stdout:'local reply',stderr:''}),{cloudSessions:{[scope.workspaceId]:['session_example']}});
 const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.state,'refused');assert.equal(result.delivery.reason_code,'destination_changed');assert.equal(result.delivery.attempted,false);assert.equal(sends,0);
});
test('a remembered negative check is refreshed before a subsequent lookup',async()=>{
 let checks=0;const p=provider(async(command,args,options)=>{if(command==='ionice'){checks++;if(checks>1)assert.deepEqual(JSON.parse(options.input),{source:['1']});return {code:0,stdout:JSON.stringify({candidates:checks===1?[]:[id],checkpoint:{source:['1']}}),stderr:''};}return {code:0,stdout:JSON.stringify({agent_type:'claude',sessions:[{session_id:id,cwd:'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''};},{cloudSessions:{[scope.workspaceId]:['session_example']}});assert.equal(await p.resolve({...scope,sessionId:'session_example'}),'session_example');await assert.rejects(p.resolve({...scope,sessionId:'session_example',authorize:async()=>false}),{code:'session_selector_unknown'});assert.equal(checks,2);
});
test('unversioned stdout on a delivery-only route is unknown, never a reply',async()=>{
 const p=provider(async(command)=>command==='ionice'?{code:0,stdout:'{"candidates":[]}',stderr:''}:{code:0,stdout:JSON.stringify({status:'queued',held:true,agent:'claude',sessionId:'session_example',correlationId:'task'}),stderr:''},{cloudSessions:{[scope.workspaceId]:['session_example']}});const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.state,'unknown');assert.equal(result.reply,undefined);
});
for(const urgent of [false,true])test(`exit zero always preserves schema-shaped result urgent=${urgent}`,async()=>{
 const text=JSON.stringify({schema:'agent-mesh.transport-receipt.v1',status:'queued',agent:'codex',sessionId:id,correlationId:'task'});const p=provider(async(command,args)=>args[2]==='inspect'?{code:0,stdout:JSON.stringify({agent_type:'codex',sessions:[{session_id:id,cwd:'/workspace/project',updated_at:new Date().toISOString()}]}),stderr:''}:args[2]==='writer-status'?{code:0,stdout:JSON.stringify({agent:'codex',sessionId:id,writers:[{pid:1,kind:'codex'}]}),stderr:''}:{code:0,stdout:text,stderr:''},{agentType:'codex'});const result=await p.send({...scope,message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key',urgent});assert.equal(result.reply,text);
});
test('audit receipt-only recovery retains its evidence and native binding atomically',async t=>{
 const {recoverMeshTask}=await import('../src/mcp/mesh-mcp.ts');const root=await dir(t);const store=new MeshTaskStore({stateDir:root});const {task}=await store.create({principalId:'owner',principalKind:'user',requesterId:'agent.sender',targetAgentId:'agent.example',workspaceId:scope.workspaceId,domainId:'domain.example',message:'hello',labels:[],idempotencyKey:'recovered',sessionMode:'fresh',sessionProvider:'codex'});await store.update({...task,status:'working'});const native='22222222-2222-4222-8222-222222222222';const gateway={listAudit:async()=>[{details:{adapter_id:'agent-session-transport',adapter_details:{correlation_id:task.task_id,delivery:receipt('queued'),resolved_session_id:native}}}]};let sends=0;const c=new MeshTaskCoordinator({store,execute:async()=>{sends++;throw Error('must not send');},recover:task=>recoverMeshTask(gateway,task)});await c.resume();for(let n=0;n<100&&await c.nonterminalTaskCount();n++)await new Promise(r=>setTimeout(r,5));const result=await store.get(task.task_id);assert.equal(result.status,'completed');assert.equal(result.delivery.state,'queued');assert.equal(result.session_id,native);assert.equal(result.session_provenance.session_id,native);assert.equal(sends,0);const final=(await readFile(join(root,'mcp-task-events.ndjson'),'utf8')).trim().split('\n').map(JSON.parse).filter(e=>e.data.status==='completed');assert.equal(final.length,1);assert.equal(final[0].data.session_id,native);
});

test('receipt-only broker outcomes are explicit across both versions and journal rollback',async t=>{
 const fixture=JSON.parse(await readFile(new URL('./fixtures/legacy-worker-190d3ec.json',import.meta.url),'utf8'));const root=await dir(t);await writeFile(join(root,'workspace-worker.ts'),fixture.router);await writeFile(join(root,'legacy-server.ts'),fixture.serverImports+fixture.serverApi);const {pathToFileURL}=await import('node:url');const oldRouter=await import(pathToFileURL(join(root,'workspace-worker.ts')).href);const oldServer=await import(pathToFileURL(join(root,'legacy-server.ts')).href);
 const config={id:'worker.example',principalId:'owner',agentId:'agent.example',workspaceId:scope.workspaceId,accessMode:'workspace-write',socketPath:join(root,'worker.sock'),control:root,repository:'/workspace',provider:'codex'};const task={schema:'agent-mesh.mcp-task.v1',task_id:'task',message_id:'m',context_id:'c',principal_id:'owner',target_agent_id:'agent.example',workspace_id:scope.workspaceId,worker_id:config.id,access_mode:config.accessMode,session_mode:'fresh',session_id:id,message:'hello',idempotency_key:'key'};let sends=0;const sender={send:async()=>{sends++;return {ok:true,delivery:receipt('queued')};}};let server=await startIsolatedWorker(config,sender);t.after(()=>new Promise(r=>server.close(r)));const modern=new WorkspaceWorkerRouter([config]),legacy=new oldRouter.WorkspaceWorkerRouter([config]);const hooks={bindSession:async()=>{},recordDelivery:async()=>{}};
 assert.equal((await modern.execute(task,hooks)).delivery.state,'queued');await assert.rejects(legacy.execute(task,hooks),e=>e.code==='delivery_receipt_only'&&/no reply|do not resend/i.test(e.message));assert.equal(sends,1);await new Promise(r=>server.close(r));server=await oldServer.startIsolatedWorker(config,sender);await assert.rejects(legacy.execute(task,hooks),{code:'delivery_receipt_only'});assert.equal((await modern.execute(task,hooks)).delivery.state,'queued');assert.equal(sends,1);
 let evidence;assert.equal((await modern.execute({...task,task_id:'legacy-new',session_id:'22222222-2222-4222-8222-222222222222'}, {...hooks,recordDelivery:async d=>{evidence=d;}})).error.code,'result_no_output');assert.equal(evidence.state,'unknown');assert.equal(sends,2);
});

test('an unfinished cloud preflight refuses without a send',async()=>{
 let sends=0;const p=provider(async command=>command==='ionice'?{code:124,stdout:'',stderr:'private'}:(sends++,{code:0,stdout:'unexpected',stderr:''}),{cloudSessions:{[scope.workspaceId]:['session_example']}});const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.reason_code,'destination_unverified');assert.equal(result.delivery.state,'refused');assert.equal(result.delivery.attempted,false);assert.equal(sends,0);
});

test('cloud preflight rejects any local evidence without consulting its workspace binding',async()=>{
 let inspections=0;const p=provider(async command=>{if(command==='ionice')return {code:0,stdout:JSON.stringify({candidates:[id]}),stderr:''};inspections++;return {code:0,stdout:JSON.stringify({agent_type:'claude',sessions:[{session_id:id,cwd:'/outside',updated_at:new Date().toISOString()}]}),stderr:''};},{cloudSessions:{[scope.workspaceId]:['session_example']}});const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.reason_code,'destination_changed');assert.equal(inspections,0);
});
test('execution refuses an admitted cloud destination whose configured route was removed',async()=>{
 let calls=0;const p=provider(async()=>{calls++;return {code:3,stdout:'',stderr:''};});const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.reason_code,'destination_unverified');assert.equal(result.delivery.attempted,false);assert.equal(calls,0);
});
test('durable reply recovery takes precedence over a later receipt-only audit',async()=>{
 const {recoverMeshTask}=await import('../src/mcp/mesh-mcp.ts');const task={task_id:'task',message_id:'m',session_id:id};const result=await recoverMeshTask({listAudit:async()=>[{details:{adapter_id:'agent-session-transport',adapter_details:{correlation_id:'task',reply:'durable reply'}}},{details:{adapter_id:'agent-session-transport',adapter_details:{correlation_id:'task',delivery:receipt('queued')}}}]},task);assert.equal(result.text,'durable reply');assert.equal(result.delivery.state,'read');
});

test('real helper IPC refreshes a saved cloud destination before any send',async t=>{
 const root=await dir(t);const keys={CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph')};const previous=Object.fromEntries(Object.keys(keys).map(key=>[key,process.env[key]]));Object.assign(process.env,keys);t.after(()=>{for(const [key,value] of Object.entries(previous))if(value===undefined)delete process.env[key];else process.env[key]=value;});await mkdir(join(root,'projects','example'),{recursive:true});await writeFile(join(root,'session-link-sources.py'),await readFile(new URL('../../tmux-bridge/bin/session-link-sources.py',import.meta.url)));
 const p=new ShellAgentSessionProvider({agentId:'agent.example',agentType:'claude',agentSessionPath:join(root,'must-not-inspect.sh'),agentSendPath:join(root,'must-not-send.sh'),agentNativeCallPath:join(root,'must-not-send.mjs'),workspaceRoots:{[scope.workspaceId]:['/workspace']},cloudSessions:{[scope.workspaceId]:['session_example']}});assert.equal(await p.resolve({...scope,sessionId:'session_example'}),'session_example');await writeFile(join(root,'projects','example',`${id}.jsonl`),JSON.stringify({type:'bridge-session',sessionId:id,bridgeSessionId:'session_example'})+'\n');const result=await p.send({...scope,sessionId:'session_example',message:'hello',messageId:'m',contextId:'c',correlationId:'task',idempotencyKey:'key'});assert.equal(result.delivery.reason_code,'destination_changed');assert.equal(result.delivery.attempted,false);
});
