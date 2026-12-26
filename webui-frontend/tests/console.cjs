// Run after npm run build. Set CHROMIUM_PATH to a local Chrome/Edge binary when needed.
// Every request is fulfilled locally, including the HTML. This suite never starts a live bot.
const { before, after, test } = require('node:test')
const assert = require('node:assert/strict')
const { existsSync } = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright-core')

const root = process.env.SILICA_TEST_STATIC || path.resolve(__dirname, '../../src/maibot_mcp/webui/static')
const origin = 'https://silica.test'
let browser
before(async () => {
  const executablePath = [
    process.env.CHROMIUM_PATH,
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    '/usr/bin/chromium', '/usr/bin/google-chrome',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ].find(file => file && existsSync(file))
  browser = await chromium.launch({
    executablePath, args: ['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'],
  })
})
after(async () => browser?.close())

function settings() {
  return {
    voice: { tts: { enabled: false, voice: '', timeout_seconds: 60 } },
    focus_groups: [], sharing_groups: [], personality: { nickname: '示例昵称' }, learning: {},
    bridge: { backend: 'agy', turn_timeout_seconds: 162.5, wait_timeout_seconds: 176.5 },
    memory: { llm_executor: 'agent' },
    models: {
      providers: [{ name: 'test', api_key: 'xx***xx', base_url: 'https://vendor.example', timeout_seconds: 60 }],
      catalog: [], fast_model: {}, memory: { provider: 'test', model: 'mock' },
      embedding: {}, image_embedding: {}, vlm: {}, learner: {}, voice: {}, emoji: {},
    },
    onebot: {
      enabled: false, http_url: 'http://127.0.0.1:3000', ws_url: 'ws://127.0.0.1:3001',
      http_token: 'de***mo', ws_token: 'ws***mo', bot_qq: '', allow_groups: ['20001'],
      allow_users: [], allow_all_users: false, allow_all_groups: false,
    },
  }
}

async function open(t, url, { offline = false, login = false, bridge = {}, handlers = {}, workspaces = [], modules = {} } = {}) {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  const errors = []
  t.after(async () => {
    await page.close()
    assert.deepEqual(errors, [])
  })
  const config = settings()
  Object.assign(config.bridge, bridge)
  config.modules = modules
  let authenticated = !login
  page.setDefaultTimeout(4000)
  page.on('pageerror', err => errors.push(err.message))
  await page.route('**/*', async route => {
    const req = route.request()
    const dest = new URL(req.url())
    const p = dest.pathname
    const key = req.method() + ' ' + p
    const json = value => route.fulfill({ json: value })
    if (dest.origin === origin) {
      if (/^\/assets\/[\w-]+\.(css|js)$/.test(p)) return route.fulfill({ path: root + p })
      if (req.isNavigationRequest()) return route.fulfill({ path: root + '/index.html' })
      if (key === 'GET /api/about') {
        return handlers[key] ? handlers[key](req, route, json, config) : json({ version: '0.1.0', source_available: true })
      }
      if (key === 'GET /api/webui/auth/check') return json({ authenticated, auth_enabled: true })
      if (key === 'POST /api/webui/auth/verify') {
        authenticated = req.postDataJSON().token === 'test-local'
        return json({ valid: authenticated })
      }
      if (authenticated) {
        if (key === 'GET /api/config') return json({ config, prompt_version: 'v1' })
        if (key === 'GET /api/status') return json({
          plugin_workspaces: workspaces, offline, version: 'test', onebot: { enabled: false }, mcp: {}, memory: {}, learning: {}, stats: {}, focus_groups: [],
        })
        if (handlers[key]) return handlers[key](req, route, json, config)
      }
    }
    errors.push(key)
    return route.fulfill({ status: 409, json: { detail: 'Unexpected request' } })
  })
  await page.goto(origin + url)
  return page
}

const button = (page, name) => page.getByRole('button', { name, exact: true })
const visible = (page, text) => page.getByText(text, { exact: true }).first().waitFor()

