import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, utimesSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
const script = new URL('../bin/session-link-sources.py', import.meta.url).pathname;
const id = '11111111-1111-4111-8111-111111111111';
const other = '22222222-2222-4222-8222-222222222222';

test('native evidence resolves bridge aliases and records every conflicting local match', t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-source-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const projects = join(root, 'projects'), metadata = join(root, 'sessions'), desktop = join(root, 'desktop');
  mkdirSync(join(projects, 'example'), { recursive: true }); mkdirSync(metadata); mkdirSync(desktop);
  writeFileSync(join(projects, 'example', `${id}.jsonl`), JSON.stringify({ type: 'bridge-session', sessionId: id, bridgeSessionId: 'cse_example' }) + '\n');
  const resolve = selector => JSON.parse(execFileSync('python3', [script, '--resolve', 'claude', selector], { encoding: 'utf8', env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: projects, CLAUDE_SESSION_METADATA_ROOT: metadata, CLAUDE_DESKTOP_SESSION_ROOT: desktop, MESH_GRAPH_STATE: join(root, 'graph') } }));
  for (const selector of ['session_example', 'cse_example', 'https://claude.ai/code/session_example']) assert.deepEqual(resolve(selector).candidates, [id]);
  assert.deepEqual(resolve(`local_${id}`).candidates, [id]);
  writeFileSync(join(projects, 'example', `${other}.jsonl`), JSON.stringify({ type: 'bridge-session', sessionId: other, bridgeSessionId: 'session_example' }) + '\n');
  assert.deepEqual(resolve('session_example').candidates, [id, other]);
  assert.equal(resolve('session_absent').candidates.length, 0);
  assert.equal(resolve('cshk_example').error_code, 'session_selector_unsupported');
  assert.equal(resolve('https://example.org/code/session_example').error_code, 'session_selector_unsupported');
});

test('an explicit catalogue successor disambiguates a transferred bridge address', t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-successor-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const projects = join(root, 'projects'), graph = join(root, 'graph');
  mkdirSync(join(projects, 'example'), { recursive: true }); mkdirSync(graph);
  for (const native of [id, other]) writeFileSync(join(projects, 'example', `${native}.jsonl`), JSON.stringify({ type: 'bridge-session', sessionId: native, bridgeSessionId: 'session_example' }) + '\n');
  writeFileSync(join(graph, 'graph.json'), JSON.stringify({ nodes: [{ agent: 'claude', runtimeUuid: id, supersededBy: `claude:${other}` }] }));
  const result = JSON.parse(execFileSync('python3', [script, '--resolve', 'claude', 'cse_example'], { encoding: 'utf8', env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: projects, MESH_GRAPH_STATE: graph } }));
  assert.deepEqual(result.candidates, [other]);
});


for (const metadataHit of [true, false]) test(`resolver bounds transcript reads; metadata hit=${metadataHit}`, t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-budget-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'projects', 'example'), { recursive: true }); mkdirSync(join(root, 'metadata'));
  if (metadataHit) writeFileSync(join(root, 'metadata', 'fixture.json'), JSON.stringify({ sessionId: id, bridgeSessionId: 'session_example' }));
  for (let n = 0; n < 20; n++) {
    const native = `${String(n).padStart(8, '0')}-1111-4111-8111-111111111111`;
    writeFileSync(join(root, 'projects', 'example', `${native}.jsonl`), ' '.repeat(128 * 1024));
  }
  const code = `import runpy, pathlib, json, sys\nm = runpy.run_path(sys.argv[1])\nopened = 0\nread = 0\nlargest = 0\noriginal = pathlib.Path.open\nclass Counted:\n def __init__(self, stream): self.stream = stream; self.bytes = 0\n def __enter__(self): return self\n def __exit__(self, *args):\n  global largest\n  largest = max(largest, self.bytes); self.stream.close()\n def __iter__(self): return self\n def __next__(self):\n  global read\n  line = next(self.stream); read += len(line); self.bytes += len(line); return line\n def read(self, size=-1):\n  global read\n  value = self.stream.read(size); read += len(value); self.bytes += len(value); return value\n def __getattr__(self, key): return getattr(self.stream, key)\ndef opening(path, *args, **kwargs):\n global opened\n stream = original(path, *args, **kwargs)\n if path.suffix == '.jsonl':\n  opened += 1; return Counted(stream)\n return stream\npathlib.Path.open = opening\nresult = m['resolve_selector']('claude', 'session_example')\nprint(json.dumps(dict(result=result, opened=opened, read=read, largest=largest)))`;
  const observed = JSON.parse(execFileSync('python3', ['-B', '-c', code, script], { encoding: 'utf8', env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: join(root, 'projects'), CLAUDE_SESSION_METADATA_ROOT: join(root, 'metadata'), CLAUDE_DESKTOP_SESSION_ROOT: join(root, 'desktop'), MESH_GRAPH_STATE: join(root, 'graph') } }));
  if (metadataHit) { assert.deepEqual(observed.result.candidates, [id]); assert.equal(observed.opened, 0); }
  else { assert.ok(observed.read <= 1024 * 1024, observed.read); assert.ok(observed.opened < 20); assert.ok(observed.largest <= 64 * 1024, observed.largest); assert.deepEqual(observed.result, { candidates: [], incomplete: true }); }
});


