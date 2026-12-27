/** In-memory WebSocket peer for the bounded native wrapper and its steer child. */
import { EventEmitter } from 'node:events';
import { appendFileSync } from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import net from 'node:net';
import { createAppServer } from './fake-app-server.mjs';

const mode = process.env.SYNTHETIC_STEER;
if (process.argv[1]?.endsWith('agent-steer.mjs')) net.connect = () => {
  const client = new EventEmitter();
  const socket = new EventEmitter();
  client.write = data => queueMicrotask(() => socket.emit('data', Buffer.from(data)));
  socket.write = data => queueMicrotask(() => client.emit('data', Buffer.from(data)));
  client.destroy = () => client.emit('close');
  const server = createAppServer((message, peer) => {
    appendFileSync(process.env.SYNTHETIC_METHODS, message.method + '\n');
    if (!message.id) return;
    if (message.method === 'thread/read' && mode === 'read-timeout') return;
    if (mode === 'provider-refusal' && message.method === 'thread/read') {
      peer.send({ id: message.id, error: { code: -32600, message: 'request refused' } });
    } else if (message.method === 'thread/turns/list') {
      peer.send({ id: message.id, result: { data: [{ id: 'turn-test', status: 'inProgress' }] } });
    } else if (message.method === 'turn/steer') {
      if (mode === 'crash') process.exit(1);
      if (mode === 'timeout') return;
      if (mode === 'error') peer.send({ id: message.id, error: { code: -32600, message: 'synthetic failure' } });
      else peer.send({ id: message.id, result: { turnId: '' } });
    } else peer.send({ id: message.id, result: {} });
  });
  queueMicrotask(() => {
    if (mode === 'missing' || mode === 'refused') {
      const code = mode === 'missing' ? 'ENOENT' : 'ECONNREFUSED';
      client.emit('error', Object.assign(new Error(code), { code }));
    } else {
      if (mode === 'handshake') socket.once('data', () => socket.write('HTTP/1.1 403 Forbidden\r\n\r\n'));
      else server.emit('connection', socket);
      client.emit('connect');
    }
  });
  return client;
};
syncBuiltinESMExports();