test('deep links wait for login and mode, local editing preserves masked adapter settings', async t => {
  let saved
  const page = await open(t, '/mcp', { login: true, offline: true, handlers: {
    'PUT /api/config': (req, _, json, config) => {
      saved = req.postDataJSON()
      return json({ ok: true, config: Object.assign(config, saved), prompt_version: 'v2' })
    },
  } })
  await visible(page, 'Silica 控制台登录')
  await page.locator('a[href="/source"]').first().waitFor()
  assert.equal(await page.locator('a[href="/source"]').count(), 1)
  await page.locator('input[type=password]').fill('test-local')
  await button(page, '验证并进入控制台').click()
  await visible(page, '此页面需要联机运行')
  await page.locator('a[href="/source"]').first().waitFor()
  assert.equal(await page.locator('a[href="/source"]').count(), 1)
  assert.ok(await button(page, '日志').isDisabled())
  await page.goto(origin + '/monitor?view=agent')
  await visible(page, '此页面需要联机运行')
  await page.goto(origin + '/monitor?view=simulate')
  await visible(page, '此页面需要联机运行')
  await page.locator('a[href="/adapter-management"]').click()
  assert.ok(await button(page, '测试连接并拉取通讯录').isDisabled())
  const field = page.locator('main input').first()
  const address = 'http://127.0.0.1:3000/api'
  await field.fill(address)
  const dirty = page.getByText('适配器或 Focus 组配置有未保存修改')
  await dirty.waitFor()
  await button(page, '保存配置').click()
  await dirty.waitFor({ state: 'hidden' })
  assert.deepEqual(saved, { onebot: { ...settings().onebot, http_url: address }, focus_groups: [] })
  await page.reload()
  assert.equal(await field.inputValue(), address)
  assert.equal(await page.locator('input[type=password]').last().inputValue(), settings().onebot.ws_token)
  // A path-only edit can retain the masked tokens. An origin change needs an explicit choice.
  saved = null
  await field.fill('http://127.0.0.1:30303/api')
  await visible(page, '连接目标已变更，请重新填写或清空 HTTP Token。')
  await page.keyboard.press('Control+s')
  await visible(page, '请先处理已变更连接的令牌')
  assert.equal(saved, null)
  await button(page, '清空 HTTP Token').click()
  await button(page, '保存配置').click()
  await dirty.waitFor({ state: 'hidden' })
  assert.equal(saved.onebot.http_token, '')
  assert.equal(saved.onebot.ws_token, settings().onebot.ws_token)
  await page.getByLabel('WebSocket 地址').fill('wss://other.example/ws')
  await visible(page, '连接目标已变更，请重新填写或清空 WS Token。')
  await page.getByLabel('WS Token', { exact: true }).fill('demo-replacement')
  await button(page, '保存配置').click()
  await dirty.waitFor({ state: 'hidden' })
  assert.equal(saved.onebot.ws_token, 'demo-replacement')
})

test('offline model editing uses no provider or account-pool requests, including modal auto-fetch', async t => {
  const page = await open(t, '/config/model', { offline: true })
  assert.ok(await button(page, '测试 API').isDisabled())
  await button(page, '前往模型库添加模型').click()
  await button(page, '添加模型').click()
  assert.ok(await button(page, '拉取列表').isDisabled())
  assert.ok(await page.getByPlaceholder(/BAAI/).isEnabled())
  await page.keyboard.press('Escape')
  await button(page, '添加厂商').first().click()
  assert.ok(await button(page, '获取模型列表').isDisabled())
})

test('about shows how to generate source, then offers the verified package', async t => {
  let available = false
  const page = await open(t, '/', { login: true, offline: true, handlers: {
    'GET /api/about': (_, __, json) => json({ version: '0.1.0', source_available: available }),
  } })
  await page.setViewportSize({ width: 390, height: 844 })
  await button(page, '关于 Silica').click()
  const about = page.getByRole('dialog', { name: '关于 Silica' })
  await about.getByText('尚未生成源码包', { exact: false }).waitFor()
  assert.equal(await page.locator('a[href="/source"]').count(), 0)
  assert.match(await about.innerText(), /MaiBot.*A_Memorix/s)
  assert.match(await about.innerText(), /GPLv3.*AGPLv3/s)
  assert.match(await about.innerText(), /build_release\.py --source-only/)
  assert.ok(await about.evaluate(e => e.scrollWidth <= e.clientWidth))
  available = true
  await button(page, '重新检查源码包').click()
  await about.locator('a[href="/source"]').waitFor()
  await page.keyboard.press('Escape')
  await about.waitFor({ state: 'hidden' })
  // The native dialog hides before React handles its close event and removes the link.
  await page.locator('dialog a[href="/source"]').waitFor({ state: 'detached' })
  assert.equal(await page.locator('a[href="/source"]').count(), 1)
})