test('bounded fallback finds bridge records in a large transcript tail', t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-tail-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'projects', 'example'), { recursive: true });
  writeFileSync(join(root, 'projects', 'example', `${id}.jsonl`), ' '.repeat(2 * 1024 * 1024) + '\n' + JSON.stringify({ type: 'bridge-session', sessionId: id, bridgeSessionId: 'session_example' }) + '\n');
  const result = JSON.parse(execFileSync('python3', ['-B', script, '--resolve', 'claude', 'cse_example'], { encoding: 'utf8', env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: join(root, 'projects'), CLAUDE_SESSION_METADATA_ROOT: join(root, 'metadata'), CLAUDE_DESKTOP_SESSION_ROOT: join(root, 'desktop'), MESH_GRAPH_STATE: join(root, 'graph') } }));
  assert.deepEqual(result.candidates, [id]);
});


test('fallback reads the newest transcript before older alphabetical entries exhaust the budget', t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-newest-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const projects = join(root, 'projects');
  mkdirSync(join(projects, 'example'), { recursive: true });
  for (let n = 0; n < 20; n++) {
    const path = join(projects, 'example', `${String(n).padStart(8, '0')}-1111-4111-8111-111111111111.jsonl`);
    writeFileSync(path, ' '.repeat(128 * 1024)); utimesSync(path, 1600000000, 1600000000);
  }
  const latest = join(projects, 'example', `${id}.jsonl`);
  writeFileSync(latest, JSON.stringify({ type: 'bridge-session', sessionId: id, bridgeSessionId: 'session_example' }) + '\n');
  utimesSync(latest, 1700000000, 1700000000);
  const code = `import runpy, pathlib, json, sys\nm = runpy.run_path(sys.argv[1])\nopened = []\noriginal = pathlib.Path.open\ndef opening(path, *args, **kwargs):\n if path.suffix == '.jsonl': opened.append(path.stem)\n return original(path, *args, **kwargs)\npathlib.Path.open = opening\nresult = m['resolve_selector']('claude', 'session_example')\nprint(json.dumps(dict(result=result, opened=opened)))`;
  const observed = JSON.parse(execFileSync('python3', ['-B', '-c', code, script], { encoding: 'utf8', env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: projects, CLAUDE_SESSION_METADATA_ROOT: join(root, 'metadata'), CLAUDE_DESKTOP_SESSION_ROOT: join(root, 'desktop'), MESH_GRAPH_STATE: join(root, 'graph') } }));
  assert.equal(observed.opened[0], id);
  assert.deepEqual(observed.result.candidates, [id]);
});

