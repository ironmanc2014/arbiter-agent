<script setup>
import { ref } from 'vue'
import { uid } from '../api'
const props = defineProps({ call: Function, models: Array, selected: String, busy: Boolean })
const emit = defineEmits(['run','model'])
const question = ref('补偿审批有哪些要求？')
const result = ref(null)
async function start() {
  result.value = null
  result.value = await props.call('/workflows', { workflow_id: uid(), kind: 'review', instruction: question.value, model: props.selected })
}
</script>
<template><section class="panel"><h2>双角色规范复核</h2><form @submit.prevent="emit('run',start)"><label for="question">运营规范问题</label><input id="question" v-model.trim="question" required><div class="actionrow"><div><label for="review-model">复核模型</label><select id="review-model" :value="selected" @change="emit('model',$event.target.value)"><option v-for="m in models" :key="m.id" :value="m.id">{{ m.id }}</option></select></div><button class="primary" :disabled="busy">开始复核</button></div></form>
<article v-if="result" class="record"><b>研究员 → 复核员</b><p>{{ result.result.answer }}</p><details v-for="source in result.result.sources" :key="source.chunk_id"><summary>{{ source.heading }}</summary><small>{{ source.chunk_id }}</small><p>{{ source.text }}</p></details></article></section></template>