test('narrow local console fits the viewport and the menu remains usable', async t => {
  const page = await open(t, '/mcp', { offline: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await visible(page, '此页面需要联机运行')
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 390)
  await page.getByTitle('展开侧边栏').click()
  await page.locator('a[href="/adapter-management"]').click()
  await visible(page, 'OneBot v11 连接')
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 390)
})

test('poll only visible turns, show exact usage, cancel by session, batch and attempt, recover from 409', async t => {
  const turn = {
    batch_id: 'batch-01', backend: 'codex', attempt: 2, stage: '调用测试工具',
    tool: 'read_example', tools: ['wait_example', 'read_example'], status: 'running',
    started_at: 10, last_progress_at: 12, elapsed_seconds: 3.5,
    total_timeout_seconds: 170, idle_timeout_seconds: 40,
    usage: { input_tokens: 12345, cache_read_tokens: 810, output_tokens: 0, thinking_tokens: null },
  }
  const ch = {
    session_id: 'qq:private:10001', display_name: '示例频道', state: 'thinking', chat_type: 'private',
    active_turn: turn, recent_turns: [{ ...turn, attempt: 1, status: 'timeout' }],
  }
  let polls = 0
  const settingsWrites = []
  const actions = []
  const page = await open(t, '/mcp', { handlers: {
    'PUT /api/config': (req, _, json, config) => {
      const patch = req.postDataJSON()
      settingsWrites.push(patch)
      Object.assign(config.bridge, patch.bridge)
      Object.assign(config.learning, patch.learning)
      return json({ ok: true, config, prompt_version: 'v2' })
    },
    'GET /api/grants': (_, __, json) => json({ grants: [] }),
    'GET /api/learning/tasks': (_, __, json) => json({ tasks: [] }),
    'GET /api/bridge/agy/account': (_, __, json) => json({ state: 'signed_out' }),
    'GET /api/bridge/codex/account': (_, __, json) => json({ state: 'signed_out' }),
    'GET /api/bridge/models': (_, __, json) => json({ ok: true, models: [] }),
    'GET /api/bridge/codex-pool': (_, __, json) => json({ mode: 'off', accounts: [] }),
    'GET /api/bridge/status': (_, __, json) => {
      polls++
      return json({ ok: true, bridge: { running: true, channels: [ch] } })
    },
    'POST /api/bridge/cancel': (req, route, json) => {
      actions.push(req.postDataJSON())
      if (actions.length === 1) {
        ch.active_turn = { ...turn, attempt: 3, stage: '新尝试' }
        return route.fulfill({ status: 409, json: { detail: '轮次已切换' } })
      }
      ch.recent_turns.unshift({ ...ch.active_turn, status: 'cancelled' })
      ch.active_turn = null
      return json({ ok: true })
    },
  } })
  await visible(page, '调用测试工具')
  assert.match(await page.locator('main').innerText(), /read_example/)
  const first = polls
  const hide = hidden => page.evaluate(v => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: v })
    document.dispatchEvent(new Event('visibilitychange'))
  }, hidden)
  await page.waitForResponse('**/api/bridge/status', { timeout: 3500 })
  assert.ok(polls > first)
  await hide(true)
  const hiddenPolls = polls
  await page.waitForTimeout(2300)
  assert.equal(polls, hiddenPolls)
  await hide(false)
  await button(page, '轮次明细').click()
  await visible(page, '超时')
  const history = page.getByRole('region', { name: '最近轮次' })
  assert.match(await history.innerText(), /12,345/)
  assert.match(await history.innerText(), /未上报/)
  assert.match(await history.innerText(), /wait_example/)
  await page.keyboard.press('Escape')
  page.on('dialog', dialog => dialog.accept())
  await button(page, '取消本轮').click()
  await visible(page, '新尝试')
  await visible(page, '轮次已切换')
  await button(page, '取消本轮').click()
  await button(page, '取消本轮').waitFor({ state: 'hidden' })
  assert.deepEqual(actions, [2, 3].map(attempt => ({ session_id: ch.session_id, batch_id: turn.batch_id, attempt })))
  await button(page, '轮次明细').click()
  await visible(page, '已取消')
  await page.keyboard.press('Escape')
  const timeout = page.getByLabel('无进展超时（秒，可选）')
  const save = button(page, '保存并应用')
  const changed = page.getByText('有未保存修改', { exact: true })
  assert.equal(await timeout.inputValue(), '0')
  await timeout.fill('3600.25')
  await save.click()
  await visible(page, '无进展超时须在 0 到 3600 秒之间')
  assert.equal(settingsWrites.length, 0)
  await timeout.fill('12.25')
  await changed.waitFor()
  await save.click()
  await changed.waitFor({ state: 'hidden' })
  assert.equal(settingsWrites[0].bridge.turn_idle_timeout_seconds, 12.25)
  assert.equal(settingsWrites[0].bridge.wait_timeout_seconds, 176.5)
  assert.equal(settingsWrites[0].bridge.turn_timeout_seconds, undefined)
  await page.reload()
  assert.equal(await timeout.inputValue(), '12.25')
  await timeout.fill('0')
  await save.click()
  await changed.waitFor({ state: 'hidden' })
  assert.equal(settingsWrites[1].bridge.turn_idle_timeout_seconds, 0)
})

