import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { appendFile, mkdir, stat, symlink, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';

export async function kernelLockLine(path, pid, { waiting = false, type = 'FLOCK', access = 'WRITE' } = {}) {
  const info = await stat(path, { bigint: true });
  const major = ((info.dev >> 8n) & 0xfffn) | ((info.dev >> 32n) & 0xfffff000n);
  const minor = (info.dev & 0xffn) | ((info.dev >> 12n) & 0xffffff00n);
  return `1: ${waiting ? '-> ' : ''}${type} ADVISORY ${access} ${pid} ${major.toString(16)}:${minor.toString(16)}:${info.ino} 0 EOF\n`;
}

export async function addKernelHolder(procRoot, lock, pid, { argv = ['codex'], unreadable = false, waiting = false, type = 'FLOCK', access = 'WRITE' } = {}) {
  await mkdir(join(procRoot, String(pid)), { recursive: true });
  await writeFile(join(procRoot, String(pid), 'stat'), `${pid} (fixture owner) S ${Array(18).fill('0').join(' ')} 12345\n`);
  await mkdir(join(procRoot, String(pid), 'fd'), { recursive: true });
  try { await symlink(lock, join(procRoot, String(pid), 'fd/7')); } catch (error) { if (error.code !== 'EEXIST') throw error; }
  if (!unreadable) await writeFile(join(procRoot, String(pid), 'cmdline'), argv.join('\0') + '\0');
  await appendFile(join(procRoot, 'locks'), await kernelLockLine(lock, pid, { waiting, type, access }));
}

export async function holdRealFlock(t, path) {
  const child = spawn('python3', ['-u', '-c', `import fcntl,os,sys,time
h=open(sys.argv[1],'a+')
fcntl.flock(h,fcntl.LOCK_EX)
print('ready',flush=True)
for command in sys.stdin:
 if command.strip()=='inherit':
  if os.fork()==0:
   print('child:'+str(os.getpid()),flush=True)
   time.sleep(60)
   os._exit(0)
  os._exit(0)
`, path], { stdio: ['pipe', 'pipe', 'pipe'] });
  const reader = createInterface({ input: child.stdout });
  const lines = [], waits = [];
  reader.on('line', line => { if (waits.length) waits.shift()(line); else lines.push(line); });
  const next = () => lines.length ? Promise.resolve(lines.shift()) : new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('flock fixture did not become ready')), 5000);
    waits.push(line => { clearTimeout(timer); resolve(line); });
  });
  let inherited;
  t.after(() => {
    if (inherited) { try { process.kill(inherited, 'SIGKILL'); } catch {} }
    child.kill('SIGKILL'); reader.close(); child.stdin.destroy(); child.stdout.destroy(); child.stderr.destroy();
  });
  assert.equal(await next(), 'ready');
  return { pid: child.pid, stop: async (signal = 'SIGTERM') => {
    const exited = new Promise(resolve => child.once('exit', resolve));
    child.kill(signal); await exited;
  }, inherit: async () => {
    const exited = new Promise(resolve => child.once('exit', resolve));
    child.stdin.write('inherit\n');
    inherited = Number((await next()).split(':')[1]);
    assert.ok(inherited > 0);
    await exited;
  } };
}

export function assertStillLocked(path) {
  const result = execFileSync('python3', ['-c', `import fcntl,sys
h=open(sys.argv[1],'r')
try:
 fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB)
 print('free')
except BlockingIOError: print('held')`, path], { encoding: 'utf8' });
  assert.equal(result.trim(), 'held');
}

// Exec preserves the flock-taking PID; handoff leaves that live PID listed while
// only its child retains the descriptor, reproducing stale app-server evidence.
export async function holdRealAppServer(t, path) {
  const script = join(dirname(path), 'codex');
  await writeFile(script, `const fs = require('node:fs');
const { spawn } = require('node:child_process');
const fd = Number(process.argv[3]);
let child;
process.stdout.write('ready\\n');
process.stdin.on('data', data => {
  if (data.toString().trim() !== 'handoff') return;
  child = spawn(process.execPath, ['-e', "console.log('child-ready'); setInterval(() => {}, 1000)"], {
    stdio: ['ignore', 'pipe', 'ignore', fd]
  });
  child.stdout.once('data', () => {
    fs.closeSync(fd);
    process.stdout.write('child:' + child.pid + '\\n');
  });
});
`);
  const child = spawn('python3', ['-u', '-c', `import fcntl,os,sys
fd=os.open(sys.argv[1],os.O_RDWR)
fcntl.flock(fd,fcntl.LOCK_EX)
os.set_inheritable(fd,True)
os.execv(sys.argv[2],[sys.argv[2],sys.argv[3],'app-server',str(fd)])`, path, process.execPath, script], { stdio: ['pipe', 'pipe', 'pipe'] });
  const reader = createInterface({ input: child.stdout });
  const lines = [], waits = [];
  reader.on('line', line => { if (waits.length) waits.shift()(line); else lines.push(line); });
  const next = () => lines.length ? Promise.resolve(lines.shift()) : new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('app-server fixture timeout')), 5000);
    waits.push(line => { clearTimeout(timer); resolve(line); });
  });
  let inherited;
  t.after(() => {
    if (inherited) { try { process.kill(inherited, 'SIGKILL'); } catch {} }
    child.kill('SIGKILL'); reader.close(); child.stdin.destroy(); child.stdout.destroy(); child.stderr.destroy();
  });
  assert.equal(await next(), 'ready');
  return { pid: child.pid, handoff: async () => {
    child.stdin.write('handoff\n');
    inherited = Number((await next()).split(':')[1]);
    assert.ok(inherited > 0);
  } };
}

export function lifecycleResumeArgs(bin, session) {
  return ['-B', '-c', `import importlib.util,json,sys
from pathlib import Path
path=Path(sys.argv[1])/'agent-lifecycle.py'
spec=importlib.util.spec_from_file_location('fixture_lifecycle',path)
engine=importlib.util.module_from_spec(spec); spec.loader.exec_module(engine)
native=sys.argv[2]; ref='codex:'+native
engine.query=lambda *args: {'sessionId':ref,'nativeId':native,'harness':'codex','resumable':True,'reasons':[],'writer':{'state':'free'}}
print(json.dumps({'native':engine.resume_safe({},ref)}))`, bin, session];
}
