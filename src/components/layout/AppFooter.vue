<script setup lang="ts">
import { SITE } from '@/data/site'

const year = new Date().getFullYear()
const years = SITE.since < year ? `${SITE.since}-${year}` : `${year}`
const policeCode = SITE.police.match(/\d+/)?.[0]
</script>

<template>
  <footer class="footer">
    <div class="container inner">
      <p class="line">
        <span>©{{ years }} {{ SITE.owner }}（{{ SITE.name }}）版权所有</span>
        <a v-if="SITE.icp" href="https://beian.miit.gov.cn/" target="_blank" rel="noopener">{{ SITE.icp }}</a>
        <a
          v-if="SITE.police" class="police" target="_blank" rel="noopener"
          :href="`https://beian.mps.gov.cn/#/query/webSearch?code=${policeCode}`"
        >{{ SITE.police }}</a>
      </p>
      <p class="line sub">
        <span>技术支持：<span class="studio">@{{ SITE.studio }}</span></span>
      </p>
    </div>
  </footer>
</template>

<style scoped>
.footer { border-top: 1px solid var(--c-border); background: var(--c-paper-2); }
.inner { padding-top: 28px; padding-bottom: 28px; display: flex; flex-direction: column; align-items: center; gap: 10px; text-align: center; }
.line {
  margin: 0; display: flex; flex-wrap: wrap; justify-content: center; gap: 6px 22px;
  font-size: 13px; line-height: 1.6; color: var(--c-text-2);
}
.line.sub { font-size: 12px; color: var(--c-text-3); }
.line a { color: inherit; }
.line a:hover { color: var(--c-primary); }
.studio { color: var(--c-primary); font-weight: 600; }
</style>
