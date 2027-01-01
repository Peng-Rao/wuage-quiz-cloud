import { computed, onMounted, ref } from 'vue'
import { bankApi } from '@/api/bank'
import { STAGES } from '@/data/constants'
import { useAppStore } from '@/stores/app'
import { useAuthStore } from '@/stores/auth'

const MAX_AGE = 5 * 60_000

/** 页头可选的学段学科：只列出有试卷的。showAll 为真（上传页，需先选学科才能传新学科的试卷）、
 * 还没有任何试卷或读取失败时，列出全部有权限的学科。 */
export function useStageSubjects(showAll: () => boolean) {
  const app = useAppStore()
  const auth = useAuthStore()
  /** 各学段有试卷的学科；未读取到时为 null */
  const used = ref<Record<string, string[]> | null>(null)
  let loadedAt = 0

  const filterStages = (keep: (stage: string, subject: string) => boolean) => Object.fromEntries(
    Object.entries(STAGES).map(([stage, subjects]) => [stage, subjects.filter((s) => keep(stage, s))] as const)
      .filter(([, subjects]) => subjects.length))

  const granted = computed(() => filterStages((_, s) => auth.isAdmin || !!auth.user?.subjects.includes(s)))
  const withPapers = computed(() => filterStages((stage, s) =>
    !!granted.value[stage]?.includes(s) && !!used.value?.[stage]?.includes(s)))
  const stages = computed(() => {
    if (showAll() || !Object.keys(withPapers.value).length) return granted.value
    // 当前所选始终列出，避免在上传页选了新学科后找不到
    return filterStages((stage, s) => !!withPapers.value[stage]?.includes(s)
      || (stage === app.stage && s === app.subject && !!granted.value[stage]?.includes(s)))
  })

  /** 读取有试卷的学科，五分钟内不重复读取 */
  async function refresh() {
    if (Date.now() - loadedAt < MAX_AGE) return
    loadedAt = Date.now()
    try {
      used.value = Object.fromEntries(await Promise.all(Object.keys(STAGES).map(async (stage) =>
        [stage, (await bankApi.listPapers({ stage, limit: 1 })).facets.subjects.map((f) => f.name)] as const)))
    } catch { loadedAt = 0 }
  }

  onMounted(async () => {
    const before = `${app.stage}/${app.subject}`
    await refresh()
    // 默认学科没有试卷时换成有试卷的，优先同一学科的其他学段；已手动切换或在上传页则不动
    const options = Object.entries(withPapers.value)
    if (showAll() || before !== `${app.stage}/${app.subject}` || !options.length
      || withPapers.value[app.stage]?.includes(app.subject)) return
    const same = options.find(([, subjects]) => subjects.includes(app.subject))
    if (same) app.pickSubject(same[0], app.subject)
    else app.pickSubject(options[0][0], options[0][1][0])
  })

  return { stages, refresh }
}