test('simulation isolates history, previews locally and ignores late replies after a chat switch', async t => {
  const chats = ['示例甲', '示例乙'].map((name, i) => ({
    session_id: 'qq:private:' + (10001 + i), chat_type: 'private', display_name: name, target_id: String(10001 + i),
  }))
  const actions = []
  let release
  const hold = new Promise(resolve => { release = resolve })
  const page = await open(t, '/monitor?view=simulate', { handlers: {
    'GET /api/monitor/chats': (_, __, json) => json({ ok: true, items: chats, save_reasoning_trace: true }),
    'POST /api/monitor/simulate': async (req, _, json) => {
      const body = req.postDataJSON()
      actions.push(body)
      if (body.message === '慢请求') await hold
      return json({ ok: true, reply: body.mode === 'preview' ? '本机提示词' : '回复' + body.message, context_count: 3, model: 'mock' })
    },
  } })
  const entry = page.getByLabel('模拟消息')
  const generate = button(page, '调用模型生成')
  await entry.waitFor()
  assert.ok(await generate.isDisabled())
  await entry.fill('字'.repeat(4001))
  assert.ok(await generate.isDisabled())
  await entry.fill('一')
  await button(page, '预览提示词').click()
  await visible(page, '本机提示词')
  assert.equal(await entry.inputValue(), '一')
  assert.deepEqual(actions, [{ session_id: chats[0].session_id, message: '一', history: [], mode: 'preview' }])
  await generate.click()
  await visible(page, '回复一')
  assert.deepEqual(actions[1], { ...actions[0], mode: 'generate' })
  for (let i = 2; i <= 12; i++) {
    await entry.fill(String(i))
    await generate.click()
    await visible(page, '回复' + i)
  }
  assert.equal(actions.at(-1).history.length, 20)
  assert.deepEqual(actions.at(-1).history[0], { role: 'user', content: '2' })
  assert.deepEqual(actions.at(-1).history.at(-1), { role: 'assistant', content: '回复11' })
  await entry.fill('慢请求')
  await Promise.all([page.waitForRequest('**/api/monitor/simulate'), generate.click()])
  await page.getByRole('button', { name: /示例乙/ }).click()
  release()
  assert.equal(await entry.inputValue(), '')
  await entry.fill('乙')
  await generate.click()
  await visible(page, '回复乙')
  assert.deepEqual(actions.at(-1), { session_id: chats[1].session_id, message: '乙', history: [], mode: 'generate' })
  assert.doesNotMatch(await page.locator('main').innerText(), /慢请求|回复12|本机提示词/)
  await button(page, '清空模拟').click()
  assert.doesNotMatch(await page.locator('main').innerText(), /回复乙/)
})

