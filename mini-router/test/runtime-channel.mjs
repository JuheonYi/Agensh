import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { once } from 'node:events';
import { mkdtemp } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { ACPSocketChannel } from '../src/acp_socket_channel.ts';

for (const fixedTitle of [undefined, 'pbench-worker2']) {
  test(`ACP session lifecycle (${fixedTitle ?? 'legacy'})`, async () => {
    const path = join(await mkdtemp(join(tmpdir(), 'agensh-acp-')), 'worker.sock');
    const methods = [];
    const server = createServer(socket => {
      const reader = createInterface({input: socket});
      reader.on('line', line => {
        const {id, method, params} = JSON.parse(line);
        methods.push(method);
        const answer = result => socket.write(JSON.stringify({jsonrpc:'2.0', id, result})+'\n');
        if (method === 'initialize') answer({protocolVersion:1, agentCapabilities:{loadSession:true}});
        else if (method === 'session/new') answer({sessionId:'fixture'});
        else if (method === 'session/set_title') { assert.equal(params.title, fixedTitle); answer({title:fixedTitle}); }
        else if (method === 'session/load') { assert.equal(params.sessionId,'fixture'); answer({}); }
        else if (method === 'session/prompt') answer({stopReason:'end_turn'});
        else assert.fail(`unexpected ${method}`);
      });
    });
    server.listen(path); await once(server,'listening');
    let saved = null;
    const channel = new ACPSocketChannel({socketPath:path, cwd:'/work', sessionTitle:fixedTitle,
      sessionStore:{get:async()=>saved, set:async id=>{saved=id;}}, onLog:()=>{}});
    try {
      assert.deepEqual(await channel.promptText('first'), {stopReason:'end_turn'});
      await channel.close(); await channel.promptText('again');
      assert.deepEqual(methods, ['initialize','session/new',...(fixedTitle ? ['session/set_title'] : []),
        'session/prompt','initialize','session/load','session/prompt']);
    } finally { await channel.close(); await new Promise(resolve=>server.close(resolve)); }
  });
}
