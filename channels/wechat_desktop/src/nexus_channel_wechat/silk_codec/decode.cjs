// SILK v3 -> PCM 解码器（Node 侧，供 Python 子进程调用）。
//
// 为什么需要 Node：微信语音是 SILK v3，ffmpeg 不支持；Python 侧唯一现成的
// 解码器 `pilk` 是 GPL-3.0（本项目 Apache-2.0）且需要 MSVC 编译。`silk-wasm`
// 是 MIT、纯 wasm、无需编译，但只有 JS 绑定，所以这里起一个最小子进程。
//
// 用法：node decode.cjs <input.silk> <output.pcm> [sampleRate]
// 输出：单声道 16-bit LE PCM；stdout 打印 JSON 统计。
const fs = require('fs');
const path = require('path');

(async () => {
  const [input, output, rateArg] = process.argv.slice(2);
  if (!input || !output) {
    console.error('usage: node decode.cjs <input.silk> <output.pcm> [rate]');
    process.exit(2);
  }
  const rate = Number(rateArg) || 24000;
  const { decode } = require(path.join(__dirname, 'silk-wasm.cjs'));
  const silk = fs.readFileSync(input);
  const result = await decode(silk, rate);
  const data = Buffer.isBuffer(result.data) ? result.data : Buffer.from(result.data);
  fs.writeFileSync(output, data);
  process.stdout.write(
    JSON.stringify({ bytes: data.length, duration_ms: result.duration, rate }) + '\n'
  );
})().catch((error) => {
  console.error(String(error && error.message ? error.message : error));
  process.exit(1);
});