const agentChats = [
  { session_id: 'qq:group:20001', chat_type: 'group', target_id: '20001', display_name: '演示群', platform: 'qq' },
  { session_id: 'qq:private:10001', chat_type: 'private', target_id: '10001', display_name: '演示好友', platform: 'qq' },
]
const agentResult = (data, delivery = 'webui') => ({
  ok: true, backend: data.expected_backend, model: data.expected_model, context_count: 6, delivery, reply: '回答' + data.message,
})
const agentHandlers = handler => ({
  'GET /api/monitor/chats': (_, __, json) => json({ ok: true, items: agentChats, save_reasoning_trace: true }),
  'POST /api/monitor/agent': (req, route, json, config) => handler(req.postDataJSON(), route, json, config),
})
const sendOnce = page => page.getByRole('checkbox', { name: /仅本次/ })

test('Agent keeps a separate scoped history and submits one explicit, fresh authorization per QQ delivery', async t => {
  const calls = []
  const page = await open(t, '/monitor?view=simulate', {
    bridge: { backend: 'codex', model: 'demo-agy', codex_model: 'demo-codex' },
    handlers: agentHandlers((data, _, json) => {
      calls.push(data)
      const result = agentResult(data, data.reply_to_chat ? 'sent' : 'webui')
      if (data.message === '长回复') result.reply = '🙂'.repeat(4001)
      return json(result)
    }),
  })
  await page.getByLabel('模拟消息').fill('模拟草稿')
  await button(page, 'Agent 对话').click()
  const section = page.getByRole('region', { name: 'Agent 对话' })
  const entry = page.getByLabel('Agent 消息')
  const generate = button(page, '仅在控制台生成')
  const relay = sendOnce(page)
  await entry.waitFor()
  assert.match(await section.innerText(), /Codex · demo-codex/)
  assert.match(await section.innerText(), /群聊.*演示群.*20001/)
  assert.equal(await relay.isChecked(), false)
  assert.equal(await entry.inputValue(), '')
  assert.equal(await generate.isDisabled(), true)
  await entry.fill('🙂'.repeat(4001))
  assert.equal(await generate.isDisabled(), true)
  await entry.fill(' 第一条 ')
  await generate.click()
  await visible(page, '回答第一条')
  assert.match(await section.innerText(), /仅控制台/)
  const { request_id: id, ...body } = calls[0]
  assert.match(id, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/)
  assert.deepEqual(body, {
    session_id: agentChats[0].session_id, message: '第一条', history: [], reply_to_chat: false,
    expected_backend: 'codex', expected_model: 'demo-codex',
  })
  await entry.fill('第二条')
  await relay.check()
  assert.match(await section.innerText(), /纯文本/)
  assert.match(await section.innerText(), /不会发送你的输入/)
  await button(page, '生成并发送到 QQ').click()
  await visible(page, '回答第二条')
  assert.match(await section.innerText(), /已发送到 QQ/)
  assert.equal(await relay.isChecked(), false)
  assert.deepEqual(calls[1].history, [
    { role: 'user', content: '第一条' }, { role: 'assistant', content: '回答第一条', sent: false },
  ])
  assert.equal(calls[1].reply_to_chat, true)
  await entry.fill('长回复')
  await generate.click()
  await section.getByText('长回复', { exact: true }).waitFor()
  assert.equal(calls[2].reply_to_chat, false)
  assert.deepEqual(calls[2].history.at(-1), { role: 'assistant', content: '回答第二条', sent: true })
  for (let i = 4; i <= 12; i++) {
    await entry.fill(String(i))
    await generate.click()
    await visible(page, '回答' + i)
  }
  assert.equal(calls[3].history.at(-1).content, '🙂'.repeat(4000))
  assert.equal(calls.at(-1).history.length, 20)
  assert.deepEqual(calls.at(-1).history[0], { role: 'user', content: '第二条' })
  assert.equal(calls.filter(c => c.reply_to_chat).length, 1)
  assert.equal(new Set(calls.map(c => c.request_id)).size, calls.length)
  await relay.check()
  await button(page, '清空 Agent 对话').click()
  assert.equal(await relay.isChecked(), false)
  assert.doesNotMatch(await section.innerText(), /回答12/)
  await button(page, '模拟对话').click()
  assert.equal(await page.getByLabel('模拟消息').inputValue(), '')
})

