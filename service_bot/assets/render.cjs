// Run `node assets/render.cjs` after installing the web fonts (npm ci in web/)
// and playwright-core locally (npm install --prefix .runtime playwright-core).
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { mkdir } = require('node:fs/promises')
const { chromium } = require(require.resolve('playwright-core', {
  paths: [path.join(__dirname, '../.runtime'), __dirname]
}))

async function render() {
  const output = path.join(__dirname, 'cards')
  await mkdir(output, { recursive: true })
  const browser = await chromium.launch({ channel: 'chrome' })
  try {
    for (const key of ['home', 'chatgpt', 'claude', 'vpn']) {
      const page = await browser.newPage({ viewport: { width: 1080, height: 400 } })
      await page.goto(pathToFileURL(path.join(__dirname, 'menu.html')).href + '#' + key)
      await page.evaluate(async () => {
        await Promise.all([...document.images].map(image => image.decode()))
        await document.fonts.ready
        if (![...document.fonts].some(font => font.status === 'loaded')) {
          throw Error('Manrope not found. Run npm ci in web/')
        }
      })
      await page.locator('main').screenshot({ path: path.join(output, key + '.jpg'), quality: 95 })
      await page.close()
    }
  } finally {
    await browser.close()
  }
}

render().catch(error => { console.error(error); process.exitCode = 1 })
