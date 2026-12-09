<script setup>
import { computed, ref, watch } from 'vue'
import EvidencePanel from './EvidencePanel.vue'
import { labels, uid } from '../api'

const props = defineProps({
  call: Function, models: Array, selected: String, busy: Boolean, account: Object,
})
const emit = defineEmits(['run', 'model'])
const example = '给 player_001 补发 100 金币，原因：活动结算遗漏'
const savedId = 'arbiter.compensation.workflow'
const instruction = ref(example)
const draft = ref(null)
const trace = ref(null)
const workflow = ref(null)
const workflowId = ref(sessionStorage.getItem(savedId) || '')
const restoreInput = ref(workflowId.value)
const balance = ref(null)
const reversal = ref(null)
const reason = ref('')
const undoReason = ref('')
const generatedFor = ref('')
const pendingRestore = ref(false)
const isLead = computed(() => props.account?.role === 'ops_lead')
const request = computed(() => workflow.value?.result?.request || draft.value?.plan)
const pending = computed(() => workflow.value?.status === 'pending')
const canDecide = computed(() => pending.value && isLead.value && props.account.id !== workflow.value.owner)
const canSubmit = computed(() => draft.value?.status === 'draft_ready' && generatedFor.value === instruction.value)
const status = computed(() => reversal.value ? '已冲正' : labels[workflow.value?.status] || workflow.value?.status ||
  (draft.value?.draft_id ? '草稿就绪' : '待生成草稿'))
let generation = 0

function clear() {
  draft.value = trace.value = workflow.value = balance.value = reversal.value = null
  reason.value = undoReason.value = generatedFor.value = ''
}

function remember(id) {
  workflowId.value = restoreInput.value = id
  if (id) sessionStorage.setItem(savedId, id)
  else sessionStorage.removeItem(savedId)
}

async function refreshAccountData() {
  const stamp = generation
  const player = request.value?.player_id
  if (!player) return
  const latest = await props.call('/players/' + encodeURIComponent(player))
  if (stamp !== generation) return
  balance.value = latest
  if (workflow.value?.status === 'accepted' && isLead.value) {
    const id = workflow.value.result.operation_id
    const ledger = await props.call('/events')
    if (stamp !== generation) return
    reversal.value = ledger.events.find(e => e.type === 'reverted' && e.payload.compensation_id === id) || null
  }
}

async function restore(id) {
  const stamp = ++generation
  const found = await props.call('/workflows/' + encodeURIComponent(id.trim()))
  if (generation !== stamp) return
  if (found.kind !== 'compensation') throw new Error('此流程属于规范复核，请输入补偿流程 ID。')
  clear()
  workflow.value = found
  remember(found.workflow_id)
  await refreshAccountData()
}

watch(() => props.account?.id, (id) => {
  generation++
  clear()
  instruction.value = example
  pendingRestore.value = Boolean(id && workflowId.value)
}, { immediate: true, flush: 'sync' })

watch([pendingRestore, () => props.busy], ([wanted, busy]) => {
  if (wanted && !busy) {
    pendingRestore.value = false
    emit('run', () => restore(workflowId.value))
  }
}, { immediate: true, flush: 'post' })

async function generate() {
  const stamp = ++generation
  const session = uid()
  const input = instruction.value
  clear()
  remember('')
  const result = await props.call('/chat', { session_id: session, instruction: input, model: props.selected })
  if (generation !== stamp) return
  draft.value = result
  generatedFor.value = input
  const record = await props.call('/trace/' + session)
  if (generation === stamp) trace.value = record
  await refreshAccountData()
}

async function submit() {
  const stamp = generation
  // 每一份草稿使用同一个流程 ID；响应丢失后重试仍指向原票据。
  const id = 'comp_' + draft.value.draft_id
  remember(id)
  const result = await props.call('/workflows', {
    workflow_id: id, kind: 'compensation', instruction: draft.value.draft_id,
  })
  if (generation !== stamp) return
  workflow.value = result
  await refreshAccountData()
}

async function decide(decision) {
  const stamp = generation
  const result = await props.call('/workflows/' + workflowId.value + '/resume', { decision, reason: reason.value })
  if (generation !== stamp) return
  workflow.value = result
  await refreshAccountData()
}

