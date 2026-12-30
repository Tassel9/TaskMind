// 仅在修改矢量源后运行。渲染器不进入桌面应用的运行依赖。
// npm install --prefix output/icon-tools --no-package-lock --ignore-scripts @resvg/resvg-js@2.6.2
// node design/render-icons.cjs
const { readFileSync, writeFileSync } = require('node:fs')
const { join } = require('node:path')
const { Resvg } = require('../output/icon-tools/node_modules/@resvg/resvg-js')

const source = readFileSync(join(__dirname, 'taskmind-mark.svg'))
const render = width => new Resvg(source, { fitTo: { mode: 'width', value: width } }).render().asPng()
writeFileSync(join(__dirname, 'taskmind.png'), render(512))

// 现代 Windows 的 ICO 支持 PNG 帧。每种尺寸直接从矢量渲染。
const sizes = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]
const directory = Buffer.alloc(6 + sizes.length * 16)
directory.writeUInt16LE(1, 2)
directory.writeUInt16LE(sizes.length, 4)
let offset = directory.length
const frames = sizes.map((size, index) => {
  const data = render(size)
  const entry = 6 + index * 16
  directory[entry] = directory[entry + 1] = size === 256 ? 0 : size
  directory.writeUInt16LE(1, entry + 4)
  directory.writeUInt16LE(32, entry + 6)
  directory.writeUInt32LE(data.length, entry + 8)
  directory.writeUInt32LE(offset, entry + 12)
  offset += data.length
  return data
})
writeFileSync(join(__dirname, 'taskmind.ico'), Buffer.concat([directory, ...frames]))
