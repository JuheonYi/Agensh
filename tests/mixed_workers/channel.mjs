// Runs in the real mini-router image with no network, only its worker's ACP socket.
import assert from 'node:assert/strict';
import { ACPSocketChannel } from '/app/dist/acp_socket_channel.js';
let id = null;
const kind = process.argv[2];
const opts = {socketPath:'/sock/agent.sock', cwd:'/work', stuckMs:30000,
  sessionStore:{get:async()=>id,set:async value=>{id=value;}},
  ...(process.env.ACP_SESSION_TITLE ? {sessionTitle:process.env.ACP_SESSION_TITLE} : {}), onLog:()=>{}};
async function turn(text) {
  const channel = new ACPSocketChannel(opts);
  try {
    assert.equal((await channel.promptText(text)).stopReason,'end_turn');
    // Keep the worker alive across several sampling intervals after a completed turn.
    if (process.argv[3] === 'profile') await new Promise(resolve => setTimeout(resolve, 8000));
  }
  finally { await channel.close(); }
}
await turn('PIN_CHECK_FIRST: call board_write, then finish.');
const first = id; assert.ok(first);
await turn('PIN_CHECK_RESUME: finish this second turn.');
assert.equal(id, first, 'session/load fell back to a new session');
console.log(JSON.stringify({kind,session:id,completedTurns:2}));
