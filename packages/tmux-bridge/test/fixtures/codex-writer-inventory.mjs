import { mkdir, symlink, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

export async function writeCodexProcess(procRoot, pid, {
  executable = '/opt/mesh-bin/codex', argv = ['codex'],
  uids = Array(4).fill(process.getuid()), gids = Array(4).fill(process.getgid()), groups = [],
  caps = '0', observable = true, lock,
} = {}) {
  const path = join(procRoot, String(pid));
  await mkdir(path, { recursive: true });
  await writeFile(join(path, 'cmdline'), argv.join('\0') + '\0');
  if (executable !== null) await symlink(executable, join(path, 'exe'));
  await writeFile(join(path, 'status'), `Uid:\t${uids.join('\t')}\nGid:\t${gids.join('\t')}\nGroups:\t${groups.join(' ')}\nCapEff:\t${caps}\n`);
  if (observable) {
    await mkdir(join(path, 'fd'));
    if (lock) await symlink(lock, join(path, 'fd/7'));
  }
  return path;
}
