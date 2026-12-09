<script setup>
defineProps({ draft: Object, trace: Object })
</script>
<template><section class="panel evidence"><div class="section-title"><h2>规范与运行记录</h2><small v-if="trace">{{ trace.model_calls }} 次模型调用 · {{ Math.round(trace.latency_ms) }} ms</small></div>
<p v-if="!draft" class="empty">生成草稿后，可在这里核对模型看到的条款和实际引用。</p>
<template v-else><p class="empty">{{ draft.model }} · {{ draft.actions?.join(' → ') || draft.reason }}</p>
<p v-if="trace?.usage">输入 {{ trace.usage.input_tokens ?? '未知' }} / 输出 {{ trace.usage.output_tokens ?? '未知' }} tokens</p>
<div v-for="read in draft.retrievals" :key="read.call_index" class="record"><b>检索词 · {{ read.query }}</b>
<details v-for="chunk in read.chunks" :key="chunk.chunk_id"><summary>{{ chunk.heading }} <small>{{ draft.cited_chunk_ids?.includes(chunk.chunk_id) ? '已引用' : draft.delivered_chunk_ids?.includes(chunk.chunk_id) ? '已投递' : '已检索' }}</small></summary><small>{{ chunk.chunk_id }} · {{ chunk.content_sha }}</small><p>{{ chunk.text }}</p></details></div>
</template></section></template>