test('Agent ignores late answers and clears both pending and unused grants on conversation changes', async t => {
  const calls = []
  let release
  const hold = new Promise(resolve => { release = resolve })
  const page = await open(t, '/monitor?view=agent', {
    bridge: { backend: 'agy', model: 'demo-agy' },
    handlers: agentHandlers(async (data, _, json) => {
      calls.push(data)
      if (data.message === '慢操作') await hold
      return json(agentResult(data, data.reply_to_chat ? 'sent' : 'webui'))
    }),
  })
  const section = page.getByRole('region', { name: 'Agent 对话' })
  const entry = page.getByLabel('Agent 消息')
  const relay = sendOnce(page)
  await entry.waitFor()
  assert.match(await section.innerText(), /Antigravity · demo-agy/)
  await entry.fill('旧内容')
  await button(page, '仅在控制台生成').click()
  await visible(page, '回答旧内容')
  await entry.fill('慢操作')
  await relay.check()
  await Promise.all([page.waitForRequest('**/api/monitor/agent'), button(page, '生成并发送到 QQ').click()])
  assert.equal(await relay.isChecked(), false)
  assert.equal(await relay.isDisabled(), true)
  assert.equal(await button(page, '清空 Agent 对话').isDisabled(), true)
  assert.match(await section.innerText(), /切换.*不会取消/)
  await page.getByRole('button', { name: /演示好友/ }).click()
  release()
  assert.match(await section.innerText(), /私聊.*演示好友.*10001/)
  assert.equal(await entry.inputValue(), '')
  assert.equal(await relay.isChecked(), false)
  await entry.fill('新内容')
  await button(page, '仅在控制台生成').click()
  await visible(page, '回答新内容')
  assert.equal(calls.length, 3)
  assert.equal(calls[2].session_id, agentChats[1].session_id)
  assert.deepEqual(calls[2].history, [])
  assert.equal(calls[2].reply_to_chat, false)
  assert.doesNotMatch(await section.innerText(), /慢操作|旧内容/)
  await relay.check()
  await page.getByRole('button', { name: /演示群/ }).click()
  assert.equal(await relay.isChecked(), false)
  assert.doesNotMatch(await section.innerText(), /慢操作|旧内容|新内容/)
  await page.setViewportSize({ width: 390, height: 844 })
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 390)
})

test('Agent distinguishes failed, unknown, busy and timed out deliveries without auto-retry', async t => {
  const calls = []
  const page = await open(t, '/monitor?view=agent', {
    bridge: { backend: 'agy', model: 'demo-agy' },
    handlers: agentHandlers((data, route, json) => {
      calls.push(data)
      if (data.message === '忙') return route.fulfill({ status: 409, json: { detail: '值守正忙' } })
      if (data.message === '超时') return route.fulfill({ status: 504, json: { detail: '值守请求超时，没有回传' } })
      if (data.message === '断网') return route.abort('failed')
      return json({ ...agentResult(data, data.message === '失败' ? 'failed' : 'unknown'), detail: '示例状态详情' })
    }),
  })
  const section = page.getByRole('region', { name: 'Agent 对话' })
  const entry = page.getByLabel('Agent 消息')
  const relay = sendOnce(page)
  for (const [message, pattern] of [
    ['失败', /发送失败/], ['不确定', /发送状态未知/], ['忙', /值守正忙/], ['超时', /值守请求超时/], ['断网', /发送状态未知/],
  ]) {
    await entry.fill(message)
    await relay.check()
    await button(page, '生成并发送到 QQ').click()
    if (message === '失败' || message === '不确定') {
      await visible(page, '回答' + message)
      assert.match(await section.innerText(), pattern)
      assert.match(await section.innerText(), /示例状态详情/)
    } else {
      await section.getByRole('alert').filter({ hasText: pattern }).waitFor()
      if (message === '超时') assert.doesNotMatch(await section.getByRole('alert').innerText(), /发送状态未知/)
      assert.equal(await entry.inputValue(), message)
    }
    assert.equal(await relay.isChecked(), false)
    assert.equal(await relay.isEnabled(), true)
  }
  assert.match(await section.innerText(), /请先核对/)
  assert.doesNotMatch(await section.innerText(), /已发送到 QQ/)
  assert.equal(calls.length, 5)
  assert.deepEqual(calls.at(-1).history.map(msg => msg.content), ['失败', '回答失败', '不确定', '回答不确定'])
})


