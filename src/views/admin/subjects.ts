import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import { STAGES } from '@/data/constants'

const ALL = [...new Set(Object.values(STAGES).flat())]

/** 可选学科：只列出已有试卷的学科，以及 keep 中已选的（避免保存时丢掉已有授权）。
 * 还没有任何试卷或读取失败时列出全部。 */
export function useSubjects(keep: () => string[]) {
  const used = ref<string[]>([])
  onMounted(async () => { used.value = await adminApi.subjects().catch(() => []) })
  return computed(() => {
    if (!used.value.length) return ALL
    const kept = keep()
    return ALL.filter((s) => used.value.includes(s) || kept.includes(s))
  })
}
