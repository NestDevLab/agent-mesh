import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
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
