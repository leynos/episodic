// PGlite socket server for the database fixtures.
//
// This replaces the script py-pglite generates, whose `pglite-socket` 0.0.8
// passes each socket read to PGlite as if it were a whole protocol message. A
// value split across two reads then drops the connection. Later releases
// reassemble messages but no longer queue connections: they either refuse a
// second one or interleave it with the first. PGlite has one session, so
// interleaved clients corrupt each other's statements. This server reassembles
// messages and serves connections strictly in turn.

const { PGlite } = require('@electric-sql/pglite');
const { rmSync } = require('fs');
const net = require('net');
const { socketPath } = require('./server.json');

const db = new PGlite();

// Return the length of the whole messages at the start of `buffer`. Every
// message carries its own length, after a type byte that only the first
// message on a connection lacks.
function completeLength(buffer, isFirst) {
  let end = 0;
  let typeBytes = isFirst ? 0 : 1;
  while (buffer.length >= end + typeBytes + 4) {
    const next = end + typeBytes + buffer.readInt32BE(end + typeBytes);
    if (next > buffer.length) break;
    end = next;
    typeBytes = 1;
  }
  return end;
}

async function serve(socket) {
  let pending = Buffer.alloc(0);
  let isFirst = true;
  try {
    for await (const chunk of socket) {
      pending = Buffer.concat([pending, chunk]);
      const end = completeLength(pending, isFirst);
      if (end === 0) continue;
      const messages = new Uint8Array(pending.subarray(0, end));
      pending = pending.subarray(end);
      isFirst = false;
      // The result is a view of memory that the next query overwrites, and the
      // socket may still be holding this reply by then, so copy it.
      const reply = Buffer.from(await db.execProtocolRaw(messages));
      if (reply.length > 0 && socket.writable) socket.write(reply);
    }
  } catch (error) {
    console.error('Connection failed:', error);
  } finally {
    socket.destroy();
    // A client that vanished must not leave its transaction to the next one.
    // Outside a transaction this does nothing. `isInTransaction` cannot decide,
    // because it does not follow raw protocol traffic.
    await db.exec('ROLLBACK');
  }
}

async function main() {
  await db.waitReady;
  rmSync(socketPath, { force: true });

  let previous = Promise.resolve();
  // Half-open sockets let `serve` finish replying after the client's last byte.
  const options = { allowHalfOpen: true, pauseOnConnect: true };
  const server = net.createServer(options, (socket) => {
    // A waiting client may give up before its turn; `serve` then sees the end.
    socket.on('error', () => {});
    previous = previous.then(() => serve(socket)).catch(console.error);
  });

  const shutDown = () => process.exit(0);
  process.on('SIGINT', shutDown);
  process.on('SIGTERM', shutDown);

  server.listen(socketPath, () => {
    console.log(`Server started on socket ${socketPath}`);
  });
}

main().catch((error) => {
  console.error('Failed to start PGlite server:', error);
  process.exit(1);
});
