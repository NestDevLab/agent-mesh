import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { appendFile, mkdir, stat, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

export async function kernelLockLine(path, pid, { waiting = false, type = 'FLOCK', access = 'WRITE' } = {}) {
  const info = await stat(path, { bigint: true });
  const major = ((info.dev >> 8n) & 0xfffn) | ((info.dev >> 32n) & 0xfffff000n);
  const minor = (info.dev & 0xffn) | ((info.dev >> 12n) & 0xffffff00n);
  return `1: ${waiting ? '-> ' : ''}${type} ADVISORY ${access} ${pid} ${major.toString(16)}:${minor.toString(16)}:${info.ino} 0 EOF\n`;
}

export async function addKernelHolder(procRoot, lock, pid, { argv = ['codex'], unreadable = false, waiting = false, type = 'FLOCK', access = 'WRITE' } = {}) {
  await mkdir(join(procRoot, String(pid)), { recursive: true });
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
  return { pid: child.pid, inherit: async () => {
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
