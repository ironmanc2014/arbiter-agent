<script setup>
defineProps({ events: Array, busy: Boolean })
defineEmits(['refresh'])
</script>
<template><section class="panel"><div class="section-title"><h2>业务事件</h2><button :disabled="busy" @click="$emit('refresh')">刷新账本</button></div>
<p v-if="!events.length" class="empty">当前身份暂无可见的业务事件。</p><article v-for="e in events" :key="e.event_id" class="record"><div class="section-title"><b>{{ e.type==='compensated'?'补偿入账':e.type==='reverted'?'冲正':e.type }}</b><small>#{{ e.seq }} · {{ e.actor }}</small></div>
<p>{{ e.payload.player_id }} {{ e.payload.amount != null ? e.payload.amount + ' 金币' : '' }} {{ e.payload.reason }}</p><details><summary>核对事件与审批记录</summary><p>{{ e.event_id }}</p><pre>{{ JSON.stringify({payload:e.payload, admission:e.admission, chain:e.chain},null,2) }}</pre></details></article></section></template>