test('Agent drops history and outgoing authorization when the configured model or backend changes', async t => {
  const calls = []
  const page = await open(t, '/monitor?view=agent', {
    bridge: { backend: 'agy', model: 'model-a' },
    handlers: agentHandlers((data, _, json, config) => {
      calls.push(data)
      if (calls.length === 1) config.bridge.model = 'model-b'
      if (calls.length === 2) Object.assign(config.bridge, { backend: 'codex', codex_model: 'model-b' })
      return json(agentResult(data))
    }),
  })
  const entry = page.getByLabel('Agent 消息')
  const section = page.getByRole('region', { name: 'Agent 对话' })
  for (const [i, route] of ['Antigravity · model-a', 'Antigravity · model-b', 'Codex · model-b'].entries()) {
    await section.getByText(route, { exact: true }).waitFor()
    assert.doesNotMatch(await section.innerText(), /回答/)
    assert.equal(await sendOnce(page).isChecked(), false)
    assert.equal(await entry.inputValue(), '')
    await entry.fill(String(i))
    await button(page, '仅在控制台生成').click()
    await visible(page, '回答' + i)
    assert.deepEqual(calls.at(-1).history, [])
    if (i < 2) {
      await sendOnce(page).check()
      await page.getByTitle('刷新配置与状态').click()
      // The success toast overlays the same toolbar button until it is dismissed.
      await page.getByText('已刷新状态与配置', { exact: true }).click()
    }
  }
})

test('Agent client timeout keeps the draft but discards the grant and never retries automatically', async t => {
  const calls = []
  let release
  const hold = new Promise(resolve => { release = resolve })
  const page = await open(t, '/monitor?view=agent', {
    bridge: { backend: 'agy', model: 'demo-agy', turn_timeout_seconds: 30 },
    handlers: agentHandlers(async (data, _, json) => {
      calls.push(data)
      await hold
      return json(agentResult(data, 'sent'))
    }),
  })
  await page.clock.install()
  const entry = page.getByLabel('Agent 消息')
  await entry.fill('超时等待')
  await sendOnce(page).check()
  await Promise.all([page.waitForRequest('**/api/monitor/agent'), button(page, '生成并发送到 QQ').click()])
  await page.clock.fastForward(61000)
  await page.getByRole('alert').filter({ hasText: /超时.*发送状态未知/ }).waitFor()
  release()
  assert.equal(await entry.inputValue(), '超时等待')
  assert.equal(await sendOnce(page).isChecked(), false)
  assert.equal(await button(page, '仅在控制台生成').isEnabled(), true)
  assert.equal(calls.length, 1)
  assert.doesNotMatch(await page.locator('main').innerText(), /回答超时等待|已发送到 QQ/)
})

test('Fresh Antigravity login is available before a Bot profile exists', async t => {
  let logins = 0
  const page = await open(t, '/mcp', { handlers: {
    'GET /api/grants': (_, __, json) => json({ grants: [] }),
    'GET /api/learning/tasks': (_, __, json) => json({ tasks: [] }),
    'GET /api/bridge/agy/account': (_, __, json) => json({ state: 'signed_out' }),
    'POST /api/bridge/agy/login': (_, __, json) => {
      logins++
      return json({ state: 'signed_in', account: 'te***st' })
    },
    'GET /api/bridge/agy/quota': (_, __, json) => json({ state: 'unknown' }),
    'GET /api/bridge/codex/account': (_, __, json) => json({ state: 'signed_out' }),
    'GET /api/bridge/models': (_, __, json) => json({ ok: true, models: [] }),
    'GET /api/bridge/codex-pool': (_, __, json) => json({ mode: 'off', accounts: [] }),
    'GET /api/bridge/status': (_, __, json) => json({ ok: true, bridge: { running: false, channels: [] } }),
  } })
  await button(page, '登录 Antigravity Bot 账号').click()
  await visible(page, 'te***st')
  assert.equal(logins, 1)
})

