<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import CompensationPane from './components/CompensationPane.vue'
import ReviewPane from './components/ReviewPane.vue'
import LedgerPane from './components/LedgerPane.vue'
import { request } from './api'

const pages = {
  desk: { title: '补偿工作台', icon: '▤', text: '核对运营请求与规范依据，跟踪补偿从草稿到入账的全过程。' },
  review: { title: '规范复核', icon: '⌕', text: '研究员检索运营规范，复核员依据检索结果回答问题。' },
  ledger: { title: '账本审计', icon: '≡', text: '按业务事件核对补偿入账、审批依据与冲正记录。' },
}
const page = ref('desk')
const current = computed(() => pages[page.value])
const account = ref(null)
const token = ref('')
const typedToken = ref('')
const demo = ref(false)
const authDialog = ref(null)
const authError = ref('')
const models = ref([])
const selected = ref('')
const busy = ref(false)
const error = ref('')
const events = ref([])

function navigate() {
  const key = location.hash.slice(1)
  page.value = Object.hasOwn(pages, key) ? key : 'desk'
  error.value = ''
}
const call = (path, data) => request(path, token.value, data)
async function loadEvents() {
  const principal = account.value
  const rows = await call('/events')
  if (principal === account.value) events.value = rows.events.slice().reverse()
}
async function run(task) {
  if (busy.value) return
  if (!account.value) { authDialog.value.showModal(); return }
  busy.value = true
  error.value = ''
  try { await task() } catch (e) { error.value = e.message } finally { busy.value = false }
}
async function connect(value) {
  if (!value || busy.value) return
  busy.value = true
  authError.value = ''
  try {
    const [identity, catalog] = await Promise.all([request('/account', value), request('/models', value)])
    token.value = value
    typedToken.value = ''
    models.value = catalog.models
    if (!models.value.some(m => m.id === selected.value)) selected.value = catalog.default
    events.value = []
    account.value = identity
    authDialog.value.close()
    error.value = ''
    if (page.value === 'ledger') await loadEvents()
  } catch (e) { authError.value = e.message; if (!authDialog.value.open) authDialog.value.showModal() }
  finally { busy.value = false }
}
watch(page, async next => {
  if (next === 'ledger' && account.value) {
    try { await loadEvents() } catch (e) { error.value = e.message }
  }
})
onMounted(async () => {
  navigate()
  window.addEventListener('hashchange', navigate)
  try {
    demo.value = (await request('/settings')).demo_login
    if (demo.value) await connect('demo-operator')
    else authDialog.value.showModal()
  } catch (e) { error.value = e.message }
})
onUnmounted(() => window.removeEventListener('hashchange', navigate))
</script>

<template>
<div class="shell"><aside>
  <a class="brand" href="#desk"><i aria-hidden="true">A</i>Arbiter</a>
  <p class="group-label">工作空间</p>
  <nav aria-label="工作空间"><a v-for="(item,key) in pages" :key="key" :href="'#'+key" :aria-current="page===key?'page':undefined"><span aria-hidden="true">{{ item.icon }}</span>{{ item.title }}</a></nav>
  <div class="aside-foot"><div class="mark"></div><b>游戏运营</b><small>审批与事件账本</small></div>
</aside><main>
  <header><div class="breadcrumb">运营中心 <span>/</span> <strong>{{ current.title }}</strong></div><button class="quiet" :disabled="busy" @click="authDialog.showModal()">{{ account ? (account.role==='ops_lead'?'主管':'运营')+' · '+account.id : '连接身份' }}</button></header>
  <div class="titlebar"><div><h1>{{ current.title }}</h1><p>{{ current.text }}</p></div><span class="badge">{{ demo?'演示账本':'运营账本' }}</span></div>
  <div v-if="busy || error" id="notice" :data-error="Boolean(error)" role="status">{{ busy?'正在处理…':error }}</div>
  <CompensationPane v-show="page==='desk'" :call="call" :account="account" :models="models" :selected="selected" :busy="busy" @run="run" @model="selected=$event"/>
  <ReviewPane v-show="page==='review'" :key="account?.id" :call="call" :selected="selected" :models="models" :busy="busy" @run="run" @model="selected=$event"/>
  <LedgerPane v-if="page==='ledger'" :events="events" :busy="busy" @refresh="run(loadEvents)"/>
</main></div>
<dialog id="auth" ref="authDialog"><form @submit.prevent="connect(typedToken)">
<div class="section-title"><h2>连接操作身份</h2><button class="quiet" type="button" aria-label="关闭" @click="authDialog.close()">×</button></div>
<label for="token">访问令牌</label><input id="token" v-model.trim="typedToken" type="password" autocomplete="off" required placeholder="输入 Bearer 令牌"><button class="primary" :disabled="busy">连接</button>
<div v-if="demo" id="demo-users"><p>本地演示身份</p><div class="buttons"><button type="button" :disabled="busy" @click="connect('demo-operator')">运营申请人</button><button type="button" :disabled="busy" @click="connect('demo-lead')">审批主管</button></div></div>
<p v-if="authError" id="auth-error" role="alert">{{ authError }}</p></form></dialog>
</template>