async function revert() {
  const stamp = generation
  const result = await props.call('/revert', {
    compensation_id: workflow.value.result.operation_id,
    reason: undoReason.value, idempotency_key: 'undo-' + workflowId.value,
  })
  if (generation !== stamp) return
  if (result.status !== 'accepted') throw new Error(result.reason || '冲正未完成')
  reversal.value = result
  await refreshAccountData()
}
</script>

<template>
  <div class="desk-grid">
    <section class="panel">
      <div class="section-title"><h2>补偿申请</h2><span class="badge neutral">单玩家</span></div>
      <form @submit.prevent="emit('run', generate)">
        <label for="instruction">运营指令</label>
        <textarea id="instruction" v-model.trim="instruction" rows="4" required :disabled="busy" />
        <div class="actionrow">
          <div>
            <label for="comp-model">草稿模型</label>
            <select id="comp-model" :value="selected" :disabled="busy" @change="emit('model', $event.target.value)">
              <option v-for="m in models" :key="m.id" :value="m.id">{{ m.id === 'demo' ? 'demo · 脚本演示' : m.id }}</option>
            </select>
          </div>
          <button class="primary" :disabled="busy || !account">生成草稿 <span aria-hidden="true">→</span></button>
        </div>
      </form>
      <div v-if="draft || workflow" id="details" class="subsection" aria-live="polite">
        <h3>申请明细</h3>
        <p v-if="request?.player_id">{{ request.player_id }} · {{ request.amount }} 金币</p>
        <p v-if="request?.reason">{{ request.reason }}</p>
        <details v-if="workflow?.result?.request?.citations?.length">
          <summary>核对票据引用</summary>
          <p v-for="citation in workflow.result.request.citations" :key="citation.chunk_id">
            {{ citation.chunk_id }} · {{ citation.content_sha }}
          </p>
        </details>
        <p v-if="draft && !draft.draft_id">{{ draft.reason || draft.error_code }}</p>
        <p v-if="balance" class="empty">账户余额 {{ balance.balance }} 金币 · 今日已补 {{ balance.daily_granted }} 金币</p>
        <button v-if="draft?.draft_id && !workflow" class="primary" :disabled="busy || !canSubmit" @click="emit('run', submit)">提交审批</button>
      </div>
    </section>
    <section class="panel">
      <div class="section-title"><h2>审批进度</h2><span class="indicator" aria-live="polite">{{ status }}</span></div>
      <ol class="steps">
        <li :class="{ done: draft?.draft_id || workflow }">生成补偿草稿</li>
        <li :class="{ done: workflow }">提交主管审批</li>
        <li :class="{ done: workflow?.status === 'accepted' }">记录账本事件</li>
      </ol>
      <div v-if="workflow" class="record">
        <small>流程 ID</small><p>{{ workflow.workflow_id }}</p>
        <small>发起人 {{ workflow.owner }}</small>
        <p v-if="pending && !canDecide" class="empty">等待另一位主管登录审批。</p>
        <p v-if="workflow.result?.reason && !pending">{{ workflow.result.reason }}</p>
        <template v-if="canDecide">
          <label for="decision-reason">审批说明（选填）</label>
          <input id="decision-reason" v-model.trim="reason">
          <div class="buttons">
            <button class="primary" :disabled="busy" @click="emit('run', () => decide('approve'))">批准入账</button>
            <button :disabled="busy" @click="emit('run', () => decide('deny'))">拒绝申请</button>
          </div>
        </template>
        <form v-if="isLead && workflow.status === 'accepted' && !reversal" id="undo" @submit.prevent="emit('run', revert)">
          <label for="undo-reason">冲正原因</label>
          <input id="undo-reason" v-model.trim="undoReason" required placeholder="说明撤回本笔补偿的原因">
          <button :disabled="busy">提交冲正</button>
        </form>
        <button v-if="pending" :disabled="busy" @click="emit('run', () => restore(workflowId))">刷新审批状态</button>
      </div>
      <details class="restore">
        <summary>恢复已有流程</summary>
        <form @submit.prevent="emit('run', () => restore(restoreInput))">
          <label for="restore-id">流程 ID</label>
          <input id="restore-id" v-model.trim="restoreInput" required pattern="[A-Za-z0-9_\-]{1,96}">
          <button :disabled="busy || !account">恢复流程</button>
        </form>
      </details>
    </section>
  </div>
  <EvidencePanel :draft="draft" :trace="trace" />
</template>