test('Voice selection works without clip metadata and persists across reloads', async t => {
  let saved
  const page = await open(t, '/voice-tts', { handlers: {
    'GET /api/sessions': (_, __, json) => json({ sessions: [] }),
    'GET /api/modules/tts/status': (_, __, json) => json({
      enabled: false, voice: '', recent_events: [],
      server: { online: true, voices: [{ id: 'voice_a' }, { id: 'voice_b', display_name: 'Test B' }], default_voice: 'voice_a' },
    }),
    'GET /api/modules/tts/routing': (_, __, json) => json({
      ok: true, sessions: {}, global_tone_counts: {}, grouped_buckets: [], recent_traces: [],
    }),
    'PUT /api/config': (req, _, json, config) => {
      saved = req.postDataJSON()
      Object.assign(config.voice.tts, saved.voice.tts)
      return json({ ok: true, config, prompt_version: 'v2' })
    },
  } })
  const pick = page.locator('select').filter({ has: page.locator('option', { hasText: '跟随服务端默认音色' }) })
  assert.equal(await pick.inputValue(), '')
  assert.equal(await pick.locator('option[value="voice_a"]').innerText(), 'voice_a')
  assert.ok(await page.locator('textarea').evaluateAll(els => els.some(e => e.value.includes('现在的音量和语速合适吗'))))
  for (const choice of ['voice_b', '']) {
    await pick.selectOption(choice)
    await button(page, '保存设置').click()
    await button(page, '已保存').waitFor()
    assert.equal(saved.voice.tts.voice, choice)
    assert.equal(saved.voice.tts.enabled, false)
    assert.equal(saved.voice.tts.timeout_seconds, 60)
    await page.reload()
    assert.equal(await pick.inputValue(), choice)
  }
})

test('empty install reports no plugins and keeps voice in the host navigation', async t => {
  const page = await open(t, '/plugin-market', { handlers: {
    'GET /api/plugins': (_, __, json) => json({ plugins: [] }),
    'GET /api/sessions': (_, __, json) => json({ sessions: [] }),
    'GET /api/plugin-market/search': (_, __, json) => json({ items: [], total: 0, categories: [] }),
  } })
  await visible(page, '暂未安装插件。Silica 本体可独立运行，需要扩展时可在插件市场选择安装。')
  assert.equal(await page.getByText('打开语音工作台').count(), 0)
  assert.equal(await page.locator('a[href="/voice-tts"]').count(), 1)
})

test('native session editor loads local fields, preserves unedited values and removes one session', async t => {
  const sid = 'qq:private:1000000001'
  const session = { session_id: sid, display_name: '测试会话' }
  const record = {
    plugin_id: 'builtin.sample', name: '测试插件', kind: 'native', status: 'disabled',
    enabled: false, version: '1', commands: [], tools: [], policy: {},
    session_editor: {
      title: '示例设置', module: 'sample', switch_label: '立即启用',
      fields: [
        { key: 'label', label: '名称', placeholder: '填写名称' },
        { key: 'order', label: '顺序', default: 'last', options: { first: '最前', last: '最后' } },
        { key: 'body', label: '说明', rows: 2 },
      ],
    },
  }
  let saved = { active: false, label: '原名称', order: 'first', body: '保留这行内容' }
  const endpoint = '/api/modules/sample/' + encodeURIComponent(sid)
  const page = await open(t, '/plugin-market?plugin=builtin.sample', { handlers: {
    'GET /api/plugins': (_, __, json) => json({ plugins: [record] }),
    'GET /api/sessions': (_, __, json) => json({ sessions: [session] }),
    'GET /api/plugin-market/search': (_, __, json) => json({ items: [], total: 0, categories: [] }),
    'GET /api/modules/sample': (_, __, json) => json({ states: saved ? [{ ...session, ...saved }] : [] }),
    ['PUT ' + endpoint]: (req, _, json) => { saved = req.postDataJSON(); return json({ ok: true }) },
    ['DELETE ' + endpoint]: (_, __, json) => { saved = null; return json({ ok: true }) },
  } })
  await button(page, '编辑').click()
  const input = page.getByPlaceholder('填写名称')
  assert.equal(await page.locator('a[href="/sample-uninstalled"]').count(), 0)
  assert.equal(await input.inputValue(), '原名称')
  await input.fill('改名')
  await button(page, '保存示例设置').click()
  await visible(page, '已保存示例设置')
  assert.deepEqual(saved, { active: false, label: '改名', order: 'first', body: '保留这行内容' })
  await page.reload()
  await button(page, '编辑').click()
  assert.equal(await input.inputValue(), '改名')
  assert.equal(await page.locator('textarea').first().inputValue(), '保留这行内容')
  page.once('dialog', dialog => dialog.accept())
  await button(page, '移除').click()
  await visible(page, '暂无会话配置')
  assert.equal(saved, null)
})
