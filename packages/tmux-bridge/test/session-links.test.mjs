import test from 'node:test';
import assert from 'node:assert/strict';
import { openSync, closeSync, mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, symlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { verifyLinks, successor } from '../bin/session-links.mjs';
const a = '11111111-1111-4111-8111-111111111111', b = '22222222-2222-4222-8222-222222222222';
const node = (id, uuid = a, extra = {}) => ({ id, agent:'claude', runtimeUuid:uuid, catalogRole:'director', refs:[], status:'quiet', ...extra });
const event = (type, body) => ({type, ...body});
function probeSources(env, sessions) {
  const input = join(env.HOME, 'sessions.json');
  writeFileSync(input, JSON.stringify(sessions));
  const fd = openSync(input, 'r');
  try {
    return spawnSync('python3', ['bin/session-link-sources.py'], {
      cwd:new URL('..',import.meta.url), env, stdio:[fd,'pipe','pipe'], encoding:'utf8', timeout:5000
    });
  } finally { closeSync(fd); }
}
test('scope, successor chains, cycles and dangling successors', () => {
  const graph = {nodes:[node('a'), node('b',b)], renewals:[{from:`claude:${a}`,to:`claude:${b}`} ]};
  assert.equal(successor(graph,graph.nodes[0]).session, `claude:${b}`);
  graph.nodes[1].supersededBy = `claude:${a}`;
  assert.equal(successor(graph,graph.nodes[0]).error,'successor-cycle');
  graph.nodes.pop(); assert.equal(successor(graph,graph.nodes[0]).error,'successor-not-found');
});
for (const reason of ['successor-not-found', 'ambiguous-successor', 'successor-cycle']) {
  for (const apply of [false, true]) {
    test(`${reason} at Codex retains each node's own evidence on ${apply ? 'apply' : 'dry run'}`, () => {
      const stop = `codex:${b}`;
      const own = `codex:${a}`;
      const url = 'https://claude.ai/code/session_Prior';
      const nodes = [
        node('claude', a, {sessionLink:{link:url}}),
        node('cloud', a, {origin:'cloud', cloudIdentity:{provider:'claude-cloud', accountScope:'fixture', nativeId:'session_Prior'}, refs:['session-link:session_Prior']}),
        node('codex', a, {agent:'codex', sessionLink:{link:own}}),
        node('foreign', a, {agent:'codex', sessionLink:{link:stop}}),
      ].map(n => ({...n, supersededBy:stop}));
      const graph = {nodes};
      const member = next => node(next, b, {agent:'codex', catalogRole:'unclassified', supersededBy:next});
      if (reason === 'successor-cycle') nodes.push(member(stop));
      if (reason === 'ambiguous-successor') nodes.push(member(own), member(`claude:${a}`));
      const report = verifyLinks(graph, {}, {apply, makeEvent:event});
      const results = report.result.results;
      assert.ok(results.every(r => r.status === 'dead' && r.reason === reason && r.resolvedSession === stop));
      const expected = [[url,true], [url,true], [own,true], [null,false]];
      const evidence = ({link,lastKnown}) => [link,lastKnown];
      assert.deepEqual(results.map(evidence), expected);
      assert.deepEqual(report.events.map(e => evidence(e.node.sessionLink)), apply ? expected : []);
    });
  }
}
test('dry-run is pure; apply records refs and timestamp without lifecycle mutation; repeat is ok', () => {
  const graph = {nodes:[node('a'),node('excluded',b,{catalogRole:'unclassified'})]};
  const observations = {[`claude:${a}`]:{status:'ok',link:'https://claude.ai/code/session_FixtureA',source:'claude-transcript'}};
  const before=JSON.stringify(graph);
  const dry=verifyLinks(graph,observations); assert.equal(dry.events.length,0); assert.equal(dry.result.results.length,1); assert.equal(JSON.stringify(graph),before);
  const applied=verifyLinks(graph,observations,{apply:true,at:'2026-01-01T00:00:00Z',makeEvent:event});
  const updated=applied.events[0].node; assert.equal(updated.status,'quiet'); assert.equal(updated.sessionLink.changedAt,'2026-01-01T00:00:00Z'); assert.deepEqual(updated.refs,['session-link:session_FixtureA']);
  assert.equal(verifyLinks({nodes:[updated]},observations).result.results[0].status,'ok');
  for (const status of ['missing','dead','archived']) assert.equal(verifyLinks(graph,{[`claude:${a}`]:{status}}).result.results[0].status,status);
});
test('native fixtures: transcript priority, pid liveness, Desktop archive, Codex thread checks and CLI replay', () => {
  const root=mkdtempSync(join(tmpdir(),'session-links-'));
  try {
    const transcripts=join(root,'projects'), metadata=join(root,'sessions'), desktop=join(root,'desktop'), db=join(root,'threads.sqlite');
    mkdirSync(join(transcripts,'fixture'),{recursive:true}); mkdirSync(metadata); mkdirSync(join(desktop,'account','project'),{recursive:true});
    const transcript=join(transcripts,'fixture',a+'.jsonl');
    writeFileSync(transcript, ['{"bridgeSessionId":"cse_Old","timestamp":"2026-01-01"}', '{"bridgeSessionId":"cse_New","timestamp":"2026-01-02"}'].join('\n'));
    writeFileSync(join(metadata,`${process.pid}.json`),JSON.stringify({pid:process.pid,sessionId:a,bridgeSessionId:'cse_Pid'}));
    const desktopPath=join(desktop,'account','project','local_fixture.json');
    writeFileSync(desktopPath,JSON.stringify({cliSessionId:a,bridgeSessionIds:['cse_Desktop'],isArchived:false}));
    const env={...process.env,HOME:root,CLAUDE_SESSION_ROOT:transcripts,CLAUDE_SESSION_METADATA_ROOT:metadata,CLAUDE_DESKTOP_SESSION_ROOT:desktop,CODEX_STATE_DB:db};
    const run=(sessions)=>{const p=probeSources(env,sessions);assert.equal(p.status,0,p.stderr);return JSON.parse(p.stdout);};
    for (const nativeId of ['cse_CloudFixture', 'session_CloudFixture']) {
      const cloud=`claude-cloud:fixture:${nativeId}`;
      assert.deepEqual(run([cloud])[cloud],{status:'ok',link:'https://claude.ai/code/session_CloudFixture',source:'cloud-identity',reason:'remote-reachability-unverified'});
    }
    assert.match(run([`claude:${a}`])[`claude:${a}`].link,/session_New$/);
    rmSync(transcript); assert.equal(run([`claude:${a}`])[`claude:${a}`].source,'claude-pidfile');
    rmSync(join(metadata,`${process.pid}.json`)); assert.equal(run([`claude:${a}`])[`claude:${a}`].source,'claude-desktop');
    writeFileSync(desktopPath,JSON.stringify({cliSessionId:a,bridgeSessionIds:['cse_Desktop'],isArchived:true}));
    assert.equal(run([`claude:${a}`])[`claude:${a}`].status,'archived');
    assert.equal(run(['claude-cloud:fixture:session_Desktop'])['claude-cloud:fixture:session_Desktop'].status,'archived');
    const sql=spawnSync('python3',['-c',"import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('create table threads(id text,archived integer)'); c.execute('insert into threads values (?,0)',(sys.argv[2],)); c.execute('insert into threads values (?,1)',(sys.argv[3],)); c.commit()",db,a,b]); assert.equal(sql.status,0);
    const values=run([`codex:${a}`,`codex:${b}`,'codex:33333333-3333-4333-8333-333333333333']);
    assert.equal(values[`codex:${a}`].status,'ok');assert.equal(values[`codex:${b}`].status,'archived');assert.equal(values['codex:33333333-3333-4333-8333-333333333333'].status,'dead');
    const state=join(root,'graph');mkdirSync(state);
    const n=node('node-fixture',a,{tmuxTarget:'fixture',cwd:'',roleProfile:'',title:'Fixture',summary:'',createdAt:'2026-01-01',updatedAt:'2026-01-01'});
    writeFileSync(join(state,'events.jsonl'),JSON.stringify({schema:'agent-mesh.session-graph-event.v1',id:'fixture',at:'2026-01-01',type:'node.upserted',node:n})+'\n');
    const cli=(args)=>{const p=spawnSync(process.execPath,['bin/mesh-graph.mjs','--state',state,...args],{cwd:new URL('..',import.meta.url),env,encoding:'utf8'});assert.equal(p.status,0,p.stderr);return JSON.parse(p.stdout);};
    const original=readFileSync(join(state,'events.jsonl'),'utf8');cli(['links','verify','--json']);assert.equal(readFileSync(join(state,'events.jsonl'),'utf8'),original);
    cli(['links','verify','--apply','--json']);assert.equal(cli(['show','--json']).nodes[0].sessionLink.status,'archived');
    cli(['migrate','--apply','--json']);
    writeFileSync(desktopPath,JSON.stringify({cliSessionId:a,bridgeSessionIds:['cse_Desktop'],isArchived:false}));
    assert.equal(cli(['links','verify','--apply','--json']).results[0].status,'changed');
    assert.equal(cli(['links','verify','--apply','--json']).results[0].status,'ok');
    const replay=cli(['show','--json']);assert.deepEqual(replay.nodes[0].refs,['session-link:session_Desktop']);assert.equal(replay.links.filter(l=>l.until===null).length,1);
  } finally {rmSync(root,{recursive:true,force:true});}
});

test('Codex searches declared stores, preferring active threads and distinguishing unavailable stores', t => {
  const root = mkdtempSync(join(tmpdir(), 'session-links-'));
  t.after(() => rmSync(root, {recursive:true, force:true}));
  const config = join(root, '.config', 'agent-mesh', 'links.json');
  const primary = join(root, '.codex', 'state_5.sqlite');
  const secondary = join(root, 'other.sqlite');
  mkdirSync(join(root, '.config', 'agent-mesh'), {recursive:true});
  mkdirSync(join(root, '.codex'));
  const env = {HOME:root, PATH:process.env.PATH, CLAUDE_SESSION_ROOT:join(root,'projects'),
    CLAUDE_SESSION_METADATA_ROOT:join(root,'sessions'), CLAUDE_DESKTOP_SESSION_ROOT:join(root,'desktop')};
  const sessions = [`codex:${a}`, `codex:${b}`, 'codex:33333333-3333-4333-8333-333333333333'];
  const probe = overrides => probeSources({...env,...overrides}, sessions);
  const run = overrides => {
    const p = probe(overrides);
    assert.equal(p.status, 0, p.stderr);
    const values = JSON.parse(p.stdout);
    return sessions.map(id => values[id]);
  };
  const setup = spawnSync('python3', ['-c', `
import sqlite3, sys
primary, secondary, a, b = sys.argv[1:]
for path, rows in [(primary, [(a, 1)]), (secondary, [(a, 0), (b, 0)])]:
    with sqlite3.connect(path) as db:
        db.execute('create table threads(id text, archived integer)')
        db.executemany('insert into threads values (?, ?)', rows)
`, primary, secondary, a, b], {env});
  assert.equal(setup.status, 0, setup.stderr.toString());
  writeFileSync(config, JSON.stringify({codex_state_dbs:['~/other.sqlite']}));
  const [active, found, absent] = run();
  assert.equal(active.status, 'ok');
  assert.deepEqual(found, {status:'ok', link:sessions[1], source:'codex-threads'});
  assert.deepEqual(absent, {status:'dead', reason:'thread-not-found'});
  assert.deepEqual(run({CODEX_STATE_DBS:['', '', secondary, ''].join(delimiter)}), [active, found, absent]);
  assert.deepEqual(run({CODEX_STATE_DBS:''}).map(v=>v.status), ['archived','dead','dead']);
  const extra = [join(root,'absent.sqlite'), secondary].join(delimiter);
  const unavailable = {status:'missing', reason:'native-store-unavailable'};
  assert.deepEqual(run({CODEX_STATE_DBS:extra}), [active, found, unavailable]);
  assert.deepEqual(run({CODEX_STATE_DB:primary, CODEX_STATE_DBS:extra}).map(v=>v.status), ['archived','dead','dead']);
  const loop = join(root, 'loop.sqlite');
  symlinkSync(loop, loop);
  assert.deepEqual(run({CODEX_STATE_DBS:[loop, secondary].join(delimiter)}), [active, found, unavailable]);
  const invalid = join(root, 'invalid.sqlite');
  writeFileSync(invalid, 'invalid database');
  assert.deepEqual(run({CODEX_STATE_DBS:invalid}).map(v=>v.status), ['archived','missing','missing']);
  writeFileSync(config, JSON.stringify({codex_state_dbs:['relative.sqlite']}));
  assert.match(probe().stderr, /codex_state_dbs.*absolute/);
  rmSync(primary);
  assert.deepEqual(run({CODEX_STATE_DBS:secondary}), [active, found, unavailable]);
  assert.deepEqual(run({CODEX_STATE_DB:secondary}), [active, found, absent]);
});

test('Codex tries a locked store only once across multiple sessions', t => {
  const root = mkdtempSync(join(tmpdir(), 'session-links-'));
  t.after(() => rmSync(root, {recursive:true, force:true}));
  const locked = join(root, 'locked.sqlite');
  const healthy = join(root, 'healthy.sqlite');
  const probe = spawnSync('python3', ['-c', `
import json, runpy, sqlite3, sys
locked, healthy, active = sys.argv[1:]
writer = sqlite3.connect(locked)
writer.execute('create table threads(id text, archived integer)')
writer.execute('begin exclusive')
with sqlite3.connect(healthy) as db:
    db.execute('create table threads(id text, archived integer)')
    db.execute('insert into threads values (?, 0)', (active,))

class CountingConnection(sqlite3.Connection):
    attempts = 0
    def execute(self, *args):
        CountingConnection.attempts += 1
        return super().execute(*args)

connect = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=CountingConnection, **kwargs)
collect = runpy.run_path('bin/session-link-sources.py')['collect']
sessions = [f'codex:33333333-3333-4333-8333-{i:012d}' for i in range(10)] + ['codex:' + active]
values = collect(sessions)
print(json.dumps([CountingConnection.attempts, [values[s]['status'] for s in sessions]]))
`, locked, healthy, a], {
    cwd:new URL('..',import.meta.url), encoding:'utf8', timeout:5000,
    env:{HOME:root, PATH:process.env.PATH, CODEX_STATE_DBS:[locked, healthy].join(delimiter)}
  });
  assert.equal(probe.status, 0, probe.error?.message || probe.stderr);
  const [attempts, statuses] = JSON.parse(probe.stdout);
  assert.deepEqual(statuses, [...Array(10).fill('missing'), 'ok']);
  assert.equal(attempts, statuses.length + 1);
});

test('Codex successors retain only their own thread identity', () => {
  const target = `codex:${b}`;
  const graph = {nodes:[node('a',a,{supersededBy:target, refs:['session-link:session_Old']}),
    node('b',b,{agent:'codex',sessionLink:{link:'https://claude.ai/code/session_Old'}})]};
  for (const status of ['missing','dead','archived']) {
    const report = verifyLinks(graph,{[target]:{status}},{apply:true,makeEvent:event});
    assert.deepEqual(report.events.map(e=>e.node.sessionLink.link), [null,null]);
    assert.ok(report.result.results.every(r=>!r.lastKnown));
  }
  graph.nodes[1].sessionLink.link = `codex:${a}`;
  assert.equal(verifyLinks(graph,{}).result.results[1].link, null);
  graph.nodes[1].sessionLink.link = target;
  assert.equal(verifyLinks(graph,{}).result.results[1].link, target);
});

test('migrated refs preserve other links and deduplicate duplicate runtime nodes', () => {
  const graph={migrated:true,nodes:[node('a'),node('duplicate')],links:[{session:`claude:${a}`,ref:'area:fixture',until:null}]};
  const report=verifyLinks(graph,{[`claude:${a}`]:{status:'ok',link:'https://claude.ai/code/session_Fixture'}},{apply:true,makeEvent:event});
  assert.equal(report.events.filter(e=>e.type==='link.opened').length,1);
  assert.equal(report.events.filter(e=>e.type==='link.closed').length,0);
});

test('explicit scope echoes capability and never observes or mutates another identity', () => {
  const graph={nodes:[node('a'),node('b',b)]};
  const session=`claude:${a}`;
  const report=verifyLinks(graph,{[session]:{status:'missing'}},{session,apply:true,makeEvent:event});
  assert.equal(report.result.session,session);assert.equal(report.result.results.length,1);assert.equal(report.events.length,1);assert.equal(report.events[0].node.id,'a');
  assert.throws(()=>verifyLinks(graph,{}, {session:'claude:33333333-3333-4333-8333-333333333333'}),/no classified/);
});

test('non-ok observations preserve prior links and observed status through repeated apply', () => {
  for (const status of ['missing', 'dead', 'archived']) {
    const link='https://claude.ai/code/session_PriorFixture';
    const graph={nodes:[node('a',a,{refs:['session-link:session_OtherFixture'],sessionLink:{link}})]};
    const observations={[`claude:${a}`]:{status,reason:'fixture-unavailable'}};
    const report=verifyLinks(graph,observations,{apply:true,makeEvent:event});
    assert.equal(report.result.results[0].link,link);
    assert.equal(report.result.results[0].status,status);
    assert.equal(report.result.results[0].lastKnown,true);
    const stored=report.events[0].node;
    assert.equal(stored.sessionLink.link,link);assert.equal(stored.sessionLink.reason,'fixture-unavailable');assert.equal(stored.sessionLink.lastKnown,true);
    assert.equal(verifyLinks({nodes:[stored]},observations,{apply:true,makeEvent:event}).events[0].node.sessionLink.link,link);
    assert.equal(graph.nodes[0].sessionLink.link,link);
  }
});
test('null prior recovers current refs from the authoritative store only', () => {
  const n=node('a',a,{sessionLink:{link:null},refs:['session-link:session_LegacyFixture']});
  const observations={[`claude:${a}`]:{status:'missing',reason:'fixture-unavailable'}};
  assert.equal(verifyLinks({nodes:[n]},observations).result.results[0].link,'https://claude.ai/code/session_LegacyFixture');
  const graph={migrated:true,nodes:[n],links:[
    {session:`claude:${a}`,ref:'session-link:session_ClosedFixture',until:'2026-01-03',since:'2026-01-03'},
    {session:`claude:${b}`,ref:'session-link:session_ForeignFixture',until:null,since:'2026-01-04'},
    {session:`claude:${a}`,ref:'session-link:session_OldFixture',until:null,since:'2026-01-01'},
    {session:`claude:${a}`,ref:'session-link:session_CurrentFixture',until:null,since:'2026-01-02'},
  ]};
  const recovered=verifyLinks(graph,observations,{apply:true,makeEvent:event});
  assert.equal(recovered.result.results[0].link,'https://claude.ai/code/session_CurrentFixture');assert.equal(recovered.events[0].node.sessionLink.lastKnown,true);
  const none=verifyLinks({...graph,links:[]},observations).result.results[0];assert.equal(none.link,null);assert.equal(none.lastKnown,false);
  const fresh=verifyLinks({nodes:[recovered.events[0].node]},{[`claude:${a}`]:{status:'ok',link:'https://claude.ai/code/session_FreshFixture'}},{apply:true,makeEvent:event});
  assert.equal(fresh.events[0].node.sessionLink.lastKnown,false);
});
