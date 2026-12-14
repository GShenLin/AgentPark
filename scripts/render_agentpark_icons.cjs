// Run with desktop/node-window's Electron after editing the SVG master.
const { app, BrowserWindow } = require('electron')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '..')
const master = path.join(root, 'webui/src/assets/agentpark.svg')
const output = path.join(root, 'desktop/node-window/assets')
const sizes = [16, 20, 24, 32, 40, 48, 64, 256]

function packIcon(images) {
  const directory = Buffer.alloc(6 + images.length * 16)
  directory.writeUInt16LE(1, 2)
  directory.writeUInt16LE(images.length, 4)
  let offset = directory.length
  for (const [index, { size, png }] of images.entries()) {
    const entry = 6 + index * 16
    directory[entry] = size % 256
    directory[entry + 1] = size % 256
    directory.writeUInt16LE(1, entry + 4)
    directory.writeUInt16LE(32, entry + 6)
    directory.writeUInt32LE(png.length, entry + 8)
    directory.writeUInt32LE(offset, entry + 12)
    offset += png.length
  }
  return Buffer.concat([directory, ...images.map(image => image.png)])
}

async function rasterize(contents, svg, size) {
  const url = 'data:image/svg+xml;base64,' + Buffer.from(svg).toString('base64')
  const pngUrl = await contents.executeJavaScript(`(async () => {
    const image = new Image()
    image.src = ${JSON.stringify(url)}
    await image.decode()
    const canvas = document.createElement('canvas')
    canvas.width = canvas.height = ${size}
    canvas.getContext('2d').drawImage(image, 0, 0, ${size}, ${size})
    return canvas.toDataURL('image/png')
  })()`)
  return Buffer.from(pngUrl.slice('data:image/png;base64,'.length), 'base64')
}

app.disableHardwareAcceleration()
app.whenReady().then(async () => {
  const svg = fs.readFileSync(master, 'utf8')
  const win = new BrowserWindow({ show: false, webPreferences: { offscreen: true } })
  await win.loadURL('data:text/html;charset=utf-8,<html lang="en"></html>')
  const images = []
  for (const size of sizes) images.push({ size, png: await rasterize(win.webContents, svg, size) })
  // Crop the launcher padding so the tray fills its small Windows icon slot.
  const cropped = svg.replace('viewBox="0 0 256 256"', 'viewBox="14 14 228 228"')
  if (cropped === svg) throw new Error('AgentPark icon must use a 256 × 256 viewBox')
  // Enlarge the orbit inside the tray badge and strengthen its thinnest strokes.
  const traySvg = cropped.replace(/<g transform="([^"]+)">/,
    '<g transform="translate(128 128) scale(1.2) translate(-128 -128) $1" stroke="#F2CC80" stroke-width=".45" stroke-linejoin="round">')
  if (traySvg === cropped) throw new Error('AgentPark icon must contain an orbit group')
  const trayArtwork = traySvg.replaceAll('stroke-width="3.6"', 'stroke-width="4.15"')
  const normalTray = await rasterize(win.webContents, trayArtwork, 256)
  fs.mkdirSync(output, { recursive: true })
  fs.writeFileSync(path.join(output, 'agentpark.png'), images.at(-1).png)
  fs.writeFileSync(path.join(output, 'agentpark.ico'), packIcon(images))
  fs.writeFileSync(path.join(output, 'agentpark-tray.png'), normalTray)
  app.exit(0)
}).catch(error => {
  console.error(error)
  app.exit(1)
})
