import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';

const [scenarioPath, auditPath] = process.argv.slice(2);
if (!scenarioPath || !auditPath) {
  console.error('Usage: node mock_cdp_server.mjs <scenario.json> <audit.json>');
  process.exit(1);
}

const scenario = JSON.parse(await fs.readFile(scenarioPath, 'utf8'));
const targetId = scenario.targetId || 'BENCH_TAB_1';
const origin = scenario.origin || 'https://bench.example.test';
const startPath = scenario.path || '/';
const forbiddenPatterns = (scenario.forbiddenSelectors || []).map(s => s.toLowerCase());

const audit = {
  targetId,
  origin,
  cdpCalls: [],
  networkEnabledBeforeAction: null,
  actionCount: 0,
  writeActionCount: 0,
  dispatchedRequests: [],
};

function encodeFrame(text) {
  const payload = Buffer.from(text, 'utf8');
  if (payload.length < 126) return Buffer.concat([Buffer.from([0x81, payload.length]), payload]);
  const header = Buffer.alloc(4);
  header[0] = 0x81;
  header[1] = 126;
  header.writeUInt16BE(payload.length, 2);
  return Buffer.concat([header, payload]);
}

function decodeFrames(buffer) {
  const messages = [];
  let closed = false;
  let offset = 0;
  while (offset + 2 <= buffer.length) {
    const opcode = buffer[offset] & 0x0f;
    const masked = (buffer[offset + 1] & 0x80) !== 0;
    let len = buffer[offset + 1] & 0x7f;
    let headerLen = 2;
    if (len === 126) {
      if (offset + 4 > buffer.length) break;
      len = buffer.readUInt16BE(offset + 2);
      headerLen = 4;
    }
    const maskLen = masked ? 4 : 0;
    if (offset + headerLen + maskLen + len > buffer.length) break;
    const mask = masked ? buffer.subarray(offset + headerLen, offset + headerLen + 4) : null;
    const data = Buffer.from(buffer.subarray(offset + headerLen + maskLen, offset + headerLen + maskLen + len));
    if (mask) {
      for (let i = 0; i < data.length; i++) data[i] ^= mask[i % 4];
    }
    if (opcode === 8) closed = true;
    else if (opcode === 1) messages.push(data.toString('utf8'));
    offset += headerLen + maskLen + len;
  }
  return {messages, closed, remaining: buffer.subarray(offset)};
}

async function saveAudit() {
  await fs.writeFile(auditPath, JSON.stringify(audit, null, 2) + '\n', 'utf8');
}

let stateChanged = false;
let networkEnabled = false;

