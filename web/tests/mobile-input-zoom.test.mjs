import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)))
const read = (rel) => readFileSync(resolve(root, rel), 'utf8')

test('nuxt.config.ts 配置移动端防缩放 viewport meta（阻止输入框聚焦时自动放大视口）', () => {
  const config = read('web/nuxt.config.ts')
  const vpMatch = config.match(/name\s*:\s*['"]viewport['"][\s\S]*?content\s*:\s*['"]([^'"]+)['"]/)
  assert.ok(vpMatch, 'app.head.meta 应显式声明 name: "viewport"')
  const content = vpMatch[1]
  assert.match(content, /width=device-width/, 'viewport 应包含 width=device-width')
  assert.match(content, /initial-scale=1(\.0)?\b/, 'viewport 应包含 initial-scale=1')
  assert.match(content, /maximum-scale=1(\.0)?\b/, 'viewport 应包含 maximum-scale=1.0 防 iOS 输入框自动放大')
  assert.match(content, /user-scalable=no/, 'viewport 应包含 user-scalable=no')
})

test('main.css 的输入控件 16px 规则不只依赖 pointer: coarse，并覆盖所有 input/textarea/select', () => {
  const css = read('web/assets/css/main.css')
  const mediaMatch = css.match(/@media[^{]*max-width\s*:\s*768px[^{]*\{([\s\S]*?)\n\}/)
  assert.ok(
    mediaMatch,
    '输入控件 16px 规则不能只依赖 pointer: coarse，应同时覆盖 max-width: 768px 等 H5 窄屏条件',
  )
  const block = mediaMatch[1]
  assert.match(block, /\binput\b[\s\S]*?\btextarea\b[\s\S]*?\bselect\b/, 'H5 16px 规则应兜底覆盖所有 input/textarea/select')
  assert.match(block, /font-size\s*:\s*16px/, 'H5 窄屏/触屏下输入控件字号应为 16px')
})

test('ChatComposer.vue 在 H5 窄屏下字号为 16px，且只在桌面端挂载时自动 focus', () => {
  const composer = read('web/components/ai/ChatComposer.vue')
  const style = composer.match(/<style[^>]*>([\s\S]*?)<\/style>/)?.[1] ?? ''
  const script = composer.match(/<script[^>]*>([\s\S]*?)<\/script>/)?.[1] ?? ''

  assert.match(
    style,
    /@media[^{]*max-width\s*:\s*768px[^{]*\{[\s\S]*?\.composer__input[\s\S]*?font-size\s*:\s*16px/,
    'AI 输入框在 ≤768px H5 窄屏下也必须强制 16px，不能仅依赖 pointer: coarse',
  )
  assert.doesNotMatch(
    script,
    /onMounted\(\s*\(\)\s*=>\s*inputEl\.value\?\.focus\(\)\s*\)/,
    '不能在所有设备上无条件自动 focus，避免移动端进入 /ai 就唤起键盘',
  )
  assert.match(
    script,
    /matchMedia\([^)]*pointer:\s*fine[^)]*\)/,
    '仅在精细指针（桌面端）环境自动聚焦 AI 输入框',
  )
})