test('resolver skips malformed metadata/graph shapes and caps metadata, graph and candidates', t => {
  const root = mkdtempSync(join(tmpdir(), 'mesh-alias-shapes-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const metadata=join(root,'metadata'), graph=join(root,'graph');mkdirSync(metadata);mkdirSync(graph);
  writeFileSync(join(metadata,'bad.json'),'[]');writeFileSync(join(graph,'graph.json'),JSON.stringify({nodes:[null,[],{agent:'claude',sessionLink:[]},'invalid']}));
  writeFileSync(join(metadata,'good.json'),JSON.stringify({sessionId:id,bridgeSessionId:'session_example'}));
  const run=()=>JSON.parse(execFileSync('python3',['-B',script,'--resolve','claude','session_example'],{encoding:'utf8',env:{...process.env,HOME:root,CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:metadata,CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:graph}}));
  assert.deepEqual(run().candidates,[id]);
  for(let n=0;n<33;n++)writeFileSync(join(metadata,`${n}.json`),JSON.stringify({sessionId:`${String(n).padStart(8,'0')}-1111-4111-8111-111111111111`,bridgeSessionId:'session_example'}));
  assert.equal(run().error_code,'session_selector_unknown');
});
test('complete local check finds an older collision beyond bounded windows', t => {
  const root=mkdtempSync(join(tmpdir(),'mesh-complete-alias-'));t.after(()=>rmSync(root,{recursive:true,force:true}));mkdirSync(join(root,'projects','example'),{recursive:true});
  const path=join(root,'projects','example',`${id}.jsonl`);
  writeFileSync(path,' '.repeat(64*1024)+'\n'+JSON.stringify({type:'bridge-session',sessionId:id,bridgeSessionId:'session_example'})+'\n'+' '.repeat(64*1024));
  const result=JSON.parse(execFileSync('python3',['-B',script,'--resolve-complete','claude','session_example'],{encoding:'utf8',env:{...process.env,HOME:root,CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph')}}));assert.deepEqual(result.candidates,[id]);
});

test('oversized graph and metadata produce safe retryable unknown', t => {
  const root=mkdtempSync(join(tmpdir(),'mesh-resolver-caps-'));t.after(()=>rmSync(root,{recursive:true,force:true}));mkdirSync(join(root,'graph'));mkdirSync(join(root,'metadata'));
  const code=`import runpy,pathlib,json,sys\nm=runpy.run_path(sys.argv[1])\nroot=pathlib.Path(sys.argv[2])\nwith (root/'graph/graph.json').open('wb') as stream: stream.truncate(32*1024*1024+1)\nfirst=m['resolve_selector']('claude','session_example')\n(root/'graph/graph.json').write_text('{}')\nwith (root/'metadata/oversized.json').open('wb') as stream: stream.truncate(256*1024+1)\nsecond=m['resolve_selector']('claude','session_example')\nprint(json.dumps([first,second]))`;
  const values=JSON.parse(execFileSync('python3',['-B','-c',code,script,root],{encoding:'utf8',env:{...process.env,HOME:root,CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph')}}));for(const value of values)assert.deepEqual(value,{error_code:'session_selector_unknown',retryable:true});
});

test('incremental complete checks read only changed sources and find new local evidence', t => {
  const root=mkdtempSync(join(tmpdir(),'mesh-incremental-alias-'));t.after(()=>rmSync(root,{recursive:true,force:true}));mkdirSync(join(root,'projects','example'),{recursive:true});writeFileSync(join(root,'projects','example',`${id}.jsonl`),'{}\n');const env={...process.env,HOME:root,CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph'),MESH_SESSION_CHECKPOINT:'0'};
  const first=JSON.parse(execFileSync('python3',['-B',script,'--resolve-complete','claude','session_example'],{encoding:'utf8',env}));assert.deepEqual(first.candidates,[]);assert.ok(first.checkpoint);
  writeFileSync(join(root,'projects','example',`${other}.jsonl`),JSON.stringify({type:'bridge-session',sessionId:other,bridgeSessionId:'session_example'})+'\n');
  const code=`import runpy,pathlib,json,sys\nm=runpy.run_path(sys.argv[1])\nopened=[]\noriginal=pathlib.Path.open\ndef opening(path,*args,**kwargs):\n if path.suffix=='.jsonl': opened.append(path.stem)\n return original(path,*args,**kwargs)\npathlib.Path.open=opening\nresult=m['resolve_selector']('claude','session_example',True)\nprint(json.dumps(dict(result=result,opened=opened)))`;
  const second=JSON.parse(execFileSync('python3',['-B','-c',code,script],{encoding:'utf8',env:{...env,MESH_SESSION_CHECKPOINT:'1'},input:JSON.stringify(first.checkpoint)}));assert.deepEqual(second.result.candidates,[other]);assert.deepEqual(second.opened,[other]);
});

test('incremental alias evidence retains unchanged catalogue successors', t => {
  const root=mkdtempSync(join(tmpdir(),'mesh-incremental-successor-'));t.after(()=>rmSync(root,{recursive:true,force:true}));mkdirSync(join(root,'projects','example'),{recursive:true});mkdirSync(join(root,'graph'));const transcript=join(root,'projects','example',`${id}.jsonl`);writeFileSync(transcript,'{}\n');writeFileSync(join(root,'graph','graph.json'),JSON.stringify({nodes:[{agent:'claude',runtimeUuid:id,supersededBy:`claude:${other}`}]}));const env={...process.env,HOME:root,CLAUDE_SESSION_ROOT:join(root,'projects'),CLAUDE_SESSION_METADATA_ROOT:join(root,'metadata'),CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop'),MESH_GRAPH_STATE:join(root,'graph')};
  const resolve=checkpoint=>JSON.parse(execFileSync('python3',['-B',script,'--resolve-complete','claude','session_example'],{encoding:'utf8',env:{...env,MESH_SESSION_CHECKPOINT:checkpoint?'1':'0'},...(checkpoint?{input:JSON.stringify(checkpoint)}:{})}));const first=resolve();assert.deepEqual(first.candidates,[]);writeFileSync(transcript,JSON.stringify({type:'bridge-session',sessionId:id,bridgeSessionId:'session_example'})+'\n');assert.deepEqual(resolve(first.checkpoint).candidates,[other]);
});
