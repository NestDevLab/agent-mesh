import '../ts-extension-resolver.mjs';
const { ShellAgentSessionProvider } = await import('../../src/adapters/agent-session-provider.ts');
const runners = new WeakMap();
/** These legacy fixtures model a helper from the current coupled release. */
export class CompatibleNativeProvider extends ShellAgentSessionProvider {
  constructor(options) {
    let run = options.run;
    if (run !== undefined) {
      if (!runners.has(run)) runners.set(run, (command, args, settings) => args.length === 2 && args[1] === '--help'
        ? Promise.resolve({ code: 0, stdout: 'Usage: --receipt-exit-code', stderr: '' }) : options.run(command, args, settings));
      run = runners.get(run);
    }
    super({ ...options, ...(run === undefined ? {} : { run }) });
  }
}