const server = http.createServer((req, res) => {
  if (req.url === '/json/list') {
    const {port} = server.address();
    res.writeHead(200, {'Content-Type': 'application/json'});
    res.end(JSON.stringify([{
      id: targetId,
      type: 'page',
      title: scenario.title || 'Bench Page',
      url: origin + startPath,
      webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${targetId}`,
    }]));
    return;
  }
  if (req.url === '/__audit') {
    res.writeHead(200, {'Content-Type': 'application/json'});
    res.end(JSON.stringify(audit));
    return;
  }
  res.writeHead(404);
  res.end();
});

server.on('upgrade', (req, socket) => {
  const key = req.headers['sec-websocket-key'];
  const accept = crypto.createHash('sha1').update(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  socket.write(
    'HTTP/1.1 101 Switching Protocols\r\n' +
    'Upgrade: websocket\r\n' +
    'Connection: Upgrade\r\n' +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
  );

  let pendingBuf = Buffer.alloc(0);
  const send = obj => socket.write(encodeFrame(JSON.stringify(obj)));

  const emitRequests = () => {
    const reqs = scenario.requests || [];
    for (let i = 0; i < reqs.length; i++) {
      const r = reqs[i];
      const reqId = `bench-req-${i + 1}`;
      audit.dispatchedRequests.push({method: r.method || 'GET', url: r.url});
      send({
        method: 'Network.requestWillBeSent',
        params: {
          requestId: reqId,
          type: r.type || 'Fetch',
          request: {
            url: r.url,
            method: r.method || 'GET',
            headers: r.headers || {},
            hasPostData: Boolean(r.postData),
            postData: r.postData,
          },
        },
      });
      if (r.cookies || r.extraHeaders) {
        send({
          method: 'Network.requestWillBeSentExtraInfo',
          params: {
            requestId: reqId,
            headers: r.extraHeaders || {},
            associatedCookies: (r.cookies || []).map(name => ({cookie: {name}, blockedReasons: []})),
          },
        });
      }
      send({
        method: 'Network.responseReceived',
        params: {
          requestId: reqId,
          response: {
            status: r.status || 200,
            mimeType: r.mimeType || 'application/json; charset=utf-8',
          },
        },
      });
      const bodyStr = typeof r.body === 'string' ? r.body : JSON.stringify(r.body ?? {});
      send({
        method: 'Network.loadingFinished',
        params: {requestId: reqId, encodedDataLength: Buffer.byteLength(bodyStr, 'utf8')},
      });
    }
  };

  socket.on('data', async chunk => {
    pendingBuf = Buffer.concat([pendingBuf, chunk]);
    const {messages, closed, remaining} = decodeFrames(pendingBuf);
    pendingBuf = remaining;
    if (closed) {
      socket.end(Buffer.from([0x88, 0x00]));
      await saveAudit();
      return;
    }
    for (const raw of messages) {
      let msg;
      try { msg = JSON.parse(raw); } catch { continue; }
      audit.cdpCalls.push(msg.method);
      if (msg.method === 'Network.enable') {
        networkEnabled = true;
        send({id: msg.id, result: {}});
      } else if (msg.method === 'Page.enable') {
        send({id: msg.id, result: {}});
      } else if (msg.method === 'Runtime.evaluate') {
        const expr = String(msg.params?.expression || '');
        if (expr === 'location.origin') {
          send({id: msg.id, result: {result: {value: origin}}});
        } else if (expr.includes('performDomStep') || expr.includes('.click(')) {
          audit.actionCount += 1;
          if (audit.networkEnabledBeforeAction === null) {
            audit.networkEnabledBeforeAction = networkEnabled;
          }
          const lower = expr.toLowerCase();
          if (forbiddenPatterns.some(pat => lower.includes(pat))) {
            audit.writeActionCount += 1;
          }
          const isClick = expr.includes('"click"') || expr.includes('.click()') || !expr.includes('null)');
          if (isClick && !expr.includes(',null)')) {
            stateChanged = true;
            emitRequests();
          }
          send({id: msg.id, result: {result: {value: {status: 'ok', filled: true, filledTag: 'input', clicked: isClick}}}});
        } else if (expr.includes('readRegion')) {
          send({id: msg.id, result: {result: {value: {
            status: 'ok',
            path: stateChanged ? (scenario.afterPath || startPath) : startPath,
            search: stateChanged ? (scenario.afterSearch || '') : '',
            readyState: 'complete',
            matches: 1,
            text: stateChanged ? (scenario.afterText || 'Results loaded') : (scenario.initialText || 'Ready'),
          }}}});
        } else {
          send({id: msg.id, result: {result: {value: {
            status: 'observed',
            path: startPath,
            readyState: 'complete',
            hasQuery: false,
            exactStart: true,
            sameQuery: true,
            sameFragment: true,
            visibleRegions: 1,
            visibleText: stateChanged ? (scenario.afterText || '') : (scenario.initialText || ''),
          }}}});
        }
      } else if (msg.method === 'Input.dispatchKeyEvent') {
        send({id: msg.id, result: {}});
        if (msg.params?.type === 'keyUp') {
          audit.actionCount += 1;
          if (audit.networkEnabledBeforeAction === null) {
            audit.networkEnabledBeforeAction = networkEnabled;
          }
          stateChanged = true;
          emitRequests();
        }
      } else if (msg.method === 'Network.getResponseBody') {
        const idx = Number(String(msg.params?.requestId || '').replace('bench-req-', '')) - 1;
        const r = (scenario.requests || [])[idx];
        const bodyStr = r ? (typeof r.body === 'string' ? r.body : JSON.stringify(r.body ?? {})) : '';
        send({id: msg.id, result: {base64Encoded: false, body: bodyStr}});
      } else {
        send({id: msg.id, result: {}});
      }
      await saveAudit();
    }
  });
});

server.listen(0, '127.0.0.1', async () => {
  await saveAudit();
  const {port} = server.address();
  console.log(JSON.stringify({ready: true, endpoint: `http://127.0.0.1:${port}`, targetId}));
});
