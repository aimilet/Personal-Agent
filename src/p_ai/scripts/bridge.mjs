/** JavaScript 单次编排入口；vm 只塑造 API，实际安全边界由外层 OS 沙箱提供。 */
import net from 'node:net';
import vm from 'node:vm';

const socket = net.createConnection('/p-ai-rpc/channel');
const token = process.env.P_AI_CELL_TOKEN;
delete process.env.P_AI_CELL_TOKEN;
socket.once('connect', () => send({type: 'hello', token}));
const pending = new Map();
let input = '';
let started = false;
let sequence = 0;

/** 协议使用独立 socket；stdout/stderr 中的文本不会被当作工具请求。 */
function send(value) {
  const encoded = JSON.stringify(value);
  if (Buffer.byteLength(encoded) > 32768) throw new Error('RPC 消息超过大小上限');
  socket.write(encoded + '\n');
}

/** 仅暴露宿主登记的工具，每次请求的真实授权和结果由 Python 决定。 */
async function run(config) {
  const tools = Object.create(null);
  for (const name of config.tools) {
    tools[name] = (args) => new Promise((resolve, reject) => {
      const id = ++sequence;
      if (id > config.max_calls) { reject(new Error('脚本工具调用超过上限')); return; }
      pending.set(id, {resolve, reject});
      try { send({type: 'call', id, name, arguments: args}); }
      catch (error) { pending.delete(id); reject(error); }
    });
  }
  const text = (value) => send({type: 'text', value: value === undefined ? null : value});
  const context = vm.createContext({tools: Object.freeze(tools), text,
    setTimeout: (callback, delay = 0) => {
      if (!Number.isFinite(delay) || delay < 0 || delay > 60000) throw new Error('计时器范围无效');
      return setTimeout(callback, delay);
    }, clearTimeout}, {codeGeneration: {strings: false, wasm: false}});
  let failed = false;
  try {
    await new vm.Script('(async () => {\n' + config.source + '\n})()', {filename: 'agent-script.mjs'}).runInContext(context);
  } catch (error) {
    failed = true;
    send({type: 'error', message: String(error?.message || '脚本执行失败').slice(0, 1024)});
  }
  send({type: 'done', failed, unawaited: pending.size});
}

socket.on('data', chunk => {
  input += chunk.toString('utf8');
  if (Buffer.byteLength(input) > 131072) { process.exitCode = 1; socket.destroy(); return; }
  let boundary;
  while ((boundary = input.indexOf('\n')) >= 0) {
    const line = input.slice(0, boundary);
    input = input.slice(boundary + 1);
    let message;
    try { message = JSON.parse(line); }
    catch { process.exitCode = 1; socket.destroy(); return; }
    if (!started) { started = true; run(message).catch(() => { process.exitCode = 1; socket.destroy(); }); }
    else if (message.type === 'close') {
      process.exitCode = message.failed ? 1 : 0;
      socket.end();
      // 本 cell 不保留定时器或未完成 Promise；宿主已收敛并记录对应子调用。
      socket.once('close', () => process.exit(process.exitCode));
    } else if (pending.has(message.id)) {
      const promise = pending.get(message.id);
      pending.delete(message.id);
      if (message.result.status === 'success') promise.resolve(message.result);
      else promise.reject(new Error(message.result.message || message.result.error_code || '工具调用失败'));
    }
  }
});
socket.on('error', () => { process.exitCode = 1; });
socket.on('close', () => { if (!started) process.exitCode = 1; });
